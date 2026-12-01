"""Serveurs MCP de l'hôte appelables depuis une cellule : l'espace `mcp` du noyau (contrat v1 d'Open Codex).

Demande d'Open Codex (audit du 30/11/2026) : le Pilote faisait 188 tours d'un seul appel MCP de lecture et 29 d'un
ToolSearch seul ; regroupées dans une cellule, ces lectures épargnent ~90 allers-retours par jour.

`OC_KERNEL_MCP`, posée par l'hôte dans l'environnement du CLI, héritée par le serveur `outils` et le noyau :
`{"v": 1, "servers": {"<nom>": {"command": "...", "args": [...], "env": {...}, "tools": ["..."]}}}`.
Transport MCP stdio (JSON-RPC, un message par ligne). Un serveur démarre à sa première utilisation (environnement du
noyau plus son `env`), reste vivant le temps du noyau (même groupe de processus : arrêté avec lui) et redémarre s'il
est mort ; `initialize` puis `notifications/initialized`, `tools/list` gardé en cache. Délai par appel : `DELAI_S`.
Seuls les outils de `tools` sont listés et appelables ; l'hôte refuse de son côté les gestes qui engagent venant du
noyau (`OC_MCP_CALLER=kernel`).

Dans le noyau (`worker.py`) : `mcp.<outil>(**arguments)` rend le texte de l'outil (blocs `text` joints par des sauts
de ligne, une image devient `[image]`) ; une erreur (`isError`, erreur JSON-RPC, serveur mort, délai) lève
`McpError`. `mcp.call(serveur, outil, **arguments)` ; un outil présent dans deux serveurs ne s'appelle que par lui.
`mcp.help()` : une ligne par outil, groupées par serveur. Sans variable ou JSON invalide, `mcp.help()` le dit, sans
exception au chargement. L'interface d'Alfie lit les motifs `mcp.<outil>(` et `mcp.call("<serveur>", "<outil>"` dans
le code des appels : ces noms ne changent pas. Le serveur `outils` ajoute `resume` à la description de `agir`.

Bibliothèque standard seulement, Python 3.9+.
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import weakref
from collections import deque
from dataclasses import dataclass, field
from typing import IO, Any, Callable, Deque, Dict, List, Mapping, NamedTuple, Optional, Tuple

VARIABLE = "OC_KERNEL_MCP"
CONTRAT = 1
PROTOCOLE = "2025-06-18"
DELAI_S = 120.0
ARRET_S = 2.0
FIN_S = 0.5  # attente du code de sortie d'un serveur dont la sortie est close
ERREURS_GARDEES = 20  # dernières lignes d'erreur d'un serveur, citées quand il meurt
PHRASE_MAX = 120
PLACE = "__room__"  # textes lus affichés sans compter dans la limite de la cellule (`kernel/output.py`)
AUCUN = "No MCP server is connected ({})."
ENTETE = ("Host MCP tools are callable in a cell through `mcp` (no ToolSearch): mcp.<tool>(**args) returns its text, "
          "errors raise McpError, mcp.help() lists them. Group reads in one agir call; actions with effects stay "
          "direct MCP tools.")
log = logging.getLogger("tokfit.kernel")


class McpError(Exception):
    """Erreur d'un outil MCP de l'hôte : `isError`, erreur JSON-RPC, serveur mort ou muet, outil refusé."""


class OutilAbsent(McpError, AttributeError):
    """`mcp.<nom>` d'un outil qu'aucun serveur ne déclare : aussi AttributeError (`hasattr` reste faux)."""


class Entree(NamedTuple):
    command: str
    args: Tuple[str, ...]
    env: Dict[str, str]
    tools: Tuple[str, ...]


def lire_config(env: Mapping[str, str]) -> Tuple[Dict[str, Entree], str]:
    """Les serveurs déclarés par `OC_KERNEL_MCP`, et la raison s'il n'y en a aucun ; jamais d'exception."""
    brut = env.get(VARIABLE, "").strip()
    if not brut:
        return {}, f"{VARIABLE} is not set"
    try:
        valeur = json.loads(brut)
    except ValueError:
        log.warning("%s illisible : aucun serveur MCP", VARIABLE)
        return {}, f"{VARIABLE} is not valid JSON"
    serveurs = valeur.get("servers") if isinstance(valeur, dict) and valeur.get("v") == CONTRAT else None
    if not isinstance(serveurs, dict):
        log.warning("%s : contrat v%s attendu", VARIABLE, CONTRAT)
        return {}, f"{VARIABLE} is not a v{CONTRAT} contract"
    entrees: Dict[str, Entree] = {}
    for nom, brute in serveurs.items():
        if not (isinstance(brute, dict) and isinstance(brute.get("command"), str) and brute["command"]):
            log.warning("%s : serveur %r sans commande, ignoré", VARIABLE, nom)
            continue
        args, variables, outils = brute.get("args", []), brute.get("env", {}), brute.get("tools", [])
        entrees[str(nom)] = Entree(
            brute["command"],
            tuple(str(a) for a in args) if isinstance(args, list) else (),
            {str(k): str(v) for k, v in variables.items()} if isinstance(variables, dict) else {},
            tuple(o for o in outils if isinstance(o, str)) if isinstance(outils, list) else ())
    return entrees, "" if entrees else f"{VARIABLE} declares no usable server"


