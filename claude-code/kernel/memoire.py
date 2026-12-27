"""Mémoire du noyau : lue par le pilote (`kernel.py` : cause d'une mort ; `server.py` : noyaux inactifs lourds) et
par le worker après chaque cellule (`apres_cellule`).

Constat du 25/12/2026 : ~200 Mo de JSON traités dans le noyau restaient en variables d'une cellule à l'autre (~1,2 Go
résidents) ; sur un serveur partagé à court de mémoire, le fil d'un autre agent a été coupé, et rien dans les sorties
ne disait la taille du noyau. Libérés à la main (`del`, `gc.collect()`), il en restait ~270 Mo : la mémoire que
l'allocateur C garde après les avoir rendus. Après chaque cellule, le worker relit donc sa mémoire résidente :
au-delà de RENDRE_MO, il rend au système ce que l'allocateur garde (`malloc_trim` de la glibc,
`malloc_zone_pressure_relief` sous macOS) ; au-delà du seuil (`TOKFIT_KERNEL_HEAVY_MB`, celui des noyaux
lourds arrêtés plus tôt quand ils sont inactifs, `server.py`), abaissé quand la machine a peu de mémoire libre
(`seuil_effectif`), il ramasse aussi les cycles, puis ajoute à la sortie une ligne (`ALERTE`) : sa taille, la mémoire
libre et ses plus grosses variables (taille estimée par échantillons, `taille_estimee`), à libérer par `del`.
Sous Windows, la mémoire résidente ne se lit pas : rien n'est dit. Sous Linux, le pilote met en plus le worker en
tête des victimes du manque de mémoire (`prioriser_pour_oom`) : c'est lui qui meurt, le dit et repart
(`kernel.Noyau.mort`), plutôt qu'un voisin.

Constat du 26/12/2026 : une cellule qui lisait en entier 9 Go de journaux de session (fichiers jusqu'à 240 Mo) a
fait arrêter par systemd-oomd toute la session de l'agent. systemd-oomd tue un cgroup entier sur la pression mémoire,
sans regarder `oom_score_adj` : la priorité ne protège donc pas la session. Sous Linux, chaque cellule tourne sous un
plafond (`plafonner`, `RLIMIT_DATA` : la mémoire privée inscriptible, pas les réservations d'adresses) : ce que le
noyau tenait à son départ plus la moitié de la mémoire libre (`budget_mo`, PLANCHER_CELLULE_MO au moins ;
`TOKFIT_KERNEL_CELL_MB` le fixe, 0 l'enlève). Au-delà, l'allocation échoue : la cellule lève `MemoryError`,
l'état du noyau reste et la sortie finit par la ligne `EPUISEE`. Le plafond est levé après la cellule.

Constat du 27/12/2026 : une limite de `setrlimit` passe à tout processus lancé, et celle-ci est absolue (la mémoire du
noyau plus le budget) : un `shell`, un `job` ou un build lancé pendant une cellule était borné à ~1,5 Go, et un job de
fond le restait après elle. Le plafond est donc levé le temps de chaque lancement (`proteger_les_enfants`, posé au
démarrage du worker) : `subprocess.Popen`, `os.system`, `os.posix_spawn(p)`, `_posixsubprocess.fork_exec`
(multiprocessing) et `os.fork` (`os.register_at_fork`). Pendant ce temps, court sauf pour `os.system` qui attend la
commande, les autres fils du noyau ne sont pas plafonnés.
"""
from __future__ import annotations

import collections
import contextlib
import functools
import gc
import itertools
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import (BuiltinFunctionType, CodeType, FrameType, FunctionType, MethodType, ModuleType, TracebackType)
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Set, Tuple, TypeVar

from kernel import tubes

