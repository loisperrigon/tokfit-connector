"""Sorties bornées : ce que le modèle relit ne doit jamais être un vidage brut."""
from __future__ import annotations

import re
from typing import List, Optional, Tuple

MAX_SORTIE = 4000
# Lignes gardées en priorité quand une sortie est coupée : erreurs et échecs de tests.
ERREUR = re.compile(r"Traceback|error|FAIL|panicked|assert", re.IGNORECASE)
# Ces lignes ne sont cherchées que dans une sortie qui dit un échec (ECHEC : traceback, code de sortie non nul, ligne
# de journal d'erreur ou de test échoué), et jamais parmi les lignes de code (CODE). Retour d'un client du 29/12/2026 :
# du code source lu par read, cat ou sed, commande réussie, perdait son passage utile au profit de ses
# `throw new Error(...)` et `catch`, hors contexte ; il relisait ensuite par tranches. Même règle dans
# service/kernel_pack/starter/system.py.
ECHEC = re.compile(r"^Traceback \(most recent call last\)|^\[exit code -?[1-9]\d*\]|^(?:FAIL|FAILED|ERROR)\b"
                   r"|(?:^|: )[\w.]*(?:Error|Exception|error(?:\[\w+\])?):\s|panicked at|test result: FAILED|^npm ERR!"
                   r"|\b[1-9]\d* (?:failed|failing)\b", re.MULTILINE)
CODE = re.compile(r"\b(?:throw|raise)\b|\bcatch\s*[({]|^\s*except\b|\bnew \w*Error\b|\.error\(|^\s*assert\b")
# Parts de la place gardée : début de la sortie, puis lignes d'erreur au plus ; le reste va à la fin.
PART_DEBUT = 0.2
PART_ERREURS = 0.4
FIN_ERREURS = "[…]\n"
# Sortie entière de la dernière cellule coupée, gardée dans `_output` du noyau (et `_sortie`, ancien nom) : bornée quand
# même (mémoire). Les marques de coupe disent l'appel qui la relit : `read(text=_output, …)` de l'amorce, un outil de
# lecture, a la place des lectures (un print de la tranche était coupé à nouveau, retour d'un client du 07/12/2026).
COMPLET_MAX = 1_000_000
TRACEBACK_LIGNES = 15
DANS_SORTIE = ", full text in _output"
# Textes rendus par les outils de lecture pendant la cellule (liste posée par l'amorce dans l'espace du noyau) ; ceux
# qui s'affichent s'ajoutent à la limite de la cellule, jusqu'à PLACE_MAX caractères. `__room_ok__` l'annonce et vaut
# PLACE_MAX (True avant la 0.7.62, place de 32 000) : `read(..., full=True)` de l'amorce lit une page de cette taille.
# Retour d'un client du 24/12/2026 : des récits de 40 000 à 60 000 caractères à lire en entier, affichés par print en
# tranches de 9 000, perdaient chacune plus de la moitié ; un appel de plus par tranche pour relire le milieu.
# Sous MAX_MCP_OUTPUT_TOKENS de Claude Code (25 000 jetons), sortie incidente comprise.
PLACE = "__room__"
PLACE_OK = "__room_ok__"
PLACE_MAX = 60_000
# Ajouté à la marque d'une coupe qui garde le texte entier ailleurs : un texte affiché pour être lu (récit, document)
# se lit entier par l'outil de lecture, pas par print.
ENTIER = "; a text to read whole: read(text=…, full=True)"
PLACE_TEXTES = 64
# Sortie à couper : ses plus longues lignes ramenées d'abord à une longueur commune, la plus grande qui la fait tenir
# (retour du 24/12/2026 : des consignes en lignes de 500 à 900 caractères, à peine au-delà de la limite, perdaient chacune
# leur milieu), jamais sous LIGNE_MAX ; une ligne raccourcie garde son début et sa fin (LIGNE_DEBUT pour LIGNE_FIN), la
# ligne entière dans `_output`.
RELIRE = "read(text=_output, start={debut}, end={fin})"
LIGNE_MAX = 300
LIGNE_DEBUT = 5
LIGNE_FIN = 1


