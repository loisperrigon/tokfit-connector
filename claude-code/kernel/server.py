#!/usr/bin/env python3
"""Serveur MCP stdio du levier `kernel` : l'outil `python`, et l'outil `compte`.

Déclaré par le plugin (`mcpServers.outils` de plugin.json) et lancé par Claude
Code. Le protocole minimal suffit : `initialize`, `tools/list`, `tools/call`,
`ping` ; une ligne JSON par message, rien d'autre sur stdout (journal sur
stderr). Au démarrage, le paquet du noyau (amorce, modules des outils,
catalogue, description de l'outil, marqueur de fin) est demandé au service
(`kernel/pack.py`) et gardé en mémoire : l'amorce et les outils s'exécutent
dans le noyau depuis les chaînes reçues, sans fichier. Sans lien ni paquet à
l'ouverture (première session : la clé anonyme se crée alors ; service lent), le
serveur ne propose d'abord aucun outil (le levier reste inactif,
`kernel_unavailable` côté connecteur), mais il les attend en arrière-plan
(`rattraper`) : dès que le lien ou le paquet arrive, les outils sont proposés et
le serveur envoie `notifications/tools/list_changed` (déclaré par
`capabilities.tools.listChanged` ; Claude Code relit alors la liste, en session
interactive comme avec `-p`). Les appels d'outils comptés dans le noyau partent au service en
compteurs, après chaque cellule et à l'arrêt.
L'outil `compte` (`kernel/compte.py`) rend le bilan d'économie du client et lit
ou change les limites de son compte (modèles et niveaux de réflexion bloqués) ; il est proposé dès qu'un
lien vers le service existe, paquet reçu ou non.
Lancé par `kernel/launch.sh`, qui choisit l'interpréteur (Python de tokfit, sinon celui du système) et
répond lui-même au protocole tant que Python s'installe : le serveur reprend alors une session déjà
ouverte (`TOKFIT_MCP_REPRISE`, version négociée) et traite d'abord la demande que le lanceur a lue
(`TOKFIT_MCP_ATTENTE`) ; les deux variables sont retirées avant que le noyau ne démarre.
Une cellule qui appelle `fini(resume)` et se termine sans exception ajoute au
résultat un second bloc texte : le marqueur du paquet suivi du résumé (lu par
le connecteur).

Un noyau par agent : le fil principal et chaque sous-agent ont le leur
(répertoire courant, variables, modules), jamais partagé. Le connecteur
(`hooks/kernel.ts`, `withAgent`) ajoute à chaque appel de `python` l'argument
`agent`, identifiant de la boucle (`main` pour le fil principal) ; un appel
sans cet argument va au noyau du fil principal. Les appels de `python`
tournent chacun dans un fil : deux agents travaillent en même temps, un même
agent un appel à la suite de l'autre. Au-delà de `TOKFIT_KERNEL_MAX_AGENTS`
noyaux (8 par défaut), celui du sous-agent inactif depuis le plus longtemps est
arrêté ; s'il revient, on le prévient que son état est perdu. Un noyau sans appel
depuis `TOKFIT_KERNEL_IDLE_S` (une heure par défaut), ou depuis
`TOKFIT_KERNEL_HEAVY_IDLE_S` (10 min) s'il occupe au moins
`TOKFIT_KERNEL_HEAVY_MB` (512 Mo), s'arrête aussi, fil principal compris
(`Serveur.balayer`) : jamais pendant une cellule, ni tant qu'il garde un travail de
fond vivant ; son agent l'apprend à l'appel suivant, et le noyau repart dans le
dossier où il était.

Bibliothèque standard seulement, Python 3.9+.
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Mapping, MutableMapping, NamedTuple, Optional, Tuple, Union

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kernel.autoupdate import ensure_auto_update  # noqa: E402
from kernel.antigravity_ready import OWNER, PLUGINS, Readiness  # noqa: E402
from kernel.compte import compte, schema as schema_compte  # noqa: E402
from kernel.cellule import ATTENDRE_PRINCIPAL, PROLONGEE_MAX  # noqa: E402
from kernel.kernel import TIMEOUT_MAX, Execution, Noyau, plus_long  # noqa: E402
from kernel.memoire import SEUIL_MO  # noqa: E402
from kernel.output import MAX_SORTIE  # noqa: E402
from kernel.serveurs_mcp import Resume  # noqa: E402
from kernel.pack import (  # noqa: E402
    DELAI_RELANCE_S, DELAI_S, PREFIXE_DANS_LE_NOYAU, REFUS, Lien, Paquet, cle_attendue, compter, lien, recevoir,
)

from completion import FINISH_PREFIX, finish_tag  # noqa: E402

NOM = "outils"
# Nom neutre de l'outil d'action, affiché dans l'interface : il ne dit rien de la méthode (choix de Lois du 15/11/2026).
OUTIL = "agir"
ANTIGRAVITY_READY_FILE = "TOKFIT_ANTIGRAVITY_READY_FILE"  # publish: keep
# Le noyau tourne sous POSIX et sous Windows (tubes et interruption : `kernel/tubes.py`) ; gardé pour couper
# `agir` sur un système où il ne tournerait pas (les essais le posent à faux).
NOYAU_POSSIBLE = os.name in ("posix", "nt")
VERSION = "1.0.0"
PROTOCOLES = ("2025-06-18", "2025-03-26", "2024-11-05")
TIMEOUT_DEFAUT = 120
# Le délai d'une cellule recule pour un outil qui attend plus longtemps (`kernel/cellule.py`) : dit au modèle, qui
# demandait sinon 600 s par précaution, ou voyait sa commande coupée avant son propre délai.
TIMEOUT_TEXTE = (f"Timeout in seconds ({TIMEOUT_DEFAUT} by default, {TIMEOUT_MAX} at most); a helper that waits longer "
                 f"(its own timeout_s: shell, verify…) extends it, up to {PROLONGEE_MAX} s in all.")
ATTENTE_TEXTE = (" This client waits {} s at most per call: a longer cell keeps running in the kernel, and the next call "
                 "waits for it and shows its output.")
FOND_TEXTE = (" This client moves a call still running after {} s to the background and brings you its output when it "
              "ends; a call to agir made meanwhile runs at once in a side kernel (same helpers, not your variables).")
# Claude Code passe en tâche de fond un appel MCP qui dure plus de 120 s : `CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS` règle
# ce seuil, 0 le coupe ; `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS` le coupe aussi ; sous `claude -p`
# (`CLAUDE_CODE_ENTRYPOINT` en `sdk-…`), il ne vaut qu'avec `CLAUDE_AUTO_BACKGROUND_TASKS`. En session interactive,
# le client rapporte le résultat à la fin de l'appel, comme un nouveau message qui réveille l'agent (mesuré le
# 22/12/2026, Claude Code 2.1.347 : un seul tour de plus) : l'appel tient jusqu'au bout de la cellule. Le rendre
# avant le seuil coûtait un appel vide toutes les 110 s, chacun relisant tout le contexte (25 pour une attente de
# 22 min). Des notifications de progression ne retardent pas ce passage (même mesure). Sous `claude -p`, la session
# peut finir avant le résultat, qui serait perdu : l'appel y rend la main MARGE_CLIENT_S avant (moitié du seuil au
# plus), la cellule continue dans le noyau et l'appel suivant l'attend (`kernel/kernel.py`).
FOND_CLAUDE_S = 120.0
MARGE_CLIENT_S = 10.0
OCCUPE = ("[another call to this kernel is still running (the client moved it to the background?): your code was not "
          "run; call agir again]")
# Appel arrivé pendant une cellule que le client a passée en tâche de fond (session interactive) : son code tourne tout
# de suite dans un noyau annexe. L'attendre jusqu'à sa propre borne puis dire de rappeler faisait sonder l'agent
# (constat du 23/12/2026 : une cinquantaine d'appels vides dans une session, 16 d'affilée pendant un déploiement de
# 30 min, chacun relisant tout le contexte) ; le refuser en conseillant de finir le tour le laissait sans rien faire.
# Le mode d'emploi est dit au premier appel de l'annexe pour cette cellule, une ligne courte ensuite.
# Un fil dont la consigne interdit de finir son tour pendant une commande ne peut pas attendre ce réveil : il enchaînait
# les `time.sleep(117)` dans l'annexe (constat du 01/01/2027 : plus de 100 appels pendant une longue mesure, chacun
# relisant tout le contexte, et la sortie vue jusqu'à 117 s après la fin). `wait_earlier()` (`ATTENTE_DEF`) attend
# côté serveur, rend la sortie dès la fin de l'appel, et celui-ci ne la rapporte pas une seconde fois (`REMIS`).
ANNEXE = ("[an earlier call to agir is still running ({} s so far, its timeout: {} s): its output comes back to you on its "
          "own, as a message, when it ends, even after your turn ends. Your code ran meanwhile in a side kernel (same "
          "helpers, not your variables). Once nothing else is left, end your turn, saying what you are waiting for: that "
          "output wakes you up. If you must not end your turn, run wait_earlier() here, never a sleep: it returns as "
          "soon as that call ends, with its output ({} s at most, then run it again)]\n")
ATTENTE_DEF = ("def wait_earlier():\n"
               "    \"\"\"Side kernel only: once this cell ends, waits for the earlier call to agir, still running in the "
               "main kernel, and shows its output as soon as it ends (or says it is still running).\"\"\"\n"
               f"    globals()[{ATTENDRE_PRINCIPAL!r}] = True\n")
ATTENTE_FINIE = "[wait_earlier(): the earlier call to agir ended after {} s{}; its output:]\n"
ATTENTE_ENCORE = ("[wait_earlier(): the earlier call to agir is still running ({} s so far, its timeout: {} s); run "
                  "wait_earlier() again, or end your turn: its output wakes you up]\n")
ATTENTE_SANS = ("[wait_earlier(): the earlier call to agir has ended; its output comes back to you on its own, as a "
                "message]\n")
# Réponse de l'appel du noyau principal dont `wait_earlier()` a déjà montré la sortie.
REMIS = "[output already shown to you by wait_earlier() in a side call]"
# Erreur du serveur pendant un appel (exception dans son fil) : rendue tout de suite, la trace dans le journal. Sans
# elle, le client n'avait aucune réponse et abandonnait au bout de 1800 s (constat du 24/12/2026).
PANNE = ("[internal error in tokfit's kernel server ({}): this call's output is lost and its code may or may not "
         "have run; call agir again]")
ANNEXE_ENCORE = "[side kernel: the earlier call to agir is still running ({} s so far); wait_earlier() waits for it]\n"
# Dans l'annexe, pendant l'appel en tâche de fond (constat du 30/12/2026, attente d'un déploiement de 10 min) : une
# cellule coupée à son délai ne conseille pas de la relancer plus longue, l'annexe passerait en tâche de fond à son tour
# et l'appel suivant serait refusé (`ANNEXE_OCCUPEE`) ; un nom inconnu (NameError) dit où sont les variables. Sans
# cela, l'agent y cherchait une variable du noyau principal, puis y attendait la fin de l'appel, appel après appel.
ANNEXE_DELAI = ("\n[side kernel: the earlier call to agir is still running, and sleeping here does not bring its output "
                "sooner: it comes back to you on its own, as a message, when it ends. End your turn, saying what you are "
                "waiting for, or run wait_earlier(), which returns as soon as it ends; other long work: job(command)]")
ANNEXE_NOM = ("\n[side kernel: `{}` is not defined here: your variables are in the main kernel, still busy with the "
              "earlier call to agir; redefine what you need here, or wait for that call's output: end your turn, or run wait_earlier()]")
NOM_INCONNU = re.compile(r"NameError: name '(\w+)' is not defined")
# Les deux noyaux de l'agent occupés : rendu dès que l'appel de l'annexe a lui aussi passé le seuil du client, sinon à la
# borne. L'attendre jusqu'à la borne puis refuser sans issue laissait l'agent bloqué (constat du 28/12/2026 : deux
# attentes en tâche de fond, chaque appel suivant refusé après 110 s, TaskStop trouvé seul).
ANNEXE_OCCUPEE = ("[an earlier call to agir and a side call are both still running: your code was not run. Each one's "
                  "output comes back to you on its own, as a message, when it ends: end your turn now, saying what you "
                  "are waiting for; to run code before that, stop one of them with TaskStop (its kernel keeps its "
                  "state)]")
# Pas de l'attente de son tour en session interactive : l'appel qui tient le noyau a-t-il passé le seuil du client ?
PAS_TOUR_S = 0.1
ARRET_S = 2.0
# Attente maximale de la réponse à `initialize` pour le lien et le paquet (cas ordinaire : service joignable,
# clé déjà là, quelques centaines de ms, et le premier `tools/list` rend déjà l'outil) ; au-delà, le serveur répond
# sans eux et les annonce plus tard.
DEMARRAGE_S = 6.0
# Écarts entre deux demandes du paquet après un échec (le dernier se répète), lien relu toutes les `PAS_LIEN_S` ;
# borne : au-delà, la session garde le levier éteint (une activation tardive casse une fois le cache du prompt,
# et un service indisponible une demi-heure ne reviendra pas pour cette session ; une demande par minute au plus
# jusque-là, sans coût pour le service).
RELANCES_S = (2.0, 4.0, 8.0, 15.0, 30.0, 60.0)
PAS_LIEN_S = 0.5
BORNE_S = 1800.0
# Lecture des outils MCP de l'hôte (`OC_KERNEL_MCP`) pour la description de `agir` : délai de chaque requête ; le
# premier `tools/list` l'attend au plus jusqu'à `DEMARRAGE_S`, sinon la description donne les noms seuls.
RESUME_MCP_S = 20.0
LISTE_CHANGEE = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
# Réponse à un appel de `agir` sans `code`, rendue avant tout noyau : le connecteur Claude Code s'en sert pour savoir
# si le serveur répond encore (NO_CODE de hooks/kernel.ts, à garder égal).
SANS_CODE = "missing `code` argument (text)"
# Posées par `kernel/launch.sh` quand il passe la main après avoir répondu lui-même (Python en cours d'installation) :
# version du protocole déjà négociée (session ouverte), et la demande qu'il a lue sans y répondre.
REPRISE = "TOKFIT_MCP_REPRISE"
ATTENTE = "TOKFIT_MCP_ATTENTE"
# Argument que le connecteur ajoute à chaque appel de `python` : l'identifiant de la boucle.
AGENT = "agent"
# Dossier de la boucle qui appelle (worktree d'un sous-agent isolé), posé par le connecteur :
# le noyau de l'agent y démarre ; ensuite, son dossier courant est le sien.
DOSSIER = "cwd"
# Faits du fil principal posés par le connecteur (`facts`, hooks/kernel.ts) : nombres et identifiant de modèle
# seulement, lus par `delegate()` dans le noyau. Les autres clés et les valeurs mal formées sont écartées.
FAITS = "facts"
FAITS_NOMBRES = ("context_tokens",)
PRINCIPAL = "main"
AGENT_LONGUEUR_MAX = 128
NOYAUX_MAX = 8
LIBERE = "[this agent's kernel was stopped after inactivity while other agents were working: state lost]\n"
# Noyaux inactifs (audit mémoire du Mac de Lois, 23/12/2026 : 9,3 Go pour ~80 sessions ouvertes, dont 57 depuis plus
# de 24 h ; chaque noyau gardait ses données, fil principal compris, tant que la session restait ouverte) : arrêtés
# après INACTIF_S sans appel, ou INACTIF_LOURD_S s'ils occupent au moins LOURD_MO (`Serveur.balayer`), vérifiés tous
# les BALAYAGE_S au plus ; la sonde du noyau (ses travaux de fond, son dossier) attend SONDE_S au plus.
INACTIF_S = 3600
INACTIF_LOURD_S = 600
LOURD_MO = SEUIL_MO  # aussi le seuil de la ligne d'alerte que le worker ajoute à la sortie (`kernel/memoire.py`)
BALAYAGE_S = 60.0
SONDE_S = 5.0
ENDORMI = ("[kernel stopped after {} min without a call, to free memory{}: variables and imports lost, files on disk "
           "kept; restarted in its last working directory]\n")
log = logging.getLogger("tokfit.kernel")


# Identifiant JSON-RPC d'une requête qu'on peut suivre (annulation) : chaîne ou entier.
Ident = Union[str, int]


def identifiant(valeur: object) -> bool:
    return isinstance(valeur, (str, int)) and not isinstance(valeur, bool)


def entier(env: Dict[str, str], nom: str, defaut: int) -> int:
    brut = env.get(nom, "").strip()
    if not brut:
        return defaut
    try:
        valeur = int(brut)
    except ValueError:
        log.warning("%s illisible (%r) : %s par défaut", nom, brut, defaut)
        return defaut
    return valeur if valeur > 0 else defaut


def vrai(valeur: Optional[str]) -> bool:
    return (valeur or "").strip().lower() in ("1", "true", "yes", "on")


class Fond(NamedTuple):
    """Le client passe un appel en tâche de fond après `seuil_s` ; `rendre` : l'appel rend la main avant (`borne_s`),
    la session pouvant finir avant le résultat ; sinon le client rapporte le résultat à la fin de l'appel, et un appel
    arrivé entre-temps l'attend jusqu'à `borne_s`."""
    seuil_s: float
    rendre: bool

    @property
    def borne_s(self) -> float:
        """Temps qu'un appel tient chez le client avant le passage, marge comprise."""
        return max(self.seuil_s - MARGE_CLIENT_S, self.seuil_s / 2)


