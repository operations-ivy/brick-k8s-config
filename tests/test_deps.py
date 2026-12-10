"""deps.brick.nozdormu.cloud: the feed job (front-door/deps/feed.py), the curated
topology, the generated ConfigMaps and their wiring into Caddy:
    python3 -m unittest discover -s tests -v
"""

import graphlib
import importlib.util
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEPS = ROOT / "front-door/deps"

spec = importlib.util.spec_from_file_location("deps_feed", DEPS / "feed.py")
feed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(feed)

TOPOLOGY_TEXT = (DEPS / "topology.yaml").read_text()
TOPOLOGY = yaml.safe_load(TOPOLOGY_TEXT)


def obj(namespace: str | None, name: str, **extra) -> dict:
    meta = {"name": name, **({"namespace": namespace} if namespace else {}), **extra.pop("meta", {})}
    return {"metadata": meta, **extra}


def pod_spec(env=None, volumes=None, containers=None) -> dict:
    return {"containers": containers or [{"name": "c", "image": "img:1", "env": env or [],
                                          "resources": {"requests": {"cpu": "100m", "memory": "64Mi"}}}],
            "volumes": volumes or []}


def has_cycle(hops: list[dict]) -> bool:
    graph: dict[str, set[str]] = {}
    for hop in hops:
        graph.setdefault(hop["to"], set()).add(hop["from"])
    try:
        graphlib.TopologicalSorter(graph).prepare()
    except graphlib.CycleError:
        return True
    return False