def texte_du_resultat(resultat: Any) -> str:
    """Le texte d'un résultat `tools/call` : blocs `text` joints par des sauts de ligne, `[image]` pour une image."""
    contenu = resultat.get("content") if isinstance(resultat, dict) else None
    morceaux: List[str] = []
    for bloc in contenu if isinstance(contenu, list) else []:
        genre = bloc.get("type") if isinstance(bloc, dict) else None
        if genre == "text":
            morceaux.append(str(bloc.get("text", "")))
        elif genre == "resource" and isinstance(bloc.get("resource"), dict) and "text" in bloc["resource"]:
            morceaux.append(str(bloc["resource"]["text"]))
        else:
            morceaux.append(f"[{genre or 'content'}]")
    if not morceaux and isinstance(resultat, dict) and "structuredContent" in resultat:
        return json.dumps(resultat["structuredContent"], ensure_ascii=False)
    return "\n".join(morceaux)


def premiere_phrase(description: object) -> str:
    texte = " ".join(str(description or "").split())
    phrase = re.split(r"(?<=[.!?])\s", texte, maxsplit=1)[0]
    return phrase if len(phrase) <= PHRASE_MAX else phrase[:PHRASE_MAX - 1] + "…"


def parametres(schema: object) -> List[str]:
    """Les paramètres d'un `inputSchema` : les requis d'abord, dans l'ordre de `required`, puis les autres."""
    proprietes = schema.get("properties") if isinstance(schema, dict) else None
    noms = [str(n) for n in proprietes] if isinstance(proprietes, dict) else []
    requis = schema.get("required") if isinstance(schema, dict) else None
    requis = [str(n) for n in requis if n in noms] if isinstance(requis, list) else []
    return requis + [n for n in noms if n not in requis]


def signature(schema: object) -> str:
    requis = schema.get("required") if isinstance(schema, dict) else None
    requis = requis if isinstance(requis, list) else []
    return ", ".join(n if n in requis else f"{n}=..." for n in parametres(schema))


def fermer(flux: Optional[IO[bytes]]) -> None:
    try:
        if flux is not None:
            flux.close()
    except OSError:
        pass  # déjà fermé, ou tube cassé par un processus parti


@dataclass
class Attente:
    evenement: threading.Event = field(default_factory=threading.Event)
    message: Optional[Dict[str, Any]] = None


