"""Short-lived checkouts, signed receipts and non-forced main pushes."""
import base64
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from policy import OWNER, REPO, Denied, check_target, require, digest

AUTHOR = "HomeServer Ops MCP"
EMAIL = "ops-mcp@users.noreply.github.com"
VALIDATORS = {
    "spoke-hermes": "ef9319ee5ef23ad232e30ac1fc0c30143a08b241e884d363f92c9b62742ac086",
    "spoke-dashboard": "a1376f5f4fc09aad08e87ebbd5ed3d76d815bca3717d9a44279d95b4868f8a77",
    "spoke-mediaserver": "2e859742cce40b52b3da1504e0a577e02faad36a098448f7e1fc933003a10b07",
}


def invoke(cwd, args, credentials=None):
    # No shell, inherited kubeconfig, user git config, hooks, URL rewrites or piped child logs.
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "TEMP", "TMP") if k in os.environ}
    env.update(HOME=str(cwd.parent), GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="https",
               GIT_AUTHOR_NAME=AUTHOR, GIT_AUTHOR_EMAIL=EMAIL,
               GIT_COMMITTER_NAME=AUTHOR, GIT_COMMITTER_EMAIL=EMAIL)
    if credentials:
        auth = base64.b64encode(("x-access-token:" + credentials).encode()).decode()
        env.update(GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                   GIT_CONFIG_VALUE_0="AUTHORIZATION: basic " + auth,
                   GIT_CONFIG_KEY_1="http.followRedirects", GIT_CONFIG_VALUE_1="false")
    command = subprocess.run(args, cwd=cwd, env=env, capture_output=True,
                             stdin=subprocess.DEVNULL, timeout=30, check=False)
    if command.returncode:
        raise Denied(f"Falha em {args[0]} {args[1]} (código {command.returncode}).")
    return command.stdout.decode("utf-8").strip()


class Checkout:
    def __init__(self, root, spoke, credential):
        check_target(spoke)
        self.root, self.spoke, self.credential = root, spoke, credential

    def git(self, *args):
        return invoke(self.root, ["git", *args])

    @property
    def head(self):
        return self.git("rev-parse", "HEAD")

    def clone(self):
        url = f"https://github.com/{OWNER}/{REPO[self.spoke]}.git"
        invoke(self.root, ["git", "clone", "--depth=2", "--no-tags", "--single-branch",
                           "--branch=main", url, "."], self.credential)
        # Reject links before any file is opened by the YAML editor or validator.
        require(not re.search("^1[26]0000 ", self.git("ls-files", "--stage"), re.M),
                "Links simbólicos e submódulos são proibidos.")

    def validate(self):
        script = (self.root / "scripts" / "validate.mjs").read_text(encoding="utf-8")
        require(hashlib.sha256(script.encode()).hexdigest() == VALIDATORS[self.spoke],
                "Validador alterado. Revise a nova assinatura antes de prosseguir.")
        invoke(self.root, ["node", "scripts/validate.mjs"])
        self.git("diff", "--check", "HEAD")
        changed = self.git("diff", "--name-only", "HEAD").splitlines()
        require(changed and all(re.fullmatch(r"kubernetes/(?:apps/[a-z0-9-]+|configmap|deployment)\.yaml", p)
                                for p in changed), "Alteração fora do escopo aprovado.")
        self.git("add", "--", *changed)
        return self.git("write-tree")

    def receipt(self, parent, tree, message):
        return hmac.new(self.credential.encode(), digest((self.spoke, parent, tree, message)).encode(),
                        "sha256").hexdigest()

    def commit(self, action, workload, change):
        tree = self.validate()
        message = json.dumps([action, workload, change], sort_keys=True, separators=(",", ":"))
        mac = self.receipt(self.head, tree, message)
        self.git("commit", "-m", f"ops-mcp: {action} {workload}", "-m", f"{message}\nOps-MAC: {mac}")
        return self.head

    def last(self):
        details = self.git("show", "-s", "--format=%an%n%ae%n%P%n%T%n%b", "HEAD").splitlines()
        require(len(details) == 6 and details[:2] == [AUTHOR, EMAIL]
                and re.fullmatch("[0-9a-f]{40}", details[2]),
                "HEAD não é uma alteração assinada pelo ops-mcp.")
        parent, tree, message, mac = details[2:]
        expected = self.receipt(parent, tree, message)
        require(hmac.compare_digest(mac, "Ops-MAC: " + expected), "Assinatura do commit inválida.")
        action, workload, change = json.loads(message)
        check_target(self.spoke, workload, cron=action == "trigger")
        return action, workload, change

    def revert(self, expected):
        require(self.head == expected, "HEAD mudou antes da reversão.")
        self.last()
        self.git("revert", "--no-edit", expected)
        require(self.git("rev-parse", "HEAD^{tree}") == self.git("rev-parse", expected + "^1^{tree}"),
                "A reversão não restaurou exatamente a árvore anterior.")
        return self.head

    def push(self):
        # Normal fast-forward only. A concurrent writer must never be overwritten.
        invoke(self.root, ["git", "push", "origin", "HEAD:refs/heads/main"], self.credential)


@contextmanager
def checkout(spoke):
    token = os.getenv("OPS_GITHUB_WRITE_TOKEN")
    require(token, "Escrita GitOps indisponível. Falta a credencial restrita aos Spokes.")
    with TemporaryDirectory(prefix="ops-mcp-") as temp:
        root = Path(temp) / "repo"
        root.mkdir()
        repo = Checkout(root, spoke, token)
        repo.clone()
        yield repo
