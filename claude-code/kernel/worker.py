"""Processus du noyau : exécute le code reçu dans un espace de noms qui dure.

Lancé par `kernel.Noyau` : `python [-I] -B worker.py <requêtes> <réponses> <limite> [<interruptions>]` (tubes
passés par `kernel/tubes.py` : descripteurs sous POSIX, poignées sous Windows, qui ajoute le tube des
interruptions) ; les paquets
des environnements du projet de même version s'ajoutent au démarrage (`kernel/projet.py`), puis le plugin
s'efface de `sys.path` et de `sys.modules` (`cacher_le_plugin`).
Les requêtes arrivent sur un tube dédié (une ligne JSON `{"code": …, "timeout_s": …}`, plus `faits` : les faits du
fil principal que lit `delegate()`, `kernel/pack.py`), les
réponses repartent sur un autre (`{"sortie": …, "ok": …, "fini": …, "groupes": …, "variables": …, "imports": …}`,
précédées des prolongations de la cellule et des aperçus de sa sortie, `kernel/cellule.py`) ; le numéro de cellule de
la requête (`cellule`) revient dans chacune ; entre deux cellules, la sonde du pilote (`cellule.REQUETE_SONDE`)
reçoit `{"sonde": true, "dossier": …, "groupes": …}` sans qu'aucune cellule ne tourne. stdin est fermé,
donc `input()` lève EOFError au lieu de lire le protocole, et les `print` du
code vont dans une capture bornée, jamais dans le tube des réponses.

Chaque cellule est inscrite dans `linecache` sous `<cell-N>` :
`inspect.getsource` retrouve ainsi les fonctions définies dans le noyau
(c'est ce que `sauve_outil` lit). SIGINT (sous Windows : un octet sur le tube des interruptions, qui lève
SIGINT) interrompt la cellule en cours
(`KeyboardInterrupt`) sans perdre l'état : le worker pose lui-même son
gestionnaire (`Interruption`) au démarrage, car il hérite sinon de la disposition de son
parent (SIG_IGN sous `nohup` ou un shell non interactif en arrière-plan), et
un délai dépassé finirait en arrêt forcé, l'état perdu ; hors du code d'une cellule, il ne fait rien.

La sortie rendue est coupée à `<limite>`, plus les textes des outils de lecture qu'elle affiche (`__room__`,
`kernel/output.py`, place annoncée par `__room_ok__`) ; la sortie entière de la dernière
cellule coupée reste dans `_output` (une cellule entière ne la remplace pas : `read(text=_output, start=…)` la
lit page après page), à relire sans relancer. `fini()` (défini par
l'amorce) écrit son résumé dans `__fini__` : il ne remonte que si la cellule
s'est terminée sans exception, le dernier appel l'emporte. Les appels d'outils
comptés par l'amorce (`__usage__`) remontent avec la réponse, puis repartent à zéro.
"""
from __future__ import annotations

import ast
import contextlib
import importlib
import json
import linecache
import os
import signal
import sys
import threading
import time
import traceback
from types import CodeType, FrameType, ModuleType, TracebackType
from typing import Any, Dict, List, Optional, Set, TextIO, Tuple

RACINE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, RACINE)

from kernel import cellule, tubes  # noqa: E402
from kernel.output import (  # noqa: E402
    COMPLET_MAX, DANS_SORTIE, PLACE, PLACE_MAX, PLACE_OK, Capture, borne, resume_traceback, tronque,
)
from kernel import memoire, pack  # noqa: E402
from kernel.pack import PREFIXE_DANS_LE_NOYAU, prendre_lien  # noqa: E402
from kernel.projet import ajouter as ajouter_projet  # noqa: E402
from kernel.serveurs_mcp import Espace, McpError  # noqa: E402

CELLULE = "<cell-{}>"