class Session:
    """Un processus serveur et ses requêtes en attente ; sa mort réveille toutes ses attentes."""

    def __init__(self, nom: str, processus: "subprocess.Popen[bytes]") -> None:
        self.nom = nom
        self.processus = processus
        self.attentes: Dict[int, Attente] = {}
        self.verrou = threading.Lock()
        self.suivant = 0
        self.erreurs: Deque[str] = deque(maxlen=ERREURS_GARDEES)
        self.finie = False
        for cible, flux in ((self.lire, processus.stdout), (self.lire_erreurs, processus.stderr)):
            threading.Thread(target=cible, args=(flux,), name=f"mcp-{nom}", daemon=True).start()

    def vivante(self) -> bool:
        return not self.finie and self.processus.poll() is None

    def ecrire(self, message: Dict[str, Any]) -> None:
        entree = self.processus.stdin
        if entree is None:
            raise McpError(f"{self.nom}: server has no input")
        try:
            entree.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
            entree.flush()
        except (OSError, ValueError) as erreur:
            raise McpError(f"{self.nom}: server stopped ({self.motif() or type(erreur).__name__})") from None

    def requete(self, methode: str, params: Dict[str, Any], delai_s: float) -> Any:
        attente = Attente()
        with self.verrou:
            self.suivant += 1
            ident = self.suivant
            self.attentes[ident] = attente
            try:
                self.ecrire({"jsonrpc": "2.0", "id": ident, "method": methode, "params": params})
            except McpError:
                self.attentes.pop(ident, None)
                raise
        try:
            if not attente.evenement.wait(delai_s):
                raise McpError(f"{self.nom}: no answer to {methode} after {delai_s:g} s")
        finally:
            with self.verrou:
                self.attentes.pop(ident, None)
        message = attente.message
        if message is None:
            raise McpError(f"{self.nom}: server stopped ({self.motif() or 'no reason given'})")
        erreur = message.get("error")
        if erreur is not None:
            texte = erreur.get("message") if isinstance(erreur, dict) else erreur
            raise McpError(f"{self.nom}: {methode} failed: {texte}")
        return message.get("result")

    def motif(self) -> str:
        """Pourquoi le serveur s'est arrêté : code de sortie (attendu un instant après la fin de sa sortie) et
        dernière ligne d'erreur."""
        try:
            code: Optional[int] = self.processus.wait(FIN_S) if self.finie else self.processus.poll()
        except subprocess.TimeoutExpired:
            code = None
        derniere = self.erreurs[-1] if self.erreurs else ""
        return "; ".join(p for p in (f"exit code {code}" if code is not None else "", derniere) if p)

    def lire(self, flux: Optional[IO[bytes]]) -> None:
        try:
            for ligne in flux if flux is not None else []:
                try:
                    message = json.loads(ligne.decode("utf-8", "replace"))
                except ValueError:
                    continue  # un serveur qui écrit autre chose sur stdout : ligne laissée
                if isinstance(message, dict):
                    self.recevoir(message)
        except (OSError, ValueError):
            pass  # flux fermé : la fin ci-dessous réveille les attentes
        finally:
            fermer(flux)
            with self.verrou:
                self.finie = True
                attentes = list(self.attentes.values())
            for attente in attentes:
                attente.evenement.set()

    def recevoir(self, message: Dict[str, Any]) -> None:
        if "method" in message:
            if "id" in message:  # requête du serveur : ping seul pris en charge
                reponse: Dict[str, Any] = ({"result": {}} if message["method"] == "ping" else
                                           {"error": {"code": -32601, "message": "method not supported"}})
                try:
                    with self.verrou:
                        self.ecrire({"jsonrpc": "2.0", "id": message["id"], **reponse})
                except McpError:
                    pass  # serveur parti : sa fin réveille les attentes
            return
        ident = message.get("id")
        with self.verrou:
            attente = self.attentes.get(ident) if isinstance(ident, int) else None
        if attente is not None:
            attente.message = message
            attente.evenement.set()

    def lire_erreurs(self, flux: Optional[IO[bytes]]) -> None:
        try:
            for ligne in flux if flux is not None else []:
                texte = ligne.decode("utf-8", "replace").strip()
                if texte:
                    self.erreurs.append(texte[:500])
        except (OSError, ValueError):
            pass  # flux fermé avec le processus
        finally:
            fermer(flux)

    def arreter(self) -> None:
        fermer(self.processus.stdin)
        try:
            self.processus.wait(ARRET_S)
        except subprocess.TimeoutExpired:
            self.processus.kill()