def cluster() -> dict:
    """A small cluster: an app that names loki, a host and a domain; loki with a
    service and a claim; a CronJob; a pod owned by something else; an ingress."""
    app_spec = pod_spec(env=[{"name": "LOKI_URL", "value": "http://loki.monitoring.svc:3100/push"},
                             {"name": "PI", "value": "brick69"},
                             {"name": "UPLOAD", "value": "https://api.wigle.net/file"},
                             {"name": "TOKEN", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}}],
                        volumes=[{"name": "cfg", "configMap": {"name": "app-config"}}])
    return {
        "nodes": [obj(None, "brick2000", status={"nodeInfo": {"kubeletVersion": "v1.36.7+k3s1"},
                                                 "conditions": [{"type": "Ready", "status": "True"}],
                                                 "allocatable": {"cpu": "4", "memory": "8Gi", "pods": "110"},
                                                 "addresses": [{"type": "InternalIP", "address": "10.77.0.21"}]},
                      meta={"labels": {"kubernetes.io/arch": "arm64", "chuck.io/storage-node": "true"}})],
        "deployments": [obj("apps", "app", spec={"replicas": 1, "template": {"metadata": {"labels": {"app": "app"}}, "spec": app_spec}},
                            status={"readyReplicas": 1})],
        "statefulsets": [obj("monitoring", "loki", spec={"replicas": 1, "template": {"metadata": {"labels": {"app": "loki"}},
                                                                                       "spec": pod_spec(volumes=[{"name": "d", "persistentVolumeClaim": {"claimName": "storage-loki-0"}}])}},
                             status={"readyReplicas": 1})],
        "daemonsets": [],
        "cronjobs": [obj("apps", "nightly", spec={"schedule": "0 3 * * *", "jobTemplate": {"spec": {"template": {"spec": pod_spec(
            env=[{"name": "PUSH", "value": "http://loki:3100"}])}}}})],
        "replicasets": [obj("apps", "app-5d9", meta={"ownerReferences": [{"kind": "Deployment", "name": "app"}]})],
        "jobs": [obj("apps", "nightly-1", meta={"ownerReferences": [{"kind": "CronJob", "name": "nightly"}]})],
        "pods": [
            obj("apps", "app-5d9-x", meta={"ownerReferences": [{"kind": "ReplicaSet", "name": "app-5d9"}]},
                spec={**app_spec, "nodeName": "brick2000"}, status={"phase": "Running", "containerStatuses": [{"ready": True, "restartCount": 2}]}),
            obj("monitoring", "loki-0", meta={"ownerReferences": [{"kind": "StatefulSet", "name": "loki"}], "labels": {"app": "loki"}},
                spec={**pod_spec(volumes=[{"name": "d", "persistentVolumeClaim": {"claimName": "storage-loki-0"}}]), "nodeName": "brick2000"},
                status={"phase": "Running", "containerStatuses": [{"ready": True, "restartCount": 0}]}),
            obj("brick-kafka", "kafka-kafka-0", meta={"ownerReferences": [{"kind": "StrimziPodSet", "name": "kafka-kafka"}]},
                spec={**pod_spec(), "nodeName": "brick2000"}, status={"phase": "Running", "containerStatuses": [{"ready": False}]}),
        ],
        "services": [obj("monitoring", "loki", spec={"type": "ClusterIP", "selector": {"app": "loki"}, "ports": [{"port": 3100}]}),
                     obj("apps", "app", spec={"selector": {"app": "app"}, "ports": [{"port": 80}]})],
        "configmaps": [obj("apps", "app-config", data={"app.yaml": "kafka: kafka-kafka-bootstrap.brick-kafka:9092\nrouter: 192.168.1.1\n",
                                                       "feed.json": '{"mentions": "192.168.1.224"}'}),
                       obj("kube-system", "coredns", data={"NodeHosts": "10.77.0.21 brick2000"})],
        "pvcs": [obj("monitoring", "storage-loki-0", spec={"volumeName": "pv-loki", "storageClassName": "local-path",
                                                           "resources": {"requests": {"storage": "10Gi"}}},
                     status={"phase": "Bound", "capacity": {"storage": "10Gi"}})],
        "pvs": [obj(None, "pv-loki", spec={"persistentVolumeReclaimPolicy": "Retain", "capacity": {"storage": "10Gi"},
                                           "hostPath": {"path": "/var/lib/rancher/k3s/storage/pvc-1_monitoring_storage-loki-0"},
                                           "nodeAffinity": {"required": {"nodeSelectorTerms": [{"matchExpressions": [
                                               {"key": "kubernetes.io/hostname", "operator": "In", "values": ["brick2000"]}]}]}}},
                    status={"phase": "Bound"}),
                obj(None, "pv-old", spec={"persistentVolumeReclaimPolicy": "Retain", "capacity": {"storage": "1Gi"}}, status={"phase": "Released"})],
        "ingresses": [obj("apps", "app", spec={"rules": [{"host": "app.brick.nozdormu.cloud", "http": {"paths": [
            {"backend": {"service": {"name": "app", "port": {"number": 80}}}}]}}]})],
        "ingressroutes": [obj("kubernetes-dashboard", "dash", spec={"routes": [
            {"match": "Host(`dashboard.brick.nozdormu.cloud`)", "services": [{"name": "kubernetes-dashboard", "port": 443}]}]})],
        "applications": [obj("argocd", "apps", spec={"source": {"repoURL": "https://github.com/x/y", "path": "k8s", "targetRevision": "main"}},
                             status={"sync": {"status": "Synced"}, "health": {"status": "Healthy"},
                                     "resources": [{"kind": "Deployment", "namespace": "apps", "name": "app"}]})],
    }