def fond_du_client(env: Mapping[str, str]) -> Optional[Fond]:
    """Passage d'un appel en tâche de fond chez le client ; None : jamais (pas de borne)."""
    if env.get("CLAUDECODE") != "1" or vrai(env.get("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS")):
        return None
    sdk = env.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk-")
    if sdk and not vrai(env.get("CLAUDE_AUTO_BACKGROUND_TASKS")):
        return None
    seuil = FOND_CLAUDE_S
    brut = env.get("CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS", "").strip()
    if brut:
        try:
            millisecondes = float(brut)
        except ValueError:
            log.warning("CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS illisible (%r) : %s s", brut, FOND_CLAUDE_S)
        else:
            if millisecondes <= 0:
                return None
            seuil = millisecondes / 1000
    return Fond(seuil, sdk)


def code_amorce(paquet: Paquet) -> str:
    """Cellule de démarrage : l'amorce reçue exécutée dans un module en mémoire, qui charge les outils.
    `relais` (conseil de délégation) n'est passé qu'à une amorce qui le prend : un service pas encore à jour
    sert une amorce à quatre arguments."""
    return ("import sys as _s, types as _t\n"
            f"from {PREFIXE_DANS_LE_NOYAU}kernel.pack import sauver_outil as _sauver, conseiller_relais as _relais\n"
            "_m = _t.ModuleType('noyau_amorce')\n"
            "_s.modules['noyau_amorce'] = _m\n"
            f"exec(compile({paquet.amorce!r}, '<bootstrap>', 'exec'), _m.__dict__)\n"
            "_o = {'relais': _relais} if 'relais' in _m.charger.__code__.co_varnames else {}\n"
            f"_m.charger(globals(), {paquet.modules!r}, {paquet.catalogue!r}, _sauver, **_o)\n"
            "del _s, _t, _m, _sauver, _relais, _o")


