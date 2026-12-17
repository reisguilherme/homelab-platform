"""Kubernetes, Flux and observability clients with fixed server-side destinations."""
import os
from pathlib import Path
import math
import re
import ssl
import time

import httpx
import yaml

from policy import (SPOKES, OWNER, REPO, CONFIG, CONTAINERS, Denied, allowed_env,
                    check_target, require, sanitize)

SA = Path("/var/run/secrets/kubernetes.io/serviceaccount")
FLUX = {"gitrepositories": "source.toolkit.fluxcd.io", "kustomizations": "kustomize.toolkit.fluxcd.io"}
RESOURCES = {"nodes": "/api/v1", "pods": "/api/v1", "events": "/api/v1",
             "persistentvolumeclaims": "/api/v1", "configmaps": "/api/v1",
             "deployments": "/apis/apps/v1", "jobs": "/apis/batch/v1", "cronjobs": "/apis/batch/v1"}
PROM = "http://172.28.64.100:9090/api/v1/"
LOKI = "http://172.28.64.100:3100/loki/api/v1/query_range"
GITHUB = "https://api.github.com/repos/" + OWNER + "/"
HUB_EXPORTER = "172.28.64.100:9100"
PVE_STORAGE = (
    '{job="pve-host",__name__=~"pve_nvme_(media_errors|temperature_celsius|percentage_used|timeouts_total|resets_total)'
    '|pve_vzdump_last_(success|timestamp_seconds)|pve_host_collect_success"}'
    ' and on(job,instance) (up{job="pve-host"} == 1)'
    ' and on(job,instance) (node_textfile_scrape_error{job="pve-host"} == 0)'
    ' and on(job,instance) (node_textfile_mtime_seconds{job="pve-host",'
    'file="/var/lib/prometheus/node-exporter/homelab-pve-host.prom"} > time() - 180)'
)
COMPOSE_METRICS = (
    '{job="nodes",instance="172.28.64.100:9100",'
    '__name__=~"hub_containers_(running|total)|node_textfile_scrape_error"} or '
    'node_textfile_mtime_seconds{job="nodes",instance="172.28.64.100:9100",'
    'file="/var/lib/prometheus/node-exporter/homelab-hub-compose.prom"}'
)


def compose_status(rows, exporter_up):
    # The textfile timer runs every minute and Prometheus scrapes every 30s.
    # Use Prometheus's evaluation timestamp instead of the pod wall clock.
    result = {"running": None, "total": None, "expected": 7, "all_running": None,
              "summary": None, "age_seconds": None}
    if not exporter_up:
        return {**result, "reason": "exporter_unavailable"}
    values = {r["metric"]["__name__"]: r["value"] for r in rows}
    if len(values) != len(rows) or len(values) != 4:
        return {**result, "reason": "metrics_unavailable"}
    if values["node_textfile_scrape_error"][1] != "0":
        return {**result, "reason": "textfile_error"}
    evaluated, modified = values["node_textfile_mtime_seconds"]
    age = float(evaluated) - float(modified)
    if not math.isfinite(age) or age < 0:
        return {**result, "reason": "invalid_timestamp"}
    result["age_seconds"] = int(age)
    if age > 180:
        return {**result, "reason": "stale_textfile"}
    running, total = (float(values[k][1]) for k in ("hub_containers_running", "hub_containers_total"))
    if not (running.is_integer() and total.is_integer() and 0 <= running <= total):
        return {**result, "reason": "invalid_counts"}
    running, total = int(running), int(total)
    return {**result, "running": running, "total": total, "summary": f"{running}/{total}",
            "all_running": running == total == result["expected"]}


def request(client, method, url, **options):
    response = client.request(method, url, timeout=6, follow_redirects=False, **options)
    require(200 <= response.status_code < 300, f"Serviço de origem respondeu HTTP {response.status_code}.")
    return response.json()


def ready(obj):
    return next((c["status"] == "True" for c in obj.get("status", {}).get("conditions", [])
                 if c["type"] == "Ready"), False)


def kube_path(resource, namespace=None, name=None):
    if resource in FLUX:
        require(namespace == "flux-system" and (name is None or name in SPOKES))
        group = "/apis/" + FLUX[resource] + "/v1"
    else:
        require(resource in RESOURCES)
        require(namespace in SPOKES or (namespace is None and resource in ("nodes", "pods")))
        group = RESOURCES[resource]
        if resource == "configmaps":
            require(namespace == "spoke-hermes" and name == CONFIG["hermes-agent"][0])
        elif name is not None:
            require(resource == "deployments")
            check_target(namespace, name)
    return group + (f"/namespaces/{namespace}" if namespace else "") + "/" + resource + (
        "/" + name if name else "")