class Connexion:
    """Un serveur déclaré : démarré à la première utilisation, redémarré s'il est mort ; sa liste d'outils en cache."""

    def __init__(self, nom: str, entree: Entree, environ: Mapping[str, str]) -> None:
        self.nom = nom
        self.entree = entree
        self.environ = environ
        self.session: Optional[Session] = None
        self.verrou = threading.RLock()
        self.liste: Optional[List[Dict[str, Any]]] = None

    def ouverte(self, delai_s: float) -> Session:
        with self.verrou:
            if self.session is not None and self.session.vivante():
                return self.session
            if self.session is not None:
                self.session.arreter()
            env = {**self.environ, **self.entree.env}
            commande = shutil.which(self.entree.command, path=env.get("PATH")) or self.entree.command
            options: Dict[str, Any] = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}
            try:
                processus = subprocess.Popen([commande, *self.entree.args], stdin=subprocess.PIPE,
                                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, **options)
            except OSError as erreur:
                raise McpError(f"{self.nom}: cannot start {self.entree.command} ({erreur})") from None
            session = Session(self.nom, processus)
            try:
                session.requete("initialize", {"protocolVersion": PROTOCOLE, "capabilities": {},
                                               "clientInfo": {"name": "tokfit-kernel", "version": "1"}}, delai_s)
                with session.verrou:
                    session.ecrire({"jsonrpc": "2.0", "method": "notifications/initialized"})
            except McpError:
                session.arreter()
                raise
            self.session = session
            return session

    def outils(self, delai_s: float = DELAI_S) -> List[Dict[str, Any]]:
        """Les outils autorisés que le serveur décrit (`tools/list`, pages suivies), gardés en cache."""
        with self.verrou:
            if self.liste is None:
                session, tous, curseur = self.ouverte(delai_s), [], None
                while True:
                    page = session.requete("tools/list", {"cursor": curseur} if curseur else {}, delai_s)
                    page = page if isinstance(page, dict) else {}
                    tous += [o for o in page.get("tools", []) if isinstance(o, dict)]
                    curseur = page.get("nextCursor")
                    if not isinstance(curseur, str) or not curseur:
                        break
                self.liste = [o for o in tous if o.get("name") in self.entree.tools]
            return self.liste

    def appeler(self, outil: str, arguments: Dict[str, Any], delai_s: float = DELAI_S) -> str:
        resultat = self.ouverte(delai_s).requete("tools/call", {"name": outil, "arguments": arguments}, delai_s)
        texte = texte_du_resultat(resultat)
        if isinstance(resultat, dict) and resultat.get("isError"):
            raise McpError(f"{self.nom}.{outil}: {texte or 'error'}")
        return texte

    def arreter(self) -> None:
        with self.verrou:
            if self.session is not None:
                self.session.arreter()
                self.session = None


class Espace:
    """L'espace `mcp` d'une cellule."""

    McpError = McpError

    def __init__(self, environ: Optional[Mapping[str, str]] = None, cellule: Optional[Dict[str, Any]] = None,
                 delai_s: float = DELAI_S) -> None:
        self._environ = os.environ if environ is None else environ
        entrees, self._absence = lire_config(self._environ)
        self._connexions = {nom: Connexion(nom, entree, self._environ) for nom, entree in entrees.items()}
        self._cellule = cellule
        self._delai_s = delai_s
        atexit.register(_arreter_tout, weakref.ref(self))

    def _serveurs_de(self, outil: str) -> List[str]:
        return [nom for nom, connexion in self._connexions.items() if outil in connexion.entree.tools]

    def __getattr__(self, outil: str) -> Callable[..., str]:
        if outil.startswith("_"):
            raise AttributeError(outil)
        serveurs = self._serveurs_de(outil)
        if not serveurs:
            raise OutilAbsent(f"mcp.{outil}: no such MCP tool; mcp.help() lists the available ones")

        def appel(*args: Any, **arguments: Any) -> str:
            if len(serveurs) > 1:
                exemples = ", ".join(f'mcp.call("{s}", "{outil}", ...)' for s in serveurs)
                raise McpError(f"mcp.{outil} exists in several servers: use {exemples}")
            return self.call(serveurs[0], outil, *args, **arguments)
        appel.__name__ = outil
        return appel

    def __dir__(self) -> List[str]:
        return sorted({"call", "help", "McpError"} | {o for c in self._connexions.values() for o in c.entree.tools})

    def __repr__(self) -> str:
        if not self._connexions:
            return f"<mcp: {AUCUN.format(self._absence)}>"
        return f"<mcp: servers {', '.join(self._connexions)}; mcp.help() lists their tools>"

    def call(self, serveur: str, outil: str, *args: Any, **arguments: Any) -> str:
        """Appelle `outil` du serveur `serveur` : texte rendu, McpError en cas d'erreur."""
        connexion = self._connexions.get(serveur)
        if connexion is None:
            raise McpError(f"no MCP server {serveur!r}" + (f"; servers: {', '.join(self._connexions)}"
                                                           if self._connexions else f": {AUCUN.format(self._absence)}"))
        if outil not in connexion.entree.tools:
            raise McpError(f"{serveur}.{outil} is not available from the kernel; mcp.help() lists the available tools")
        if args:
            schema = next((o.get("inputSchema") for o in connexion.outils(self._delai_s) if o.get("name") == outil), None)
            noms = parametres(schema)
            if len(args) > len(noms):
                raise TypeError(f"{outil}() takes at most {len(noms)} positional arguments ({', '.join(noms)})")
            for nom, valeur in zip(noms, args):
                if nom in arguments:
                    raise TypeError(f"{outil}() got multiple values for argument {nom!r}")
                arguments[nom] = valeur
        texte = connexion.appeler(outil, arguments, self._delai_s)
        if self._cellule is not None:
            self._cellule.setdefault(PLACE, []).append(texte)
        return texte

    def lignes(self) -> List[str]:
        """Une ligne par outil, groupées par serveur ; un serveur injoignable donne ses noms d'outils et la raison."""
        if not self._connexions:
            return [AUCUN.format(self._absence)]
        lignes: List[str] = []
        for nom, connexion in self._connexions.items():
            lignes.append(f"{nom}:")
            try:
                decrits = {str(o["name"]): o for o in connexion.outils(self._delai_s)}
            except McpError as erreur:
                lignes.append(f"  (unavailable: {erreur})")
                decrits = {}
            for outil in connexion.entree.tools:
                decrit = decrits.get(outil, {})
                params = signature(decrit.get("inputSchema"))
                if len(self._serveurs_de(outil)) > 1:
                    appel = f'mcp.call("{nom}", "{outil}"' + (f", {params})" if params else ")")
                else:
                    appel = f"mcp.{outil}({params})" if decrit else f"mcp.{outil}(...)"
                phrase = premiere_phrase(decrit.get("description"))
                lignes.append(f"  {appel}" + (f" — {phrase}" if phrase else ""))
        return lignes

    def help(self) -> str:
        """Les outils MCP appelables, une ligne par outil, groupées par serveur."""
        return "\n".join(self.lignes())

    def _arreter(self) -> None:
        for connexion in self._connexions.values():
            connexion.arreter()


