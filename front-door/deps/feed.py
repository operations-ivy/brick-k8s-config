"""deps.brick.nozdormu.cloud's live half: what runs where, and what talks to
what, read from the Kubernetes API every ten minutes and written as
cluster.json into the ConfigMap deps-feed, which Caddy serves beside the page.
The curated half (hosts off the cluster, the network, the internet services,
the data flows) is topology.yaml.

What it finds out by itself:

- nodes, workloads (a pod's top owner: Deployment, StatefulSet, DaemonSet,
  CronJob, or what else owns it), pods, services, ingresses (and Traefik
  IngressRoutes), claims and volumes, Argo CD applications;
- edges: a service to the workloads its selector picks, an ingress host to its
  services, a workload to its claims, an Argo app to what it deploys, and a
  workload to every service, curated host (by address) or internet service
  (by domain) named in its containers' env, args or mounted ConfigMaps.

Only where a reference was found goes into the feed (`env LOKI_URL`,
`configmap alloy-config`), never the value: nothing read here is shown. Secrets
aren't read at all. Standard library only; run by the CronJob deps-feed
(front-door/deps.yaml) on a stock Python image.

    python3 feed.py                                   # in the cluster: write the ConfigMap
    python3 feed.py --stdout --api http://127.0.0.1:8001 --topology topology.yaml
                                                      # anywhere, through `kubectl proxy`
"""

import argparse
import functools
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

NAMESPACE = "front-door"
CONFIGMAP = "deps-feed"
KUBE = "https://kubernetes.default.svc"
SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
PUSHGATEWAY = os.environ.get("PUSHGATEWAY_URL", "http://pushgateway-prometheus-pushgateway.monitoring:9091")
TOPOLOGY = Path(os.environ.get("DEPS_TOPOLOGY", "/opt/deps-site/topology.yaml"))
PROMETHEUS = os.environ.get("PROMETHEUS_URL", "http://kube-prometheus-stack-prometheus.monitoring:9090")
# Real disks only: not the RAM, image or boot filesystems.
FS_SELECTOR = 'fstype!~"tmpfs|overlay|ramfs|squashfs|vfat|nsfs|fuse.*",mountpoint!~"/boot.*|/run.*|/var/lib/kubelet/.*"'

# What the feed lists, by API path. The ClusterRole in deps.yaml grants these.
LISTS = {
    "nodes": "/api/v1/nodes",
    "pods": "/api/v1/pods",
    "services": "/api/v1/services",
    "configmaps": "/api/v1/configmaps",
    "pvcs": "/api/v1/persistentvolumeclaims",
    "pvs": "/api/v1/persistentvolumes",
    "replicasets": "/apis/apps/v1/replicasets",
    "deployments": "/apis/apps/v1/deployments",
    "statefulsets": "/apis/apps/v1/statefulsets",
    "daemonsets": "/apis/apps/v1/daemonsets",
    "jobs": "/apis/batch/v1/jobs",
    "cronjobs": "/apis/batch/v1/cronjobs",
    "ingresses": "/apis/networking.k8s.io/v1/ingresses",
}
# Lists the cluster may not have (a CRD): an empty list if they're missing.
OPTIONAL_LISTS = {
    "ingressroutes": "/apis/traefik.io/v1alpha1/ingressroutes",
    "applications": "/apis/argoproj.io/v1alpha1/applications",
}

# A service named in config: name.namespace, optionally .svc[.cluster.local],
# then a port, a path or the end. Same-namespace short names only with a port
# or a scheme (`http://loki:3100`): a bare word is too often something else.
LABEL = r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?"  # one DNS label
SVC_FQDN = re.compile(rf"(?<![\w.-])({LABEL})\.({LABEL})(?:\.svc(?:\.cluster\.local)?)?(?=[:/\s\"',;]|$)")
SVC_SHORT = re.compile(rf"(?:://|@)({LABEL}):\d{{2,5}}\b")
IPV4 = re.compile(r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3})(?![\d.])")
# ConfigMap keys that are served content, not configuration (a site's assets):
# what they mention isn't a connection.
ASSET_SUFFIXES = (".json", ".js", ".css", ".html", ".svg", ".txt", ".woff", ".woff2")
# ConfigMaps that name things without talking to them.
IGNORED_CONFIGMAPS = {
    "kube-system/coredns": "NodeHosts lists every node's name and address: DNS records, not traffic",
    "front-door/deps-site": "this site's curated topology names every host and service: a map, not traffic",
    "front-door/timeline-site": "the timeline's history mentions hosts by name: prose, not traffic",
}