class FeedTest(unittest.TestCase):
    def setUp(self):
        self.data = feed.feed(cluster(), TOPOLOGY_TEXT, now=0)

    def edges(self, wl):
        return {e["to"]: e["where"] for e in self.data["edges"] if e["from"] == f"wl:{wl}"}

    def test_quantities(self):
        self.assertEqual(feed.quantity("250m"), 0.25)
        self.assertEqual(feed.quantity("1Gi"), 2**30)
        self.assertEqual(feed.quantity("2"), 2.0)
        self.assertEqual(feed.quantity(None), 0.0)

    def test_every_pod_has_its_top_workload(self):
        owners = {p["id"]: p["workload"] for p in self.data["pods"]}
        self.assertEqual(owners["apps/app-5d9-x"], "apps/app")
        self.assertEqual(owners["monitoring/loki-0"], "monitoring/loki")
        self.assertEqual(owners["brick-kafka/kafka-kafka-0"], "brick-kafka/kafka-kafka")
        kinds = {w["id"]: w["kind"] for w in self.data["workloads"]}
        self.assertEqual(kinds["brick-kafka/kafka-kafka"], "StrimziPodSet")
        self.assertEqual(kinds["apps/nightly"], "CronJob")

    def test_references_by_service_host_and_domain_with_where_not_what(self):
        found = self.edges("apps/app")
        self.assertEqual(found["svc:monitoring/loki"], ["env LOKI_URL"])
        self.assertEqual(found["host:brick69"], ["env PI"])
        self.assertEqual(found["ext:wigle"], ["env UPLOAD"])
        self.assertEqual(found["host:router"], ["configmap app-config"])
        # Only where, never the value.
        for e in self.data["edges"]:
            for where in e["where"]:
                self.assertRegex(where, r"^(env [A-Z_]+|configmap [\w.-]+|(command|args) of [\w-]+)$")

    def test_a_short_name_with_a_port_is_its_own_namespace(self):
        self.assertNotIn("svc:monitoring/loki", self.edges("apps/nightly"))  # loki:3100 in apps: no such service
        cron = {**cluster(), "services": cluster()["services"] + [obj("apps", "loki", spec={"selector": {"x": "y"}})]}
        data = feed.feed(cron, TOPOLOGY_TEXT, now=0)
        self.assertIn("svc:apps/loki", {e["to"] for e in data["edges"] if e["from"] == "wl:apps/nightly"})

    def test_served_assets_and_dns_records_are_not_references(self):
        # feed.json names brick9000's address, coredns lists the nodes: neither is traffic.
        self.assertNotIn("host:brick9000", self.edges("apps/app"))
        self.assertFalse(any(e["from"].startswith("wl:kube-system/") for e in self.data["edges"]))

    def test_the_sites_own_map_is_not_a_reference(self):
        data = cluster()
        data["configmaps"].append(obj("front-door", "deps-site", data={"topology.yaml": "addresses: [192.168.1.1]\n"}))
        data["deployments"].append(obj("front-door", "caddy", spec={"replicas": 1, "template": {"spec": pod_spec(
            volumes=[{"name": "deps", "projected": {"sources": [{"configMap": {"name": "deps-site"}}]}}])}}))
        edges = feed.feed(data, TOPOLOGY_TEXT, now=0)["edges"]
        self.assertFalse([e for e in edges if e["from"] == "wl:front-door/caddy"])

    def test_a_service_picks_its_workloads_and_no_edge_to_its_own(self):
        svc = {s["id"]: s for s in self.data["services"]}
        self.assertEqual(svc["monitoring/loki"]["workloads"], ["monitoring/loki"])
        self.assertNotIn("svc:apps/app", self.edges("apps/app"))

    def test_routes_from_ingresses_and_ingressroutes(self):
        routes = {r["host"]: r for r in self.data["routes"]}
        self.assertEqual(routes["app.brick.nozdormu.cloud"]["services"], ["apps/app"])
        self.assertEqual(routes["dashboard.brick.nozdormu.cloud"]["services"], ["kubernetes-dashboard/kubernetes-dashboard"])

    def test_volumes_with_node_users_and_the_released_one(self):
        vols = {v["id"]: v for v in self.data["volumes"]}
        loki = vols["monitoring/storage-loki-0"]
        self.assertEqual((loki["node"], loki["reclaim"], loki["size"]), ("brick2000", "Retain", 10 * 2**30))
        self.assertEqual(loki["workloads"], ["monitoring/loki"])
        self.assertEqual(vols["pv/pv-old"]["phase"], "Released")

    def test_argo_app_and_node_state(self):
        self.assertEqual({w["id"]: w.get("app") for w in self.data["workloads"]}["apps/app"], "apps")
        node = self.data["nodes"][0]
        self.assertEqual((node["ready"], node["arch"], node["labels"]), (True, "arm64", {"chuck.io/storage-node": "true"}))

    def test_nothing_internal_leaks_into_the_feed(self):
        text = json.dumps(self.data)
        for secret_ish in ("_spec", "valueFrom", "secretKeyRef", "http://loki", "api.wigle.net/file"):
            self.assertNotIn(secret_ish, text)

    def test_never_lists_secrets(self):
        self.assertFalse(any("secret" in path for path in {**feed.LISTS, **feed.OPTIONAL_LISTS}.values()))


