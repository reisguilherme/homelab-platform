"""Closed data model. Inputs are names, never paths, patches, queries or commands."""
import hashlib
import hmac
import json
import re
import secrets
import time
from threading import Lock

SPOKES = {
    "spoke-dashboard": ("dashboard",),
    "spoke-hermes": ("hermes-agent",),
    "spoke-mediaserver": ("arr-mcp", "bazarr", "byparr", "jellyfin", "prowlarr",
                          "qbittorrent", "radarr", "seerr", "sonarr"),
}
JOBS = {"spoke-mediaserver": ("recyclarr",)}
CONTAINERS = {"hermes-agent": "hermes"}
CONFIG = {"hermes-agent": ("hermes-profile", "config.yaml", "timezone")}
ZONES = ("UTC", "America/Sao_Paulo")
ENV = {"TZ": ZONES, "LOG_LEVEL": ("info", "warn", "error")}
SELF_LOCKOUT_DENYLIST = ("hermes_home", "whatsapp_", "hermes_dashboard", "api_server_",
                         "mcp_servers", "security", "agent.disabled_toolsets", "platform_toolsets")
REPO = {ns: ns.replace("spoke-", "homelab-") for ns in SPOKES}
OWNER = "reisguilherme"


class Denied(Exception):
    """Static, safe messages only."""


def require(ok, message="Operação fora da lista permitida."):
    if not ok:
        raise Denied(message)


def check_target(spoke, workload=None, cron=False):
    require(spoke in SPOKES)
    if workload is not None:
        require(workload in (JOBS if cron else SPOKES).get(spoke, ()))


def allowed_env(name):
    return ENV if name == "arr-mcp" else {"TZ": ZONES}


def check_field(spoke, workload, kind, key, value):
    check_target(spoke, workload)
    require(not key.lower().startswith(SELF_LOCKOUT_DENYLIST))
    if kind == "env":
        require(value in allowed_env(workload).get(key, ()))
    else:
        require(kind == "configmap" and workload in CONFIG
                and key == CONFIG[workload][2] and value in ZONES)


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Confirmations:
    """One process, one replica. A restart invalidates all outstanding previews."""
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.pending = {}
        self.lock = Lock()

    def issue(self, args, revision):
        with self.lock:
            now = self.clock()
            self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
            require(len(self.pending) < 128, "Limite de prévias ativas atingido.")
            token = secrets.token_urlsafe(32)
            self.pending[digest(token)] = (now + 300, digest((args, revision)))
            return token

    def consume(self, token, args, revision):
        with self.lock:
            entry = self.pending.pop(digest(token), None)
            require(entry and entry[0] > self.clock()
                    and hmac.compare_digest(entry[1], digest((args, revision))),
                    "Confirmação inválida, expirada, reutilizada ou desatualizada. Solicite outra prévia.")


# Redact the entire line, including any continuation of a credential after spaces.
SENSITIVE = re.compile(
    r"(?ix)authorization|proxy-auth|cookie|bearer|basic\s+[a-z0-9+/=]+|token|secret|passwd|password|"
    r"api[-_ ]?key|access[-_ ]?key|credential|session[-_ ]?id|private[-_ ]?key|"
    r"(?:https?|ftp)://\S+@|[?&][^=\s]+=|(?:gh[pousr]_|github_pat_|sk-|AIza)[\w-]+|"
    r"eyJ[a-z0-9_-]+\.|[a-z0-9_/+-]{40,}"
)


def sanitize(line):
    if SENSITIVE.search(line):
        return "[linha com credencial ocultada]"
    return "".join(char for char in line if char.isprintable())[:512]