Get = Callable[[str], Any]


# --- reading the API ---------------------------------------------------------

def in_cluster() -> tuple[dict[str, str], ssl.SSLContext]:
    """The ServiceAccount's auth header and the cluster's CA, for calls to KUBE."""
    token = Path(f"{SA_DIR}/token").read_text().strip()
    return {"Authorization": f"Bearer {token}"}, ssl.create_default_context(cafile=f"{SA_DIR}/ca.crt")


def kube_get(api: str | None) -> Get:
    """A GET against the API: in the cluster with the ServiceAccount's token, or
    plain HTTP through `kubectl proxy` when `api` is given."""
    if api:
        def get(path: str) -> Any:
            with urllib.request.urlopen(f"{api}{path}", timeout=60) as reply:
                return json.load(reply)
        return get
    auth, ctx = in_cluster()

    def get(path: str) -> Any:
        req = urllib.request.Request(f"{KUBE}{path}", headers=auth)
        with urllib.request.urlopen(req, timeout=60, context=ctx) as reply:
            return json.load(reply)
    return get


def read_cluster(get: Get) -> dict[str, list[dict]]:
    found = {key: get(path)["items"] for key, path in LISTS.items()}
    for key, path in OPTIONAL_LISTS.items():
        try:
            found[key] = get(path)["items"]
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            found[key] = []
    return found


# --- small helpers -----------------------------------------------------------

def ref(ns: str | None, name: str) -> str:
    return f"{ns}/{name}" if ns else name


def meta_ref(obj: dict) -> str:
    m = obj["metadata"]
    return ref(m.get("namespace"), m["name"])


UNITS = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "Pi": 2**50,
         "k": 10**3, "M": 10**6, "G": 10**9, "T": 10**12, "P": 10**15}


def quantity(text: str | None) -> float:
    """A Kubernetes quantity as a number: '250m' -> 0.25, '1Gi' -> 1073741824."""
    if not text:
        return 0.0
    if text.endswith("m"):
        return float(text[:-1]) / 1000
    for suffix in sorted(UNITS, key=len, reverse=True):
        if text.endswith(suffix):
            return float(text[: -len(suffix)]) * UNITS[suffix]
    return float(text)


def selects(selector: dict | None, labels: dict | None) -> bool:
    """A plain matchLabels-style selector against labels; an empty one picks nothing."""
    return bool(selector) and all((labels or {}).get(k) == v for k, v in selector.items())


# --- workloads ---------------------------------------------------------------

def owner_index(data: dict[str, list[dict]]) -> dict[tuple[str, str, str], tuple[str, str]]:
    """(kind, namespace, name) of a ReplicaSet or Job -> its own owner (kind, name)."""
    index = {}
    for key, kind in (("replicasets", "ReplicaSet"), ("jobs", "Job")):
        for obj in data[key]:
            owners = obj["metadata"].get("ownerReferences") or []
            if owners:
                index[(kind, obj["metadata"]["namespace"], obj["metadata"]["name"])] = (owners[0]["kind"], owners[0]["name"])
    return index


def top_owner(pod: dict, owners: dict) -> tuple[str, str]:
    """The workload a pod belongs to: (kind, name). A bare pod is its own."""
    ns = pod["metadata"]["namespace"]
    refs = pod["metadata"].get("ownerReferences") or []
    if not refs:
        return "Pod", pod["metadata"]["name"]
    kind, name = refs[0]["kind"], refs[0]["name"]
    while (kind, ns, name) in owners:
        kind, name = owners[(kind, ns, name)]
    return kind, name