def passages_demandes(textes: object, sortie: str) -> List[Tuple[int, int]]:
    """Positions (début, fin), dans l'ordre et sans chevauchement, des `textes` (PLACE_TEXTES au plus) affichés dans
    `sortie`."""
    if not isinstance(textes, list):
        return []
    passages: List[Tuple[int, int]] = []
    for texte in dict.fromkeys(texte for texte in textes[:PLACE_TEXTES] if isinstance(texte, str) and texte):
        debut = sortie.find(texte)
        while debut >= 0 and any(debut < fin and debut + len(texte) > autre for autre, fin in passages):
            debut = sortie.find(texte, debut + 1)
        if debut >= 0:
            passages.append((debut, debut + len(texte)))
    return sorted(passages)


def marque_de_ligne(retires: int, numero: int, indice: str) -> str:
    ou = f": {RELIRE.format(debut=numero, fin=numero)}" if indice else ""
    return f" [… {retires} characters of this line removed{ou} …] "


def raccourcit_ligne(ligne: str, numero: int, indice: str, maximum: int) -> str:
    """`ligne` ramenée à `maximum` caractères au plus, marque comprise : son début et sa fin (LIGNE_DEBUT pour
    LIGNE_FIN)."""
    garde = max(maximum - len(marque_de_ligne(len(ligne), numero, indice)), 2)
    fin = garde * LIGNE_FIN // (LIGNE_DEBUT + LIGNE_FIN)
    debut = garde - fin
    return ligne[:debut] + marque_de_ligne(len(ligne) - garde, numero, indice) + ligne[len(ligne) - fin:]


def raccourcit_lignes(texte: str, premiere_ligne: int = 1, indice: str = "", maximum: int = LIGNE_MAX) -> str:
    """Chaque ligne de plus de `maximum` caractères réduite à son début et sa fin ; avec `indice`, la marque donne la
    ligne entière (RELIRE, `premiere_ligne` étant le numéro de la première ligne de `texte`)."""
    lignes = texte.split("\n")
    for rang, ligne in enumerate(lignes):
        if len(ligne) > maximum:
            lignes[rang] = raccourcit_ligne(ligne, premiere_ligne + rang, indice, maximum)
    return "\n".join(lignes)


def longueur_commune(textes: List[str], place: int) -> int:
    """Longueur de ligne la plus grande, LIGNE_MAX au moins, à laquelle ramener les plus longues lignes de `textes`
    pour qu'ils tiennent ensemble dans `place` caractères."""
    longueurs = [len(ligne) for texte in textes for ligne in texte.split("\n")]
    sauts = len(longueurs) - len(textes)
    coupees = [part for part, longueur in zip(parts(max(place - sauts, 0), longueurs), longueurs) if part < longueur]
    return max(LIGNE_MAX, min(coupees, default=LIGNE_MAX))