SEUIL_MO = 512  # mémoire résidente d'un noyau lourd : ligne d'alerte, arrêt plus tôt s'il reste inactif
RENDRE_MO = 128  # au-delà, l'allocateur rend au système la mémoire libérée après chaque cellule
PLANCHER_MO = 128  # seuil le plus bas, même sur une machine presque pleine
PART_LIBRE = 4  # le seuil ne dépasse pas le quart de la mémoire que le noyau pourrait prendre (la sienne + la libre)
SONDE_PS_S = 10.0
# oom_score_adj du worker (de -1000 à 1000, `prioriser_pour_oom`) : PRIORITE_OOM au moins (tué avant les processus
# ordinaires, à 0), et ECART_OOM au-dessus du pilote, qui le lui transmet sinon (le serveur d'Alfie pose déjà 800 à ses
# agents, constaté le 25/12/2026 : le noyau n'était pas devant le CLI qui l'a lancé).
PRIORITE_OOM = 500
ECART_OOM = 100
OOM_MAX = 1000
# Estimation des plus grosses variables : ECHANTILLON éléments au plus par conteneur (le reste extrapolé),
# PROFONDEUR_MAX niveaux, NOEUDS_MAX objets par variable, ESTIMATION_S secondes en tout.
ECHANTILLON = 32
PROFONDEUR_MAX = 8
NOEUDS_MAX = 20_000
ESTIMATION_S = 0.5
NOMS_CITES = 4
CITEE_MO = 1  # taille estimée en dessous de laquelle une variable n'est pas citée
ALERTE = "[kernel memory {taille} (over {seuil}{libre}): {noms}]"
LIBRE = "; {} free on this machine"
NOMS = "largest names {}; del those you no longer need"
SANS_NOM = "no large variable left: memory held by imported modules, or kept by Python after freeing"
# Plafond d'une cellule (`plafonner`) : au-delà de ce que le noyau tient à son départ, la mémoire libre divisée par
# PART_CELLULE, PLANCHER_CELLULE_MO au moins ; VARIABLE_CELLULE le fixe en Mo (0 : pas de plafond).
PART_CELLULE = 2
PLANCHER_CELLULE_MO = 256
VARIABLE_CELLULE = "TOKFIT_KERNEL_CELL_MB"
EPUISEE = ("[out of memory: a cell may take {budget} beyond what the kernel already held (half the free memory), so "
           "the session is not killed; the kernel and its variables are intact. Read big files in chunks or line by "
           "line, keep only what you need, del large variables]")

# Ni données du modèle ni conteneurs à parcourir : modules, classes, fonctions (leurs globales sont l'espace entier).
IGNORES = (ModuleType, type, FunctionType, BuiltinFunctionType, MethodType, CodeType, FrameType, TracebackType)
ATOMES = (str, bytes, bytearray, int, float, complex, bool, type(None), memoryview, range)
SEQUENCES = (list, tuple, set, frozenset, collections.deque)


def taille_mo(mo: int) -> str:
    return f"{mo / 1024:.1f} GB" if mo >= 1024 else f"{mo} MB"


def prioriser_pour_oom(pid: int, valeur: int = PRIORITE_OOM) -> bool:
    """Linux : met le processus `pid` en tête des victimes du manque de mémoire, devant ce processus-ci
    (`oom_score_adj` : `valeur` au moins, ECART_OOM au-dessus du sien, jamais abaissé) ; vrai si c'est fait ou s'il n'y
    a rien à faire (autre système, déjà plus haut), faux si l'écriture échoue."""
    propre = Path("/proc/self/oom_score_adj")
    fichier = Path(f"/proc/{pid}/oom_score_adj")
    if not propre.exists():
        return True
    try:
        cible = min(OOM_MAX, max(valeur, int(propre.read_text().strip()) + ECART_OOM))
        if int(fichier.read_text().strip()) >= cible:
            return True
        fichier.write_text(str(cible))
    except (OSError, ValueError):
        return False
    return True


