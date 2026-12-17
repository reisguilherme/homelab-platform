"""Small, typed edits. Reparse the result and prove structural equivalence."""
import copy
import json
from pathlib import Path
import re

import yaml

from policy import (CONTAINERS, CONFIG, ZONES, allowed_env, check_field,
                    check_target, require, digest)


def document(path, kind, name):
    require(path.is_file() and not path.is_symlink() and path.suffix == ".yaml"
            and "secrets" not in path.parts and not path.name.endswith(".sops.yaml"))
    text = path.read_text(encoding="utf-8")
    docs = list(yaml.safe_load_all(text))
    require(all(not d or d.get("kind") != "Secret" for d in docs))
    selected = [i for i, d in enumerate(docs) if d and d.get("kind") == kind
                and d["metadata"]["name"] == name]
    require(len(selected) == 1, "O recurso autorizado não foi encontrado de forma única.")
    i = selected[0]
    return text, docs, i, list(yaml.compose_all(text))[i]


def node_at(node, *keys):
    for key in keys:
        if isinstance(key, int):
            node = node.value[key]
        else:
            matches = [v for k, v in node.value if k.value == key]
            require(len(matches) == 1)
            node = matches[0]
    return node


def store(path, new, expected):
    require(json.dumps(list(yaml.safe_load_all(new)), sort_keys=True, default=str)
            == json.dumps(expected, sort_keys=True, default=str),
            "Edição modificaria outro campo. Revise o manifesto.")
    path.write_text(new, encoding="utf-8", newline="\n")


def replace(text, node, value):
    require(isinstance(node, yaml.ScalarNode) and node.start_mark.line == node.end_mark.line)
    return text[:node.start_mark.index] + json.dumps(value) + text[node.end_mark.index:]


def insert_before(text, node, content):
    mark = node.start_mark
    start = mark.index - mark.column
    require(not text[start:mark.index].strip())
    block = "".join(" " * mark.column + line + "\n" for line in content)
    return text[:start] + block + text[start:]


def change_env(path, workload, key, value):
    text, docs, i, root = document(path, "Deployment", workload)
    keys = ("spec", "template", "spec", "containers")
    containers = docs[i]["spec"]["template"]["spec"]["containers"]
    indexes = [n for n, c in enumerate(containers) if c["name"] == CONTAINERS.get(workload, workload)]
    require(len(indexes) == 1)
    env = containers[indexes[0]]["env"]
    node = node_at(root, *keys, indexes[0], "env")
    matches = [n for n, e in enumerate(env) if e["name"] == key]
    require(len(matches) <= 1)
    old = None
    if matches:
        at = matches[0]
        require(set(env[at]) == {"name", "value"}, "Referências externas são protegidas.")
        old = env[at]["value"]
        require(old in allowed_env(workload)[key] and old != value)
        new = replace(text, node_at(node, at, "value"), value)
        env[at]["value"] = value
    else:
        new = insert_before(text, node, [f"- name: {key}", f"  value: {json.dumps(value)}"])
        env.insert(0, {"name": key, "value": value})
    store(path, new, docs)
    return old


def change_config(path, workload, key, value):
    cm, data, _ = CONFIG[workload]
    text, docs, i, root = document(path, "ConfigMap", cm)
    scalar = node_at(root, "data", data)
    require(scalar.style == "|")
    profile = docs[i]["data"][data]
    before = yaml.safe_load(profile)
    old = before.get(key)
    require(old in ZONES and value != old)
    updated = replace(profile, node_at(yaml.compose(profile), key), value)
    before[key] = value
    require(yaml.safe_load(updated) == before)
    # Preserve untouched lines of the embedded YAML exactly, including comments.
    idx = node_at(yaml.compose(profile), key).start_mark.line
    lines = text.splitlines(keepends=True)
    line = scalar.start_mark.line + 1 + idx
    old_line = profile.splitlines()[idx]
    require(lines[line].rstrip("\n").endswith(old_line))
    lines[line] = lines[line][:-(len(old_line) + 1)] + updated.splitlines()[idx] + "\n"
    docs[i]["data"][data] = updated
    store(path, "".join(lines), docs)
    return old


def restart(path, workload, marker):
    text, docs, i, root = document(path, "Deployment", workload)
    meta = docs[i]["spec"]["template"]["metadata"]
    key = "homelab.greis.dev.br/ops-restart"
    old = meta.get("annotations", {}).get(key)
    node = node_at(root, "spec", "template", "metadata")
    if old is not None:
        require(re.fullmatch("[a-f0-9]{24}", old))
        new = replace(text, node_at(node, "annotations", key), marker)
    elif "annotations" in meta:
        new = insert_before(text, node_at(node, "annotations"), [f'{key}: "{marker}"'])
    else:
        new = insert_before(text, node, ["annotations:", f'  {key}: "{marker}"'])
    meta.setdefault("annotations", {})[key] = marker
    store(path, new, docs)
    return {"annotation": key, "before": old, "after": marker}


def trigger(path, workload, marker):
    text, docs, i, _ = document(path, "CronJob", workload)
    cron = docs[i]
    require(not cron["spec"].get("suspend") and not any(
        d and d["kind"] == "Job" for d in docs), "CronJob suspenso ou execução já registrada.")
    template = cron["spec"]["jobTemplate"]
    metadata = copy.deepcopy(template.get("metadata", {}))
    metadata["name"] = f"{workload}-ops-{marker}"
    job = {"apiVersion": "batch/v1", "kind": "Job", "metadata": metadata, "spec": template["spec"]}
    docs.append(job)
    store(path, text.rstrip("\n") + "\n---\n" + yaml.safe_dump(job, sort_keys=False), docs)
    return {"job": metadata["name"], "template_sha256": digest(template),
            "cleanup": "Reverter a criação no Git após a execução ou após 90s."}


def prepare(root: Path, spoke, action, workload, key, value, head):
    check_target(spoke, workload, cron=action == "trigger")
    kube = root / "kubernetes"
    path = kube / ("apps/" + workload + ".yaml" if spoke == "spoke-mediaserver" else "deployment.yaml")
    marker = digest((head, action, workload, key, value))[:24]
    if action == "trigger":
        return trigger(path, workload, marker)
    if action == "restart":
        return restart(path, workload, marker)
    check_field(spoke, workload, action, key, value)
    update = {"field": key, "after": value}
    if action == "env":
        update["before"] = change_env(path, workload, key, value)
    else:
        update["before"] = change_config(kube / "configmap.yaml", workload, key, value)
        update["restart"] = restart(path, workload, marker)
    return update