def container_specs(pod_spec: dict) -> list[dict]:
    return (pod_spec.get("initContainers") or []) + (pod_spec.get("containers") or [])


def pod_spec_of(obj: dict, kind: str) -> dict:
    spec = obj.get("spec", {})
    if kind == "CronJob":
        return spec.get("jobTemplate", {}).get("spec", {}).get("template", {}).get("spec", {})
    return spec.get("template", {}).get("spec", {})


def requests_of(pod_spec: dict) -> tuple[float, float]:
    cpu = mem = 0.0
    for c in pod_spec.get("containers") or []:
        req = (c.get("resources") or {}).get("requests") or {}
        cpu += quantity(req.get("cpu"))
        mem += quantity(req.get("memory"))
    return cpu, mem


def workloads(data: dict[str, list[dict]]) -> tuple[dict[str, dict], dict[str, str]]:
    """Every workload by ref (namespace/name), and every pod's ref -> its workload's."""
    found: dict[str, dict] = {}
    for key, kind in (("deployments", "Deployment"), ("statefulsets", "StatefulSet"),
                      ("daemonsets", "DaemonSet"), ("cronjobs", "CronJob")):
        for obj in data[key]:
            spec = pod_spec_of(obj, kind)
            status = obj.get("status", {})
            wanted = (obj.get("spec", {}).get("replicas") if kind in ("Deployment", "StatefulSet")
                      else status.get("desiredNumberScheduled"))
            found[meta_ref(obj)] = {
                "id": meta_ref(obj), "ns": obj["metadata"]["namespace"], "name": obj["metadata"]["name"],
                "kind": kind, "wanted": wanted,
                "ready": status.get("readyReplicas", status.get("numberReady")),
                "schedule": obj.get("spec", {}).get("schedule"),
                "suspended": obj.get("spec", {}).get("suspend") or None,
                "images": sorted({c["image"] for c in container_specs(spec)}),
                "labels": (obj.get("spec", {}).get("template", {}).get("metadata", {}).get("labels") or {}),
                "nodeSelector": spec.get("nodeSelector") or None,
                "pods": [], "nodes": [],
                "_spec": spec,
            }
    owners = owner_index(data)
    pod_owner = {}
    for pod in data["pods"]:
        ns = pod["metadata"]["namespace"]
        kind, name = top_owner(pod, owners)
        wid = ref(ns, name)
        if wid not in found:  # owned by something else (a StrimziPodSet), or bare
            found[wid] = {"id": wid, "ns": ns, "name": name, "kind": kind, "wanted": None, "ready": None,
                          "schedule": None, "suspended": None,
                          "images": sorted({c["image"] for c in container_specs(pod["spec"])}),
                          "labels": pod["metadata"].get("labels") or {}, "nodeSelector": None,
                          "pods": [], "nodes": [], "_spec": pod["spec"]}
        pod_owner[meta_ref(pod)] = wid
    return found, pod_owner


def pods(data: dict[str, list[dict]], pod_owner: dict[str, str]) -> list[dict]:
    out = []
    for pod in data["pods"]:
        cpu, mem = requests_of(pod["spec"])
        statuses = pod.get("status", {}).get("containerStatuses") or []
        out.append({
            "id": meta_ref(pod), "ns": pod["metadata"]["namespace"], "name": pod["metadata"]["name"],
            "workload": pod_owner[meta_ref(pod)], "node": pod["spec"].get("nodeName"),
            "phase": pod.get("status", {}).get("phase"),
            "ready": all(s.get("ready") for s in statuses) if statuses else False,
            "restarts": sum(s.get("restartCount", 0) for s in statuses),
            "cpu": round(cpu, 3), "mem": int(mem),
            "started": pod.get("status", {}).get("startTime"),
        })
    return out


# --- references in config ----------------------------------------------------