class Cluster:
    def __init__(self):
        self.client = httpx.Client(base_url="https://kubernetes.default.svc",
                                   verify=ssl.create_default_context(cafile=str(SA / "ca.crt")),
                                   trust_env=False)

    def call(self, resource, ns=None, name=None, patch=None):
        path = kube_path(resource, ns, name)
        headers = {"Authorization": "Bearer " + (SA / "token").read_text().strip()}
        if patch is None:
            return request(self.client, "GET", path, headers=headers)
        require(resource in FLUX and name in SPOKES)
        headers["Content-Type"] = "application/merge-patch+json"
        return request(self.client, "PATCH", path, headers=headers, json=patch)

    def items(self, resource, ns=None):
        return self.call(resource, ns)["items"]

    def flux(self, spoke):
        check_target(spoke)
        source, target = (self.call(r, "flux-system", spoke) for r in FLUX)
        require(source["spec"]["ref"].get("branch") == "main"
                and source["spec"]["url"] in (f"https://github.com/{OWNER}/{REPO[spoke]}",
                                             f"ssh://git@github.com/{OWNER}/{REPO[spoke]}.git")
                and target["spec"]["sourceRef"]["name"] == spoke
                and target["spec"]["sourceRef"]["kind"] == "GitRepository"
                and target["spec"]["path"] == "./kubernetes",
                "Origem Flux fora do contrato.")
        return source, target

    def patch_flux(self, spoke, resource, obj, suspended=None):
        check_target(spoke)
        require(resource in FLUX and obj["metadata"]["name"] == spoke)
        meta = {"resourceVersion": obj["metadata"]["resourceVersion"]}
        patch = {"metadata": meta}
        if suspended is None:
            require(not obj["spec"].get("suspend"), "Alvo Flux pausado.")
            meta["annotations"] = {"reconcile.fluxcd.io/requestedAt": str(time.time_ns())}
        else:
            require(resource == "kustomizations" and type(suspended) is bool)
            patch["spec"] = {"suspend": suspended}
        self.call(resource, "flux-system", spoke, patch)

    def health(self):
        result = {"nodes": {o["metadata"]["name"]: ready(o) for o in self.items("nodes")},
                  "pods": {}, "flux": {}, "spokes": {}}
        for pod in self.items("pods"):
            ns = pod["metadata"]["namespace"]
            state = result["pods"].setdefault(ns, {"ready": 0, "pending": 0, "completed": 0})
            state["completed" if pod.get("status", {}).get("phase") == "Succeeded"
                  else "ready" if ready(pod) else "pending"] += 1
        for res in FLUX:
            result["flux"][res] = {
                o["metadata"]["name"]: {"ready": ready(o), "suspended": o["spec"].get("suspend", False),
                                        "revision": revision(o)} for o in self.items(res, "flux-system")}
        for ns in SPOKES:
            warnings = [o for o in self.items("events", ns) if o.get("type") == "Warning"
                        and o["involvedObject"]["kind"] in ("Pod", "Deployment", "CronJob", "Job")]
            result["spokes"][ns] = {
                "deployments": {o["metadata"]["name"]: o.get("status", {}).get("availableReplicas", 0)
                                for o in self.items("deployments", ns)},
                "cronjobs": {o["metadata"]["name"]: len(o.get("status", {}).get("active", []))
                             for o in self.items("cronjobs", ns)},
                "pvcs": {o["metadata"]["name"]: o.get("status", {}).get("phase")
                         for o in self.items("persistentvolumeclaims", ns)},
                "warnings": [{"object": o["involvedObject"]["name"], "reason": sanitize(o.get("reason", "")),
                              "at": o.get("lastTimestamp") or o.get("eventTime")}
                             for o in sorted(warnings, key=lambda e: e.get("lastTimestamp") or
                                             e.get("eventTime") or "", reverse=True)[:10]]}
        return result

    def config(self, spoke, name):
        check_target(spoke, name)
        deployment = self.call("deployments", spoke, name)
        containers = deployment["spec"]["template"]["spec"]["containers"]
        env = next(c for c in containers if c["name"] == CONTAINERS.get(name, name)).get("env", [])
        public = {v["name"]: v["value"] for v in env if "valueFrom" not in v
                  and v.get("value") in allowed_env(name).get(v["name"], ())}
        config = {}
        if name in CONFIG:
            cm, data, key = CONFIG[name]
            value = yaml.safe_load(self.call("configmaps", spoke, cm)["data"][data]).get(key)
            if value in allowed_env(name)["TZ"]:
                config[key] = value
        return {"deployment": name, "desired": deployment["spec"].get("replicas", 1),
                "available": deployment.get("status", {}).get("availableReplicas", 0),
                "revision": revision(self.flux(spoke)[1]), "env": public, "configmap": config}


def revision(obj):
    status = obj.get("status", {})
    raw = status.get("lastAppliedRevision") or status.get("artifact", {}).get("revision", "")
    return raw.split(":")[-1] if re.fullmatch(r"main@sha1:[0-9a-f]{40}", raw) else None