def du_plugin(chemin: str) -> bool:
    """Vrai si `chemin` est la racine du plugin ou un fichier, un dossier sous elle."""
    reel = os.path.realpath(chemin)
    return reel == RACINE or reel.startswith(RACINE + os.sep)


def cacher_le_plugin() -> None:
    """Retire les dossiers du plugin de `sys.path` et renomme ses modules chargés (`kernel.output` devient
    `_tokfit_kernel.output`) : le projet importe ses propres `kernel`, `output`, `server`… comme avec `python3`."""
    sys.path[:] = [chemin for chemin in sys.path if not chemin or not du_plugin(chemin)]
    for nom, module in list(sys.modules.items()):
        fichier = getattr(module, "__file__", None)
        if nom != "__main__" and isinstance(fichier, str) and du_plugin(fichier):
            sys.modules[PREFIXE_DANS_LE_NOYAU + nom] = sys.modules.pop(nom)
FINI = "__fini__"
USAGE = "__usage__"
# Images posées par `look` de l'amorce (`{"data": base64, "mimeType": …}`), rendues en blocs image par le
# serveur ; `IMAGES_OK` dit à l'amorce que ce connecteur sait les rendre.
IMAGES = "__images__"
IMAGES_OK = "__images_ok__"
TYPES_IMAGE = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
IMAGES_MAX = 4
LIGNE_MAX = 200  # longueur gardée de la ligne interrompue citée après KeyboardInterrupt
# Fonctions de la bibliothèque standard qu'une cellule remplace sans le voir (constat du 27/12/2026 : pour simuler un
# module, `EL.time.sleep = lambda s: None`, alors que `EL.time` est le module `time` de tout le noyau ; les
# `time.sleep(112)` des cellules suivantes rendaient la main tout de suite, l'agent a cru le noyau en cause et une
# boucle d'attente a envoyé des ssh en rafale). Le remplacement reste, voulu ou non : une ligne le dit une fois, à la
# fin de la sortie de la cellule, avec l'original gardé dans `_originals` pour le remettre.
SURVEILLES = ("builtins", "time", "os", "os.path", "subprocess", "shutil", "socket", "datetime", "random", "json")
ORIGINAUX = "_originals"
REMPLACES_MAX = 3  # noms cités, puis « +N »
REMPLACES = ("[this cell replaced {noms}: the change lasts in every later cell, the module being shared; "
             "to undo it: {nom} = " + ORIGINAUX + "['{nom}']]")
ABSENT = object()  # attribut retiré du module


def compiler(code: str, nom: str) -> Tuple[Optional[CodeType], Optional[CodeType]]:
    """Le corps de la cellule, et sa dernière expression à part (affichée comme dans un REPL)."""
    arbre = ast.parse(code, nom, "exec")
    derniere: Optional[ast.Expression] = None
    if arbre.body and isinstance(arbre.body[-1], ast.Expr):
        derniere = ast.Expression(arbre.body.pop().value)  # type: ignore[attr-defined]
    corps = compile(arbre, nom, "exec") if arbre.body else None
    return corps, compile(derniere, nom, "eval") if derniere is not None else None


def sans_cadres_du_noyau(tb: Optional[TracebackType]) -> Optional[TracebackType]:
    """Retire du traceback les cadres de ce fichier : le modèle ne lit que son code."""
    while tb is not None and tb.tb_frame.f_code.co_filename == __file__:
        tb = tb.tb_next
    return tb


class Canal:
    """Tube des réponses, partagé par le fil de la cellule (réponse, prolongations) et celui de l'aperçu : chaque
    écriture (une ligne entière) part seule, tout de suite."""

    def __init__(self, flux: TextIO) -> None:
        self.flux = flux
        self.verrou = threading.Lock()

    def write(self, texte: str) -> int:
        with self.verrou:
            return self.ecrire(texte)

    def ecrire(self, texte: str) -> int:
        """Sous `verrou`, déjà pris."""
        n = self.flux.write(texte)
        self.flux.flush()
        return n

    def flush(self) -> None:
        return None


