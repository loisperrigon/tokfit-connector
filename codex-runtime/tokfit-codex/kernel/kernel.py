"""Pilote du noyau : démarre `worker.py`, lui passe le code, borne le temps et la sortie.

Délai dépassé : SIGINT (la cellule s'arrête, l'état reste), renvoyé pendant
un délai de grâce ; une cellule qui l'ignore encore (appel en C, interruption
attrapée) continue, l'état gardé : l'appel suivant l'attend jusqu'à son propre
délai, en renvoyant SIGINT, et ne redémarre le noyau qu'ensuite. Noyau
mort (crash, `os._exit`, mémoire épuisée) : redémarrage, l'amorce rejouée, et le modèle lit la sortie déjà écrite
par la cellule (aperçus du worker), la cause (signal ou code, mémoire maximale) et les noms perdus (`Noyau.mort`).

Un outil qui attend plus longtemps que le reste du délai (`shell(timeout_s=…)`…) le fait reculer, jusqu'à
PROLONGEE_MAX depuis le début de la cellule (`kernel/cellule.py`) ; le délai affiché est alors celui atteint.
Un client qui borne le temps d'un appel (`attente_max_s` : `claude -p` avec tâches de fond, qui passe un appel MCP
en tâche de fond après 120 s et peut finir avant son résultat) reçoit la main avant : la cellule continue, état gardé,
jusqu'à son propre délai ; l'appel suivant l'attend (borné de même), montre sa sortie, puis lance son propre code. Ce
délai n'est vérifié qu'à cet appel suivant. En session interactive, l'appel tient jusqu'au bout (le client en
rapporte le résultat, `Fond` de `kernel/server.py`). `annuler` interrompt la cellule d'un appel que le client annule.
Une cellule coupée propose l'arrière-plan (`job`). Les travaux de fond s'arrêtent avec le noyau : redémarrage,
fin de session.

Le noyau tourne sur le Python du projet, celui que lance `python3` dans `shell()` depuis
son dossier (`python_du_projet`) : le `.venv` du dossier s'il existe, sinon le premier
`python3` du PATH, avec -B ; ses paquets, son site de l'utilisateur et sa version sont
donc ceux du projet. Sans Python du projet utilisable (absent, avant 3.9, sonde en échec,
noyau mort à son démarrage, `TOKFIT_PYTHON` posé), il tourne sur l'interpréteur du
serveur (le Python de tokfit, choisi par `kernel/launch.sh`), avec -I (ni PYTHONPATH, ni
PYTHONHOME, ni site de l'utilisateur) et -B ; les paquets d'un venv du projet de même
version s'y ajoutent (`kernel/projet.py`, au démarrage du worker). Environnement des
commandes qu'il lance : un dossier de shims en tête du PATH, où `python` et `python3`
lancent le `.venv` du dossier courant s'il existe, sinon le premier `python3` du PATH,
sinon le Python de tokfit (machine sans Python), sans boucler avec un autre relais du PATH
(`MARQUE_SHIM`), et `PYTHONDONTWRITEBYTECODE=1`.
Les options du plugin n'y passent pas ; le lien au service arrive par une
variable que le noyau retire à son démarrage (`kernel/pack.py`).
"""
from __future__ import annotations

import json
import logging
import os
import queue
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from kernel import tubes
from kernel.cellule import (
    AMORCE, APERCU, CELLULE, DOSSIER, GROUPES, IMPORTS, PROLONGE, PROLONGEE_MAX, REQUETE_SONDE, SONDE, VARIABLES,
)
from kernel.output import MAX_SORTIE, marge_valide, tronque
from kernel.pack import Lien, environnement_du_noyau
from kernel.projet import suivi_par_git

# Code du worker figé au démarrage du serveur (constat du 24/12/2026 : serveur ouvert à 06:47, plugin mis à jour en
# place à 10:05, noyau relancé à 14:37 sur le nouveau `worker.py`, dont l'ancien pilote prenait les aperçus pour la
# réponse ; deux appels sans réponse pendant 1800 s, puis chaque sortie rendue deux appels plus tard) : les fichiers
# que le worker importe, lus à l'import de ce module (en même temps que le code du serveur), sont réécrits dans le
# dossier du noyau à chaque démarrage, et le worker part de là. Une mise à jour du plugin, ou le retrait de son ancien
# dossier, ne vaut qu'à la session suivante.
FICHIERS_DU_WORKER = ("kernel/*.py", "hooks/completion.py")
WORKER = "kernel/worker.py"  # dans `code_du_worker`
CODE = "code"  # sous-dossier du dossier du noyau qui reçoit le code du worker
TIMEOUT_MAX = 600  # délai le plus long d'une cellule (`timeout_s` de l'outil)
GRACE_S = 5.0
INTERRUPTION_TOUS_S = 0.5
REDEMARRE = "[kernel restarted: state lost]"
# Noyau mort (retour d'un client du 24/12/2026 : 2 965 images d'une vidéo chargées en liste, ~18 Go, puis seulement
# REDEMARRE, sans cause ni sortie, un tour perdu à deviner) : sa sortie déjà écrite (aperçus du worker), la cause
# (signal ou code, mémoire maximale du processus mort et mémoire disponible) et les noms à redéfinir.
MORT = "[kernel died: {}]"
SANS_MEMOIRE = "likely out of memory: load less at once (iterate, batch, or memory-map the data)"
SIGKILL_SEUL = "sent by the system's out-of-memory killer or by another process"
PERDUS = "\n[names to define again: {}]"
# Part de la mémoire disponible atteinte par un noyau tué par SIGKILL pour que la mort soit dite « out of memory ».
PART_SANS_MEMOIRE = 0.5
FIN_DU_MORT_S = 2.0  # attente de la fin du processus dont le tube s'est fermé
TOURNE_ENCORE = ("[cell still running after {} s: it ignores the interrupt (long call in C, or KeyboardInterrupt "
                 "caught); state kept, the next call waits for it up to its timeout_s, then restarts the kernel]")
