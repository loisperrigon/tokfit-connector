#!/usr/bin/env python3
"""Lanceur Codex CLI du service (tokfit) : `tokfit codex …`.

Au lancement d'une conversation neuve dont le premier message est donné en
ligne de commande (`tokfit codex "…"`, `tokfit codex exec "…"`), il
demande au service le modèle et la réflexion, puis lance `codex` avec
`-m <modèle> -c model_reasoning_effort="<effort>"`. Chez Codex, changer de
modèle en cours de fil réécrit le cache : seul le lancement est gratuit, donc
rien n'est demandé à la reprise (`resume`, `fork`), sans message, ou quand
l'utilisateur fixe lui-même le réglage (`-m`, `-c model=…`, `-p`). Toute
erreur, lenteur (6 s) ou clé refusée lance `codex` tel quel, sans rien
afficher ; une décision aboutie s'affiche : « tokfit : <modèle> · <effort> ».

Pour toute conversation menée par le lancement (neuve, reprise, fork), le
service dit aussi à partir de quelle taille de contexte la compaction paie
(/v1/compact-limit, même règle au coût que pour Claude Code) : le lanceur la
pose par `-c model_auto_compact_token_limit=<tokens>`, sauf si l'utilisateur
l'a fixée lui-même (ligne de commande ou config.toml).

Seuls le message de l'utilisateur et des faits partent vers /v1/route.
Avec TOKFIT_SUBAGENT_PROMPTS=1, la consigne d'un sous-agent sans historique
peut aussi partir vers le décideur du service, sans enregistrement ; les autres réponses OpenAI
restent privées. À la fin, un processus détaché relève les
compteurs de tokens dans les fichiers de session de Codex
(`$CODEX_HOME/sessions/…/rollout-*.jsonl`, événements `token_count`) et les
envoie à /v1/usage par lots ; une étape ne porte que des nombres et des
identifiants, et son `step_id` est stable (session, rang de l'événement) : un
renvoi n'est compté qu'une fois. Le format de ces fichiers n'est pas une
interface stable de Codex : un format inconnu ne fait perdre que des compteurs.

`tokfit handoff <étapes> <décidé> <contrôle> <goût>` (lancé par le modèle de Codex par son shell, comme le dit la
description de l'agent `tokfit_executor` qu'installe `connector/install.sh codex`) : relit la session en
cours (modèle, taille du prompt, ancienneté) et demande au service (/v1/handoff) qui doit faire le travail.

Clé et adresse : `~/.config/tokfit/config.json` (`{"url", "key"}`, écrit
par `connector/install.sh codex`, le même que pour Claude Code), ou le fichier
de `TOKFIT_CONFIG`. Sans clé dans ce fichier (essai sans inscription), le
lancement demande une clé anonyme au service (`POST /v1/keys/anonymous`, sans
identité) et la range à côté, dans `anonymous.json` (droits 600, liée à
l'adresse du service) ; un échec n'est retenté qu'après ANONYMOUS_RETRY_S. Fin
d'essai : le message du service (`notice` d'une réponse 402) est écrit tel quel
sur la sortie d'erreur. Python 3.9+, bibliothèque standard seule.
"""
from __future__ import annotations

from contextlib import closing
import datetime
import functools
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import shlex
import signal
import sqlite3
import subprocess
import tempfile
import sys
import threading
import time
from typing import Dict, Iterable, List, NamedTuple, Optional, Tuple
import urllib.error
import urllib.request

# Nom du connecteur, comme NAME du plugin Claude Code (nom de production dans la copie publique).
NAME = "tokfit"
# L’adresse officielle est posée par publish.py dans la copie publique.
DEFAULT_URL = "https://api.tokfit.fr"
# Attente maximale d'une décision (TIMEOUT_MS du plugin, ROUTE_MOD_TIMEOUT_S du service).
TIMEOUT_S = 6.0
USAGE_TIMEOUT_S = 10.0
# Clé anonyme : attente maximale au lancement, délai avant de redemander après un échec, fichier.
ANONYMOUS_TIMEOUT_S = 5.0
ANONYMOUS_RETRY_S = 600
ANONYMOUS_FILE = "anonymous.json"
# Attente maximale du seuil de compaction : le lancement ne doit pas traîner.
LIMIT_TIMEOUT_S = 2.0
COMPACT_KEY = "model_auto_compact_token_limit"
# Conversations menées par un lancement : compteurs remontés, seuil de compaction posé.
CONVERSATIONS = ("interactive", "exec", "resume", "fork", "exec resume")
# Lot maximal accepté par le service (USAGE_BATCH_MAX de service/usage.py).
BATCH_MAX = 50
# Dernier argument de `_usage` quand l'utilisateur a fixé le modèle au lancement (-m, -p, -c model=…).
PINNED = "pinned"
# Paliers des compteurs ; ultra n'est jamais choisi automatiquement.
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
HEAD, TAIL = 3000, 1000
KEY = re.compile(r"ek_[A-Za-z0-9_-]{20,200}")
ADDRESS = re.compile(r"(https://[^\s/?#@]+|http://(127\.0\.0\.1|localhost)(:\d{1,5})?)(/[^\s?#]*)?")
# Modèle que le service peut rendre pour Codex (gpt-6-luna, gpt-6.1-terra…).
MODEL_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,60}")
SESSION_ID = re.compile(r"[A-Za-z0-9-]{1,64}")