class PrometheusTest(unittest.TestCase):
    def query(self, q):
        series = [({"node": "brick666", "device": "/dev/nvme1n1p1", "fstype": "ext4", "mountpoint": "/srv/data"}, 500),
                  ({"node": "brick666", "device": "/dev/nvme1n1p1", "fstype": "ext4", "mountpoint": "/var/lib/rancher/k3s/storage"}, 500),
                  ({"instance": "brick1982", "nodename": "brick1982", "device": "/dev/mmcblk0p2", "fstype": "ext4", "mountpoint": "/"}, 400)]
        if q.startswith("node_filesystem_size_bytes"):
            return [{"metric": m, "value": [0, str(v)]} for m, v in series]
        if q.startswith("node_filesystem_avail_bytes"):
            return [{"metric": m, "value": [0, str(v // 4)]} for m, v in series]
        if q.startswith("up"):
            return [{"metric": {"instance": "10.77.0.22:19100"}, "value": [0, "1"]}, {"metric": {"instance": "brick1982"}, "value": [0, "0"]}]
        if q.startswith("node_uname_info"):
            return [{"metric": {"instance": "10.77.0.22:19100", "node": "brick666"}, "value": [0, "1"]}]
        raise AssertionError(q)

    def test_one_disk_per_device_with_every_mount(self):
        disks = feed.disks(self.query)
        self.assertEqual([(d["host"], d["mounts"]) for d in disks],
                         [("brick1982", ["/"]), ("brick666", ["/srv/data", "/var/lib/rancher/k3s/storage"])])
        self.assertEqual(disks[1]["free"], 125)

    def test_exporters_by_host_name(self):
        self.assertEqual(feed.exporters(self.query), [{"host": "brick1982", "up": False}, {"host": "brick666", "up": True}])

    def test_prometheus_unreadable_is_empty_not_fatal(self):
        def broken(q):
            raise OSError("refused")
        self.assertEqual(feed.from_prometheus(broken), {"disks": [], "exporters": []})


class TopologyTest(unittest.TestCase):
    hosts = {h["id"] for h in TOPOLOGY["hosts"]}
    externals = {e["id"] for e in TOPOLOGY["externals"]}

    def test_the_feed_reads_the_same_addresses_and_domains_as_yaml(self):
        addresses, domains = feed.curated_targets(TOPOLOGY_TEXT)
        want_addr = {a.lower(): h["id"] for h in TOPOLOGY["hosts"] for a in h.get("addresses", []) + h.get("names", [])}
        want_dom = {d.lower(): e["id"] for e in TOPOLOGY["externals"] for d in e.get("domains", [])}
        self.assertEqual(addresses, want_addr)
        self.assertEqual(domains, want_dom)

    def test_ids_are_unique(self):
        ids = [x["id"] for x in TOPOLOGY["hosts"] + TOPOLOGY["externals"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(TOPOLOGY["flows"]), len({f["id"] for f in TOPOLOGY["flows"]}))

    def test_links_and_caddy_routes_point_at_known_hosts(self):
        for h in TOPOLOGY["hosts"]:
            for link in h.get("links", []):
                with self.subTest(host=h["id"], to=link["to"]):
                    self.assertIn(link["to"], self.hosts | {"internet"})
        for r in TOPOLOGY["caddy_routes"]:
            with self.subTest(r["host"]):
                self.assertTrue(r["to"] in self.hosts or re.fullmatch(r"[a-z0-9-]+/[a-z0-9-]+", r["to"]))

    def test_every_hop_names_something_the_page_knows(self):
        for f in TOPOLOGY["flows"]:
            for hop in f["hops"]:
                self.assertLessEqual(set(hop), {"from", "to", "data", "note", "src", "weight"}, hop)
                for ref in (hop["from"], hop["to"]):
                    with self.subTest(flow=f["id"], ref=ref):
                        self.assertTrue(ref in self.hosts or ref in self.externals
                                        or re.fullmatch(r"[a-z0-9-]+/[a-z0-9-]+", ref)
                                        or re.fullmatch(r"(topic|disk|thing):.+", ref), ref)

    def test_no_flow_loops(self):
        # A Sankey diagram can't draw a cycle: a reply goes in its hop's note.
        for f in TOPOLOGY["flows"]:
            with self.subTest(f["id"]):
                self.assertFalse(has_cycle(f["hops"]))

    def test_no_private_repos_or_secrets_named(self):
        for private in ("brick-k8s-secrets", "homelab/"):
            self.assertNotIn(private, TOPOLOGY_TEXT)


class WiringTest(unittest.TestCase):
    def test_the_generated_configmaps_are_up_to_date(self):
        result = subprocess.run([sys.executable, str(ROOT / "scripts/build-deps"), "--check"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_each_configmap_fits(self):
        for doc in yaml.safe_load_all((ROOT / "front-door/deps-site.yaml").read_text()):
            size = sum(len(v.encode()) for v in (doc.get("data") or {}).values()) + sum(len(v) for v in (doc.get("binaryData") or {}).values())
            with self.subTest(doc["metadata"]["name"]):
                self.assertLess(size, 900 * 1024)

    def test_caddy_serves_the_page_the_vendor_files_and_the_feed(self):
        text = (ROOT / "front-door/caddy.yaml").read_text()
        self.assertIn("@deps host deps.brick.nozdormu.cloud", text)
        self.assertIn("root * /srv/deps", text)
        docs = list(yaml.safe_load_all(text))
        deploy = next(d for d in docs if d and d["kind"] == "Deployment")
        vol = next(v for v in deploy["spec"]["template"]["spec"]["volumes"] if v["name"] == "deps")
        self.assertEqual([s["configMap"]["name"] for s in vol["projected"]["sources"]], ["deps-site", "deps-vendor", "deps-feed"])
        self.assertTrue(vol["projected"]["sources"][2]["configMap"]["optional"])

    def test_the_page_loads_only_its_own_files(self):
        html = (DEPS / "index.html").read_text()
        served = {"index.html", "deps.js", "topology.yaml"} | {p.name for p in (DEPS / "vendor").iterdir()}
        for src in re.findall(r'(?:src|href)="([^"#]+)"', html):
            with self.subTest(src):
                self.assertFalse(src.startswith(("http:", "https:", "//")), "no outside requests")
                if not src.startswith("data:"):
                    self.assertIn(src, served)

    def test_the_feed_reads_but_never_secrets(self):
        docs = list(yaml.safe_load_all((ROOT / "front-door/deps.yaml").read_text()))
        role = next(d for d in docs if d["kind"] == "ClusterRole")
        for rule in role["rules"]:
            self.assertNotIn("secrets", rule["resources"])
            self.assertEqual(rule["verbs"], ["list"])
        cron = next(d for d in docs if d["kind"] == "CronJob")
        volumes = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["volumes"]
        site = next(v for v in volumes if v["name"] == "site")
        self.assertIn({"key": "topology.yaml", "path": "topology.yaml"}, site["configMap"]["items"])


if __name__ == "__main__":
    unittest.main()