def _arreter_tout(reference: "weakref.ref[Espace]") -> None:
    espace = reference()
    if espace is not None:
        espace._arreter()


def resume(environ: Mapping[str, str], delai_s: float) -> str:
    """Texte ajouté à la description de `agir` quand des serveurs sont déclarés (vide sinon) : l'en-tête et une ligne
    par outil. Les serveurs sont lancés le temps de lire leurs outils, puis arrêtés."""
    espace = Espace(environ, delai_s=delai_s)
    if not espace._connexions:
        return ""
    try:
        return ENTETE + "\n" + espace.help()
    finally:
        espace._arreter()


def resume_sans_serveur(environ: Mapping[str, str]) -> str:
    """Le résumé sans lancer de serveur (noms seulement), quand la lecture des outils n'a pas fini à temps."""
    entrees, _ = lire_config(environ)
    if not entrees:
        return ""
    lignes = [ENTETE]
    for nom, entree in entrees.items():
        lignes.append(f"{nom}:")
        lignes += [f'  mcp.call("{nom}", "{o}", ...)' if sum(o in e.tools for e in entrees.values()) > 1
                   else f"  mcp.{o}(...)" for o in entree.tools]
    return "\n".join(lignes)


class Resume:
    """Résumé pour la description de `agir`, lu dans un fil au démarrage du serveur `outils`."""

    def __init__(self, environ: Mapping[str, str]) -> None:
        self.environ = dict(environ)
        self.texte_lu: Optional[str] = None
        self.fini = threading.Event()
        if not lire_config(self.environ)[0]:
            self.texte_lu = ""
            self.fini.set()

    def demarrer(self, delai_s: float) -> None:
        if self.fini.is_set():
            return
        threading.Thread(target=self.lire, args=(delai_s,), name="mcp-resume", daemon=True).start()

    def lire(self, delai_s: float) -> None:
        try:
            self.texte_lu = resume(self.environ, delai_s)
        finally:
            self.fini.set()

    def attendre(self, delai_s: float) -> None:
        self.fini.wait(max(0.0, delai_s))

    def texte(self) -> str:
        return self.texte_lu if self.fini.is_set() and self.texte_lu is not None else resume_sans_serveur(self.environ)