def config_texts(spec: dict, configmaps: dict[str, dict], ns: str) -> Iterable[tuple[str, str]]:
    """(where, text) for every string a workload's containers are configured with:
    env values, command and args, envFrom and mounted ConfigMaps. Not Secrets."""
    for c in container_specs(spec):
        for e in c.get("env") or []:
            if "value" in e:
                yield f"env {e['name']}", str(e["value"])
        for part in ("command", "args"):
            for arg in c.get(part) or []:
                yield f"{part} of {c['name']}", str(arg)
        for src in c.get("envFrom") or []:
            if name := (src.get("configMapRef") or {}).get("name"):
                for key, value in configmap_items(configmaps, ns, name):
                    yield f"configmap {name}", f"{key}={value}"
    for vol in spec.get("volumes") or []:
        names = [(vol.get("configMap") or {}).get("name")]
        names += [(s.get("configMap") or {}).get("name") for s in (vol.get("projected") or {}).get("sources") or []]
        for name in filter(None, names):
            for _, value in configmap_items(configmaps, ns, name):
                yield f"configmap {name}", value


def configmap_items(configmaps: dict[str, dict], ns: str, name: str) -> list[tuple[str, str]]:
    """A ConfigMap's configuration: not served assets, not the ignored ones."""
    if ref(ns, name) in IGNORED_CONFIGMAPS or not (cm := configmaps.get(ref(ns, name))):
        return []
    return [(k, v) for k, v in (cm.get("data") or {}).items() if not k.lower().endswith(ASSET_SUFFIXES)]


@functools.cache
def name_pattern(names: frozenset[str]) -> re.Pattern[str] | None:
    """Whole-word match for any of the curated host names (built once per set)."""
    if not names:
        return None
    return re.compile(r"(?<![\w.-])(" + "|".join(map(re.escape, sorted(names))) + r")(?![\w-])")


def references(texts: Iterable[tuple[str, str]], ns: str, services: set[str],
               addresses: dict[str, str], domains: dict[str, str]) -> dict[str, set[str]]:
    """Target -> where it was named. Targets: `svc:<ns>/<name>` for a known
    service, `host:<id>` for a curated host's address or name, `ext:<id>` for a
    curated internet service's domain. Names (keys in `addresses` without a
    digit-dot shape) match as whole words."""
    found: dict[str, set[str]] = {}
    names = {k: v for k, v in addresses.items() if not IPV4.fullmatch(k)}
    name_re = name_pattern(frozenset(names))
    for where, text in texts:
        for name, other_ns in SVC_FQDN.findall(text):
            if f"{other_ns}/{name}" in services:
                found.setdefault(f"svc:{other_ns}/{name}", set()).add(where)
        for name in SVC_SHORT.findall(text):
            if f"{ns}/{name}" in services:
                found.setdefault(f"svc:{ns}/{name}", set()).add(where)
        for ip in IPV4.findall(text):
            if ip in addresses:
                found.setdefault(f"host:{addresses[ip]}", set()).add(where)
        if name_re:
            for name in name_re.findall(text.lower()):
                found.setdefault(f"host:{names[name]}", set()).add(where)
        lowered = text.lower()
        for domain, ext in domains.items():
            if domain in lowered:
                found.setdefault(f"ext:{ext}", set()).add(where)
    return found


# --- the rest of the picture -------------------------------------------------