FINIE_ENFIN = "[previous cell stopped; its output:]\n"
RENDUE = ("[cell still running after {} s (its timeout: {} s), state kept: call agir again; the next call waits for it, "
          "shows its output, then runs its own code]")
ATTENDUE = ("[previous cell still running after {} s (its timeout: {} s): your code was not run; call agir again to "
            "keep waiting]")
FINIE_APRES = "[previous cell finished after {} s; its output:]\n"
PRECEDENTE = "[previous cell:]\n"
NON_LANCE = "\n[your code was not run]"
TOUJOURS_SOURD = "[previous cell still running after {} more s]"
PLUS_LONG = "\n[longer work: run it in the background with job(command) and check on it in later calls{}]"
ENCORE = ", or run it again with timeout_s={} ({} at most)"
TRAVAUX_ARRETES = "\n[background jobs stopped: {}]"
ARRETE = "[kernel stopped: the session is closing]"
log = logging.getLogger("tokfit.kernel")
# Shim de `python` et `python3` : les dossiers de shims (celui-ci, ceux d'un noyau qui lance ce noyau) sont
# sautés, sinon deux shims se relanceraient l'un l'autre. PYTHONHOME ne vaut jamais pour le Python de tokfit.
# Un autre relais du PATH peut relancer « le premier python3 du PATH qui n'est pas lui », donc ce shim (garde-fou
# d'Alfie, boucle sans fin constatée le 30/11/2026) : avant chaque exec, le shim note dans `MARQUE_SHIM` son pid
# et les dossiers déjà essayés ; rappelé dans le même processus (exec après exec, même pid), il les saute. Une
# marque d'un autre pid (héritée par le vrai Python et ses enfants) ne compte pas.
MARQUE_SHIM = "NOYAU_PY_SHIM"
SHIM_PYTHON = """#!/bin/sh
# {nom} du noyau : le .venv du dossier courant s'il existe, sinon le premier python3 du PATH, sinon le Python de tokfit.
if [ -x .venv/bin/python ]; then exec "$(pwd)/.venv/bin/python" "$@"; fi
essayes=
case ${marque} in "$$:"*) essayes=${{{marque}#"$$:"}} ;; esac
set -f
IFS=:
for d in $PATH; do
  case $d in ''|*/noyau-shims-*) continue ;; esac
  case ":$essayes:" in *":$d:"*) continue ;; esac
  if [ -x "$d/python3" ] && [ ! -d "$d/python3" ]; then
    {marque}="$$:$essayes:$d"
    export {marque}
    exec "$d/python3" "$@"
  fi
done
unset PYTHONHOME {marque}
exec {secours} "$@"
"""
# Sous Windows (fichiers .cmd, trouvés par PATHEXT) : le .venv du dossier courant, sinon le premier python.exe
# du PATH qui n'est pas l'alias du Microsoft Store (WindowsApps, qui ouvre le Store au lieu de Python), sinon le
# Python de tokfit. `python3.exe` n'existe guère sous Windows : le shim `python3` suit la même règle.
SHIM_CMD = """@echo off
rem {nom} du noyau : .venv du dossier courant, sinon python.exe du PATH, sinon le Python de tokfit.
if not exist ".venv\\Scripts\\python.exe" goto systeme
"%CD%\\.venv\\Scripts\\python.exe" %*
exit /b %errorlevel%
:systeme
set "TOKFIT_PY="
for %%P in (python.exe) do set "TOKFIT_PY=%%~$PATH:P"
if defined TOKFIT_PY echo "%TOKFIT_PY%" | find /i "\\WindowsApps\\" >nul && set "TOKFIT_PY="
if not defined TOKFIT_PY set "PYTHONHOME=" & set "TOKFIT_PY={secours}"
"%TOKFIT_PY%" %*
"""
SHIMS = ("python", "python3")
# Dossier des shims : `noyau-shims-<pid du serveur>-<hasard>`, retiré à l'arrêt du noyau ; un serveur tué sans
# arrêter ses noyaux (SIGKILL, SIGTERM) laisse le sien, que le prochain dossier créé retire (pid mort).
PREFIXE_SHIMS = "noyau-shims-"
# Python du projet pour le noyau (17/11/2026, retours d'un client : Pillow absent du Python de tokfit, paquets
# d'un .venv 3.14 invisibles d'un noyau 3.13) : la règle des shims, appliquée au dossier du noyau. La sonde
# vérifie la version et les modules dont le worker a besoin, sans rien importer du projet : elle tourne depuis le
# dossier du worker (`sys.path[0]` du worker), jamais depuis celui du projet.
SONDE_NOYAU = ("import sys; sys.version_info >= (3, 9) or sys.exit(1); "
               "import ast, base64, json, linecache, queue, signal, site, subprocess, threading, traceback; "
               "print('noyau-ok')")
SONDE_NOYAU_S = 10.0
RELAIS_MACOS = "/usr/bin/python3"  # sans outils de développement, il ouvre la fenêtre d'installation