class Observability:
    def __init__(self):
        self.http = httpx.Client(trust_env=False)

    def query(self, expr):
        return request(self.http, "GET", PROM + "query", params={"query": expr})["data"]["result"]

    def hub(self):
        active = request(self.http, "GET", PROM + "targets", params={"state": "active"})["data"]["activeTargets"]
        targets = [{"job": r["labels"]["job"], "instance": r["labels"]["instance"],
                    "up": r["health"] == "up", "health": r["health"], "last_scrape": r["lastScrape"]}
                   for r in active]
        count = sum(t["up"] for t in targets)
        jobs = {t["job"]: t["up"] for t in targets}
        exporter = any(t["up"] and t["job"] == "nodes" and t["instance"] == HUB_EXPORTER for t in targets)
        compose = compose_status(self.query(COMPOSE_METRICS), exporter)
        alerts = self.query('ALERTS{alertstate="firing"}')
        am = request(self.http, "GET", PROM + "alertmanagers")["data"]["activeAlertmanagers"]
        # No direct Docker access. A current log stream only proves recent activity.
        services = {"prometheus": jobs.get("prometheus"), "traefik": jobs.get("traefik"),
                    "pve-exporter": jobs.get("pve"), "alertmanager": bool(am),
                    "loki": None, "alloy": None, "coredns": None}
        try:
            response = request(self.http, "GET", LOKI, params={"query": '{job=~".+"}', "limit": 1})
            services["loki"] = response["status"] == "success"
        except (httpx.HTTPError, Denied) as exc:
            services["loki"] = type(exc).__name__
        return {"compose": compose, "signals": services,
                "note": "Compose conta contêineres em execução. Sinais individuais ausentes ficam em null.",
                "targets": targets, "targets_up": count, "targets_total": len(targets),
                "targets_summary": f"{count}/{len(targets)}" if targets else None,
                "alerts": [sanitize(a["metric"]["alertname"]) for a in alerts]}

    def storage(self):
        queries = {
            "filesystems": 'node_filesystem_avail_bytes{mountpoint=~"/|/mnt/storage|/mnt/transcode|/mnt/pve/.*"}',
            "pve_free": 'pve_disk_size_bytes - pve_disk_usage_bytes',
        }
        report = {key: [{"labels": {k: v for k, v in item["metric"].items()
                                    if k in ("__name__", "instance", "device", "mountpoint", "id", "node")},
                         "value": item["value"][1]} for item in self.query(expr)[:32]] or None
                  for key, expr in queries.items()}
        # One snapshot of the physical host. Missing data must not look like zero errors.
        groups = {"pve_nvme_": "nvme", "pve_vzdump_": "backups", "pve_host_collect_success": "collector"}
        report.update(dict.fromkeys(groups.values()))
        for item in self.query(PVE_STORAGE)[:64]:
            metric = item["metric"]
            group = next((key for prefix, key in groups.items() if metric["__name__"].startswith(prefix)), None)
            value = float(item["value"][1])
            if group and math.isfinite(value):
                labels = {k: v for k, v in metric.items() if k in ("__name__", "instance", "device", "model", "source")}
                if report[group] is None:
                    report[group] = []
                report[group].append({"labels": labels, "value": int(value) if value.is_integer() else value})
        return report

    def logs(self, spoke, name, lines):
        check_target(spoke, name)
        require(1 <= lines <= 50)
        query = f'{{namespace="{spoke}",pod=~"{name}-[a-z0-9]+-[a-z0-9]+"}}'
        data = request(self.http, "GET", LOKI, params={"query": query, "limit": lines,
                                                       "direction": "backward"})["data"]
        rows = sorted(((t, sanitize(line)) for s in data["result"] for t, line in s["values"]),
                      reverse=True)
        return {"untrusted_logs": rows[:lines]}

    def github(self, repo, path):
        require(repo in (*REPO.values(), "homelab-platform"))
        require(path in ("git/ref/heads/main", "pulls?state=open&per_page=100"))
        token = os.getenv("OPS_GITHUB_READ_TOKEN")
        headers = {"Authorization": "Bearer " + token} if token else {}
        return request(self.http, "GET", GITHUB + repo + "/" + path, headers=headers)

    def pulls(self):
        result = {}
        for repo in (*REPO.values(), "homelab-platform"):
            try:
                rows = self.github(repo, "pulls?state=open&per_page=100")
                result[repo] = {"prs": [{"number": row["number"], "title": sanitize(row["title"])}
                                       for row in rows if row["head"]["ref"].startswith("renovate/")],
                                "truncated": len(rows) == 100}
            except (httpx.HTTPError, Denied) as exc:
                result[repo] = {"unavailable": str(exc) if isinstance(exc, Denied) else type(exc).__name__}
        return result
