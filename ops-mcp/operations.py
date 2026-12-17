"""Previews and serialized writes for a single-replica service."""
from contextlib import contextmanager
import logging
import time
import threading

from changes import prepare
from clients import revision, ready
from gitops import checkout
from policy import (Confirmations, Denied, REPO, check_target, check_field, require)

LOG = logging.getLogger("ops")
FATAL = {"CrashLoopBackOff", "ErrImagePull", "ImagePullBackOff", "CreateContainerConfigError"}


class Operations:
    def __init__(self, kube, obs, clock=time.monotonic, sleep=time.sleep):
        self.kube, self.obs = kube, obs
        self.clock, self.sleep = clock, sleep
        self.tokens = Confirmations(clock)
        self.busy = threading.Lock()

    def approve(self, args, ref, confirm, confirm_token):
        if not confirm:
            require(not confirm_token, "Token sem confirmação explícita.")
            return {"preview": args, "revision": ref, "confirm_token": self.tokens.issue(args, ref),
                    "message": "Aguardando autorização explícita do operador. Uso único, expira em 5 minutos."}
        require(confirm is True and confirm_token, "Confirmação explícita e token obrigatórios.")
        self.tokens.consume(confirm_token, args, ref)
        LOG.info("ação autorizada %s em %s na revisão %s", args["action"], args["spoke"], ref)
        return None

    @contextmanager
    def serialized(self):
        require(self.busy.acquire(blocking=False), "Outra operação está em curso. Tente novamente.")
        try:
            yield
        finally:
            self.busy.release()

    def reconcile(self, spoke, head, deadline):
        source, target = self.kube.flux(spoke)
        require(not target["spec"].get("suspend"), "Reconciliação pausada.")
        self.kube.patch_flux(spoke, "gitrepositories", source)
        requested = False
        while self.clock() < deadline:
            source, target = self.kube.flux(spoke)
            if ready(source) and revision(source) == head:
                if not requested:
                    self.kube.patch_flux(spoke, "kustomizations", target)
                    requested = True
                elif ready(target) and revision(target) == head:
                    return
            self.sleep(3)
        raise Denied("O Flux não aplicou a revisão no prazo.")

    def flux_action(self, spoke, suspended=None, confirm=False, confirm_token=""):
        check_target(spoke)
        with self.serialized():
            source, target = self.kube.flux(spoke)
            paused = bool(target["spec"].get("suspend"))
            require(not source["spec"].get("suspend") and ready(source))
            require((suspended is None and not paused)
                    or (type(suspended) is bool and suspended != paused),
                    "Estado Flux incompatível com a ação.")
            ref = revision(source)
            # An inaccessible private main cannot be confirmed against a stale artifact.
            require(ref and self.obs.github(REPO[spoke], "git/ref/heads/main")["object"]["sha"] == ref,
                    "A fonte Flux está desatualizada.")
            args = {"action": "reconcile" if suspended is None else "suspend_or_resume",
                    "spoke": spoke, "suspend_before": paused,
                    "suspend_after": suspended if suspended is not None else paused,
                    "applied": revision(target)}
            preview = self.approve(args, ref, confirm, confirm_token)
            if preview:
                return preview
            if suspended is not None:
                self.kube.patch_flux(spoke, "kustomizations", target, suspended)
            if suspended is not True:
                self.reconcile(spoke, ref, self.clock() + 90)
            return {"spoke": spoke, "suspended": bool(suspended), "revision": ref}

    def rollout(self, spoke, name, previous, deadline):
        while self.clock() < deadline:
            d = self.kube.call("deployments", spoke, name)
            status = d.get("status", {})
            generation = d["metadata"]["generation"]
            replicas = d["spec"].get("replicas", 1)
            require(replicas > 0, "Deployment sem réplicas.")
            if generation > previous and status.get("observedGeneration", 0) >= generation and all(
                status.get(k, 0) == replicas for k in
                    ("replicas", "availableReplicas", "updatedReplicas", "readyReplicas")):
                return
            labels = d["spec"]["selector"]["matchLabels"]
            require(labels)
            for pod in self.kube.items("pods", spoke):
                if pod["metadata"].get("deletionTimestamp") or not all(
                        pod["metadata"]["labels"].get(k) == v for k, v in labels.items()):
                    continue
                for field in ("initContainerStatuses", "containerStatuses"):
                    for c in pod.get("status", {}).get(field, []):
                        reason = c["state"].get("waiting", {}).get("reason")
                        if reason in FATAL:
                            raise Denied("Falha de prontidão: " + reason)
            self.sleep(3)
        raise Denied("Deployment não ficou pronto em 90 segundos.")

    def job(self, spoke, name, deadline):
        while self.clock() < deadline:
            for job in self.kube.items("jobs", spoke):
                if job["metadata"]["name"] == name:
                    for c in job.get("status", {}).get("conditions", []):
                        if c["status"] == "True":
                            require(c["type"] != "Failed", "Job falhou.")
                            if c["type"] == "Complete":
                                return
            self.sleep(3)
        raise Denied("Job não terminou em 90 segundos.")

    def watch(self, repo, spoke, workload, action, change, previous):
        head, deadline = repo.head, self.clock() + 90
        report = {"revision": head, "rolled_back": False}
        try:
            self.reconcile(spoke, head, deadline)
            if action == "trigger":
                self.job(spoke, change["job"], deadline)
                report["completed"] = True
            else:
                self.rollout(spoke, workload, previous, deadline)
                return report
        except Exception as exc:
            reason = str(exc) if isinstance(exc, Denied) else type(exc).__name__
            LOG.error("falha após push %s %s: %s", spoke, head, reason)
            report["diagnosis"] = reason
        # A one-off Job must also be pruned after success. Never force-push.
        try:
            reverted = repo.revert(head)
            repo.push()
            report["rollback_revision"] = reverted
            self.reconcile(spoke, reverted, self.clock() + 90)
            report["rolled_back"] = not report.get("completed", False)
        except Exception as exc:
            LOG.error("falha na reversão %s %s: %s", spoke, head, type(exc).__name__)
            report["manual_intervention"] = "Verifique main e a reconciliação da reversão."
        return report

    def change(self, action, spoke, workload="", key="", value="", confirm=False, confirm_token=""):
        require(action in ("restart", "env", "configmap", "trigger", "rollback"))
        if action in ("env", "configmap"):
            check_field(spoke, workload, action, key, value)
        check_target(spoke, None if action == "rollback" else workload, cron=action == "trigger")
        with self.serialized(), checkout(spoke) as repo:
            head = repo.head
            source, target = self.kube.flux(spoke)
            require(all(ready(obj) and not obj["spec"].get("suspend") and revision(obj) == head
                        for obj in (source, target)), "Flux pausado ou divergente de main.")
            if action == "rollback":
                kind, workload, prior = repo.last()
                diff = {"revert": head, "prior": prior}
            else:
                kind = action
                diff = prepare(repo.root, spoke, action, workload, key, value, head)
            if kind == "trigger":
                jobs = self.kube.items("cronjobs", spoke)
                require(any(j["metadata"]["name"] == workload and not j["spec"].get("suspend")
                            and not j.get("status", {}).get("active") for j in jobs),
                        "CronJob inexistente, pausado ou ocupado.")
                previous = None
            else:
                deployment = self.kube.call("deployments", spoke, workload)
                previous = deployment["metadata"]["generation"]
                replicas = deployment["spec"].get("replicas", 1)
                require(replicas > 0 and deployment.get("status", {}).get("availableReplicas") == replicas,
                        "O workload não está saudável antes da operação.")
            args = {"action": action, "spoke": spoke, "workload": workload, "diff": diff,
                    "generation": previous}
            preview = self.approve(args, head, confirm, confirm_token)
            if preview:
                return preview
            if action == "rollback":
                reverted = repo.revert(head)
                repo.push()
                deadline = self.clock() + 90
                self.reconcile(spoke, reverted, deadline)
                if previous is not None:
                    self.rollout(spoke, workload, previous, deadline)
                return {"revision": reverted, "rolled_back": True}
            repo.commit(action, workload, diff)
            repo.push()
            return self.watch(repo, spoke, workload, action, diff, previous)