def parts(budget: int, tailles: List[int]) -> List[int]:
    """`budget` partagé : chacun reçoit au plus sa taille, le reste à parts égales entre les plus grands."""
    resultat = [0] * len(tailles)
    reste = budget
    ordre = sorted(range(len(tailles)), key=tailles.__getitem__)
    for rang, i in enumerate(ordre):
        resultat[i] = min(tailles[i], reste // (len(ordre) - rang))
        reste -= resultat[i]
    return resultat


def borne(sortie: str, limite: int, textes: object, indice: str = "") -> Tuple[str, int]:
    """Sortie d'une cellule ramenée à `limite` caractères plus la marge des textes demandés (rendus par les outils de
    lecture, `__room__`) qu'elle affiche : ceux-là restent entiers (PLACE_MAX au plus), seule la sortie incidente est
    coupée, ses lignes trop longues raccourcies d'abord. Rend la sortie et sa marge."""
    passages, marge, place_libre = dans_la_place(passages_demandes(textes, sortie))
    if len(sortie) <= limite + marge:
        return sortie, marge
    morceaux: List[Tuple[str, bool, int]] = []  # texte, demandé, numéro de sa première ligne
    position = 0
    for debut, fin in passages + [(len(sortie), len(sortie))]:
        if debut > position:
            morceaux.append((sortie[position:debut], False, ligne_de(sortie, position)))
        if fin > debut:
            morceaux.append((sortie[debut:fin], True, ligne_de(sortie, debut)))
        position = fin
    maximum = longueur_commune([texte for texte, demande, _ in morceaux if not demande], limite)
    morceaux = [(texte if demande else raccourcit_lignes(texte, premiere, indice, maximum), demande, premiere)
                for texte, demande, premiere in morceaux]
    libres = [rang for rang, (_, demande, _) in enumerate(morceaux) if not demande]
    for rang, budget in zip(libres, parts(limite + place_libre, [len(morceaux[rang][0]) for rang in libres])):
        texte, _, premiere = morceaux[rang]
        morceaux[rang] = (tronque(texte, budget, indice, premiere), False, premiere)
    resultat = "".join(texte for texte, _, _ in morceaux)
    return resultat, max(marge, len(resultat) - limite)


def dans_la_place(passages: List[Tuple[int, int]]) -> Tuple[List[Tuple[int, int]], int, int]:
    """Les passages demandés gardés entiers, dans l'ordre, tant qu'ils tiennent ensemble dans PLACE_MAX ; leur
    taille ; et la place restée libre quand un passage n'y tenait pas (il est coupé comme la sortie incidente, avec
    elle) : un texte lu de trop ne fait pas tout retomber à la limite de la cellule."""
    gardes: List[Tuple[int, int]] = []
    taille = 0
    for debut, fin in passages:
        if taille + fin - debut <= PLACE_MAX:
            gardes.append((debut, fin))
            taille += fin - debut
    return gardes, taille, PLACE_MAX - taille if len(gardes) < len(passages) else 0


def marge_valide(marge: object) -> int:
    """Marge annoncée par le worker, ramenée entre 0 et PLACE_MAX."""
    return min(marge, PLACE_MAX) if type(marge) is int and marge > 0 else 0


def marqueur(retires: int, indice: str = "", lignes: Optional[Tuple[int, int]] = None) -> str:
    """Marque d'une coupe ; avec `indice` (texte entier gardé ailleurs), les lignes coupées et leur tranche
    lue par RELIRE, sans relancer la commande."""
    if indice and lignes is not None:
        premiere, derniere = lignes
        return (f"\n[… {retires} characters removed{indice}: lines {premiere}-{derniere}, "
                f"{RELIRE.format(debut=premiere, fin=derniere)}{ENTIER} …]\n")
    return f"\n[… {retires} characters removed{indice} …]\n"


def ligne_de(texte: str, position: int) -> int:
    return texte.count("\n", 0, position) + 1


def erreurs_du_milieu(texte: str, debut: int, fin: int, place: int) -> Tuple[List[str], int]:
    """Lignes d'erreur distinctes (ERREUR, hors lignes de code CODE) entièrement comprises entre `debut` et `fin`, dans l'ordre, qui tiennent
    dans `place` caractères ; et la position où finit la dernière gardée (`debut` sans ligne gardée)."""
    gardees: List[str] = []
    vues = set()
    taille = 0
    position = 0
    apres = debut
    for ligne in texte.splitlines(True):
        commence, position = position, position + len(ligne)
        if position > fin or taille == place:
            break
        if (commence < debut or ligne in vues or len(ligne) > place - taille or not ERREUR.search(ligne)
                or CODE.search(ligne)):
            continue
        affichee = ligne if ligne.endswith("\n") else ligne + "\n"
        if taille + len(affichee) > place:
            continue
        vues.add(ligne)
        gardees.append(affichee)
        taille += len(affichee)
        apres = position
    return gardees, apres


def tronque(texte: str, maximum: int = MAX_SORTIE, indice: str = "", premiere_ligne: int = 1) -> str:
    """Quand `texte` dépasse `maximum` caractères : garde son début, ses lignes d'erreur (Traceback, error, FAIL,
    panicked, assert) en priorité si `texte` dit un échec (ECHEC), puis sa fin, la plus longue possible ; sans échec
    ni erreur au milieu, début et fin à parts égales. Les numéros de ligne de la marque partent de `premiere_ligne` (morceau d'une sortie plus longue)."""
    if len(texte) <= maximum:
        return texte
    indice_erreurs = f"{indice}; distinct error lines kept"
    decalage = premiere_ligne - 1
    pire = (texte.count("\n") + premiere_ligne,) * 2  # numéros de ligne les plus longs : place de la marque au plus juste
    place = max(maximum - len(marqueur(len(texte), indice_erreurs, pire)) - len(FIN_ERREURS), 2)
    tete = int(place * PART_DEBUT)
    queue_min = place - tete - int(place * PART_ERREURS)
    erreurs, apres = erreurs_du_milieu(texte, tete, len(texte) - queue_min, place - tete - queue_min) \
        if ECHEC.search(texte) else ([], tete)
    if not erreurs:
        garde = max(maximum - len(marqueur(len(texte), indice, pire)), 2)
        debut = garde // 2
        fin = garde - debut
        lignes = (ligne_de(texte, debut) + decalage, ligne_de(texte, len(texte) - fin) + decalage)
        return texte[:debut] + marqueur(len(texte) - debut - fin, indice, lignes) + texte[-fin:]
    # La fin prend toute la place laissée par les erreurs, sans revenir sur la dernière ligne gardée.
    gardees = sum(map(len, erreurs))
    queue = min(place - tete - gardees, len(texte) - apres)
    retires = len(texte) - tete - queue - gardees
    lignes = (ligne_de(texte, tete) + decalage, ligne_de(texte, len(texte) - queue) + decalage)
    return (texte[:tete] + marqueur(retires, indice_erreurs, lignes) + "".join(erreurs) + FIN_ERREURS
            + texte[len(texte) - queue:])


def resume_traceback(tb: str, lignes: int = TRACEBACK_LIGNES) -> str:
    """Les `lignes` dernières lignes d'un traceback : l'erreur et ses appels les plus proches."""
    toutes = tb.rstrip("\n").splitlines()
    if len(toutes) <= lignes:
        return "\n".join(toutes)
    return "\n".join([f"[… {len(toutes) - lignes} lines …]"] + toutes[-lignes:])


class Capture:
    """Flux texte borné : garde le début et la fin, compte ce qui tombe entre les deux.

    Remplace sys.stdout et sys.stderr du noyau : un `print` de 50 Mo ne doit pas
    remplir la mémoire avant d'être coupé.
    """

    def __init__(self, limite: int) -> None:
        self.moitie = max(limite // 2, 1)
        self.debut: List[str] = []
        self.taille_debut = 0
        self.fin = ""
        self.retires = 0
        # Écritures reçues : l'aperçu (`worker.Apercu`) ne renvoie la sortie que si elle a changé.
        self.ecrits = 0

    def write(self, texte: str) -> int:
        n = len(texte)
        self.ecrits += 1
        place = self.moitie - self.taille_debut
        if place > 0:
            self.debut.append(texte[:place])
            self.taille_debut += min(place, n)
            texte = texte[place:]
        if texte:
            self.fin += texte
            if len(self.fin) > self.moitie:
                self.retires += len(self.fin) - self.moitie
                self.fin = self.fin[-self.moitie:]
        return n

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return False

    def valeur(self) -> str:
        debut = "".join(self.debut)
        if self.retires:
            return debut + marqueur(self.retires) + self.fin
        return debut + self.fin