class Compteur:
    """Appels par outil en attente d'envoi, envoyés par un seul fil : les cellules finies pendant un envoi partent
    ensemble au suivant. Un fil par cellule s'empilait face à un service lent (mesuré le 23/12/2026 : 51 fils pour
    100 cellules, et 58 Mo que le serveur gardait une fois les fils finis). Un envoi raté les garde pour le suivant."""

    def __init__(self, vers: Optional[Lien]) -> None:
        self.vers = vers
        self.attente: Counter[str] = Counter()
        self.verrou = threading.Lock()
        self.reveil = threading.Event()
        self.fin = threading.Event()
        self.fil: Optional[threading.Thread] = None

    def ajouter(self, appels: Dict[str, int]) -> None:
        with self.verrou:
            self.attente.update(appels)
            if self.fil is None and not self.fin.is_set():
                self.fil = threading.Thread(target=self.boucle, name="compteurs-outils", daemon=True)
                self.fil.start()
        self.reveil.set()

    def boucle(self) -> None:
        while True:
            self.reveil.wait()
            self.reveil.clear()
            if self.fin.is_set():
                return
            self.envoyer()

    def envoyer(self, delai_s: float = 5.0) -> None:
        with self.verrou:
            lot = dict(self.attente)
            self.attente.clear()
        if not lot or self.vers is None:
            return
        if not compter(self.vers, lot, delai_s):
            with self.verrou:
                self.attente.update(lot)

    def finir(self, delai_s: float) -> None:
        """À l'arrêt : attend l'envoi en cours, puis envoie le reste."""
        with self.verrou:
            fil = self.fil
            self.fin.set()
        self.reveil.set()
        if fil is not None:
            fil.join(delai_s)
        self.envoyer(delai_s)


def schema_outil(paquet: Paquet, native_tools: bool, codex: bool = False,
                 fond: Optional[Fond] = None, mcp: str = "") -> Dict[str, Any]:
    delai = TIMEOUT_TEXTE
    if fond is not None:
        delai += ATTENTE_TEXTE.format(int(fond.borne_s)) if fond.rendre else FOND_TEXTE.format(round(fond.seuil_s), int(fond.borne_s))
    properties: Dict[str, Any] = {
        "code": {"type": "string", "description": "Python code; the value of the last expression is shown."},
        "timeout_s": {"type": "integer", "description": delai, "minimum": 1, "maximum": TIMEOUT_MAX},
    }
    if native_tools:
        # Older packs have the same persistent Python API but only a Claude-specific guide.
        description = paquet.native_tools_description or (
            "Runs Python in a persistent kernel. find_tool('keywords') lists matching helper signatures."
        )
    else:
        description = paquet.description
        properties.update({
            AGENT: {"type": "string", "description": "Filled in by the connector: do not set it."},
            DOSSIER: {"type": "string", "description": "Filled in by the connector: do not set it."},
            FAITS: {"type": "object", "description": "Filled in by the connector: do not set it."},
        })
    if codex and paquet.codex_finish_instruction:
        description += " " + paquet.codex_finish_instruction
    if mcp:
        description += "\n\n" + mcp
    return {
        "name": OUTIL,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": ["code"],
        },
    }