def nodes(data: dict[str, list[dict]]) -> list[dict]:
    out = []
    for n in data["nodes"]:
        labels = n["metadata"].get("labels") or {}
        info = n.get("status", {}).get("nodeInfo", {})
        conditions = {c["type"]: c["status"] for c in n.get("status", {}).get("conditions") or []}
        alloc = n.get("status", {}).get("allocatable") or {}
        out.append({
            "id": n["metadata"]["name"],
            "roles": sorted(k.split("/", 1)[1] for k in labels if k.startswith("node-role.kubernetes.io/")),
            "arch": labels.get("kubernetes.io/arch"), "version": info.get("kubeletVersion"),
            "os": info.get("osImage"), "kernel": info.get("kernelVersion"),
            "address": next((a["address"] for a in n.get("status", {}).get("addresses") or []
                             if a["type"] == "InternalIP"), None),
            "ready": conditions.get("Ready") == "True",
            "pressure": sorted(t for t, s in conditions.items() if t != "Ready" and s == "True"),
            "unschedulable": bool(n.get("spec", {}).get("unschedulable")),
            "taints": [f"{t['key']}={t.get('value', '')}:{t['effect']}" for t in n.get("spec", {}).get("taints") or []],
            "labels": {k: v for k, v in labels.items() if k.startswith("chuck.io/")},
            "cpu": quantity(alloc.get("cpu")), "mem": int(quantity(alloc.get("memory"))),
            "maxPods": int(quantity(alloc.get("pods"))),
        })
    return out


def services(data: dict[str, list[dict]], wls: dict[str, dict]) -> list[dict]:
    out = []
    for s in data["services"]:
        ns = s["metadata"]["namespace"]
        spec = s.get("spec", {})
        selector = spec.get("selector")
        out.append({
            "id": meta_ref(s), "ns": ns, "name": s["metadata"]["name"], "type": spec.get("type"),
            "ports": [f"{p.get('port')}/{p.get('protocol', 'TCP')}" for p in spec.get("ports") or []],
            "external": [i.get("ip") or i.get("hostname") for i in
                         (s.get("status", {}).get("loadBalancer", {}).get("ingress") or [])] or None,
            "workloads": sorted(w["id"] for w in wls.values() if w["ns"] == ns and selects(selector, w["labels"])),
        })
    return out


HOST_RULE = re.compile(r"Host\(`([^`]+)`\)")


def routes(data: dict[str, list[dict]]) -> list[dict]:
    """Each host name the cluster answers, and the services behind it."""
    out = []
    for ing in data["ingresses"]:
        ns = ing["metadata"]["namespace"]
        for rule in ing.get("spec", {}).get("rules") or []:
            backends = sorted({ref(ns, p["backend"]["service"]["name"])
                               for p in (rule.get("http") or {}).get("paths") or [] if "service" in p.get("backend", {})})
            out.append({"host": rule.get("host"), "via": f"ingress {meta_ref(ing)}", "services": backends})
    for ir in data["ingressroutes"]:
        ns = ir["metadata"]["namespace"]
        for route in ir.get("spec", {}).get("routes") or []:
            for host in HOST_RULE.findall(route.get("match", "")):
                out.append({"host": host, "via": f"ingressroute {meta_ref(ir)}",
                            "services": sorted({ref(s.get("namespace", ns), s["name"]) for s in route.get("services") or []})})
    return sorted(out, key=lambda r: r["host"] or "")


def pv_node(pv: dict) -> str | None:
    """The node a local volume lives on, from its node affinity."""
    for term in (pv.get("spec", {}).get("nodeAffinity", {}).get("required", {}).get("nodeSelectorTerms") or []):
        for expr in term.get("matchExpressions") or []:
            if expr.get("key") == "kubernetes.io/hostname" and expr.get("values"):
                return expr["values"][0]
    return None


def pv_path(pv: dict) -> str | None:
    """Where a local or hostPath volume lives on its node."""
    return (pv["spec"].get("local") or pv["spec"].get("hostPath") or {}).get("path")


def pv_fields(pv: dict | None) -> dict:
    """What a volume row says about its PV (all None without one)."""
    if not pv:
        return {"pv": None, "reclaim": None, "node": None, "path": None}
    return {"pv": pv["metadata"]["name"], "reclaim": pv["spec"].get("persistentVolumeReclaimPolicy"),
            "node": pv_node(pv), "path": pv_path(pv)}