class Apercu:
    """Pendant une cellule, sa sortie déjà écrite remonte au pilote toutes les APERCU_TOUS_S si elle a changé, coupée
    à `limite` : un noyau tué (mémoire épuisée, signal) ne l'emporte plus. Aucun aperçu ne part après la réponse."""

    def __init__(self, canal: Canal, limite: int) -> None:
        self.canal = canal
        self.limite = limite
        self.capture: Optional[Capture] = None
        self.vue = 0
        self.active = threading.Event()
        threading.Thread(target=self.boucle, name="apercu-de-la-sortie", daemon=True).start()

    def suivre(self, capture: Optional[Capture]) -> None:
        """`capture` : la sortie de la cellule qui commence ; None : la cellule finit, avant sa réponse."""
        with self.canal.verrou:
            self.capture, self.vue = capture, 0
            if capture is None:
                self.active.clear()
            else:
                self.active.set()

    def boucle(self) -> None:
        while True:
            self.active.wait()
            time.sleep(cellule.APERCU_TOUS_S)
            try:
                self.envoyer()
            except (OSError, ValueError):
                return  # tube fermé : le pilote est parti, le worker s'arrête à sa prochaine lecture

    def envoyer(self) -> None:
        with self.canal.verrou:
            capture = self.capture
            if capture is None or capture.ecrits == self.vue:
                return
            self.vue = capture.ecrits
            texte = tronque(capture.valeur(), self.limite)
            self.canal.ecrire(json.dumps({cellule.APERCU: texte, **cellule.marque()}, ensure_ascii=False) + "\n")


class Remplacements:
    """Les fonctions publiques des modules SURVEILLES relevées au démarrage du worker, avant toute cellule, et celles
    qu'une cellule a remplacées (ou retirées) depuis. Une fonction rechargée (`importlib.reload`) n'est pas un
    remplacement : même module et même nom, sans `__wrapped__` (une enveloppe de `functools.wraps` en est un)."""

    def __init__(self) -> None:
        self.originaux: Dict[str, object] = {}
        self.dits: Dict[str, object] = {}  # remplacement déjà signalé, par nom : dit une fois
        for nom_module in SURVEILLES:
            module = importlib.import_module(nom_module)
            for nom, valeur in vars(module).items():
                if not nom.startswith("_") and callable(valeur):
                    self.originaux[f"{nom_module}.{nom}"] = valeur

    def nouveaux(self) -> List[str]:
        """Les noms remplacés depuis le relevé et pas encore signalés sous ce remplacement-là."""
        nouveaux: List[str] = []
        for cle, original in self.originaux.items():
            nom_module, nom = cle.rsplit(".", 1)
            module = sys.modules.get(nom_module)
            actuelle = getattr(module, nom, ABSENT) if module is not None else ABSENT
            if actuelle is original or recharge(actuelle, original):
                self.dits.pop(cle, None)
            elif cle not in self.dits or self.dits[cle] is not actuelle:
                self.dits[cle] = actuelle
                nouveaux.append(cle)
        return nouveaux

    def signaler(self, reponse: Dict[str, Any], espace: Dict[str, Any]) -> None:
        """Ajoute à la sortie la ligne REMPLACES s'il y a du nouveau ; les originaux vont dans `_originals`."""
        noms = self.nouveaux()
        if not noms:
            return
        gardes = espace.get(ORIGINAUX)
        if not isinstance(gardes, dict):
            gardes = espace[ORIGINAUX] = {}
        gardes.update({nom: self.originaux[nom] for nom in noms})
        cites = ", ".join(noms[:REMPLACES_MAX]) + (f" +{len(noms) - REMPLACES_MAX}" if len(noms) > REMPLACES_MAX else "")
        reponse["sortie"] = (str(reponse["sortie"]).rstrip("\n") + "\n" if reponse["sortie"] else "") \
            + REMPLACES.format(noms=cites, nom=noms[0]) + "\n"