class Execution(NamedTuple):
    sortie: str
    ok: bool
    fini: Optional[str] = None
    # Appels par outil pendant la cellule (`module.nom` -> nombre).
    usage: Optional[Dict[str, int]] = None
    # Images montrées par `look` (`{"data": base64, "mimeType": …}`), rendues en blocs image.
    images: Optional[List[Dict[str, str]]] = None
    cell_response: bool = False


class Sonde(NamedTuple):
    """Réponse du noyau à la sonde (`Noyau.sonder`) : un travail de fond vivant, et son dossier courant."""
    travaux: bool
    dossier: Optional[str]


def memoire_residente_mo(pid: int) -> Optional[int]:
    """Mémoire résidente du processus `pid`, en Mo : /proc sous Linux, `ps` ailleurs sous POSIX (macOS) ; None sous
    Windows, ou si elle ne se lit pas (processus parti)."""
    if tubes.WINDOWS:
        return None
    try:
        if Path("/proc/self/status").exists():
            for ligne in Path(f"/proc/{pid}/status").read_text(encoding="ascii", errors="replace").splitlines():
                if ligne.startswith("VmRSS:"):
                    return int(ligne.split()[1]) // 1024
            return None
        sortie = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=SONDE_NOYAU_S).stdout.strip()
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None
    return int(sortie) // 1024 if sortie.isdigit() else None


def fin_du_processus(processus: "subprocess.Popen[bytes]", delai_s: float = FIN_DU_MORT_S) \
        -> Tuple[Optional[int], Optional[int]]:
    """Le processus mort (son tube fermé) attendu au plus `delai_s` : son code de retour (négatif : tué par ce signal)
    et sa mémoire résidente maximale en Mo (`wait4`, POSIX) ; None pour ce qui ne se sait pas (toujours vivant,
    Windows, déjà attendu ailleurs)."""
    if not tubes.WINDOWS:
        fin = time.monotonic() + delai_s
        while True:
            try:
                pid, statut, usage = os.wait4(processus.pid, os.WNOHANG)
            except ChildProcessError:
                break  # déjà attendu par Popen : son code seul
            if pid:
                processus.returncode = os.waitstatus_to_exitcode(statut)
                octets = usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024)  # octets sous macOS, Ko ailleurs
                return processus.returncode, octets // 2 ** 20
            if time.monotonic() >= fin:
                return None, None
            time.sleep(0.02)
    try:
        return processus.wait(delai_s), None
    except subprocess.TimeoutExpired:
        return None, None