def volumes(data: dict[str, list[dict]], pod_list: list[dict], wls: dict[str, dict]) -> list[dict]:
    pvs = {pv["metadata"]["name"]: pv for pv in data["pvs"]}
    users: dict[str, set[str]] = {}
    for pod in data["pods"]:
        for vol in pod["spec"].get("volumes") or []:
            if claim := (vol.get("persistentVolumeClaim") or {}).get("claimName"):
                users.setdefault(ref(pod["metadata"]["namespace"], claim), set()).add(meta_ref(pod))
    # Claims a workload asks for even with no pod running (a CronJob between runs).
    for w in wls.values():
        for vol in w["_spec"].get("volumes") or []:
            if claim := (vol.get("persistentVolumeClaim") or {}).get("claimName"):
                users.setdefault(ref(w["ns"], claim), set()).add(f"workload:{w['id']}")
    pod_wl = {p["id"]: p["workload"] for p in pod_list}
    out, claimed = [], set()
    for pvc in data["pvcs"]:
        cid = meta_ref(pvc)
        pv = pvs.get(pvc.get("spec", {}).get("volumeName") or "")
        if pv:
            claimed.add(pv["metadata"]["name"])
        who = users.get(cid, set())
        out.append({
            "id": cid, "ns": pvc["metadata"]["namespace"], "name": pvc["metadata"]["name"],
            "phase": pvc.get("status", {}).get("phase"),
            "size": int(quantity((pvc.get("status", {}).get("capacity") or {}).get("storage")
                                 or pvc["spec"].get("resources", {}).get("requests", {}).get("storage"))),
            "class": pvc["spec"].get("storageClassName"),
            **pv_fields(pv),
            "workloads": sorted({pod_wl.get(u, u.removeprefix("workload:")) for u in who}),
            "pods": sorted(u for u in who if not u.startswith("workload:")),
        })
    for pv in data["pvs"]:  # Released or otherwise unclaimed volumes
        if pv["metadata"]["name"] not in claimed:
            out.append({"id": f"pv/{pv['metadata']['name']}", "ns": None, "name": pv["metadata"]["name"],
                        "phase": pv.get("status", {}).get("phase"),
                        "size": int(quantity(pv["spec"].get("capacity", {}).get("storage"))),
                        "class": pv["spec"].get("storageClassName"), **pv_fields(pv),
                        "workloads": [], "pods": []})
    return out


def applications(data: dict[str, list[dict]]) -> tuple[list[dict], dict[str, str]]:
    """Argo CD apps, and each workload's (or service's, ingress's) app by ref."""
    out, owned = [], {}
    for app in data["applications"]:
        spec, status = app.get("spec", {}), app.get("status", {})
        sources = spec.get("sources") or ([spec["source"]] if spec.get("source") else [])
        for r in status.get("resources") or []:
            owned[f"{r.get('kind')}:{ref(r.get('namespace'), r['name'])}"] = app["metadata"]["name"]
        out.append({
            "id": app["metadata"]["name"], "namespace": spec.get("destination", {}).get("namespace"),
            "sources": [{"repo": s.get("repoURL"), "path": s.get("path"), "chart": s.get("chart"),
                         "revision": s.get("targetRevision")} for s in sources],
            "sync": status.get("sync", {}).get("status"), "health": status.get("health", {}).get("status"),
            "resources": len(status.get("resources") or []),
        })
    return out, owned


def curated_targets(topology_text: str) -> tuple[dict[str, str], dict[str, str]]:
    """From topology.yaml without a YAML parser (stdlib only): each host's
    addresses and each internet service's domains, as `address: id`, `domain: id`.

    It reads the keys the file keeps on one line each for this, each after its
    item's `- id:` line: `addresses: [a, b]` and `names: [n]` under a host (both
    returned in the first dict), `domains: [x, y]` under an internet service."""
    addresses, domains, current = {}, {}, None
    for line in topology_text.splitlines():
        if m := re.match(r"\s*- id:\s*([\w.-]+)", line):
            current = m.group(1)
        elif current and (m := re.match(r"\s*(addresses|names|domains):\s*\[(.*)\]", line)):
            for item in filter(None, (v.strip().strip("'\"") for v in m.group(2).split(","))):
                (domains if m.group(1) == "domains" else addresses)[item.lower()] = current
    return addresses, domains


