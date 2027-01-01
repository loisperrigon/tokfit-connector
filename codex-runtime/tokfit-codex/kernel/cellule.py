"""Cellule en cours, côté noyau : son échéance, que les outils qui attendent font reculer, et les travaux de fond.

Un outil de départ qui attend (`shell`, `verify`, `need`, `Job.wait` : leur propre `timeout_s`) appelle
`prolonger(secondes)` avant d'attendre et `relacher()` après : pendant l'attente, si la cellule finirait plus tôt,
son échéance recule, jamais au-delà de PROLONGEE_MAX depuis son début ; après, elle revient au délai de la cellule
augmenté du temps passé à attendre dans ses outils (le temps de la cellule elle-même reste borné par son délai).
Le pilote (`kernel.py`) apprend chaque changement par une ligne `{"prolonge": durée}` sur le tube des réponses,
avant la réponse de la cellule. L'outil reçoit le temps qu'il peut attendre et le dit s'il est plus court que
demandé : le délai d'une cellule ne coupe plus une commande qui demandait plus (banc Terminal-Bench de novembre
2026 : six cellules coupées à 120 s au milieu d'un `shell(timeout_s=600)` ou plus). Sans le retour après
l'attente, une boucle d'appels courts à `shell` (attendre un serveur qui ne démarre pas) repoussait l'échéance à
chaque tour et tournait jusqu'à PROLONGEE_MAX au lieu du délai demandé.

Les travaux de fond (`job`) sont suivis ici (`suivre`) : leurs groupes de processus encore vivants partent avec
chaque réponse (`groupes`), et le pilote les arrête avec le noyau (fin de session, redémarrage). Entre deux cellules,
la sonde du pilote (`REQUETE_SONDE`) les relit (un travail fini est alors attendu, sans zombie compté vivant) : un
noyau qui en garde un vivant n'est jamais arrêté pour inactivité (`Serveur.balayer` de `kernel/server.py`).

Servis par le service, les outils de départ cherchent ce module dans `sys.modules` : sous un connecteur qui ne
l'a pas, ils attendent sans prolonger et les travaux de fond survivent au noyau.
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from typing import Dict, List, Optional, Protocol

from kernel import tubes

PROLONGEE_MAX = 1800  # durée la plus longue d'une cellule prolongée par ses outils (s)
MARGE_S = 5.0  # l'outil rend son résultat avant l'échéance : sa propre attente finit MARGE_S plus tôt
PROLONGE = "prolonge"
GROUPES = "groupes"
# Sonde du noyau entre deux cellules (`Noyau.sonder`) : cette ligne exacte sur le tube des requêtes ; le worker rend
# ses travaux de fond encore vivants (`GROUPES`) et son dossier courant (`DOSSIER`), sans lancer de cellule.
SONDE = "sonde"
DOSSIER = "dossier"
REQUETE_SONDE = json.dumps({SONDE: True})
# Pendant une cellule, sa sortie déjà écrite (coupée à la limite) : `{"apercu": texte}`, toutes les APERCU_TOUS_S
# si elle a changé ; un noyau qui meurt (mémoire épuisée, signal) ne l'emporte plus avec lui (`Noyau.mort`).
APERCU = "apercu"
APERCU_TOUS_S = 0.25
# Requête de l'amorce (`{"amorce": true}`) : les noms qu'elle définit ne comptent pas parmi ceux du modèle. Chaque
# réponse de cellule dit les noms définis depuis (`variables`, `imports` : NOMS_MAX au plus chacun, puis « +N »), que
# le pilote cite quand le noyau meurt.
AMORCE = "amorce"
VARIABLES = "variables"
IMPORTS = "imports"
NOMS_MAX = 40
# Numéro de la cellule, posé par le pilote dans chaque requête (`{"cellule": n}`) et rendu par le worker dans tout ce
# qui en vient (prolongations, aperçus, réponse) : le pilote écarte ce qui ne vient pas de la cellule qu'il attend
# (constat du 24/12/2026 : la réponse d'un appel perdu servait de réponse à l'appel suivant).
CELLULE = "cellule"
# Seuil d'alerte de la mémoire du noyau en Mo, posé par le pilote dans chaque requête (`{"memoire_mo": n}`) : au-delà,
# la réponse finit par la ligne de `kernel/memoire.py` (taille du noyau, plus grosses variables).
MEMOIRE = "memoire_mo"
# Nom que `wait_earlier()` du noyau annexe pose pendant une cellule (`ATTENTE_DEF` de `kernel/server.py`) : la réponse
# dit `{"attente": true}`, et le serveur attend après elle la fin de l'appel du noyau principal.
ATTENDRE_PRINCIPAL = "__wait_earlier__"
ATTENTE = "attente"

class Canal(Protocol):
    """Le tube des réponses (`worker.Canal` : une ligne entière par écriture, partagée avec le fil de l'aperçu)."""

    def write(self, texte: str, /) -> int: ...

    def flush(self) -> None: ...


_canal: Optional[Canal] = None
_debut: Optional[float] = None
_fin = 0.0
_delai = 0.0  # délai demandé pour la cellule (s)
_excuse = 0.0  # temps déjà passé à attendre dans ses outils (s)
_attentes = 0  # attentes en cours (imbriquées)
_depuis = 0.0  # début de l'attente la plus extérieure
_suivis: List["subprocess.Popen[bytes]"] = []
_numero: Optional[int] = None  # numéro de la cellule en cours (`CELLULE`), None s'il n'est pas donné


def ouvrir(canal: Canal) -> None:
    """Le tube des réponses, où partent les prolongations."""
    global _canal
    _canal = canal


def commencer(timeout_s: float, numero: Optional[int] = None) -> None:
    global _debut, _fin, _delai, _excuse, _attentes, _numero
    _numero = numero
    _debut = time.monotonic()
    _fin = _debut + timeout_s
    _delai, _excuse, _attentes = float(timeout_s), 0.0, 0


def marque() -> Dict[str, int]:
    """Le numéro de la cellule en cours à joindre à ce qui en part (`CELLULE`), vide s'il n'est pas donné."""
    return {} if _numero is None else {CELLULE: _numero}


def finir() -> None:
    global _debut
    _debut = None


def _suivie() -> bool:
    """Une cellule en cours, vue depuis son propre fil (depuis un autre, sa réponse pourrait déjà être partie)."""
    return _canal is not None and _debut is not None and threading.current_thread() is threading.main_thread()


def _annoncer(fin: float) -> None:
    global _fin
    assert _canal is not None and _debut is not None
    _fin = fin
    _canal.write(json.dumps({PROLONGE: _fin - _debut, **marque()}) + "\n")
    _canal.flush()


def prolonger(secondes: float) -> float:
    """Le temps qu'un outil peut attendre dès maintenant quand il en demande `secondes` : l'échéance de la cellule
    recule s'il le faut (PROLONGEE_MAX au plus depuis son début), jusqu'à `relacher()`. Hors cellule, ou depuis un
    autre fil que celui de la cellule, `secondes` telles quelles, sans rien prolonger."""
    global _attentes, _depuis
    if not _suivie():
        return secondes
    assert _debut is not None
    maintenant = time.monotonic()
    if _attentes == 0:
        _depuis = maintenant
    _attentes += 1
    voulue = min(maintenant + secondes + MARGE_S, _debut + PROLONGEE_MAX)
    if voulue > _fin:
        _annoncer(voulue)
    return max(0.0, min(secondes, _fin - MARGE_S - maintenant))


def relacher() -> None:
    """Fin de l'attente ouverte par `prolonger` : le temps attendu est excusé, et l'échéance revient au délai de la
    cellule augmenté de tout le temps excusé (PROLONGEE_MAX au plus) ; elle peut donc baisser. Sans attente ouverte
    (ou hors cellule), rien."""
    global _attentes, _excuse
    if not _suivie() or _attentes == 0:
        return
    assert _debut is not None
    _attentes -= 1
    if _attentes:
        return
    _excuse += time.monotonic() - _depuis
    fin = _debut + min(_delai + _excuse, PROLONGEE_MAX)
    if fin != _fin:
        _annoncer(fin)


def suivre(processus: "subprocess.Popen[bytes]") -> None:
    """Un travail de fond, à arrêter avec le noyau (son groupe de processus)."""
    _suivis.append(processus)


def groupes() -> List[int]:
    """Groupes des travaux de fond encore vivants ; les autres ne sont plus suivis."""
    _suivis[:] = [processus for processus in _suivis if tubes.groupe_vivant(processus)]
    return [processus.pid for processus in _suivis]