def recharge(actuelle: object, original: object) -> bool:
    """Vrai si `actuelle` est l'original rechargé (`importlib.reload`) : même module, même nom qualifié, sans
    `__wrapped__`."""
    module, nom = getattr(original, "__module__", None), getattr(original, "__qualname__", None)
    return (actuelle is not ABSENT and module is not None and nom is not None and not hasattr(actuelle, "__wrapped__")
            and getattr(actuelle, "__module__", None) == module and getattr(actuelle, "__qualname__", None) == nom)


def noms_definis(espace: Dict[str, Any], socle: Set[str]) -> Dict[str, List[str]]:
    """Les noms que le modèle a définis (hors `socle`, ceux de l'amorce, et hors noms en `_`), dans leur ordre :
    variables et fonctions d'un côté, modules importés de l'autre ; NOMS_MAX au plus chacun, puis « +N »."""
    variables: List[str] = []
    imports: List[str] = []
    for nom, valeur in list(espace.items()):
        if not nom.startswith("_") and nom not in socle:
            (imports if isinstance(valeur, ModuleType) else variables).append(nom)

    def bornes(noms: List[str]) -> List[str]:
        reste = len(noms) - cellule.NOMS_MAX
        return noms[:cellule.NOMS_MAX] + [f"+{reste}"] if reste > 0 else noms
    return {cellule.VARIABLES: bornes(variables), cellule.IMPORTS: bornes(imports)}


class Interruption:
    """Gestionnaire de SIGINT du worker : `KeyboardInterrupt` pendant le code d'une cellule (`active`), rien
    ailleurs. Le pilote renvoie l'interruption jusqu'à la réponse d'une cellule sourde ou en délai de grâce : une
    interruption tombée après la fin du code perdait la sortie ou, levée dans `boucle` hors de tout `try` (après la
    réponse), arrêtait le worker, tué par SIGINT ou bloqué derrière un fil non démon, état perdu (constat du
    01/01/2027, test_cellule_sourde_continue_etat_garde instable sous charge). Un gestionnaire Python et non
    SIG_IGN : un processus lancé par une cellule repart avec la disposition par défaut."""

    def __init__(self) -> None:
        self.active = False

    def __call__(self, signum: int, frame: Optional[FrameType]) -> None:
        if self.active:
            raise KeyboardInterrupt

    def poser(self) -> None:
        signal.signal(signal.SIGINT, self)


INTERRUPTION = Interruption()