# --- the feed ----------------------------------------------------------------

def feed(data: dict[str, list[dict]], topology_text: str = "", now: float | None = None,
         prometheus: dict | None = None) -> dict:
    wls, pod_owner = workloads(data)
    pod_list = pods(data, pod_owner)
    for p in pod_list:
        w = wls[p["workload"]]
        w["pods"].append(p["id"])
        if p["node"] and p["node"] not in w["nodes"]:
            w["nodes"].append(p["node"])
    svc_list = services(data, wls)
    svc_ids = {s["id"] for s in svc_list}
    configmaps = {meta_ref(cm): cm for cm in data["configmaps"]}
    addresses, domains = curated_targets(topology_text)
    apps, owned = applications(data)
    vols = volumes(data, pod_list, wls)
    edges = []
    for w in wls.values():
        own = {f"svc:{s['id']}" for s in svc_list if w["id"] in s["workloads"]}
        found = references(config_texts(w["_spec"], configmaps, w["ns"]), w["ns"], svc_ids, addresses, domains)
        for target, where in sorted(found.items()):
            if target in own:
                continue  # its own service
            edges.append({"from": f"wl:{w['id']}", "to": target, "kind": "config", "where": sorted(where)})
        w["app"] = owned.get(f"{w['kind']}:{w['id']}") or owned.get(f"Kafka:{w['id']}")
        for internal in ("_spec", "labels"):
            w.pop(internal)
    for s in svc_list:
        s["app"] = owned.get(f"Service:{s['id']}")
    return {
        "generated": datetime.fromtimestamp(time.time() if now is None else now, timezone.utc).isoformat(timespec="seconds"),
        "nodes": nodes(data),
        "workloads": sorted(wls.values(), key=lambda w: w["id"]),
        "pods": pod_list,
        "services": svc_list,
        "routes": routes(data),
        "volumes": vols,
        "apps": apps,
        "edges": edges,
        **(prometheus or {"disks": [], "exporters": []}),
    }


# --- from Prometheus (best effort) -----------------------------------------

def prom_query(query: str, base: str = PROMETHEUS) -> list[dict]:
    url = f"{base}/api/v1/query?" + urllib.parse.urlencode({"query": query})
    with urllib.request.urlopen(url, timeout=20) as reply:
        return json.load(reply)["data"]["result"]


def host_of(metric: dict) -> str | None:
    """The host a node-exporter series is from: the cluster's relabelled `node`,
    the exporter's own `nodename`, or the instance's host part."""
    return metric.get("node") or metric.get("nodename") or (metric.get("instance") or "").split(":")[0] or None


def disks(query: Callable[[str], list[dict]] = prom_query) -> list[dict]:
    """Every host's real filesystems from node-exporter: size and free bytes.
    Mount points of the same device are one disk, named by its first mount."""
    size = query(f"node_filesystem_size_bytes{{{FS_SELECTOR}}}")
    free = {(host_of(r["metric"]), r["metric"]["mountpoint"]): float(r["value"][1])
            for r in query(f"node_filesystem_avail_bytes{{{FS_SELECTOR}}}")}
    out: dict[tuple[str, str], dict] = {}
    for r in sorted(size, key=lambda r: len(r["metric"]["mountpoint"])):
        m = r["metric"]
        host, device = host_of(m), m.get("device")
        if not host:
            continue
        if (host, device) in out:
            out[(host, device)]["mounts"].append(m["mountpoint"])
            continue
        out[(host, device)] = {"host": host, "device": device, "fstype": m.get("fstype"),
                               "mounts": [m["mountpoint"]], "size": int(float(r["value"][1])),
                               "free": int(free.get((host, m["mountpoint"]), 0))}
    return sorted(out.values(), key=lambda d: (d["host"], d["mounts"][0]))