# Options de Codex suivies d'une valeur (codex --help, codex exec --help, 0.177.4).
VALUED = {"-c", "--config", "--enable", "--disable", "--remote", "--remote-auth-token-env", "--env", "-i", "--image", "-m",
          "--model", "--local-provider", "-p", "--profile", "-s", "--sandbox", "-C", "--cd", "--add-dir", "-a",
          "--ask-for-approval", "--thread-source", "--cyber-access-program", "--output-schema", "--color", "-o",
          "--output-last-message"}
SUBCOMMANDS = {"agents", "exec", "e", "review", "login", "logout", "mcp", "plugin", "app-server", "remote-control", "app",
               "completion", "update", "doctor", "sandbox", "debug", "apply", "a", "resume", "queue", "archive", "delete",
               "migrate-rollouts", "migrate-nfs-db", "unarchive", "fork", "cloud", "exec-server", "features", "help"}

Json = Dict[str, object]
Step = Dict[str, object]
Link = Tuple[str, str]
Reply = Optional[Tuple[int, str]]


class Launch(NamedTuple):
    """Ce que dit la ligne de commande : mode, premier message, choix de l'utilisateur."""

    # interactive, exec, ou la sous-commande (resume, fork, exec resume…).
    mode: str
    prompt: Optional[str]
    keep_model: bool
    keep_effort: bool
    images: bool
    # Où insérer -m / -c : en tête, ou juste après `exec`.
    insert_at: int
    cwd: Optional[str]
    # L'utilisateur fixe lui-même le seuil de compaction (-c model_auto_compact_token_limit=…).
    keep_compact: bool = False


def parse(args: List[str]) -> Launch:
    mode, prompt, insert_at, cwd = "interactive", None, 0, None
    keep_model = keep_effort = keep_compact = images = local = False
    index, literal, positionals = 0, False, 0
    while index < len(args):
        arg = args[index]
        if literal or not arg.startswith("-") or arg == "-":
            positionals += 1
            if positionals == 1 and not literal and arg in SUBCOMMANDS:
                mode = "exec" if arg in ("exec", "e") else arg
                insert_at = index + 1
            elif positionals == 2 and mode == "exec" and arg in ("resume", "review"):
                mode = f"exec {arg}"
            elif prompt is None:
                prompt = arg
            index += 1
            continue
        if arg == "--":
            literal = True
            index += 1
            continue
        name, has_value, value = arg.partition("=")
        if not has_value and name in VALUED:
            value = args[index + 1] if index + 1 < len(args) else ""
            index += 1
        index += 1
        if name in ("-m", "--model"):
            keep_model = True
        elif name in ("-p", "--profile"):
            keep_model = keep_effort = True
        elif name in ("-c", "--config"):
            key = value.split("=", 1)[0].strip()
            keep_model = keep_model or key == "model"
            keep_effort = keep_effort or key == "model_reasoning_effort"
            keep_compact = keep_compact or key == COMPACT_KEY
        elif name in ("-i", "--image"):
            images = True
        elif name in ("-C", "--cd"):
            cwd = value
        elif name in ("--oss", "--local-provider"):
            local = True
    routable = mode in ("interactive", "exec") and not local and prompt not in (None, "", "-")
    return Launch(mode, prompt if routable else None, keep_model, keep_effort, images, insert_at, cwd, keep_compact)


def codex_setting(text: str, profile_name: str = "") -> Tuple[str, str]:
    """(modèle, effort) de `config.toml` : clés de tête, ou celles du profil choisi (en tête ou par -p)."""
    sections: Dict[str, Dict[str, str]] = {"": {}}
    current = ""
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        header = re.fullmatch(r"\[([^\]]+)\]", line)
        if header:
            current = header.group(1).strip()
            sections.setdefault(current, {})
            continue
        found = re.fullmatch(r'([A-Za-z_]+)\s*=\s*"([^"]*)"', line)
        if found:
            sections[current][found.group(1)] = found.group(2)
    top = sections[""]
    chosen = profile_name or top.get("profile", "")
    profile = sections.get(f"profiles.{chosen}", {}) if chosen else {}
    pick = {**top, **profile}
    return pick.get("model", ""), pick.get("model_reasoning_effort", "")


def user_setting(args: List[str], config: str, setting_key: str) -> str:
    """Effective native model/effort: command-line override, selected profile, then config."""
    explicit, profile_name, index = "", "", 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            break
        name, has_value, value = arg.partition("=")
        if arg.startswith("-") and not has_value and name in VALUED:
            value = args[index + 1] if index + 1 < len(args) else ""
            index += 1
        index += 1
        if name in ("-m", "--model") and setting_key == "model":
            explicit = value
        elif name in ("-c", "--config"):
            key, _, setting = value.partition("=")
            if key.strip() == setting_key:
                explicit = setting.strip().strip('"')
        elif name in ("-p", "--profile"):
            profile_name = value
    return explicit or codex_setting(config, profile_name)[0 if setting_key == "model" else 1]