def executer(code: str, numero: int, espace: Dict[str, Any], limite: int,
             apercu: Optional[Apercu] = None, plafonnee: bool = False) -> Dict[str, Any]:
    """Exécute une cellule ; `plafonnee` : sous le plafond de mémoire (`memoire.plafonner`), et une `MemoryError`
    finit la sortie par la ligne qui le dit (`memoire.epuisee`), gardée par la coupe."""
    nom = CELLULE.format(numero)
    linecache.cache[nom] = (len(code), None, code.splitlines(True), nom)
    capture = Capture(COMPLET_MAX)
    if apercu is not None:
        apercu.suivre(capture)
    sys.stdout = sys.stderr = capture
    espace[FINI] = None
    espace.pop(PLACE, None)
    espace.pop(cellule.ATTENDRE_PRINCIPAL, None)
    ok = True
    budget: Optional[int] = None
    manque = False
    INTERRUPTION.poser()
    try:
        INTERRUPTION.active = True
        with memoire.plafonner() if plafonnee else contextlib.nullcontext() as budget:
            corps, derniere = compiler(code, nom)
            if corps is not None:
                exec(corps, espace)
            if derniere is not None:
                valeur = eval(derniere, espace)
                if valeur is not None:
                    espace["_"] = valeur
                    # Une chaîne (lire, carte…) se lit telle quelle : son repr échapperait chaque saut de ligne.
                    capture.write((valeur if isinstance(valeur, str) else repr(valeur)) + "\n")
    except KeyboardInterrupt as interruption:
        INTERRUPTION.active = False
        ok = False
        capture.write(f"KeyboardInterrupt{ligne_interrompue(interruption.__traceback__, nom, code)}\n")
    except BaseException as erreur:  # noqa: BLE001 - l'erreur du code est le résultat rendu au modèle
        INTERRUPTION.active = False
        ok = False
        manque = isinstance(erreur, MemoryError)
        if isinstance(erreur, SystemExit) and erreur.code in (None, 0):
            ok = True
        else:
            pile = traceback.format_exception(type(erreur), erreur, sans_cadres_du_noyau(erreur.__traceback__))
            capture.write(resume_traceback("".join(pile)) + "\n")
    finally:
        INTERRUPTION.active = False
        INTERRUPTION.poser()  # la cellule a pu poser le sien (SIG_IGN, default_int_handler…)
        sys.stdout, sys.stderr = sys.__stdout__, sys.__stderr__
        if apercu is not None:
            apercu.suivre(None)
    complete = capture.valeur()
    fini = espace.pop(FINI, None)
    attente = espace.pop(cellule.ATTENDRE_PRINCIPAL, None)
    usage = espace.pop(USAGE, None)
    sortie, marge = borne(complete, limite, espace.pop(PLACE, None), DANS_SORTIE)
    if sortie != complete:
        espace["_output"] = espace["_sortie"] = complete  # `_sortie` : ancien nom, gardé en alias
    if manque and budget is not None:
        sortie = sortie.rstrip("\n") + "\n" + memoire.epuisee(budget) + "\n"
    return {"sortie": sortie, "ok": ok, "marge": marge,
            "fini": str(fini) if ok and fini is not None else None,
            "usage": {cle: n for cle, n in usage.items() if isinstance(cle, str) and type(n) is int}
            if isinstance(usage, dict) else {},
            "images": images_valides(espace.pop(IMAGES, None)), cellule.ATTENTE: ok and attente is True}


def ligne_interrompue(tb: Optional[TracebackType], nom: str, code: str) -> str:
    """« at line N: source » : la ligne de la cellule qui tournait quand l'interruption est arrivée (la plus
    profonde : un appel d'outil compte pour la ligne qui l'appelle) ; rien si elle n'était pas dans la cellule."""
    numero = None
    while tb is not None:
        if tb.tb_frame.f_code.co_filename == nom:
            numero = tb.tb_lineno
        tb = tb.tb_next
    lignes = code.splitlines()
    if numero is None or not 0 < numero <= len(lignes):
        return ""
    source = lignes[numero - 1].strip()
    return f" at line {numero}: {source[:LIGNE_MAX] + '…' if len(source) > LIGNE_MAX else source}"


def images_valides(images: object) -> List[Dict[str, str]]:
    """Les images bien formées posées pendant la cellule (IMAGES_MAX au plus), le reste ignoré."""
    if not isinstance(images, list):
        return []
    return [{"data": image["data"], "mimeType": image["mimeType"]} for image in images
            if isinstance(image, dict) and isinstance(image.get("data"), str)
            and image.get("mimeType") in TYPES_IMAGE][:IMAGES_MAX]