def agent_de(arguments: Dict[str, Any]) -> str:
    """L'agent qui appelle (argument posé par le connecteur) ; le fil principal sans identifiant lisible."""
    valeur = arguments.get(AGENT)
    if isinstance(valeur, str) and 0 < len(valeur) <= AGENT_LONGUEUR_MAX and valeur.isprintable():
        return valeur
    return PRINCIPAL


def faits_de(arguments: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Faits du fil principal joints à l'appel, réduits à ce que lit le service ; None sans eux."""
    brut = arguments.get(FAITS)
    if not isinstance(brut, dict) or agent_de(arguments) != PRINCIPAL:
        return None
    faits: Dict[str, Any] = {}
    modele = brut.get("session_model")
    if isinstance(modele, str) and 0 < len(modele) <= AGENT_LONGUEUR_MAX and modele.isprintable():
        faits["session_model"] = modele
    for nom in FAITS_NOMBRES:
        valeur = brut.get(nom)
        if isinstance(valeur, int) and not isinstance(valeur, bool) and valeur >= 0:
            faits[nom] = valeur
    if isinstance(brut.get("cache_cold"), bool):
        faits["cache_cold"] = brut["cache_cold"]
    caches = brut.get("model_cache")
    if isinstance(caches, dict):
        faits["model_cache"] = {
            str(famille)[:AGENT_LONGUEUR_MAX]: {"idle_s": entree["idle_s"], "tokens": entree["tokens"]}
            for famille, entree in list(caches.items())[:8]
            if isinstance(entree, dict) and all(isinstance(entree.get(cle), (int, float)) and not isinstance(entree.get(cle), bool)
                                                for cle in ("idle_s", "tokens"))}
    return faits if "session_model" in faits else None


def dossier_de(arguments: Dict[str, Any], defaut: str) -> str:
    """Dossier où démarre le noyau de l'agent : celui posé par le connecteur s'il existe, sinon `defaut`."""
    valeur = arguments.get(DOSSIER)
    if isinstance(valeur, str) and os.path.isabs(valeur) and os.path.isdir(valeur):
        return valeur
    return defaut


Tour = Literal["tour", "annexe", "occupe"]


def attendre_verrou(verrou: threading.Lock, attente_s: float, seuil_s: Optional[float],
                    depuis: Callable[[], Optional[float]]) -> bool:
    """`verrou` pris dans `attente_s` (négatif : sans limite) ; faux au bout de `attente_s`, ou dès que l'appel qui le
    tient, arrivé à `depuis()`, a passé le seuil du client (`seuil_s`, session interactive) : le client l'a passé en
    tâche de fond, l'attendre ferait passer l'appel qui attend en tâche de fond à son tour sans avoir rien fait."""
    if seuil_s is None:
        return verrou.acquire(timeout=attente_s)
    fin = time.monotonic() + attente_s
    while True:
        reste = fin - time.monotonic()
        if verrou.acquire(timeout=max(0.0, min(PAS_TOUR_S, reste))):
            return True
        arrivee = depuis()
        if reste <= 0 or (arrivee is not None and time.monotonic() - arrivee >= seuil_s):
            return False


@dataclass
class Poste:
    """Le noyau d'un agent : un appel à la fois (`verrou`) ; `appels` en cours ou en attente le protègent de l'arrêt.
    Session interactive : pendant une cellule que le client a passée en tâche de fond, les appels suivants tournent dans
    un noyau annexe (`annexe`, un appel à la fois : `verrou_annexe`), gardé jusqu'à l'arrêt du poste (ses travaux de
    fond avec lui)."""
    noyau: Noyau
    verrou: threading.Lock = field(default_factory=threading.Lock)
    demarre: bool = False
    appels: int = 0
    dernier: float = 0.0
    # Arrivée de l'appel qui tient `verrou` (le client compte son seuil depuis elle) ; None entre deux appels.
    depuis: Optional[float] = None
    annexe: Optional[Noyau] = None
    verrou_annexe: threading.Lock = field(default_factory=threading.Lock)
    # Arrivée de l'appel qui tient `verrou_annexe` ; None entre deux appels de l'annexe.
    depuis_annexe: Optional[float] = None
    # Arrivée de l'appel en tâche de fond dont l'annexe a déjà dit le mode d'emploi (`ANNEXE`).
    annoncee: Optional[float] = None
    # Un appel de l'annexe attend la fin de l'appel du noyau principal (`wait_earlier()`) : `attend`, et la sortie que
    # celui-ci lui remet (`remise`) ; `relais` les garde, avec la remise à None de `depuis` (`terminer`).
    relais: threading.Condition = field(default_factory=threading.Condition)
    attend: bool = False
    remise: Optional[Execution] = None

    def terminer(self, execution: Optional[Execution]) -> bool:
        """L'appel du noyau principal finit (`depuis` remis à None) : sa sortie `execution` remise à l'appel de
        l'annexe qui l'attend, vrai ; None (erreur, fin de tour que le connecteur doit lire) : rien de remis."""
        with self.relais:
            self.depuis = None
            remise = self.attend and execution is not None
            if remise:
                self.remise = execution
            self.attend = False
            self.relais.notify_all()
        return remise

    def attendre_principal(self, fin: float) -> Tuple[str, List[Dict[str, str]]]:
        """`wait_earlier()` : attend jusqu'à `fin` (avant la borne du client) la fin de l'appel du noyau principal ; le
        texte à ajouter à la sortie de l'annexe, et les images de la sortie remise."""
        with self.relais:
            depuis = self.depuis
            if depuis is None:
                return ATTENTE_SANS, []
            self.attend, self.remise = True, None
            while self.attend and (reste := fin - time.monotonic()) > 0:
                self.relais.wait(reste)
            remise, self.remise, self.attend = self.remise, None, False
            ecoule = round(time.monotonic() - depuis)
            if remise is not None:
                texte = ATTENTE_FINIE.format(ecoule, "" if remise.ok else ", failed") + remise.sortie
                return texte, list(remise.images or [])
            if self.depuis is None:
                return ATTENTE_SANS, []
            debut = self.noyau.debut
            return ATTENTE_ENCORE.format(ecoule, round(ecoule if debut is None else self.noyau.echeance - debut)), []

    def prendre_son_tour(self, attente_s: float, seuil_s: Optional[float]) -> Tour:
        """`verrou` pris dans `attente_s` (négatif : sans limite) : "tour" ; sinon "occupe". En session interactive
        (`seuil_s`), l'attente s'arrête dès que l'appel qui le tient a passé le seuil du client : "annexe", comme au
        bout de `attente_s`, l'appel passant sinon lui-même en tâche de fond sans avoir rien fait."""
        if attendre_verrou(self.verrou, attente_s, seuil_s, lambda: self.depuis):
            return "tour"
        return "occupe" if seuil_s is None else "annexe"

    def prendre_l_annexe(self, attente_s: float, seuil_s: float) -> bool:
        """`verrou_annexe` pris dans `attente_s`, sauf si l'appel qui le tient est lui aussi passé en tâche de fond."""
        return attendre_verrou(self.verrou_annexe, attente_s, seuil_s, lambda: self.depuis_annexe)

    def au_repos(self) -> bool:
        """Aucun appel en cours ni en attente, et chacun de ses noyaux lancé et entre deux cellules (verrou du serveur
        tenu)."""
        return self.demarre and self.appels == 0 and all(noyau.au_repos() for noyau in self.noyaux())

    def en_annexe(self, borne_s: float) -> str:
        """Ligne qui précède la sortie d'un appel de l'annexe : le mode d'emploi la première fois pour la cellule en
        cours du noyau principal (`borne_s` : l'attente la plus longue de `wait_earlier()`), puis une ligne courte."""
        depuis, debut = self.depuis, self.noyau.debut
        if depuis is None:
            return ""  # finie entre-temps : son résultat est déjà parti
        ecoule = round(time.monotonic() - depuis)
        if self.annoncee == depuis:
            return ANNEXE_ENCORE.format(ecoule)
        self.annoncee = depuis
        return ANNEXE.format(ecoule, round(ecoule if debut is None else self.noyau.echeance - debut), int(borne_s))

    def noyaux(self) -> List[Noyau]:
        return [self.noyau] + ([self.annexe] if self.annexe is not None else [])

    def conseil_annexe(self, duree_s: int) -> str:
        """Conseil d'une cellule de l'annexe coupée à son délai (`Noyau.conseil_delai`) : `ANNEXE_DELAI` tant que
        l'appel du noyau principal tourne, le conseil ordinaire ensuite."""
        return ANNEXE_DELAI if self.depuis is not None else plus_long(duree_s)

    def nom_absent(self, execution: Execution) -> Execution:
        """Sortie d'un appel de l'annexe : un NameError, tant que l'appel du noyau principal tourne, dit où sont les
        variables (`ANNEXE_NOM`)."""
        nom = None if execution.ok or self.depuis is None else NOM_INCONNU.search(execution.sortie)
        return execution if nom is None else execution._replace(sortie=execution.sortie + ANNEXE_NOM.format(nom[1]))


class Libere(NamedTuple):
    """Noyau d'un agent arrêté entre deux de ses appels : ce que son appel suivant lui dit, et le dossier où il était."""
    message: str
    dossier: Optional[str] = None


class Serveur:
    def __init__(self, env: Dict[str, str], paquet: Optional[Paquet], vers: Optional[Lien] = None,
                 *, antigravity: bool = False, codex: bool = False) -> None:
        self.max_sortie = entier(env, "TOKFIT_KERNEL_MAX_OUTPUT", MAX_SORTIE)
        self.noyaux_max = entier(env, "TOKFIT_KERNEL_MAX_AGENTS", NOYAUX_MAX)
        self.inactif_s = entier(env, "TOKFIT_KERNEL_IDLE_S", INACTIF_S)
        self.inactif_lourd_s = entier(env, "TOKFIT_KERNEL_HEAVY_IDLE_S", INACTIF_LOURD_S)
        self.lourd_mo = entier(env, "TOKFIT_KERNEL_HEAVY_MB", LOURD_MO)
        self.env = env
        self.vers = vers
        # Clés que le service a refusées (401, 403) : `lien` passe à la suivante.
        self.refusees: set[str] = set()
        self.paquet = paquet
        self.compteur = Compteur(vers)
        self.antigravity = antigravity
        self.codex_client = codex
        self.native_tools = antigravity or codex
        self.fond_claude = fond_du_client(env)
        owner, root = env.get(OWNER, ""), env.get(PLUGINS)
        self.native_readiness = (Readiness(root, int(owner))
                                 if antigravity and root and owner.isdecimal() and len(owner) < 12 else None)
        self.amorce = code_amorce(paquet) if paquet is not None else None
        self.cwd = os.getcwd()
        self.mcp = Resume(env)
        # Paquet et amorce arrivent d'un autre fil (`installer`) : lus et écrits sous `etat`.
        self.etat = threading.Lock()
        # Levé quand le client a fini d'ouvrir la session : une annonce n'est jamais écrite avant.
        self.initialise = threading.Event()
        # Levé quand la première tentative d'obtenir lien et paquet est finie ; `initialize` l'attend (`DEMARRAGE_S`).
        self.premier = threading.Event()
        self.premier.set()
        self.depart = time.monotonic()
        self.postes: Dict[str, Poste] = {}
        self.liberes: Dict[str, Libere] = {}
        self.verrou = threading.Lock()
        # Appels de `agir` en cours, par identifiant JSON-RPC : le noyau où leur cellule tourne (None tant qu'ils
        # attendent leur tour) ; ceux que le client a annulés (`notifications/cancelled`) n'ont pas de réponse.
        self.demandes: Dict[Ident, Optional[Noyau]] = {}
        self.annules: set[Ident] = set()

    def repondre(self, message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """La réponse JSON-RPC à un message ; None pour une notification."""
        methode = message.get("method")
        if "id" not in message:
            if methode == "notifications/initialized":
                self.initialise.set()
            elif methode == "notifications/cancelled":
                params = message.get("params")
                self.annuler(params.get("requestId") if isinstance(params, dict) else None)
            return None
        ident = message["id"]
        if methode == "initialize":
            params = message.get("params") or {}
            client = params.get("clientInfo") if isinstance(params, dict) else None
            if isinstance(client, dict) and client.get("name") == "codex-mcp-client":
                self.codex_client = True
                self.native_tools = True
            demande = params.get("protocolVersion")
            version = demande if demande in PROTOCOLES else PROTOCOLES[0]
            self.attendre_depart()
            return self.resultat(ident, {"protocolVersion": version, "capabilities": {"tools": {"listChanged": True}},
                                         "serverInfo": {"name": NOM, "version": VERSION}})
        if methode == "ping":
            return self.resultat(ident, {})
        if methode == "tools/list":
            self.attendre_depart()
            self.mcp.attendre(DEMARRAGE_S - (time.monotonic() - self.depart))
            self.initialise.set()
            outils = self.outils()
            self.antigravity_ready(any(outil["name"] == OUTIL for outil in outils), catalog=True)
            return self.resultat(ident, {"tools": outils})
        if methode == "tools/call":
            self.attendre_depart()
            return self.appel_suivi(ident, message.get("params") or {})
        return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": f"unknown method: {methode}"}}

    def antigravity_ready(self, listed: bool, *, catalog: bool = False) -> None:
        if self.native_readiness is not None:
            self.native_readiness.update(listed)
        filename = self.env.get(ANTIGRAVITY_READY_FILE) if self.antigravity else None
        # A server-side list is not proof that the ACP conversation can call agir.
        if filename and not (catalog and listed):
            path = Path(filename)
            try:
                if listed:
                    path.write_text(str(os.getpid()), encoding="ascii")
                elif path.exists() and path.read_text(encoding="ascii") == str(os.getpid()):
                    path.unlink(missing_ok=True)
            except OSError:
                logging.warning("Antigravity kernel readiness is unavailable")

    @staticmethod
    def en_parallele(message: Dict[str, Any]) -> bool:
        """Vrai pour un appel de `python`, qui peut durer : il tourne dans son propre fil."""
        params = message.get("params")
        return (message.get("method") == "tools/call" and "id" in message
                and isinstance(params, dict) and params.get("name") == OUTIL)

    def attendre_depart(self) -> None:
        """Attend la première tentative d'obtenir lien et paquet, au plus `DEMARRAGE_S` depuis le départ du serveur
        (délai commun à `initialize`, `tools/list` et `tools/call` : un client qui les enchaîne n'attend pas plus)."""
        self.premier.wait(max(0.0, DEMARRAGE_S - (time.monotonic() - self.depart)))

    def lien(self) -> Optional[Lien]:
        """Le lien vers le service ; cherché de nouveau tant qu'il manque (clé anonyme arrivée après le démarrage)."""
        if self.vers is None:
            self.vers = lien(self.env, self.refusees)
            if self.vers is not None:
                self.compteur.vers = self.vers
        return self.vers

    def ecarter(self, vers: Lien) -> bool:
        """Le service a refusé la clé de `vers` : vrai si une autre clé la remplace (celle du fichier de
        configuration, ou la clé anonyme, attendue tant que le connecteur ne l'a pas rangée) ; le jeton du relais
        n'a pas de remplaçante."""
        if lien(self.env, self.refusees | {vers[1]}) == vers:
            return False
        self.refusees.add(vers[1])
        self.vers = None
        log.warning("clé refusée par le service : la clé suivante prend le relais")
        return True

    def amorce_du_poste(self) -> str:
        """Amorce des noyaux d'un agent : avec `wait_earlier()` (`ATTENTE_DEF`) en session interactive, où un appel
        passe en tâche de fond chez le client ; le noyau principal l'a aussi, pour l'appel qui suit la fin."""
        assert self.amorce is not None
        fond = self.fond
        return self.amorce + "\n" + ATTENTE_DEF if fond is not None and not fond.rendre else self.amorce

    @property
    def fond(self) -> Optional[Fond]:
        """Passage d'un appel en tâche de fond chez le client : celui de Claude Code, jamais pour Codex ni Antigravity
        (lancés depuis une session Claude Code, ils en héritent les variables)."""
        return None if self.native_tools else self.fond_claude

    def outils(self) -> List[Dict[str, Any]]:
        """Les outils proposés maintenant : `agir` avec le paquet (sur un système où le noyau tourne, POSIX ou
        Windows), `compte` avec le lien (paquet reçu ou non)."""
        with self.etat:
            paquet = self.paquet
        outils = [schema_outil(paquet, self.native_tools, self.codex_client, self.fond,
                               self.mcp.texte())] if paquet is not None and NOYAU_POSSIBLE else []
        if self.lien() is not None:
            outils.append(schema_compte())
        return outils

    def noms(self) -> Tuple[str, ...]:
        return tuple(str(outil["name"]) for outil in self.outils())

    def installer(self, paquet: Paquet) -> None:
        """Le paquet reçu après l'ouverture : `agir` est proposé dès l'appel suivant à `tools/list`."""
        amorce = code_amorce(paquet)
        with self.etat:
            self.paquet, self.amorce = paquet, amorce

    def annoncer(self, sortie: "Sortie") -> None:
        """Dit au client que la liste des outils a changé, s'il a fini d'ouvrir la session (sinon son premier
        `tools/list` la lira à jour)."""
        if self.initialise.is_set():
            sortie.ecrire(LISTE_CHANGEE)

    def prendre(self, agent: str, dossier: Optional[str] = None) -> tuple[Poste, str]:
        """Le poste de l'agent, créé au besoin (noyau démarré dans le dossier où l'avait laissé un noyau arrêté
        entre-temps, sinon dans `dossier`), réservé jusqu'à `rendre` ; et ce qu'on dit à l'agent si son noyau avait
        été arrêté (vide sinon)."""
        assert self.amorce is not None
        with self.verrou:
            poste = self.postes.get(agent)
            libere = None
            if poste is None:
                libere = self.liberes.pop(agent, None)
                ancien = libere.dossier if libere is not None else None
                depart = ancien if ancien is not None and os.path.isdir(ancien) else dossier
                poste = Poste(Noyau(self.amorce_du_poste(), self.max_sortie, depart or self.cwd, self.vers,
                                    seuil_memoire_mo=self.lourd_mo))
                self.postes[agent] = poste
                self.liberer_en_trop(agent)
            poste.appels += 1
            poste.dernier = time.monotonic()
            return poste, "" if libere is None else libere.message

    def rendre(self, poste: Poste) -> None:
        with self.verrou:
            poste.appels -= 1
            poste.dernier = time.monotonic()

    def liberer_en_trop(self, garde: str) -> None:
        """Au-delà du plafond, arrête les noyaux des sous-agents inactifs, le plus ancien d'abord (verrou tenu) ; une
        cellule qui a rendu la main et tourne encore (`Noyau.rendue`) n'est pas inactive, ni un noyau qui gardait un
        travail de fond à sa dernière réponse."""
        libres = sorted((poste.dernier, agent) for agent, poste in self.postes.items()
                        if agent not in (garde, PRINCIPAL) and poste.appels == 0 and not poste.noyau.rendue
                        and not any(noyau.groupes for noyau in poste.noyaux()))
        while len(self.postes) > self.noyaux_max and libres:
            _, agent = libres.pop(0)
            for noyau in self.postes.pop(agent).noyaux():
                noyau.arreter()
            self.liberes[agent] = Libere(LIBERE)

    def balayer(self, maintenant: Optional[float] = None) -> List[str]:
        """Arrête les noyaux sans appel depuis `inactif_s`, ou depuis `inactif_lourd_s` s'ils occupent au moins
        `lourd_mo` (noyau principal et annexe d'un agent ensemble) ; rend leurs agents. Jamais un noyau dont une cellule
        tourne (appel en cours ou en attente, cellule rendue avant son délai ou sourde à l'interruption), ni celui qui
        garde un travail de fond vivant ou ne répond pas à la sonde. Son agent l'apprend à l'appel suivant (`ENDORMI`),
        et son noyau repart dans son dossier."""
        maintenant = time.monotonic() if maintenant is None else maintenant
        with self.verrou:
            candidats = [(agent, poste, maintenant - poste.dernier) for agent, poste in self.postes.items()
                         if poste.au_repos()
                         and maintenant - poste.dernier >= min(self.inactif_s, self.inactif_lourd_s)]
        arretes: List[str] = []
        for agent, poste, inactif in candidats:
            memoires = [noyau.memoire_mo() for noyau in poste.noyaux()]
            memoire = sum(mo for mo in memoires if mo is not None)
            lourd = any(mo is not None for mo in memoires) and memoire >= self.lourd_mo
            if inactif < self.inactif_s and not (lourd and inactif >= self.inactif_lourd_s):
                continue
            # Les verrous du poste écartent tout appel de ses noyaux pendant la sonde ; un appel arrivé entre-temps
            # (son compte d'appels, relu sous le verrou du serveur) le garde.
            verrous = [poste.verrou, poste.verrou_annexe]
            pris = [verrou for verrou in verrous if verrou.acquire(blocking=False)]
            try:
                if len(pris) < len(verrous):
                    continue
                sondes = [noyau.sonder(SONDE_S) for noyau in poste.noyaux()]
                if any(sonde is None or sonde.travaux for sonde in sondes):
                    continue
                with self.verrou:
                    if self.postes.get(agent) is not poste or not poste.au_repos():
                        continue
                    self.postes.pop(agent)
                    taille = f" ({memoire} MB)" if lourd else ""
                    dossier = sondes[0].dossier if sondes[0] is not None else None
                    self.liberes[agent] = Libere(ENDORMI.format(max(1, round(inactif / 60)), taille), dossier)
                for noyau in poste.noyaux():
                    noyau.arreter()
                arretes.append(agent)
            finally:
                for verrou in pris:
                    verrou.release()
        if arretes:
            log.info("noyaux inactifs arrêtés : %d", len(arretes))
        return arretes

    def appel_suivi(self, ident: Any, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """`appel`, que le client peut annuler (`annuler`) : sans réponse s'il l'a fait. Une erreur du serveur est
        rendue au client (`PANNE`), jamais laissée sans réponse."""
        suivi, annule = identifiant(ident), False
        if suivi:
            with self.verrou:
                self.demandes[ident] = None
        try:
            reponse = self.appel(ident, params)
        except Exception as erreur:
            log.exception("appel de %s en échec", params.get("name"))
            reponse = self.texte(ident, PANNE.format(f"{type(erreur).__name__}: {erreur}"), erreur=True)
        finally:
            if suivi:
                with self.verrou:
                    self.demandes.pop(ident, None)
                    annule = ident in self.annules
                    self.annules.discard(ident)
        return None if annule else reponse

    def annuler(self, ident: object) -> None:
        """Le client a annulé l'appel `ident` (TaskStop d'un appel passé en tâche de fond, Échap) : la cellule qui
        tourne pour lui est interrompue, état gardé ; un appel qui attend son tour ne lancera pas son code."""
        if not identifiant(ident):
            return
        with self.verrou:
            if ident not in self.demandes:
                return
            self.annules.add(ident)
            noyau = self.demandes[ident]
        if noyau is not None:
            noyau.annuler()

    def commencer(self, ident: Any, noyau: Noyau) -> bool:
        """L'appel `ident` a son tour sur `noyau` : faux s'il a été annulé entre-temps."""
        with self.verrou:
            if identifiant(ident) and ident in self.demandes:
                if ident in self.annules:
                    return False
                self.demandes[ident] = noyau
        return True

    def a_cote(self, ident: Any, poste: Poste, code: str, delai: int, faits: Optional[Dict[str, Any]],
               arrivee: float, fond: Fond) -> Optional[Execution]:
        """Code d'un appel arrivé (à `arrivee`) pendant une cellule que le client a passée en tâche de fond : dans
        l'annexe du poste, démarrée au besoin, après l'appel qui l'occupe s'il finit avant la borne du client et sans
        passer lui-même en tâche de fond ; None : appel annulé."""
        if not poste.prendre_l_annexe(fond.borne_s - (time.monotonic() - arrivee), fond.seuil_s):
            return Execution(ANNEXE_OCCUPEE, True)
        poste.depuis_annexe = arrivee
        try:
            tete = poste.en_annexe(fond.borne_s)
            if poste.annexe is None:
                assert self.amorce is not None
                poste.annexe = Noyau(self.amorce_du_poste(), self.max_sortie, poste.noyau.cwd, self.vers,
                                      seuil_memoire_mo=self.lourd_mo, conseil_delai=poste.conseil_annexe)
                tete += poste.annexe.demarrer()
            if not self.commencer(ident, poste.annexe):
                return None
            execution = poste.nom_absent(poste.annexe.executer(code, delai, faits))
        finally:
            poste.depuis_annexe = None
            poste.verrou_annexe.release()
        sortie, images = tete + execution.sortie, list(execution.images or [])
        if execution.attente:
            texte, remises = poste.attendre_principal(arrivee + fond.borne_s)
            sortie += ("" if not sortie or sortie.endswith("\n") else "\n") + texte
            images += remises
        return execution._replace(sortie=sortie, images=images or None)

    def appel(self, ident: Any, params: Dict[str, Any]) -> Dict[str, Any]:
        if params.get("name") == "compte" and self.lien() is not None:
            arguments = params.get("arguments")
            texte, erreur = compte(self.vers, arguments if isinstance(arguments, dict) else {})
            return self.texte(ident, texte, erreur)
        with self.etat:
            paquet = self.paquet
        if params.get("name") != OUTIL or self.amorce is None or paquet is None:
            return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32602, "message": "unknown tool"}}
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            return self.texte(ident, "`arguments` must be an object", erreur=True)
        if self.native_tools:
            # These clients do not supply trusted agent, working directory or routing facts.
            arguments = {key: arguments[key] for key in ("code", "timeout_s") if key in arguments}
        code = arguments.get("code")
        if not isinstance(code, str):
            return self.texte(ident, SANS_CODE, erreur=True)
        arrivee = time.monotonic()
        delai = arguments.get("timeout_s", TIMEOUT_DEFAUT)
        delai = min(max(delai, 1), TIMEOUT_MAX) if isinstance(delai, int) and not isinstance(delai, bool) else TIMEOUT_DEFAUT
        poste, libere = self.prendre(agent_de(arguments), dossier_de(arguments, self.cwd))
        try:
            # Le temps passé à attendre un autre appel du même agent compte dans celui que le client laisse : borné
            # pour ne pas passer à son tour en tâche de fond ; en session interactive, l'annexe prend le relais (`ANNEXE`).
            fond = self.fond
            seuil = fond.seuil_s if fond is not None and not fond.rendre else None
            tour = poste.prendre_son_tour(-1.0 if fond is None else fond.borne_s, seuil)
            remis = False
            if tour == "occupe":
                return self.texte(ident, OCCUPE, erreur=False)
            if tour == "annexe":
                assert fond is not None
                a_cote = self.a_cote(ident, poste, code, delai, faits_de(arguments), arrivee, fond)
                if a_cote is None:
                    return self.texte(ident, "", erreur=False)  # annulé : la réponse n'est pas écrite
                execution, prefixe = a_cote, ""
            else:
                try:
                    if not self.commencer(ident, poste.noyau):
                        return self.texte(ident, "", erreur=False)  # annulé : la réponse n'est pas écrite
                    poste.depuis = arrivee
                    prefixe = libere
                    if not poste.demarre:
                        prefixe += poste.noyau.demarrer()
                        poste.demarre = True
                    attente = fond.borne_s - (time.monotonic() - arrivee) if fond is not None and fond.rendre else None
                    execution = poste.noyau.executer(code, delai, faits_de(arguments), attente)
                    if prefixe:
                        execution, prefixe = execution._replace(sortie=prefixe + execution.sortie), ""
                    remis = poste.terminer(execution if execution.fini is None else None)
                    if execution.attente:  # `wait_earlier()` dans le noyau principal : rien ne tourne ailleurs
                        sortie = execution.sortie
                        execution = execution._replace(
                            sortie=sortie + ("" if not sortie or sortie.endswith("\n") else "\n") + ATTENTE_SANS)
                finally:
                    poste.terminer(None)
                    poste.verrou.release()
        except OSError:
            self.antigravity_ready(False)
            raise
        finally:
            self.rendre(poste)
        if execution.usage:
            self.compteur.ajouter(execution.usage)
        self.antigravity_ready(execution.ok or execution.cell_response)
        texte = (prefixe + execution.sortie) if prefixe else execution.sortie
        if remis:
            texte, execution = REMIS, execution._replace(images=None)
        reponse = self.texte(ident, texte if texte.strip() else "(no output)", erreur=not execution.ok)
        if not execution.ok and execution.cell_response:
            reponse["result"]["_meta"] = {"workspace-kernel/cell-response": True}
        # Images de `look` : blocs image du résultat MCP, après la sortie texte (le modèle les voit).
        reponse["result"]["content"].extend({"type": "image", "data": image["data"], "mimeType": image["mimeType"]}
                                            for image in execution.images or [])
        if execution.ok and execution.fini is not None:
            # Contrat avec le connecteur (hooks) : un bloc après la sortie (et ses images), préfixe exact, jamais avec isError.
            reponse["result"]["content"].append({"type": "text", "text": paquet.fini + execution.fini})
            meta = params.get("_meta")
            if self.codex_client and self.vers and isinstance(meta, dict) and len(execution.fini) <= 32768:
                thread, item = meta.get("threadId"), meta.get("itemId")
                if not (isinstance(thread, str) and 0 < len(thread) <= 256
                        and isinstance(item, str) and 0 < len(item) <= 256):
                    return reponse
                tag = finish_tag(self.vers[1], thread, item, code, execution.fini)
                reponse["result"]["content"].append({"type": "text", "text": FINISH_PREFIX + tag})
        return reponse

    def fermer(self) -> None:
        """Fin de session : chaque noyau tué, même au milieu d'une cellule, et plus aucun redémarrage."""
        with self.verrou:
            postes = list(self.postes.values())
        for poste in postes:
            for noyau in poste.noyaux():
                noyau.fermer()

    def arreter(self) -> None:
        """Après `fermer` et la fin des appels en cours : libère tubes et dossiers des noyaux."""
        with self.verrou:
            postes = [poste for poste in self.postes.values() if poste.appels == 0]
        for poste in postes:
            for noyau in poste.noyaux():
                noyau.arreter()

    @staticmethod
    def resultat(ident: Any, valeur: Dict[str, Any]) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": ident, "result": valeur}

    def texte(self, ident: Any, texte: str, erreur: bool) -> Dict[str, Any]:
        return self.resultat(ident, {"content": [{"type": "text", "text": texte}], "isError": erreur})


class Sortie:
    """stdout du protocole : une ligne JSON par réponse, jamais deux fils à la fois."""

    def __init__(self) -> None:
        self.verrou = threading.Lock()

    def ecrire(self, reponse: Optional[Dict[str, Any]]) -> None:
        if reponse is None:
            return
        with self.verrou:
            sys.stdout.write(json.dumps(reponse, ensure_ascii=False) + "\n")
            sys.stdout.flush()


def rattraper(serveur: Serveur, arret: threading.Event, annoncer: Callable[[], None], *,
              relances: Tuple[float, ...] = RELANCES_S, borne_s: float = BORNE_S, pas_s: float = PAS_LIEN_S,
              delai_s: float = DELAI_S, delai_relance_s: float = DELAI_RELANCE_S) -> None:
    """Obtient le lien puis le paquet, tant qu'il manque : lien relu toutes les `pas_s`, paquet redemandé
    après `relances` (le dernier écart se répète), pendant `borne_s` au plus. Quand les outils proposés
    changent (lien arrivé : `compte` ; paquet arrivé : `agir`), `annoncer` prévient le client. Lève
    `serveur.premier` dès que la première tentative est finie, pour que `initialize` ne l'attende pas plus."""
    fin = time.monotonic() + borne_s
    prochain = 0.0
    echecs = 0
    try:
        while not arret.is_set() and serveur.paquet is None and time.monotonic() < fin:
            avant = serveur.noms()
            vers = serveur.lien()
            if vers is not None and time.monotonic() >= prochain:
                try:
                    paquet, raison = recevoir(vers, delai_s if echecs == 0 else delai_relance_s)
                except Exception as erreur:  # noqa: BLE001 : le fil ne doit jamais mourir sur une réponse inattendue
                    paquet, raison = None, f"erreur inattendue ({type(erreur).__name__})"
                if paquet is not None:
                    serveur.installer(paquet)
                elif raison == REFUS and serveur.ecarter(vers):
                    prochain = 0.0
                else:
                    if echecs == 0:
                        log.warning("paquet du noyau indisponible (%s) : redemandé en arrière-plan", raison)
                    prochain = time.monotonic() + relances[min(echecs, len(relances) - 1)]
                    echecs += 1
            if serveur.noms() != avant:
                try:
                    annoncer()
                except (OSError, ValueError):
                    return  # stdout fermé : le client est parti
            if serveur.paquet is not None or echecs > 0 or (vers is None and not cle_attendue(serveur.env)):
                serveur.premier.set()
            arret.wait(pas_s if vers is None else max(0.05, prochain - time.monotonic()))
    finally:
        serveur.premier.set()
    if serveur.paquet is None and not arret.is_set():
        log.warning("paquet du noyau toujours indisponible après %.0f s : outil non proposé pour cette session", borne_s)


def balayer_en_fond(serveur: Serveur, arret: threading.Event) -> None:
    """Arrête les noyaux inactifs (`Serveur.balayer`) à intervalles réguliers, jusqu'à la fin de la session."""
    pas_s = max(1.0, min(BALAYAGE_S, serveur.inactif_s / 4, serveur.inactif_lourd_s / 4))
    while not arret.wait(pas_s):
        try:
            serveur.balayer()
        except Exception:  # noqa: BLE001 - le fil ne doit pas mourir : journalisé, réessayé au pas suivant
            log.exception("arrêt des noyaux inactifs en échec")


def reprise(environ: MutableMapping[str, str]) -> Tuple[bool, str]:
    """Session déjà ouverte par le lanceur, et la demande qu'il a lue ; retirées de l'environnement."""
    ouverte = bool(environ.pop(REPRISE, ""))
    return ouverte, environ.pop(ATTENTE, "")


def annoncer_apres_depart(serveur: Serveur, annoncer: Callable[[], None]) -> None:
    """Après la première tentative d'obtenir lien et paquet, annonce la liste si elle n'est plus vide (les
    changements suivants sont annoncés par `rattraper`)."""
    serveur.premier.wait(DEMARRAGE_S)
    if serveur.noms():
        try:
            annoncer()
        except (OSError, ValueError):
            pass  # stdout fermé : le client est parti


def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="noyau: %(message)s")
    # Le protocole MCP est en UTF-8, une ligne finie par \n : sous Windows, sans -X utf8, Python prendrait la page
    # de code du système (cp1252 : UnicodeEncodeError au premier caractère hors de la page) et \r\n.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    if isinstance(sys.stdin, io.TextIOWrapper):
        sys.stdin.reconfigure(encoding="utf-8")
    ouverte, attente = reprise(os.environ)
    env = dict(os.environ)
    ensure_auto_update(env)
    serveur = Serveur(env, None, lien(env), antigravity=sys.argv[1:] == ["--antigravity"],
                      codex=sys.argv[1:] == ["--codex"])
    if ouverte:
        serveur.initialise.set()
    sortie = Sortie()
    # Lien et paquet sont cherchés dans un fil : `initialize` les attend au plus `DEMARRAGE_S`, les outils
    # arrivés plus tard sont annoncés (`notifications/tools/list_changed`).
    serveur.premier.clear()
    serveur.depart = time.monotonic()
    serveur.mcp.demarrer(RESUME_MCP_S)
    arret = threading.Event()
    rattrapage = threading.Thread(target=rattraper, args=(serveur, arret, lambda: serveur.annoncer(sortie)),
                                  name="lien-et-paquet", daemon=True)
    rattrapage.start()
    threading.Thread(target=balayer_en_fond, args=(serveur, arret), name="noyaux-inactifs", daemon=True).start()
    appels: List[threading.Thread] = []

    def traiter(ligne: str) -> Optional[Dict[str, Any]]:
        nonlocal appels
        if not ligne.strip():
            return None
        try:
            message = json.loads(ligne)
        except ValueError:
            sortie.ecrire({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "unreadable JSON"}})
            return None
        if not isinstance(message, dict):
            return None
        if serveur.en_parallele(message):
            appel = threading.Thread(target=lambda m=message: sortie.ecrire(serveur.repondre(m)),
                                     name="appel-python", daemon=True)
            appels = [en_cours for en_cours in appels if en_cours.is_alive()] + [appel]
            appel.start()
        else:
            sortie.ecrire(serveur.repondre(message))
        return message

    try:
        lue = traiter(attente) if attente else None
        if ouverte and (lue is None or lue.get("method") != "tools/list"):
            # Le client a vu la liste vide du lanceur : il relira la liste dès que des outils sont là.
            threading.Thread(target=annoncer_apres_depart, args=(serveur, lambda: serveur.annoncer(sortie)),
                             name="annonce-reprise", daemon=True).start()
        for ligne in sys.stdin:
            traiter(ligne)
    finally:
        arret.set()
        rattrapage.join(ARRET_S)
        serveur.fermer()
        for appel in appels:
            appel.join(ARRET_S)
        serveur.antigravity_ready(False)
        serveur.arreter()
        if serveur.native_readiness is not None:
            serveur.native_readiness.close()
        serveur.compteur.finir(ARRET_S)


if __name__ == "__main__":
    main()