def limite_du_cgroup_mo() -> Optional[int]:
    """Linux : la plus basse limite `memory.max` du cgroup v2 de ce processus et de ses parents, en Mo ; None sans
    limite ou hors cgroup v2."""
    try:
        chemin = next((ligne[3:] for ligne in Path("/proc/self/cgroup").read_text().splitlines()
                       if ligne.startswith("0::")), None)
    except OSError:
        return None
    if chemin is None:
        return None
    dossier = Path("/sys/fs/cgroup") / chemin.strip().lstrip("/")
    limites = []
    for niveau in (dossier, *dossier.parents):
        try:
            valeur = (niveau / "memory.max").read_text().strip()
        except OSError:
            valeur = ""
        if valeur.isdigit():
            limites.append(int(valeur) // 2 ** 20)
        if niveau == Path("/sys/fs/cgroup"):
            break
    return min(limites) if limites else None


def memoire_disponible_mo() -> Optional[int]:
    """Mémoire que le noyau peut prendre, en Mo : la mémoire physique, ou la limite du cgroup si elle est plus basse ;
    None si rien ne se lit (Windows)."""
    try:
        physique: Optional[int] = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 2 ** 20
    except (AttributeError, ValueError, OSError):
        physique = None
    tailles = [taille for taille in (physique, limite_du_cgroup_mo()) if taille]
    return min(tailles) if tailles else None


def taille_mo(mo: int) -> str:
    return f"{mo / 1024:.1f} GB" if mo >= 1024 else f"{mo} MB"


def cause_de_mort(code: Optional[int], pic_mo: Optional[int], disponible_mo: Optional[int]) -> str:
    """La mort d'un noyau en une ligne : signal ou code de sortie, mémoire maximale, et l'épuisement de la mémoire
    quand un SIGKILL suit un pic d'au moins PART_SANS_MEMOIRE de la mémoire disponible."""
    if code is None:
        parts = ["cause unknown"]
    elif code < 0:
        try:
            nom = signal.Signals(-code).name
        except ValueError:
            nom = str(-code)
        parts = [f"killed by signal {nom}"]
    else:
        parts = [f"exited with code {code:#x}" if code > 0xFFFF else f"exited with code {code}"]
    if pic_mo is not None:
        parts.append(f"peak memory {taille_mo(pic_mo)}"
                     + (f" of {taille_mo(disponible_mo)} available" if disponible_mo else ""))
    if code == -getattr(signal, "SIGKILL", 9):
        sans_memoire = pic_mo is not None and disponible_mo is not None and pic_mo >= disponible_mo * PART_SANS_MEMOIRE
        parts.append(SANS_MEMOIRE if sans_memoire else SIGKILL_SEUL)
    return "; ".join(parts)


def noms_valides(noms: object) -> List[str]:
    return [nom for nom in noms if isinstance(nom, str)] if isinstance(noms, list) else []


def code_du_worker(racine: Path) -> Dict[str, bytes]:
    """Les fichiers du plugin de racine `racine` dont le worker a besoin : chemin relatif (`/`) → contenu."""
    return {chemin.relative_to(racine).as_posix(): chemin.read_bytes()
            for motif in FICHIERS_DU_WORKER for chemin in sorted(racine.glob(motif))}


CODE_DU_WORKER = code_du_worker(Path(__file__).resolve().parent.parent)


def ecrire_code(dossier: Path, code: Dict[str, bytes]) -> Path:
    """Écrit `code` (`code_du_worker`) sous `dossier` et rend le chemin du worker."""
    for relatif, contenu in code.items():
        chemin = dossier.joinpath(*relatif.split("/"))
        chemin.parent.mkdir(parents=True, exist_ok=True)
        chemin.write_bytes(contenu)
    return dossier.joinpath(*WORKER.split("/"))


def creer_shims(dossier: Path, secours: str = sys.executable) -> Path:
    """Écrit les shims (`python`, `python3`) dans `dossier` et le rend ; `secours` : le Python de tokfit."""
    dossier.mkdir(parents=True, exist_ok=True)
    for nom in SHIMS:
        if tubes.WINDOWS:
            (dossier / f"{nom}.cmd").write_text(SHIM_CMD.format(nom=nom, secours=secours), encoding="utf-8")
            continue
        shim = dossier / nom
        shim.write_text(SHIM_PYTHON.format(nom=nom, secours=shlex.quote(secours), marque=MARQUE_SHIM), encoding="utf-8")
        shim.chmod(0o755)
    return dossier


def dossier_de_shims() -> "tempfile.TemporaryDirectory[str]":
    """Un dossier neuf pour les shims d'un noyau, après le retrait de ceux des serveurs morts."""
    balayer_shims(Path(tempfile.gettempdir()))
    return tempfile.TemporaryDirectory(prefix=f"{PREFIXE_SHIMS}{os.getpid()}-")


def balayer_shims(racine: Path) -> None:
    """Retire de `racine` les dossiers de shims de cet utilisateur dont le serveur (pid du nom) est mort. Un nom
    sans pid (avant le 30/11/2026) reste au nettoyage du système. Rien sous Windows, où `os.kill` tue."""
    if tubes.WINDOWS:
        return
    for dossier in racine.glob(PREFIXE_SHIMS + "*"):
        pid, separateur, _ = dossier.name[len(PREFIXE_SHIMS):].partition("-")
        if not (separateur and pid.isdigit()) or processus_vivant(int(pid)):
            continue
        try:
            infos = dossier.lstat()
            if stat.S_ISDIR(infos.st_mode) and infos.st_uid == os.getuid():
                shutil.rmtree(dossier)
        except OSError as erreur:
            log.warning("dossier de shims %s non retiré (%s)", dossier, erreur)


def processus_vivant(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def relais_macos(chemin: str) -> bool:
    if sys.platform != "darwin" or chemin != RELAIS_MACOS:
        return False
    try:
        return subprocess.run(["xcode-select", "-p"], capture_output=True, timeout=SONDE_NOYAU_S).returncode != 0
    except (OSError, subprocess.TimeoutExpired):
        return True


def candidat_du_projet(dossier: str, env: Dict[str, str]) -> Optional[str]:
    """Ce que lance `python3` dans `shell()` depuis `dossier` (règle des shims), None sans rien. Un `.venv` dont
    l'interpréteur est suivi par le dépôt git du projet est sauté."""
    venv = Path(dossier, ".venv", "Scripts", "python.exe") if tubes.WINDOWS else Path(dossier, ".venv", "bin", "python")
    if venv.is_file():
        if not suivi_par_git(str(venv)):
            return str(venv)
        log.warning("Python du projet %s écarté (suivi par git)", venv)
    nom = "python.exe" if tubes.WINDOWS else "python3"
    for entree in env.get("PATH", "").split(os.pathsep):
        if not entree or "noyau-shims-" in entree or (tubes.WINDOWS and "\\windowsapps" in entree.lower()):
            continue
        chemin = os.path.join(entree, nom)
        if os.path.isfile(chemin) and os.access(chemin, os.X_OK):
            return None if relais_macos(chemin) else chemin
    return None


def python_du_projet(dossier: str, env: Dict[str, str], depuis: Path) -> Optional[str]:
    """Le Python du projet s'il peut porter le noyau (3.9 ou plus, sonde réussie, lancée depuis `depuis`, le dossier du
    worker), None sinon : le noyau prend alors l'interpréteur du serveur. `TOKFIT_PYTHON` (interpréteur imposé par l'utilisateur) vaut aussi
    pour le noyau."""
    if env.get("TOKFIT_PYTHON"):
        return None
    chemin = candidat_du_projet(dossier, env)
    if chemin is None:
        return None
    try:
        sonde = subprocess.run([chemin, "-B", *tubes.OPTIONS_PYTHON, "-c", SONDE_NOYAU], cwd=depuis, env=env,
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=SONDE_NOYAU_S)
    except (OSError, subprocess.TimeoutExpired) as erreur:
        log.warning("Python du projet %s écarté (%s)", chemin, type(erreur).__name__)
        return None
    if sonde.returncode != 0 or sonde.stdout.strip() != b"noyau-ok":
        log.warning("Python du projet %s écarté (sonde : code %s)", chemin, sonde.returncode)
        return None
    return chemin


def environnement(shims: Path, base: Optional[Dict[str, str]] = None, lien: Optional[Lien] = None) -> Dict[str, str]:
    env = environnement_du_noyau(dict(os.environ if base is None else base), lien)
    env["PATH"] = os.pathsep.join(p for p in (str(shims), env.get("PATH", "")) if p)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def lire_en_fond(fd: int) -> "queue.Queue[bytes]":
    """Lit le tube `fd` dans un fil (le même code sous POSIX et Windows, où `select` ne prend pas de tube) ;
    les morceaux arrivent dans la file rendue, b"" à la fermeture, et le fil ferme `fd`."""
    file: "queue.Queue[bytes]" = queue.Queue()

    def boucle() -> None:
        try:
            while True:
                try:
                    morceau = os.read(fd, 65536)
                except OSError:
                    morceau = b""  # Windows : tube cassé à la mort du noyau
                file.put(morceau)
                if not morceau:
                    return
        finally:
            os.close(fd)

    threading.Thread(target=boucle, name="reponses-du-noyau", daemon=True).start()
    return file


def plus_long(duree_s: int) -> str:
    """Après un délai dépassé (cellule arrêtée après `duree_s`) : l'arrière-plan, et le délai à redemander (quatre
    fois plus, au plus TIMEOUT_MAX) s'il reste de la marge."""
    encore = ENCORE.format(min(duree_s * 4, TIMEOUT_MAX), TIMEOUT_MAX) if duree_s < TIMEOUT_MAX else ""
    return PLUS_LONG.format(encore)


def coupee_sourde(duree_s: int) -> str:
    """Cellule qui ignore l'interruption après son délai de `duree_s` : elle continue, état gardé."""
    return TOURNE_ENCORE.format(duree_s) + plus_long(duree_s)


def joindre(precedente: Optional[Execution], execution: Execution) -> Execution:
    """`execution` (sa sortie commence déjà par celle de `precedente`), avec les appels d'outils, les images et la
    fin de tour de la cellule précédente, finie pendant cet appel."""
    if precedente is None:
        return execution
    usage = dict(precedente.usage or {})
    for nom, nombre in (execution.usage or {}).items():
        usage[nom] = usage.get(nom, 0) + nombre
    images = [*(precedente.images or []), *(execution.images or [])]
    return execution._replace(usage=usage or None, images=images or None,
                              fini=execution.fini if execution.fini is not None else precedente.fini)


class NoyauMort(Exception):
    """Le processus du noyau a disparu pendant une cellule."""


class Noyau:
    def __init__(self, amorce: str = "", max_sortie: int = MAX_SORTIE, cwd: Optional[str] = None,
                 lien: Optional[Lien] = None, code: Optional[Dict[str, bytes]] = None) -> None:
        self.amorce = amorce
        # Code que lance chaque démarrage (`CODE_DU_WORKER` : celui que le serveur a lu en même temps que le sien).
        self.code = CODE_DU_WORKER if code is None else code
        # Numéro de la dernière cellule envoyée (`cellule.CELLULE`) : seul ce qui en vient est lu.
        self.numero = 0
        self.lien = lien
        self.max_sortie = max_sortie
        self.cwd = cwd
        self.processus: Optional[subprocess.Popen[bytes]] = None
        self.requetes: Optional[int] = None
        # Morceaux lus sur le tube des réponses par un fil dédié (b"" : tube fermé), un fil et une file par
        # démarrage : rien d'un noyau arrêté ne se mêle au suivant.
        self.reponses: Optional["queue.Queue[bytes]"] = None
        # Tube d'interruption (Windows, `kernel/tubes.py`) ; None : SIGINT.
        self.interruption: Optional[int] = None
        self.tampon = b""
        self.shims: Optional[tempfile.TemporaryDirectory[str]] = None
        # Posé par `fermer()` : plus aucun redémarrage, l'arrêt du serveur est en cours.
        self.ferme = False
        # Une cellule a dépassé son délai sans céder à l'interruption et tourne encore.
        self.en_cours = False
        # Cellule en cours de lecture : son début et son échéance, que ses outils font reculer (`kernel/cellule.py`).
        self.debut: Optional[float] = None
        self.echeance = 0.0
        # La cellule en cours a rendu la main avant son délai (`attente_max_s`) : elle continue, l'appel suivant
        # l'attend ; `debut` et `echeance` restent les siens.
        self.rendue = False
        # Groupes de processus des travaux de fond du noyau (`job`), arrêtés avec lui.
        self.groupes: List[int] = []
        # Interpréteur du noyau, choisi au premier démarrage (`python_du_projet`) ; sys.executable : celui du serveur.
        self.python: Optional[str] = None
        # Faux tant que le noyau lancé n'a rendu aucune réponse : mort avant, sur le Python du projet, il repasse sur
        # celui du serveur.
        self.eprouve = False
        # Dernier aperçu de la sortie de la cellule en cours (`cellule.APERCU`), montré si le noyau meurt.
        self.apercu = ""
        # Noms définis par le modèle selon la dernière réponse (hors amorce), cités si le noyau meurt.
        self.variables: List[str] = []
        self.imports: List[str] = []

    def demarrer(self) -> str:
        """Lance le noyau et rejoue l'amorce ; rend ce que l'amorce a écrit."""
        self.arreter()
        lecture_enfant, ecriture_parent = os.pipe()
        lecture_parent, ecriture_enfant = os.pipe()
        enfant = [lecture_enfant, ecriture_enfant]
        if tubes.WINDOWS:
            lecture_interruption, self.interruption = os.pipe()
            enfant.append(lecture_interruption)
        if self.shims is None:
            self.shims = dossier_de_shims()
        env = environnement(creer_shims(Path(self.shims.name)), lien=self.lien)
        worker = ecrire_code(Path(self.shims.name) / CODE, self.code)
        if self.python is None:
            self.python = python_du_projet(self.cwd or os.getcwd(), env, worker.parent) or sys.executable
            log.info("noyau sur %s", self.python)
        arguments, options = tubes.pour_enfant(enfant)

        def lancer(python: str) -> "subprocess.Popen[bytes]":
            isolement = ["-I"] if python == sys.executable else []
            return subprocess.Popen(
                [python, *isolement, "-B", *tubes.OPTIONS_PYTHON, str(worker), arguments[0], arguments[1],
                 str(self.max_sortie), *arguments[2:]],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                cwd=self.cwd, env=env, **options,
            )

        try:
            try:
                self.processus = lancer(self.python)
            except OSError as erreur:
                if self.python == sys.executable:
                    raise
                log.warning("noyau non lancé sur %s (%s) : Python du serveur", self.python, type(erreur).__name__)
                self.python = sys.executable
                self.processus = lancer(self.python)
        finally:
            for fd in enfant:
                os.close(fd)
        self.requetes, self.reponses, self.tampon = ecriture_parent, lire_en_fond(lecture_parent), b""
        self.en_cours = self.eprouve = self.rendue = False
        self.debut = None
        self.apercu = ""
        self.variables, self.imports = [], []
        if not self.amorce:
            return ""
        return self.executer(self.amorce, 120, amorce=True).sortie

    def arreter(self) -> None:
        self.arreter_travaux()
        # Le tube des réponses appartient à son fil, qui le ferme quand le noyau s'arrête.
        for fd in (self.requetes, self.interruption):
            if fd is not None:
                os.close(fd)
        self.requetes = self.interruption = None
        self.reponses = None
        if self.processus is not None and self.processus.poll() is None:
            self.processus.kill()
            self.processus.wait()
        self.processus = None
        if self.shims is not None:
            self.shims.cleanup()
            self.shims = None

    def fermer(self) -> None:
        """Arrêt du serveur : le processus est tué tout de suite, même au milieu d'une cellule
        (celle-ci rend ARRETE, sans redémarrage) ; `arreter()` libère ensuite le reste."""
        self.ferme = True
        processus = self.processus
        if processus is not None and processus.poll() is None:
            processus.kill()
        self.arreter_travaux()

    def arreter_travaux(self) -> str:
        """Arrête les travaux de fond du noyau ; rend la ligne qui le dit, vide s'il n'y en avait pas."""
        groupes, self.groupes = self.groupes, []
        for groupe in groupes:
            tubes.tuer_groupe(groupe)
        return TRAVAUX_ARRETES.format(len(groupes)) if groupes else ""

    def executer(self, code: str, timeout_s: int, faits: Optional[Dict[str, Any]] = None,
                 attente_max_s: Optional[float] = None, amorce: bool = False) -> Execution:
        """Lance `code`, `timeout_s` au plus (ses outils le prolongent) ; l'appel rend la main au bout
        d'`attente_max_s` s'il est donné, la cellule continuant alors jusqu'à son délai (voir le module). `amorce` :
        le code est l'amorce, ses noms ne sont pas ceux du modèle."""
        if self.ferme:
            return Execution(ARRETE, False)
        if self.processus is None:
            self.demarrer()
        rendre = None if attente_max_s is None else time.monotonic() + max(attente_max_s, 0.0)
        prefixe = ""
        precedente: Optional[Execution] = None
        lance = False
        try:
            if self.en_cours:
                attente = float(timeout_s) if rendre is None else min(float(timeout_s), self.reste(rendre))
                sourde = self.interrompre_jusqu_a(attente)
                if sourde is None:
                    log.warning("cellule toujours sourde à SIGINT après %s s de plus : redémarrage", round(attente))
                    sortie = f"{TOUJOURS_SOURD.format(round(attente))}\n{REDEMARRE}{self.arreter_travaux()}{self.perdus()}"
                    return Execution(tronque(f"{sortie}\n{self.demarrer()}".rstrip("\n"), self.max_sortie), False)
                self.en_cours = False
                prefixe = FINIE_ENFIN + str(sourde["sortie"]).rstrip("\n") + "\n\n"
            if self.rendue:
                assert self.debut is not None
                debut_precedente = self.debut
                reponse = self.attendre(rendre)
                if reponse is None and time.monotonic() < self.echeance:
                    return Execution(ATTENDUE.format(round(time.monotonic() - debut_precedente),
                                                     round(self.echeance - debut_precedente)), True)
                self.rendue = False
                if reponse is None:
                    coupee = self.couper(debut_precedente)
                    if coupee is None:
                        return Execution(tronque(coupee_sourde(round(self.echeance - debut_precedente)) + NON_LANCE,
                                                 self.max_sortie), False)
                    prefixe = PRECEDENTE + coupee + "\n\n"
                else:
                    self.debut = None
                    precedente = self.borne(reponse, self.max_sortie + marge_valide(reponse.get("marge")))
                    prefixe = (FINIE_APRES.format(round(time.monotonic() - debut_precedente))
                               + precedente.sortie.rstrip("\n") + "\n\n")
            debut = time.monotonic()
            self.debut, self.echeance = debut, debut + timeout_s
            self.apercu = ""
            try:
                self.envoyer(code, timeout_s, faits, amorce)
                lance = True
                reponse = self.attendre(rendre)
            except BaseException:
                self.debut = None
                raise
            if reponse is None and time.monotonic() < self.echeance:
                self.rendue = True
                rendue = RENDUE.format(round(time.monotonic() - debut), round(self.echeance - debut))
                return joindre(precedente, Execution(tronque(prefixe + rendue, self.max_sortie), True))
            if reponse is not None:
                self.debut = None
                limite = self.max_sortie + marge_valide(reponse.get("marge"))
                execution = self.borne(reponse, limite)
                return joindre(precedente, execution._replace(sortie=tronque(prefixe + execution.sortie, limite)))
            coupee = self.couper(debut)
            if coupee is None:
                return joindre(precedente, Execution(
                    tronque(prefixe + coupee_sourde(round(self.echeance - debut)), self.max_sortie), False))
            return joindre(precedente, Execution(tronque(prefixe + coupee, self.max_sortie), False))
        except NoyauMort:
            if self.ferme:
                return Execution(ARRETE, False)
            sortie = self.mort(prefixe, lance)
            if not self.eprouve and self.python != sys.executable:
                log.warning("noyau mort avant sa première réponse sur %s : Python du serveur", self.python)
                self.python = sys.executable
        relance = self.demarrer()
        return Execution(tronque(f"{sortie}\n{relance}".rstrip("\n"), self.max_sortie), False)

    def mort(self, prefixe: str, lance: bool) -> str:
        """Le noyau est mort : ce que le modèle en lit, avant le redémarrage (sortie déjà rendue par l'appel, aperçu
        de la cellule, cause, travaux de fond arrêtés, noms perdus) ; `lance` : son code a été envoyé."""
        assert self.processus is not None
        code, pic_mo = fin_du_processus(self.processus)
        cause = cause_de_mort(code, pic_mo, memoire_disponible_mo() if pic_mo is not None else None)
        log.warning("noyau mort (%s) : redémarrage", cause)
        apercu = self.apercu.rstrip("\n")
        return (prefixe + (apercu + "\n" if apercu else "") + MORT.format(cause) + ("" if lance else NON_LANCE)
                + "\n" + REDEMARRE + self.arreter_travaux() + self.perdus())

    def perdus(self) -> str:
        """Les noms définis par le modèle, perdus avec le noyau ; vide s'il n'y en avait pas."""
        parts = ([", ".join(self.variables)] if self.variables else []) \
            + ([f"imports {', '.join(self.imports)}"] if self.imports else [])
        return PERDUS.format("; ".join(parts)) if parts else ""

    @staticmethod
    def reste(rendre: float) -> float:
        return max(rendre - time.monotonic(), 0.0)

    def attendre(self, rendre: Optional[float]) -> Optional[dict[str, object]]:
        """La réponse de la cellule en cours, None si son échéance passe ou, avant elle, l'instant `rendre`."""
        return self.lire(max(self.echeance - time.monotonic(), 0.0), rendre)

    def couper(self, debut: float) -> Optional[str]:
        """La cellule commencée à `debut` a passé son échéance : interrompue, sa sortie et le conseil ; None si elle
        ignore l'interruption (elle continue, état gardé, `en_cours`)."""
        duree = round(self.echeance - debut)
        self.debut = None
        reponse = self.interrompre_jusqu_a(GRACE_S)
        if reponse is not None:
            return f"{reponse['sortie']}[interrupted after {duree} s]{plus_long(duree)}"
        log.warning("cellule sourde à SIGINT après %s s : elle continue, état gardé", duree)
        self.en_cours = True
        return None

    def borne(self, reponse: dict[str, object], limite: int) -> Execution:
        """Réponse du worker vérifiée, sortie coupée à `limite` (la limite plus la marge des textes lus)."""
        ok = bool(reponse["ok"])
        fini = reponse.get("fini")
        usage = reponse.get("usage")
        appels = {cle: n for cle, n in usage.items() if isinstance(cle, str) and isinstance(n, int) and n > 0} \
            if isinstance(usage, dict) else {}
        brutes = reponse.get("images")
        images = [{"data": str(image["data"]), "mimeType": str(image["mimeType"])} for image in brutes
                  if isinstance(image, dict) and isinstance(image.get("data"), str)
                  and isinstance(image.get("mimeType"), str)] if isinstance(brutes, list) else []
        return Execution(tronque(str(reponse["sortie"]), limite), ok,
                         fini if ok and isinstance(fini, str) else None, appels or None, images or None, cell_response=True)

    def interrompre_jusqu_a(self, delai_s: float) -> Optional[dict[str, object]]:
        """Interrompt la cellule en cours, l'interruption renvoyée toutes les `INTERRUPTION_TOUS_S` ; sa
        réponse, None si elle tourne encore au bout de `delai_s`."""
        fin = time.monotonic() + delai_s
        while True:
            self.interrompre()
            reponse = self.lire(min(INTERRUPTION_TOUS_S, max(fin - time.monotonic(), 0.0)))
            if reponse is not None or time.monotonic() >= fin:
                return reponse

    def annuler(self) -> None:
        """Le client a annulé l'appel de la cellule en cours : interrompue, état gardé ; appelé d'un autre fil que
        celui qui l'attend, qui reçoit sa réponse (`KeyboardInterrupt`)."""
        if self.debut is not None and self.processus is not None and not self.ferme:
            self.interrompre()

    def interrompre(self) -> None:
        """Arrête la cellule en cours, l'état gardé : SIGINT, ou un octet sur le tube d'interruption."""
        assert self.processus is not None
        if self.interruption is None:
            os.kill(self.processus.pid, signal.SIGINT)
            return
        try:
            os.write(self.interruption, tubes.INTERRUPTION)
        except OSError:
            pass  # noyau mort : la lecture qui suit le dira

    def au_repos(self) -> bool:
        """Vrai entre deux cellules : noyau lancé, aucune cellule en cours, rendue avant son délai ni sourde."""
        return (self.processus is not None and not self.ferme and self.debut is None and not self.rendue
                and not self.en_cours)

    def sonder(self, delai_s: float) -> Optional[Sonde]:
        """Entre deux cellules, l'appelant seul à parler au noyau : ses travaux de fond encore vivants et son dossier
        courant ; None s'il n'est pas au repos ou ne répond pas dans `delai_s` (sa réponse tardive sera ignorée).
        Un noyau mort n'a plus de travail."""
        if not self.au_repos():
            return None
        assert self.processus is not None
        if self.processus.poll() is not None:
            return Sonde(False, None)
        fin = time.monotonic() + delai_s
        try:
            self.ecrire(REQUETE_SONDE)
            reponse = self.ligne(fin)
            while reponse is not None and SONDE not in reponse:
                reponse = self.ligne(fin)  # prolongation tardive d'une cellule finie : sans effet
        except NoyauMort:
            return Sonde(False, None)
        if reponse is None:
            return None
        groupes = reponse.get(GROUPES)
        self.groupes = [groupe for groupe in groupes if type(groupe) is int and groupe > 0] \
            if isinstance(groupes, list) else []
        dossier = reponse.get(DOSSIER)
        return Sonde(bool(self.groupes), dossier if isinstance(dossier, str) else None)

    def memoire_mo(self) -> Optional[int]:
        """Mémoire résidente du processus du noyau (sans ses travaux de fond), en Mo ; None si elle ne se lit pas."""
        return None if self.processus is None else memoire_residente_mo(self.processus.pid)

    def envoyer(self, code: str, timeout_s: int, faits: Optional[Dict[str, Any]] = None, amorce: bool = False) -> None:
        self.numero += 1
        requete: Dict[str, Any] = {"code": code, "timeout_s": timeout_s, CELLULE: self.numero,
                                   **({"faits": faits} if faits is not None else {}), **({AMORCE: True} if amorce else {})}
        self.ecrire(json.dumps(requete, ensure_ascii=False))

    def ecrire(self, ligne: str) -> None:
        """Une requête sur le tube du noyau ; NoyauMort s'il est fermé."""
        assert self.requetes is not None
        donnees = (ligne + "\n").encode("utf-8")
        try:
            while donnees:
                donnees = donnees[os.write(self.requetes, donnees):]
        except BrokenPipeError as erreur:
            raise NoyauMort() from erreur

    def lire(self, delai_s: float, rendre: Optional[float] = None) -> Optional[dict[str, object]]:
        """Une réponse, None si le délai passe ; NoyauMort si le tube se ferme. Une prolongation de la cellule en
        cours (`kernel/cellule.py`) déplace son échéance, et ce délai avec elle, sans dépasser l'instant `rendre` ;
        hors cellule (interruption, cellule sourde attendue), elle est ignorée. Chaque réponse dit les travaux de fond
        encore vivants."""
        fin = time.monotonic() + delai_s
        if rendre is not None:
            fin = min(fin, rendre)
        while True:
            reponse = self.ligne(fin)
            if reponse is not None and SONDE in reponse:
                continue  # réponse d'une sonde arrivée après son délai (`sonder`) : rien de la cellule
            if reponse is not None and not self.de_la_cellule(reponse):
                continue
            if reponse is not None and APERCU in reponse:
                apercu = reponse[APERCU]
                self.apercu = apercu if isinstance(apercu, str) else self.apercu
                continue
            if reponse is not None and PROLONGE not in reponse and not ("sortie" in reponse and "ok" in reponse):
                log.warning("message du noyau inconnu écarté (clés : %s)", ", ".join(sorted(reponse)))
                continue
            if reponse is None or PROLONGE not in reponse:
                break
            duree = reponse[PROLONGE]
            if self.debut is not None and isinstance(duree, (int, float)):
                # L'échéance peut baisser : après l'attente d'un outil, elle revient au délai de la cellule plus le
                # temps excusé (`cellule.relacher`).
                self.echeance = self.debut + min(float(duree), PROLONGEE_MAX)
                fin = self.echeance if rendre is None else min(self.echeance, rendre)
        if reponse is not None:
            groupes = reponse.get(GROUPES)
            self.groupes = [groupe for groupe in groupes if type(groupe) is int and groupe > 0] \
                if isinstance(groupes, list) else []
            if VARIABLES in reponse:
                self.variables, self.imports = noms_valides(reponse[VARIABLES]), noms_valides(reponse.get(IMPORTS))
        return reponse

    def de_la_cellule(self, message: dict[str, object]) -> bool:
        """Vrai si `message` vient de la dernière cellule envoyée (ou ne dit pas la sienne) ; la réponse d'une autre,
        celle d'un appel perdu (son fil arrêté sans la lire), est écartée et journalisée."""
        numero = message.get(CELLULE)
        if numero is None or numero == self.numero:
            return True
        if "sortie" in message:
            log.warning("réponse de la cellule %s écartée : la cellule attendue est la %s", numero, self.numero)
        return False

    def ligne(self, fin: float) -> Optional[dict[str, object]]:
        """Le message suivant du noyau, None si `fin` (horloge monotone) passe ; NoyauMort si le tube se ferme."""
        assert self.reponses is not None
        while b"\n" not in self.tampon:
            reste = fin - time.monotonic()
            if reste <= 0:
                return None
            try:
                morceau = self.reponses.get(timeout=reste)
            except queue.Empty:
                return None
            if not morceau:
                raise NoyauMort()
            self.tampon += morceau
        ligne, self.tampon = self.tampon.split(b"\n", 1)
        reponse = json.loads(ligne.decode("utf-8"))
        if not isinstance(reponse, dict):
            raise NoyauMort()
        self.eprouve = True
        return reponse