def residente_mo(pid: int) -> Optional[int]:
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
                                text=True, timeout=SONDE_PS_S).stdout.strip()
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None
    return int(sortie) // 1024 if sortie.isdigit() else None


def niveaux_du_cgroup() -> List[Path]:
    """Linux, cgroup v2 : le dossier du cgroup de ce processus puis ceux de ses parents ; [] hors cgroup v2."""
    try:
        chemin = next((ligne[3:] for ligne in Path("/proc/self/cgroup").read_text().splitlines()
                       if ligne.startswith("0::")), None)
    except OSError:
        return []
    if chemin is None:
        return []
    racine = Path("/sys/fs/cgroup")
    dossier = racine / chemin.strip().lstrip("/")
    return [dossier, *(parent for parent in dossier.parents if racine in (parent, *parent.parents))]


def valeur_mo(fichier: Path) -> Optional[int]:
    """Nombre d'octets d'un fichier du cgroup (`memory.max`, `memory.current`) en Mo ; None pour « max » ou illisible."""
    try:
        valeur = fichier.read_text().strip()
    except OSError:
        return None
    return int(valeur) // 2 ** 20 if valeur.isdigit() else None


def limite_du_cgroup_mo() -> Optional[int]:
    """Linux : la plus basse limite `memory.max` du cgroup v2 de ce processus et de ses parents, en Mo ; None sans
    limite ou hors cgroup v2."""
    limites = [mo for mo in (valeur_mo(niveau / "memory.max") for niveau in niveaux_du_cgroup()) if mo is not None]
    return min(limites) if limites else None


def disponible_mo() -> Optional[int]:
    """Mémoire que le noyau peut prendre, en Mo : la mémoire physique, ou la limite du cgroup si elle est plus basse ;
    None si rien ne se lit (Windows)."""
    try:
        physique: Optional[int] = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 2 ** 20
    except (AttributeError, ValueError, OSError):
        physique = None
    tailles = [taille for taille in (physique, limite_du_cgroup_mo()) if taille]
    return min(tailles) if tailles else None