def user_model(args: List[str], config: str) -> str:
    """Baseline model before routing; also used for API-equivalent savings."""
    return user_setting(args, config, "model")


def codex_home(env: Dict[str, str]) -> Path:
    return Path(env.get("CODEX_HOME") or Path(env.get("HOME", "~")).expanduser() / ".codex")


def link(env: Dict[str, str], ask: bool = False, *, default_config: bool = False) -> Optional[Link]:
    """(adresse, clé) du fichier de configuration, ou la clé anonyme rangée à côté (demandée au service
    avec `ask`) ; None s'il manque ou s'il est douteux."""
    home = env.get("HOME", "") or (str(Path.home()) if default_config else "")
    path = env.get("TOKFIT_CONFIG") or (f"{home}/.config/{NAME}/config.json" if home else "")
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8")) if path else None
    except FileNotFoundError:
        data = {} if default_config and not env.get("TOKFIT_CONFIG") else None
    except (OSError, ValueError):
        # Fichier absent ou illisible : le lanceur reste inerte.
        return None
    if not isinstance(data, dict):
        return None
    url, key = str(data.get("url") or DEFAULT_URL).strip().rstrip("/"), str(data.get("key") or "").strip()
    if not ADDRESS.fullmatch(url):
        return None
    if not key:
        key = anonymous_key(Path(path).with_name(ANONYMOUS_FILE), url, ask) or ""
    return (url, key) if KEY.fullmatch(key) else None


def anonymous_state(file: Path, url: str) -> Tuple[Optional[str], bool]:
    """Retourne la clé de cette adresse, et si une nouvelle demande est possible."""
    try:
        kept = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        kept = None
    kept = kept if isinstance(kept, dict) and kept.get("url") == url else {}
    key = str(kept.get("key") or "")
    failed = kept.get("failed_at")
    return (key if KEY.fullmatch(key) else None,
            not isinstance(failed, (int, float)) or time.time() - failed >= ANONYMOUS_RETRY_S)