def exporters(query: Callable[[str], list[dict]] = prom_query) -> list[dict]:
    """Whether each host's node-exporter answers: the hosts off the cluster have
    no other live signal here."""
    up = {r["metric"].get("instance"): r["value"][1] == "1" for r in query('up{job=~".*node.*"}')}
    names = {r["metric"].get("instance"): host_of(r["metric"]) for r in query('node_uname_info')}
    return sorted(({"host": names.get(inst) or inst.split(":")[0], "up": ok} for inst, ok in up.items()),
                  key=lambda e: e["host"])


def from_prometheus(query: Callable[[str], list[dict]] = prom_query) -> dict:
    try:
        return {"disks": disks(query), "exporters": exporters(query)}
    except (OSError, ValueError, KeyError) as e:
        print(f"deps-feed: Prometheus unreadable, no disks or exporters: {e}", file=sys.stderr)
        return {"disks": [], "exporters": []}


# --- writing it --------------------------------------------------------------

def kube_write(text: str) -> None:
    """Create or replace the ConfigMap Caddy serves cluster.json from."""
    auth, ctx = in_cluster()
    body = {"apiVersion": "v1", "kind": "ConfigMap",
            "metadata": {"name": CONFIGMAP, "namespace": NAMESPACE, "labels": {"app.kubernetes.io/name": "deps-feed"}},
            "data": {"cluster.json": text}}
    base = f"/api/v1/namespaces/{NAMESPACE}/configmaps"
    for method, path in (("PUT", f"{base}/{CONFIGMAP}"), ("POST", base)):
        req = urllib.request.Request(f"{KUBE}{path}", method=method, data=json.dumps(body).encode(),
                                     headers={**auth, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30, context=ctx) as reply:
                reply.read()  # the API server logs errors if we hang up mid-reply
                return
        except urllib.error.HTTPError as e:
            if not (method == "PUT" and e.code == 404):
                raise RuntimeError(f"writing ConfigMap {CONFIGMAP}: HTTP {e.code}") from e


def push_metrics(data: dict | None, size: int = 0) -> None:
    """Best effort: the job's result for Grafana and alerts; None for a failed run."""
    lines = [f"deps_feed_success {0 if data is None else 1}"]
    if data is not None:
        lines += [f"deps_feed_last_success_timestamp_seconds {time.time():.0f}",
                  f"deps_feed_bytes {size}", f"deps_feed_edges {len(data['edges'])}",
                  f"deps_feed_workloads {len(data['workloads'])}"]
    req = urllib.request.Request(f"{PUSHGATEWAY}/metrics/job/deps-feed", method="PUT",
                                 data=("\n".join(lines) + "\n").encode())
    try:
        with urllib.request.urlopen(req, timeout=10):
            pass
    except OSError as e:
        print(f"deps-feed: no metrics pushed: {e}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stdout", action="store_true", help="print cluster.json instead of writing the ConfigMap")
    parser.add_argument("--api", help="the API's address without auth, e.g. kubectl proxy's http://127.0.0.1:8001")
    parser.add_argument("--topology", type=Path, default=TOPOLOGY, help="the curated topology.yaml")
    parser.add_argument("--prometheus", help="Prometheus's address, if not the in-cluster one")
    args = parser.parse_args()
    try:
        topology_text = args.topology.read_text()
    except OSError as e:
        print(f"deps-feed: no topology read, no host or internet edges: {e}", file=sys.stderr)
        topology_text = ""
    try:
        data = feed(read_cluster(kube_get(args.api)), topology_text, prometheus=from_prometheus(
            (lambda q: prom_query(q, args.prometheus)) if args.prometheus else prom_query))
    except (OSError, ValueError, KeyError) as e:
        print(f"deps-feed: the API unreadable, the last feed stays: {e}", file=sys.stderr)
        if not args.stdout:
            push_metrics(None)
        return 1
    text = json.dumps(data, separators=(",", ":"))
    if args.stdout:
        print(text)
        return 0
    kube_write(text)
    push_metrics(data, len(text))
    print(f"deps-feed: {len(data['workloads'])} workloads, {len(data['edges'])} edges, {len(text)} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