def libre_mo() -> Optional[int]:
    """Linux : mémoire encore libre pour ce processus, en Mo (`MemAvailable`, ou la marge la plus basse d'un cgroup
    limité, `memory.max` moins `memory.current`) ; None ailleurs."""
    try:
        meminfo = Path("/proc/meminfo").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    libres = [int(ligne.split()[1]) // 1024 for ligne in meminfo.splitlines() if ligne.startswith("MemAvailable:")]
    for niveau in niveaux_du_cgroup():
        limite, occupee = valeur_mo(niveau / "memory.max"), valeur_mo(niveau / "memory.current")
        if limite is not None and occupee is not None:
            libres.append(max(limite - occupee, 0))
    return min(libres) if libres else None


def seuil_effectif(seuil_mo: int, residente: int, libre: Optional[int]) -> int:
    """Le seuil d'alerte, abaissé sur une machine qui a peu de mémoire libre : au plus le PART_LIBRE de ce que le noyau
    pourrait occuper (sa mémoire et la libre), jamais sous PLANCHER_MO (ni au-dessus de `seuil_mo`)."""
    if libre is None:
        return seuil_mo
    return min(seuil_mo, max(PLANCHER_MO, (residente + libre) // PART_LIBRE))


def donnees_octets() -> Optional[int]:
    """Linux : la mémoire privée inscriptible de ce processus (`VmData`, ce que compte `RLIMIT_DATA`), en octets ;
    None ailleurs."""
    try:
        status = Path("/proc/self/status").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    for ligne in status.splitlines():
        if ligne.startswith("VmData:"):
            return int(ligne.split()[1]) * 1024
    return None


def budget_mo(env: Mapping[str, str], libre: Optional[int]) -> Optional[int]:
    """Ce qu'une cellule peut prendre en plus de ce que le noyau tient, en Mo : VARIABLE_CELLULE si elle vaut un entier
    (0 : None, pas de plafond), sinon la mémoire `libre` divisée par PART_CELLULE, PLANCHER_CELLULE_MO au moins ;
    None si la mémoire libre ne se lit pas."""
    fixe = env.get(VARIABLE_CELLULE, "").strip()
    if fixe.isdigit():
        return int(fixe) or None
    if libre is None:
        return None
    return max(PLANCHER_CELLULE_MO, libre // PART_CELLULE)


_LIMITE_D_ORIGINE: List[Tuple[int, int]] = []  # (souple, dure) de RLIMIT_DATA avant la première cellule plafonnée
F = TypeVar("F", bound=Callable[..., Any])


class _Plafond:
    """La limite souple de `RLIMIT_DATA` que veut le worker : le plafond de la cellule en cours (`poser`), sauf pendant
    un lancement de processus (`lancer` … `lance`, imbriqués et entre fils), où la limite d'origine revient pour que
    l'enfant en hérite."""

    def __init__(self) -> None:
        self.verrou = threading.Lock()
        self.plafond: Optional[int] = None
        self.lancements = 0
        self.posee: Optional[int] = None  # limite souple posée par ce worker, None : celle d'origine

    def _appliquer(self, toujours: bool = False) -> None:
        """Sous le verrou : pose la limite voulue si elle change (`toujours` : même sans changement)."""
        voulue = self.plafond if self.lancements == 0 else None
        if (voulue == self.posee and not toujours) or not _LIMITE_D_ORIGINE:
            return
        import resource  # POSIX seulement : _LIMITE_D_ORIGINE n'est relevée que là
        souple, dure = _LIMITE_D_ORIGINE[0]
        resource.setrlimit(resource.RLIMIT_DATA, (souple if voulue is None else voulue, dure))
        self.posee = voulue

    def poser(self, plafond: Optional[int]) -> None:
        """Le plafond de la cellule (None : la limite d'origine) ; ValueError ou OSError si `setrlimit` le refuse."""
        with self.verrou:
            self.plafond = plafond
            try:
                self._appliquer(toujours=True)  # un retour manqué ne reste pas
            except (ValueError, OSError):
                self.plafond = None
                raise

    def lancer(self) -> None:
        with self.verrou:
            self.lancements += 1
            self._appliquer()

    def lance(self) -> None:
        with self.verrou:
            self.lancements -= 1
            self._appliquer()

    def oublier(self) -> None:
        """Dans l'enfant d'un `os.fork` : il a la limite d'origine (levée pour le lancement) et aucune cellule."""
        self.verrou = threading.Lock()
        self.plafond, self.lancements, self.posee = None, 0, None

    def hors_plafond(self, fonction: F) -> F:
        """`fonction` qui lance un processus, appelée sous la limite d'origine."""
        @functools.wraps(fonction)
        def enveloppe(*args: Any, **kwargs: Any) -> Any:
            self.lancer()
            try:
                return fonction(*args, **kwargs)
            finally:
                self.lance()
        return enveloppe  # type: ignore[return-value]


_PLAFOND = _Plafond()
_PROTEGE: List[bool] = []


def proteger_les_enfants() -> None:
    """POSIX : chaque façon de lancer un processus depuis le worker le lance sous la limite d'origine, jamais sous le
    plafond d'une cellule ; une fois par processus, au démarrage du worker (avant toute cellule)."""
    if _PROTEGE or tubes.WINDOWS:
        return
    _PROTEGE.append(True)
    subprocess.Popen._execute_child = _PLAFOND.hors_plafond(subprocess.Popen._execute_child)  # type: ignore[attr-defined]
    for nom in ("system", "posix_spawn", "posix_spawnp"):
        if hasattr(os, nom):
            setattr(os, nom, _PLAFOND.hors_plafond(getattr(os, nom)))
    import _posixsubprocess  # POSIX ; appelé directement par multiprocessing (spawnv_passfds : forkserver, spawn)
    _posixsubprocess.fork_exec = _PLAFOND.hors_plafond(_posixsubprocess.fork_exec)
    os.register_at_fork(before=_PLAFOND.lancer, after_in_parent=_PLAFOND.lance, after_in_child=_PLAFOND.oublier)


@contextlib.contextmanager
def plafonner(env: Mapping[str, str] = os.environ) -> Iterator[Optional[int]]:
    """Linux : pendant le bloc, `RLIMIT_DATA` vaut la mémoire privée du noyau plus `budget_mo` (sans dépasser la
    limite dure), hors lancements de processus (`proteger_les_enfants`) ; rend ce budget en Mo, ou None sans plafond
    (autre système, mémoire illisible, variable à 0). Après le bloc, la limite d'avant la première cellule revient, même
    si un retour précédent a été manqué."""
    plafond: Optional[int] = None
    budget: Optional[int] = None
    resource: Optional[ModuleType] = None
    donnees = donnees_octets()
    if donnees is not None:
        budget = budget_mo(env, libre_mo())
    if budget is not None:
        try:
            import resource  # POSIX seulement
        except ImportError:
            resource = None
    if resource is not None and budget is not None and donnees is not None:
        if not _LIMITE_D_ORIGINE:
            _LIMITE_D_ORIGINE.append(resource.getrlimit(resource.RLIMIT_DATA))
        souple, dure = _LIMITE_D_ORIGINE[0]
        plafond = donnees + budget * 2 ** 20
        if dure != resource.RLIM_INFINITY:
            plafond = min(plafond, dure)
        if souple != resource.RLIM_INFINITY and souple <= plafond:
            plafond = None  # une limite déjà plus basse, posée avant le noyau, reste seule
        else:
            try:
                _PLAFOND.poser(plafond)
            except (ValueError, OSError):
                plafond = None
    try:
        yield budget if plafond is not None else None
    finally:
        if plafond is not None:
            _PLAFOND.poser(None)


def epuisee(budget: int) -> str:
    """La ligne qui finit la sortie d'une cellule arrêtée par son plafond (`MemoryError`), `budget` en Mo."""
    return EPUISEE.format(budget=taille_mo(budget))


def _rendeur() -> Optional[Callable[[], object]]:
    """La fonction de la bibliothèque C qui rend au système la mémoire libérée gardée par l'allocateur, si elle existe."""
    try:
        import ctypes  # absent d'un Python construit sans libffi : rien n'est rendu, le noyau tourne quand même
        import ctypes.util
        if sys.platform == "darwin":
            libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.dylib")
            soulager = libc.malloc_zone_pressure_relief
            soulager.argtypes, soulager.restype = [ctypes.c_void_p, ctypes.c_size_t], ctypes.c_size_t
            return lambda: soulager(None, 0)
        if sys.platform.startswith("linux"):
            couper = ctypes.CDLL(None).malloc_trim  # glibc ; absent sous musl
            couper.argtypes, couper.restype = [ctypes.c_size_t], ctypes.c_int
            return lambda: couper(0)
    except (ImportError, OSError, AttributeError):
        return None
    return None


RENDEUR = _rendeur()


def rendre() -> bool:
    """Rend au système la mémoire libérée que l'allocateur C garde ; faux s'il ne le permet pas (Windows, musl)."""
    if RENDEUR is None:
        return False
    RENDEUR()
    return True


def _enfants(objet: Any) -> Tuple[int, List[Any]]:
    """(nombre d'éléments, échantillon régulier d'au plus ~ECHANTILLON d'entre eux) d'un objet à parcourir ; un élément
    de dictionnaire est sa paire (clé, valeur)."""
    source: Iterable[Any]
    if isinstance(objet, dict):
        nombre, source = len(objet), objet.items()
    elif isinstance(objet, SEQUENCES):
        nombre, source = len(objet), objet
    elif getattr(type(objet), "__sizeof__") is not object.__sizeof__:
        return 0, []  # taille déjà comptée par l'objet lui-même (tableau numpy, DataFrame pandas…)
    else:
        referents = [enfant for enfant in gc.get_referents(objet) if not isinstance(enfant, IGNORES)]
        nombre, source = len(referents), referents
    pas = max(1, nombre // ECHANTILLON)
    return nombre, list(itertools.islice(source, 0, None, pas))


def taille_estimee(objet: Any, vus: Set[int], noeuds: List[int], fin: float, profondeur: int = 0) -> int:
    """Taille de `objet` et de ce qu'il contient, en octets, estimée : chaque conteneur est mesuré sur un échantillon
    régulier de ses éléments, le reste extrapolé ; un objet déjà vu (`vus`, partagé entre les variables) compte zéro.
    Au-delà de PROFONDEUR_MAX niveaux, de `noeuds[0]` objets ou de l'heure `fin`, seul l'objet lui-même compte."""
    if id(objet) in vus or isinstance(objet, IGNORES):
        return 0
    vus.add(id(objet))
    noeuds[0] -= 1
    try:
        taille = sys.getsizeof(objet)
    except (TypeError, ValueError):
        taille = 0
    if isinstance(objet, ATOMES) or profondeur >= PROFONDEUR_MAX or noeuds[0] <= 0 or time.monotonic() > fin:
        return taille
    nombre, echantillon = _enfants(objet)
    if not echantillon:
        return taille
    mesures = 0
    for element in echantillon:
        if isinstance(objet, dict):
            mesures += sum(taille_estimee(partie, vus, noeuds, fin, profondeur + 1) for partie in element)
        else:
            mesures += taille_estimee(element, vus, noeuds, fin, profondeur + 1)
    return taille + mesures * nombre // len(echantillon)


def plus_grosses(espace: Dict[str, Any], socle: Set[str], nombre: int = NOMS_CITES) -> List[Tuple[str, int]]:
    """Les `nombre` plus grosses variables définies hors de l'amorce (`socle`), noms en `_` compris (`_`, `_output`,
    ce que les outils gardent), avec leur taille estimée en Mo ; CITEE_MO au moins."""
    vus: Set[int] = {id(espace)}
    fin = time.monotonic() + ESTIMATION_S
    tailles = [(nom, taille_estimee(valeur, vus, [NOEUDS_MAX], fin) // 2 ** 20)
               for nom, valeur in list(espace.items()) if nom not in socle and not isinstance(valeur, IGNORES)]
    tailles.sort(key=lambda paire: -paire[1])
    return [(nom, mo) for nom, mo in tailles[:nombre] if mo >= CITEE_MO]


def apres_cellule(espace: Dict[str, Any], socle: Set[str], seuil_mo: int = SEUIL_MO) -> Optional[str]:
    """Après une cellule : au-delà de RENDRE_MO résidents, la mémoire libérée est rendue au système ; au-delà du seuil
    (`seuil_effectif`), les cycles sont ramassés, et s'il est encore dépassé, la ligne d'alerte est rendue."""
    residente = residente_mo(os.getpid())
    if residente is None or residente < min(RENDRE_MO, seuil_mo):
        return None
    rendre()
    libre = libre_mo()
    residente = residente_mo(os.getpid()) or residente
    seuil = seuil_effectif(seuil_mo, residente, libre)
    if residente < seuil:
        return None
    gc.collect()
    rendre()
    residente = residente_mo(os.getpid()) or residente
    if residente < seuil:
        return None
    noms = plus_grosses(espace, socle)
    return ALERTE.format(
        taille=taille_mo(residente), seuil=taille_mo(seuil), libre=LIBRE.format(taille_mo(libre)) if libre is not None else "",
        noms=NOMS.format(", ".join(f"{nom} ~{taille_mo(mo)}" for nom, mo in noms)) if noms else SANS_NOM)