def anonymous_key(file: Path, url: str, ask: bool) -> Optional[str]:
    """Une seule émission par installation, même si le lanceur et le MCP démarrent ensemble."""
    key, retry = anonymous_state(file, url)
    if key or not ask or not retry:
        return key
    try:
        file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Un verrou SQLite borné et libéré par l'OS en cas de crash, sur Windows aussi.
        # Aucune donnée, pas même la clé, dans ce fichier de coordination.
        with closing(sqlite3.connect(str(file) + ".lock", timeout=ANONYMOUS_TIMEOUT_S + 1)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            key, retry = anonymous_state(file, url)
            if key or not retry:
                return key
            reply = post((url, ""), "/v1/keys/anonymous", {}, ANONYMOUS_TIMEOUT_S)
            try:
                value = str(json.loads(reply[1]).get("key") or "") if reply and reply[0] == 201 else ""
            except (ValueError, AttributeError):
                value = ""
            entry: Json = {"url": url, "key": value} if KEY.fullmatch(value) else {"url": url, "failed_at": time.time()}
            out = tempfile.NamedTemporaryFile(mode="w", dir=file.parent, delete=False, encoding="utf-8")
            temporary = Path(out.name)
            try:
                with out:
                    json.dump(entry, out)
                os.replace(temporary, file)
            finally:
                temporary.unlink(missing_ok=True)
            return value if KEY.fullmatch(value) else None
    except (OSError, sqlite3.Error):
        # Dossier inutilisable ou attente dépassée : laisser Codex continuer sans compte.
        return None


def show_account(env: Dict[str, str]) -> int:
    """Lien de cet appareil à la demande de la personne, comme la commande du plugin Claude."""
    to = link(env, ask=True)
    reply = post(to, "/v1/dashboard/link", {}, TIMEOUT_S) if to else None
    try:
        message = json.loads(reply[1]).get("text") if reply and reply[0] == 200 else None
    except (ValueError, AttributeError):
        message = None
    if isinstance(message, str) and message.strip():
        print(re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", " ", message).strip())
        return 0
    print(f"{NAME} : lien du tableau de bord indisponible.", file=sys.stderr)
    return 1


def trial_notice(reply: Reply) -> None:
    """Fin d'essai : le message du service (`notice` d'une réponse 402), tel quel, sur la sortie d'erreur."""
    if reply is None or reply[0] != 402:
        return
    try:
        notice = json.loads(reply[1]).get("notice")
    except (ValueError, AttributeError):
        # Réponse illisible : rien à montrer.
        return
    if isinstance(notice, str) and notice.strip():
        print(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", notice).strip()[:2000], file=sys.stderr)


def bounded(text: str, head: int, tail: int) -> str:
    return text if len(text) <= head + tail else text[:head] + " […] " + text[-tail:]


def facts(launch: Launch, model: str, effort: str) -> Json:
    """Le message de l'utilisateur et des faits ; jamais de sortie d'un modèle d'OpenAI."""
    return {
        "surface": "codex", "kind": "main", "message": bounded(launch.prompt or "", HEAD, TAIL),
        "images_attached": launch.images, "previous_exchanges": [], "last_assistant_message": "",
        "conversation_tokens": 0, "rate_limits": [], "model": model,
        **({"effort": effort} if effort in EFFORTS else {}),
        "keep_model": launch.keep_model, "keep_effort": launch.keep_effort,
    }


def catalog_models(raw: object) -> Dict[str, List[str]]:
    """Only native model IDs and efforts; descriptions and other text never leave the client."""
    entries = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        return {}
    models: Dict[str, List[str]] = {}
    ordered = sorted((entry for entry in entries[:100] if isinstance(entry, dict)),
                     key=lambda entry: number(entry.get("priority")) or 10_000)
    for entry in ordered:
        name, levels = entry.get("slug"), entry.get("supported_reasoning_levels")
        if not isinstance(name, str) or not MODEL_ID.fullmatch(name) or not isinstance(levels, list):
            continue
        efforts = [level["effort"] for level in levels if isinstance(level, dict) and level.get("effort") in EFFORTS]
        if efforts:
            models[name] = list(dict.fromkeys(efforts))
    return models


def native_catalog(env: Dict[str, str]) -> Dict[str, List[str]]:
    binary = env.get("TOKFIT_CODEX") or shutil.which("codex", path=env.get("PATH"))
    if binary is None:
        return {}
    try:
        result = subprocess.run([binary, "debug", "models"], env=env, capture_output=True, text=True, timeout=2)
        return catalog_models(json.loads(result.stdout)) if result.returncode == 0 else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        # An unavailable/older catalogue must not delay or break Codex.
        return {}


def subagent_hook(event: Json, env: Dict[str, str]) -> Json:
    """Opt-in only: the generated task is the sole OpenAI text sent to /v1/route.

    Full-context forks and custom agent profiles keep their native settings:
    profile files can override explicit spawn settings after this hook runs.
    Never change the fork mode or add permission/context instructions.
    """
    if env.get("TOKFIT_SUBAGENT_PROMPTS") != "1":
        return {}
    if event.get("hook_event_name") != "PreToolUse" or event.get("tool_name") not in (
            "spawn_agent", "collaborationspawn_agent", "Agent"):
        return {}
    args = event.get("tool_input")
    if not isinstance(args, dict) or args.get("fork_context") is True or args.get("fork_turns") == "all":
        return {}
    if args.get("fork_turns") != "none" and args.get("fork_context") is not False:
        # Codex 0.166 defaults fork_turns to all. Overrides would be rejected.
        return {}
    if args.get("agent_type", "default") != "default":
        return {}
    task = args.get("message")
    model = args.get("model") or event.get("model")
    if not isinstance(task, str) or not task.strip() or not isinstance(model, str) or not MODEL_ID.fullmatch(model):
        return {}
    to = link(env)
    if to is None:
        return {}
    payload: Json = {"surface": "codex", "kind": "subagent", "model": model,
                     "message": bounded(task, HEAD, TAIL), "conversation_tokens": 0,
                     "previous_exchanges": [], "last_assistant_message": "", "cache_cold": True}
    effort = args.get("reasoning_effort")
    if isinstance(effort, str) and effort in EFFORTS:
        payload["effort"] = effort
    session = event.get("session_id")
    if isinstance(session, str) and SESSION_ID.fullmatch(session):
        payload["session_id"] = session
    catalog = native_catalog(env)
    if not catalog:
        return {}
    payload["available_models"] = catalog
    reply = post(to, "/v1/route", payload, TIMEOUT_S)
    choice = decision(reply[1]) if reply is not None and reply[0] == 200 else None
    if choice is None:
        return {}
    selected_model, selected_effort = choice
    target = selected_model or model
    if catalog and (target not in catalog or (selected_effort is not None and selected_effort not in catalog[target])):
        return {}
    updated = dict(args)
    if selected_model is not None:
        updated["model"] = selected_model
    if selected_effort is not None:
        updated["reasoning_effort"] = selected_effort
    if updated == args:
        return {}
    # Codex (0.169) n'applique `updatedInput` qu'avec `permissionDecision: "allow"` : sans décision, le hook est
    # refusé (« updatedInput without permissionDecision:allow ») et « ask » n'est pas pris en charge.
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow", "updatedInput": updated}}


def hook_args(args: List[str], env: Dict[str, str]) -> List[str]:
    """An invocation config layer; Codex merges its hooks with the user's layers.

    Hook trust is left to /hooks. Never add a trust-bypass flag.
    """
    launch = parse(args)
    if env.get("TOKFIT_SUBAGENT_PROMPTS") != "1" or launch.mode not in CONVERSATIONS or link(env) is None:
        return args
    command = shlex.join([sys.executable, os.path.abspath(__file__), "_hook"])
    value = ('hooks.PreToolUse=[{matcher="^(collaboration)?spawn_agent$|^Agent$",hooks=[{type="command",command='
             + json.dumps(command) + ',timeout=9}]}]')
    return args[:launch.insert_at] + ["-c", value] + args[launch.insert_at:]


def decision(text: str) -> Optional[Tuple[Optional[str], Optional[str]]]:
    """(modèle, effort) rendus par le service ; None si la réponse n'est pas une décision valide."""
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    model, effort = parsed.get("model"), parsed.get("effort")
    if model is not None and not (isinstance(model, str) and MODEL_ID.fullmatch(model)):
        return None
    if effort is not None and effort not in EFFORTS:
        return None
    return model, effort


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Redirection refusée : l'en-tête Authorization ne la suit jamais vers une autre adresse."""
    def redirect_request(self, req: urllib.request.Request, fp: object, code: int, msg: str,
                         headers: object, newurl: str) -> None:
        return None


@functools.lru_cache(maxsize=1)
def opener() -> urllib.request.OpenerDirector:
    """Un seul ouvreur par lancement, comme `opener` de runtime/completion.py : un par requête faisait grossir le
    processus d'environ 0,15 Mo à chaque envoi (cycle handlers et contexte TLS, mesuré le 23/12/2026)."""
    return urllib.request.build_opener(NoRedirect())


def post(to: Link, path: str, body: object, timeout: float, shows_notice: bool = False) -> Reply:
    """POST JSON borné dans le temps (total) ; None sur toute erreur réseau ou lenteur. `shows_notice` :
    la réponse peut porter le message de fin d'essai, que l'appelant montre (`trial_notice`)."""
    headers = {"content-type": "application/json", **({"authorization": f"Bearer {to[1]}"} if to[1] else {}),
               **({"x-show-notice": "1"} if shows_notice else {})}
    request = urllib.request.Request(to[0] + path, data=json.dumps(body).encode(), method="POST", headers=headers)
    result: List[Reply] = [None]

    def call() -> None:
        try:
            with opener().open(request, timeout=timeout) as response:
                result[0] = (response.status, response.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as error:
            # Corps gardé (borné) : une réponse 402 porte le message de fin d'essai.
            with error:
                result[0] = (error.code, error.read(65536).decode("utf-8", "replace"))
        except (OSError, ValueError):
            # Injoignable ou réponse cassée : l'appelant garde le réglage.
            result[0] = None

    worker = threading.Thread(target=call, daemon=True)
    worker.start()
    worker.join(timeout)
    return result[0]


def routed(args: List[str], launch: Launch, model: Optional[str], effort: Optional[str]) -> List[str]:
    added = (["-m", model] if model else []) + (["-c", f'model_reasoning_effort="{effort}"'] if effort else [])
    return args[:launch.insert_at] + added + args[launch.insert_at:]


def decide(args: List[str], env: Dict[str, str]) -> List[str]:
    """Arguments de `codex` : avec le réglage du service, ou inchangés sur toute panne."""
    launch = parse(args)
    to = link(env, ask=True)
    if to is None:
        return args
    try:
        config = (codex_home(env) / "config.toml").read_text(encoding="utf-8")
    except OSError:
        config = ""
    out, chosen_model = args, None
    if launch.prompt is not None and not (launch.keep_model and launch.keep_effort):
        effort = user_setting(args, config, "model_reasoning_effort")
        catalog = native_catalog(env)
        model = user_model(args, config) or next(iter(catalog), "")
        payload = facts(launch, model, effort)
        if catalog:
            payload["available_models"] = catalog
        reply = post(to, "/v1/route", payload, TIMEOUT_S, shows_notice=True) if catalog else None
        trial_notice(reply)
        choice = decision(reply[1]) if reply is not None and reply[0] == 200 else None
        if choice is not None and catalog:
            target = model if launch.keep_model else choice[0] or model
            wanted_effort = effort if launch.keep_effort else choice[1] or effort
            if target not in catalog or (wanted_effort is not None and wanted_effort not in catalog[target]):
                choice = None
        if choice is not None:
            chosen_model = None if launch.keep_model else choice[0]
            chosen_effort = None if launch.keep_effort else choice[1]
            shown = " · ".join(part for part in (chosen_model or model, chosen_effort or effort) if part)
            if shown:
                print(f"{NAME} : {shown}", file=sys.stderr)
            out = routed(args, launch, chosen_model, chosen_effort)
    return limited(out, launch, to, config, chosen_model or user_model(args, config))


def compact_limit(text: str) -> Optional[int]:
    try:
        value = json.loads(text).get("compact_at")
    except (ValueError, AttributeError):
        # Réponse illisible : Codex garde son propre seuil.
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) and 10_000 <= value <= 10_000_000 else None


def limited(args: List[str], launch: Launch, to: Link, config: str, model: str) -> List[str]:
    """Seuil de compaction du service, sauf si l'utilisateur a fixé le sien ; inchangé sur toute panne."""
    if launch.mode not in CONVERSATIONS or launch.keep_compact or re.search(rf"(?m)^\s*{COMPACT_KEY}\s*=", config):
        return args
    reply = post(to, "/v1/compact-limit", {"model": model}, LIMIT_TIMEOUT_S)
    limit = compact_limit(reply[1]) if reply is not None and reply[0] == 200 else None
    if limit is None:
        return args
    return args[:launch.insert_at] + ["-c", f"{COMPACT_KEY}={limit}"] + args[launch.insert_at:]


def step_id(session: str, rank: object) -> str:
    return hashlib.sha256(f"codex\n{session}\n{rank}".encode()).hexdigest()[:32]


def number(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def quota(limits: object) -> Optional[float]:
    windows = [limits.get(name) for name in ("primary", "secondary")] if isinstance(limits, dict) else []
    used = [w.get("used_percent") for w in windows if isinstance(w, dict)]
    values = [float(v) for v in used if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return min(100.0, max(0.0, *values)) if values else None


def steps_of(lines: Iterable[str]) -> List[Step]:
    """Une étape par requête au modèle (`token_count` dont le total avance), sans aucun texte."""
    session, model, effort, total = "", "", "", -1
    steps: List[Step] = []
    for rank, line in enumerate(lines):
        try:
            item = json.loads(line)
        except ValueError:
            continue
        payload = item.get("payload") if isinstance(item, dict) else None
        if not isinstance(payload, dict):
            continue
        kind = item.get("type")
        if kind == "session_meta" and isinstance(payload.get("id"), str) and SESSION_ID.fullmatch(payload["id"]):
            session = payload["id"]
        elif kind == "turn_context":
            named, level = payload.get("model"), payload.get("effort")
            model = named if isinstance(named, str) else model
            effort = level if isinstance(level, str) else ""
        elif kind == "event_msg" and payload.get("type") == "token_count" and isinstance(payload.get("info"), dict):
            info = payload["info"]
            grand = number((info.get("total_token_usage") or {}).get("total_tokens"))
            last = info.get("last_token_usage")
            if grand <= total or not isinstance(last, dict) or not session or not MODEL_ID.fullmatch(model):
                continue
            total = grand
            read, write = number(last.get("cached_input_tokens")), number(last.get("cache_write_input_tokens"))
            used = quota(payload.get("rate_limits"))
            ordinal = item.get("ordinal")
            steps.append({
                "step_id": step_id(session, ordinal if isinstance(ordinal, int) else rank), "session_id": session,
                "engine": "codex",
                "model": model, **({"effort": effort} if effort in EFFORTS else {}),
                # Chez OpenAI, input_tokens compte aussi le cache lu et écrit.
                "input": max(0, number(last.get("input_tokens")) - read - write), "cache_read": read,
                "cache_write": write, "output": number(last.get("output_tokens")),
                **({"quota_percent": used} if used is not None else {}),
            })
    return steps


def session_files(home: Path, since: float, cwd: str) -> List[Path]:
    """Fichiers de session écrits depuis `since` pour ce dossier (dossiers du jour du lancement à aujourd'hui)."""
    days = {datetime.date.fromtimestamp(since), datetime.date.today()}
    found = []
    for day in sorted(days):
        folder = home / "sessions" / f"{day:%Y/%m/%d}"
        for path in sorted(folder.glob("rollout-*.jsonl")) if folder.is_dir() else []:
            try:
                if path.stat().st_mtime < since - 1:
                    continue
                with path.open(encoding="utf-8") as stream:
                    first = json.loads(stream.readline() or "{}")
            except (OSError, ValueError):
                continue
            meta = first.get("payload") if isinstance(first, dict) else None
            where = meta.get("cwd") if isinstance(meta, dict) else None
            if isinstance(where, str) and os.path.realpath(where) == os.path.realpath(cwd):
                found.append(path)
    return found


def send_usage(env: Dict[str, str], since: float, cwd: str, reference: str = "", pinned: bool = False) -> None:
    """Relève et envoie les compteurs des sessions de ce lancement ; ne lève jamais. `pinned` :
    l'utilisateur a fixé le modèle au lancement, ses étapes sont hors mesure pour le service."""
    to = link(env)
    if to is None:
        return
    steps: List[Step] = []
    for path in session_files(codex_home(env), since, cwd):
        try:
            steps += steps_of(path.read_text(encoding="utf-8").splitlines())
        except OSError:
            continue
    for step in steps:
        if reference:
            step["reference_model"] = reference
        if pinned:
            step["pinned"] = True
    for start in range(0, len(steps), BATCH_MAX):
        reply = post(to, "/v1/usage", {"steps": steps[start:start + BATCH_MAX]}, USAGE_TIMEOUT_S)
        # Injoignable, lent ou en erreur : le reste est perdu pour ce lancement (sous-compte,
        # jamais double compte) ; un lancement suivant dans la même session le renverra.
        if reply is None or reply[0] == 408 or reply[0] == 429 or reply[0] >= 500:
            return


# Agent d'exécution de Codex (`tokfit_executor`), rangé par `connector/install.sh codex` dans
# $CODEX_HOME/agents/ (seul endroit où Codex lit un agent personnalisé). Sans `model` : le modèle choisi au
# lancement (`spawn_agent`, d'après `tokfit handoff`) s'applique, un modèle dans le fichier passerait devant.
# Applications, plugins, mémoires et consignes des skills retirés : il démarre léger et agit par le shell.
EXECUTOR_FILE = "tokfit-executor.toml"
EXECUTOR_MARK = "# tokfit executor agent"
EXECUTOR_AGENT = EXECUTOR_MARK + '''
name = "tokfit_executor"
description = "Executes one fully decided piece of work (a brief with GOAL, DECIDED, SCOPE, CHECK), then reports. Before delegating, run `tokfit handoff <steps> <decided yes|no> <checkable yes|no> <taste yes|no>` (taste: the result is judged by eye or style, such as visuals, layout, wording or creative choices; that work is never delegated): it says whether to delegate, with which model, and gives the brief format."
developer_instructions = """
You carry out the brief you are given, nothing more. Everything you need is in the brief; when it is not, or the code contradicts it, stop and say so in your report instead of guessing. End with the report the brief asks for.
"""

[features]
apps = false
plugins = false
memories = false

[skills]
include_instructions = false
'''
YES_NO = {"yes": True, "no": False}
HANDOFF_ARGS = "<steps> <decided yes|no> <checkable yes|no> <taste yes|no>"


def install_executor(home: Path) -> str:
    """Range l'agent dans `home/agents` ; un fichier de même nom qui n'est pas le nôtre est laissé tel quel."""
    target = home / "agents" / EXECUTOR_FILE
    try:
        if target.exists() and not target.read_text(encoding="utf-8").startswith(EXECUTOR_MARK):
            return f"{target} existe déjà et n'est pas celui de {NAME} : laissé tel quel."
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(EXECUTOR_AGENT, encoding="utf-8")
    except OSError as error:
        return f"agent d'exécution non installé ({type(error).__name__})."
    return f"agent d'exécution installé : {target}"


def current_session(home: Path, cwd: str, now: float) -> Optional[Json]:
    """Faits de la session Codex la plus récente de ce dossier (celle qui lance la commande) : modèle, taille du
    dernier prompt, tokens relus en cache et ancienneté du dernier appel. Aucun texte."""
    files = session_files(home, now - 86_400, cwd)
    if not files:
        return None
    try:
        path = max(files, key=lambda found: found.stat().st_mtime)
        lines = path.read_text(encoding="utf-8").splitlines()
        idle = max(0, round(now - path.stat().st_mtime))
    except OSError:
        return None
    model, context, cached = "", 0, 0
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        payload = item.get("payload") if isinstance(item, dict) else None
        if not isinstance(payload, dict):
            continue
        if item.get("type") == "turn_context" and isinstance(payload.get("model"), str):
            model = payload["model"]
        elif item.get("type") == "event_msg" and payload.get("type") == "token_count" and isinstance(payload.get("info"), dict):
            last = payload["info"].get("last_token_usage")
            if isinstance(last, dict) and number(last.get("input_tokens")) > 0:
                context, cached = number(last.get("input_tokens")), number(last.get("cached_input_tokens"))
    if not MODEL_ID.fullmatch(model):
        return None
    return {"session_model": model, "context_tokens": context,
            "model_cache": {model: {"idle_s": idle, "tokens": max(context, cached)}}}


def handoff(args: List[str], env: Dict[str, str]) -> int:
    """`tokfit handoff <étapes> <décidé> <contrôle> <goût>` (yes|no) : qui doit faire le travail, d'après le service."""
    if len(args) != 4 or not args[0].isdigit() or any(arg not in YES_NO for arg in args[1:]):
        print(f"usage : {NAME} handoff {HANDOFF_ARGS}", file=sys.stderr)
        return 2
    to = link(env)
    facts = current_session(codex_home(env), os.getcwd(), time.time())
    if to is None or facts is None:
        print("Do it yourself (no service or no Codex session found).")
        return 0
    reply = post(to, "/v1/handoff", {**facts, "surface": "codex", "steps": int(args[0]), "decided": YES_NO[args[1]],
                                     "checkable": YES_NO[args[2]], "taste": YES_NO[args[3]]}, TIMEOUT_S)
    try:
        text = json.loads(reply[1]).get("text") if reply is not None and reply[0] == 200 else None
    except (ValueError, AttributeError):
        text = None
    print(text if isinstance(text, str) else "Do it yourself (the service did not answer).")
    return 0


def run_codex(args: List[str], env: Dict[str, str], *, pinned: bool = False) -> int:
    binary = env.get("TOKFIT_CODEX") or shutil.which("codex", path=env.get("PATH"))
    if not binary:
        print(f"{NAME} : codex introuvable (installe Codex CLI d'abord).", file=sys.stderr)
        return 127
    # Same local mechanisms as a host/ACP launch; old services decline the
    # versioned handshake and leave Codex's native transport unchanged.
    to = link(env)
    base = Path(__file__).parent
    for runtime in (base / "tokfit-codex" / "runtime", base / "runtime", base.parent / "runtime"):
        if (runtime / "relay.py").is_file():
            sys.path.insert(0, str(runtime.parent))
            if not to:
                from runtime.process import codex_output_mode, run_child
                return run_child(binary, args, env, output_mode=codex_output_mode(args))
            from runtime.relay import run
            return run(binary, args, {**env, "ECONOMISEUR_RELAY_URL": to[0], "ECONOMISEUR_RELAY_TOKEN": to[1]}, pinned=pinned)  # publish: keep
    # Ctrl-C va à Codex (même groupe de processus) : le lanceur attend sa fin.
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        return subprocess.call([binary, *args])
    finally:
        signal.signal(signal.SIGINT, previous)


def run_mcp(env: Dict[str, str], *, antigravity: bool = False) -> int:
    """Start one isolated kernel per native MCP connection, using this installation's identity."""
    if antigravity and env.get("OPEN_CODEX_PANE"):
        # Alfie registers its own guarded MCP server for this conversation.
        return 0
    server = Path(__file__).resolve().parent / "tokfit-codex" / "kernel" / "server.py"
    if not server.is_file():
        client = "Antigravity" if antigravity else "Codex"
        print(f"{NAME} : noyau absent ; relance l'installation {client}.", file=sys.stderr)
        return 1
    child = env.copy()
    root = child.get("PLUGIN_ROOT") if antigravity else None
    if root:
        sys.path.insert(0, str(server.parents[1]))
        from kernel.antigravity_ready import OWNER, plugin_enabled
        from runtime.completion import levers_off
        if "kernel" in levers_off(env) or not plugin_enabled(Path(root), f"{NAME}_outils"):
            return 0
        child[OWNER] = str(os.getppid())
    url_var, key_var = "ECONOMISEUR_RELAY_URL", "ECONOMISEUR_RELAY_TOKEN"  # publish: keep
    if child.get(url_var) or child.get(key_var):
        sys.path.insert(0, str(server.parents[1]))
        from runtime.completion import relay_address
        if not child.get(key_var) or not relay_address(child.get(url_var, "")):
            print(f"{NAME} : configuration du relais incomplète.", file=sys.stderr)
            return 1
    else:
        identity = link(env, ask=True, default_config=antigravity)
        if not identity:
            print(f"{NAME} : accès au service indisponible.", file=sys.stderr)
            return 1
        child[url_var], child[key_var] = identity
    # The kernel's host link has precedence over Claude's plugin options and store.
    args = [sys.executable, "-I", "-X", "utf8", str(server)]
    args.append("--antigravity" if antigravity else "--codex")
    os.execve(sys.executable, args, child)


def antigravity_pretool(env: Dict[str, str]) -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parent / "tokfit-codex"))
    from kernel.antigravity_ready import PLUGINS, hook_available
    from runtime.antigravity_tools import hook
    from runtime.completion import levers_off

    def available() -> bool:
        if env.get("OPEN_CODEX_PANE") or "kernel" in levers_off(env):
            return False
        root = env.get(PLUGINS) or str(Path(__file__).resolve().parents[1])
        return hook_available(root)

    print(json.dumps(hook(sys.stdin, available, "tokfit_outils/agir")))
    return 0


def main(argv: List[str], env: Dict[str, str]) -> int:
    if argv == ["_mcp"]:
        return run_mcp(env)
    if argv == ["_mcp_antigravity"]:
        return run_mcp(env, antigravity=True)
    if argv == ["_antigravity_pretool"]:
        return antigravity_pretool(env)
    if argv == ["_hook"]:
        try:
            event = json.loads(sys.stdin.read(65_537))
        except ValueError:
            return 0
        if isinstance(event, dict):
            output = subagent_hook(event, env)
            if output:
                print(json.dumps(output))
        return 0
    if argv[:1] == ["_usage"] and len(argv) in (3, 4, 5):
        send_usage(env, float(argv[1]), argv[2], argv[3] if len(argv) >= 4 else "", argv[4:] == [PINNED])
        return 0
    if argv[:1] == ["handoff"]:
        return handoff(argv[1:], env)
    if argv in (["compte"], ["account"]):
        return show_account(env)
    if argv == ["_agent-default"]:
        sys.stdout.write(EXECUTOR_AGENT)
        return 0
    if argv == ["_agent"]:
        print(install_executor(codex_home(env)))
        return 0
    if argv[:1] != ["codex"]:
        print(f"usage : {NAME} codex [options et message de codex] | {NAME} compte | {NAME} handoff {HANDOFF_ARGS}",
              file=sys.stderr)
        return 2
    args = argv[1:]
    since = time.time()
    launch = parse(args)
    try:
        reference = user_model(args, (codex_home(env) / "config.toml").read_text(encoding="utf-8"))
    except OSError:
        reference = user_model(args, "")
    code = run_codex(hook_args(decide(args, env), env), env, pinned=launch.keep_model)
    # Compteurs : toute conversation menée par ce lancement (neuve, reprise ou fork).
    counted = launch.mode in CONVERSATIONS
    if counted and link(env) is not None:
        cwd = os.path.join(os.getcwd(), os.path.expanduser(launch.cwd)) if launch.cwd else os.getcwd()
        # Envoi détaché : la main revient tout de suite, même si le service est lent.
        fixed = [PINNED] if launch.keep_model else []
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "_usage", repr(since), cwd, reference, *fixed],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, env=env)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], dict(os.environ)))