def boucle(fd_requetes: int, fd_reponses: int, limite: int) -> None:
    espace: Dict[str, Any] = {"__name__": "__main__", "__builtins__": __builtins__, IMAGES_OK: True,
                              PLACE_OK: PLACE_MAX}
    # Serveurs MCP de l'hôte (`OC_KERNEL_MCP`, `kernel/serveurs_mcp.py`) : lancés à leur première utilisation.
    espace.update(mcp=Espace(os.environ, espace), McpError=McpError)
    requetes = os.fdopen(fd_requetes, "r", encoding="utf-8")
    reponses = Canal(os.fdopen(fd_reponses, "w", encoding="utf-8", newline="\n"))
    cellule.ouvrir(reponses)
    apercu = Apercu(reponses, limite)
    remplacements = Remplacements()
    socle = set(espace)
    numero = 0
    while True:
        ligne = requetes.readline()  # SIGINT entre deux cellules : rien à interrompre (`Interruption`)
        if not ligne:
            return
        if ligne.strip() == cellule.REQUETE_SONDE:
            repondre(reponses, {cellule.SONDE: True, cellule.DOSSIER: dossier_courant()})
            continue
        numero += 1
        marque: Dict[str, int] = {}
        amorce = False
        try:
            requete = json.loads(ligne)
            demande = requete.get(cellule.CELLULE)
            cellule.commencer(float(requete["timeout_s"]), demande if type(demande) is int else None)
            marque = cellule.marque()
            faits = requete.get("faits")
            pack.faits_du_fil = faits if isinstance(faits, dict) else None
            # Aperçus seulement pour un pilote qui annonce sa cellule (0.7.64 et après) : un serveur plus ancien resté
            # en mémoire, qui relance ce worker après une mise à jour en place, prenait l'aperçu pour la réponse.
            amorce = requete.get(cellule.AMORCE) is True
            reponse = executer(str(requete["code"]), numero, espace, limite, apercu if marque else None,
                               plafonnee=not amorce)
            if amorce:
                socle |= set(espace)
            else:
                alerter_memoire(reponse, espace, socle, requete.get(cellule.MEMOIRE))
        except KeyboardInterrupt:
            reponse = {"sortie": "KeyboardInterrupt\n", "ok": False}
        finally:
            cellule.finir()
        if not amorce:
            remplacements.signaler(reponse, espace)
        reponse.update(noms_definis(espace, socle), **marque)
        repondre(reponses, reponse)


def alerter_memoire(reponse: Dict[str, Any], espace: Dict[str, Any], socle: Set[str], seuil: object) -> None:
    """Mémoire rendue après la cellule et, au-delà du seuil de la requête (`memoire.SEUIL_MO` sans seuil valable), la
    ligne d'alerte ajoutée au bout de la sortie, que la coupe du pilote garde (`kernel/memoire.py`)."""
    # Hors de la cellule (`Interruption`) : la mesure, bornée (`memoire.ESTIMATION_S`), n'est pas interrompue.
    ligne = memoire.apres_cellule(espace, socle, seuil if type(seuil) is int and seuil > 0 else memoire.SEUIL_MO)
    if ligne:
        reponse["sortie"] = str(reponse["sortie"]).rstrip("\n") + "\n" + ligne + "\n"


def repondre(reponses: Canal, reponse: Dict[str, Any]) -> None:
    """Écrit `reponse` avec les travaux de fond encore vivants ; hors de la cellule, une interruption encore renvoyée
    par le pilote ne la coupe pas (`Interruption`)."""
    reponse[cellule.GROUPES] = cellule.groupes()
    reponses.write(json.dumps(reponse, ensure_ascii=False) + "\n")


def dossier_courant() -> Optional[str]:
    """Le dossier courant du noyau ; None s'il a été retiré (worktree supprimé)."""
    try:
        return os.getcwd()
    except OSError:
        return None


if __name__ == "__main__":
    INTERRUPTION.poser()
    memoire.proteger_les_enfants()  # avant toute cellule, et avant le relevé des fonctions de la bibliothèque standard
    if len(sys.argv) > 4:
        tubes.ecouter_interruptions(tubes.ouvrir(sys.argv[4], ecriture=False))
    prendre_lien()
    requetes, reponses = tubes.ouvrir(sys.argv[1], ecriture=False), tubes.ouvrir(sys.argv[2], ecriture=True)
    ajouter_projet(os.getcwd(), os.environ)
    cacher_le_plugin()
    boucle(requetes, reponses, int(sys.argv[3]))
