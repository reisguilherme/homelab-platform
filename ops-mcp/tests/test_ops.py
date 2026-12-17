import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile
import unittest
from unittest.mock import Mock, patch

import httpx
from starlette.testclient import TestClient
import yaml

from changes import prepare
from clients import Cluster, Observability, kube_path
from gitops import Checkout, VALIDATORS
from operations import Operations
from policy import Confirmations, Denied, check_field, check_target, sanitize
from server import Bearer, build

H = "spoke-hermes"
A = "hermes-agent"
REV = "1" * 40

DEPLOYMENT = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: hermes-agent
spec:
  template:
    metadata:
      labels:
        name: hermes-agent
    spec:
      containers:
        - name: hermes
          image: unchanged
          env:
            - name: TZ
              value: UTC
            - name: SAFE
              valueFrom:
                configMapKeyRef:
                  name: other
                  key: test
"""
PROFILE = """apiVersion: v1
kind: ConfigMap
metadata:
  name: hermes-profile
data:
  config.yaml: |
    timezone: America/Sao_Paulo
    security:
      redact_secrets: true
"""


def flux_objects():
    status = {"conditions": [{"type": "Ready", "status": "True"}]}
    metadata = {"name": H, "resourceVersion": "3"}
    return (
        {"metadata": metadata, "spec": {"ref": {"branch": "main"},
         "url": "https://github.com/reisguilherme/homelab-hermes"},
         "status": {**status, "artifact": {"revision": "main@sha1:" + REV}}},
        {"metadata": metadata, "spec": {"sourceRef": {"kind": "GitRepository", "name": H},
         "path": "./kubernetes"}, "status": {**status, "lastAppliedRevision": "main@sha1:" + REV}},
    )


class Security(unittest.TestCase):
    def test_single_use_expiry_revision_and_arguments(self):
        now = [0]
        store = Confirmations(lambda: now[0])
        for args, ref in [("other", REV), ("op", "new")]:
            token = store.issue("op", REV)
            with self.assertRaises(Denied):
                store.consume(token, args, ref)
            with self.assertRaises(Denied):
                store.consume(token, "op", REV)
        token = store.issue("op", REV)
        store.consume(token, "op", REV)
        with self.assertRaises(Denied):
            store.consume(token, "op", REV)
        token = store.issue("op", REV)
        now[0] = 300
        with self.assertRaises(Denied):
            store.consume(token, "op", REV)

    def test_forbidden_config_and_targets(self):
        for key in ("HERMES_HOME", "WHATSAPP_ONE", "HERMES_DASHBOARD", "API_SERVER_KEY",
                    "mcp_servers", "security.x", "agent.disabled_toolsets", "platform_toolsets",
                    "image", "resources", "envFrom", "valueFrom", "ports", "securityContext",
                    "volumeMounts", "volumes", "NODE_OPTIONS", "../../secrets"):
            for kind in ("configmap", "env"):
                with self.assertRaises(Denied):
                    check_field(H, A, kind, key, "UTC")
        for target in ("flux-system", "spoke-workbench", "platform", H + "/../secrets"):
            with self.assertRaises(Denied):
                check_target(target)
        with self.assertRaises(Denied):
            check_target(H, "unknown")
        with self.assertRaises(Denied):
            check_field(H, A, "env", "TZ", "UTC\nimage: different")

    def test_no_raw_resources(self):
        for resource in ("secrets", "Secret", "pods/exec", "pods/log", "serviceaccounts",
                         "namespaces", "../secrets", "networkpolicies", "nodes/proxy"):
            with self.assertRaises(Denied):
                kube_path(resource, H)
        with self.assertRaises(Denied):
            kube_path("configmaps", H)
        with self.assertRaises(Denied):
            kube_path("kustomizations", "flux-system", "platform-core")

    def test_redaction(self):
        for line in ("Authorization: Bearer canary", "Cookie: a=b; canary", "url?key=canary",
                     '{"password":"canary"}', "Authorization: Basic canary", "accessToken=canary",
                     "X-API-KEY: canary", "ghp_canary", "https://user:canary@internal"):
            self.assertNotIn("canary", sanitize(line))
        self.assertEqual("pod ready", sanitize("pod ready"))

    def test_config_omits_references(self):
        kube = Cluster.__new__(Cluster)
        doc = yaml.safe_load(DEPLOYMENT)
        kube.call = Mock(side_effect=[doc, yaml.safe_load(PROFILE)])
        kube.flux = Mock(return_value=flux_objects())
        visible = kube.config(H, A)
        self.assertEqual({"TZ": "UTC"}, visible["env"])
        self.assertEqual({"timezone": "America/Sao_Paulo"}, visible["configmap"])
        self.assertNotIn("valueFrom", str(visible))

    def test_observability_fixed_queries(self):
        obs = Observability()
        with self.assertRaises(Denied):
            obs.logs(H, 'other"} | {', 5)
        with self.assertRaises(Denied):
            obs.logs(H, A, 51)
        def response(req):
            self.assertEqual("172.28.64.100", req.url.host)
            self.assertEqual(3100, req.url.port)
            self.assertNotIn("authorization", req.headers)
            return httpx.Response(200, json={"data": {"result": [{"values": [["9", "Cookie: canary"]]}]}})
        obs.http = httpx.Client(transport=httpx.MockTransport(response))
        self.assertNotIn("canary", str(obs.logs(H, A, 2)))


class Changes(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.kube = self.root / "kubernetes"
        self.kube.mkdir()
        self.deploy = self.kube / "deployment.yaml"
        self.config = self.kube / "configmap.yaml"
        self.deploy.write_text(DEPLOYMENT)
        self.config.write_text(PROFILE)

    def test_literal_only(self):
        change = prepare(self.root, H, "env", A, "TZ", "America/Sao_Paulo", REV)
        self.assertEqual("UTC", change["before"])
        self.assertIn('value: "America/Sao_Paulo"', self.deploy.read_text())
        self.assertIn("image: unchanged", self.deploy.read_text())
        self.deploy.write_text(DEPLOYMENT.replace("- name: TZ\n              value: UTC", "- name: TZ\n              valueFrom: {}"))
        with self.assertRaises(Denied):
            prepare(self.root, H, "env", A, "TZ", "America/Sao_Paulo", REV)

    def test_add_env(self):
        self.deploy.write_text(DEPLOYMENT.replace("name: TZ", "name: B"))
        prepare(self.root, H, "env", A, "TZ", "UTC", REV)
        self.assertIn('value: "UTC"', self.deploy.read_text())

    def test_config_restart(self):
        prepare(self.root, H, "configmap", A, "timezone", "UTC", REV)
        self.assertIn("redact_secrets: true", self.config.read_text())
        self.assertIn('timezone: "UTC"', self.config.read_text())
        self.assertIn("ops-restart", self.deploy.read_text())
        prepare(self.root, H, "restart", A, "", "", REV)
        self.assertEqual(1, self.deploy.read_text().count("ops-restart"))

    def test_job_mirrors_only_approved_template(self):
        jobs = self.kube / "apps"
        jobs.mkdir()
        path = jobs / "recyclarr.yaml"
        path.write_text("kind: CronJob\nmetadata: {name: recyclarr}\nspec:\n"
                        "  jobTemplate:\n    spec: {template: {spec: {containers: [{image: unchanged}]}}}\n")
        name = prepare(self.root, "spoke-mediaserver", "trigger", "recyclarr", "", "", REV)["job"]
        cron, job = yaml.safe_load_all(path.read_text())
        self.assertEqual(cron["spec"]["jobTemplate"]["spec"], job["spec"])
        self.assertEqual(name, job["metadata"]["name"])
        with self.assertRaises(Denied):
            prepare(self.root, "spoke-mediaserver", "trigger", "recyclarr", "", "", REV)

    def test_no_signing_arbitrary_head_and_revert_exact_tree(self):
        repo = Checkout(self.root, H, secrets.token_hex(32))
        repo.git("init", "-b", "main")
        script = self.root / "scripts" / "validate.mjs"
        script.parent.mkdir()
        script.write_text("process.exit(0)")
        repo.git("add", ".")
        repo.git("commit", "-m", "ordinary")
        with self.assertRaises(Denied):
            repo.last()
        change = prepare(self.root, H, "restart", A, "", "", REV)
        with self.assertRaises(Denied):
            repo.validate()
        with patch.dict(VALIDATORS, {H: hashlib.sha256(script.read_bytes()).hexdigest()}):
            commit = repo.commit("restart", A, change)
        self.assertEqual(("restart", A, change), repo.last())
        with self.assertRaises(Denied):
            Checkout(self.root, H, secrets.token_hex(32)).last()
        repo.revert(commit)
        self.assertEqual(DEPLOYMENT, self.deploy.read_text())
        with self.assertRaises(Denied):
            repo.last()


class Watchdog(unittest.TestCase):
    def setUp(self):
        self.now = 0
        def sleep(seconds):
            self.now += seconds
        self.kube = Mock()
        self.kube.flux.return_value = flux_objects()
        self.obs = Mock()
        self.obs.github.return_value = {"object": {"sha": REV}}
        self.ops = Operations(self.kube, self.obs, lambda: self.now, sleep)

    def test_preview_and_then_reconcile(self):
        preview = self.ops.flux_action(H)
        self.kube.patch_flux.assert_not_called()
        with self.assertRaises(Denied):
            self.ops.flux_action(H, confirm=True)
        result = self.ops.flux_action(H, confirm=True, confirm_token=preview["confirm_token"])
        self.assertEqual(REV, result["revision"])
        self.assertEqual(2, self.kube.patch_flux.call_count)
        with self.assertRaises(Denied):
            self.ops.flux_action(H, confirm=True, confirm_token=preview["confirm_token"])

    def test_paused_targets_untouched(self):
        self.kube.flux.return_value[1]["spec"]["suspend"] = True
        with self.assertRaises(Denied):
            self.ops.flux_action(H)
        self.kube.patch_flux.assert_not_called()

    @patch.dict(os.environ, {}, clear=True)
    def test_missing_token_denies_git(self):
        with self.assertRaisesRegex(Denied, "indisponível"):
            self.ops.change("restart", H, A)

    def test_timeout_never_accepts_previous_generation(self):
        self.kube.call.return_value = {
            "metadata": {"generation": 4}, "spec": {"selector": {"matchLabels": {"app": A}}},
            "status": {"observedGeneration": 4, "readyReplicas": 1, "availableReplicas": 1,
                       "updatedReplicas": 1, "replicas": 1}}
        self.kube.items.return_value = []
        self.ops.reconcile = Mock()
        repo = Mock(head=REV)
        report = self.ops.watch(repo, H, A, "restart", {}, 4)
        self.assertEqual(90, self.now)
        repo.revert.assert_called_once_with(REV)
        repo.push.assert_called_once()
        self.assertTrue(report["rolled_back"])

    def test_fatal_error_rolls_back_and_failed_push_is_not_success(self):
        self.kube.call.return_value = {"metadata": {"generation": 5},
                                       "spec": {"selector": {"matchLabels": {"app": A}}}}
        self.kube.items.return_value = [{"metadata": {"labels": {"app": A}}, "status": {
            "initContainerStatuses": [{"state": {"waiting": {"reason": "CrashLoopBackOff"}}}]}}]
        self.ops.reconcile = Mock()
        repo = Mock(head=REV)
        repo.push.side_effect = Denied("conflito")
        report = self.ops.watch(repo, H, A, "restart", {}, 4)
        self.assertIn("CrashLoopBackOff", report["diagnosis"])
        self.assertFalse(report["rolled_back"])
        self.assertIn("manual_intervention", report)
        self.assertEqual(0, self.now)


class Transport(unittest.TestCase):
    def test_bearer_streamable_http(self):
        token = secrets.token_hex(32)
        mcp = build(Mock())
        app = Bearer(mcp.streamable_http_app(), token)
        with TestClient(app) as client:
            self.assertEqual(200, client.get("/readyz").status_code)
            self.assertEqual(401, client.post("/mcp").status_code)
            self.assertEqual(401, client.post("/mcp", headers={"authorization": "Bearer wrong"}).status_code)
            headers = {"Authorization": "Bearer " + token, "Accept": "application/json, text/event-stream"}
            self.assertEqual(403, client.post("/mcp", headers={**headers, "origin": "https://example.invalid"}).status_code)
            data = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                               "clientInfo": {"name": "test", "version": "1"}}}
            self.assertIn("result", client.post("/mcp", headers=headers, json=data).json())
            data = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
            tools = client.post("/mcp", headers=headers, json=data).json()["result"]["tools"]
            self.assertEqual(13, len(tools))
            self.assertNotIn(token, json.dumps(tools))


if __name__ == "__main__":
    unittest.main()
