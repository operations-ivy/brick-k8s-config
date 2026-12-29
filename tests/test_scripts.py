"""Tests for scripts/prune_images.py and scripts/validate (stdlib unittest):
    python3 -m unittest discover -s tests -v
"""

import base64
import importlib.machinery
import ipaddress
import importlib.util
import io
import json
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import yaml
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
# The cluster's own config repos, which aren't apps (brick-games is).
CONFIG_REPOS = {"brick-k8s-config", "brick-k8s-secrets", "brick-cicd-config"}


def load(name: str, filename: str):
    loader = importlib.machinery.SourceFileLoader(name, str(SCRIPTS / filename))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


prune = load("prune_images", "prune_images.py")
validate = load("validate", "validate")
join_worker = load("join_worker", "join-worker")
rebalance = load("rebalance", "rebalance")
trial = load("trial_branch", "trial-branch")
theme = load("argocd_theme", "argocd-theme")


class PruneTests(unittest.TestCase):
    def test_versions_sort_as_numbers(self):
        self.assertGreater(prune.version_key("1.0.10"), prune.version_key("1.0.9"))

    def test_stale_keeps_the_newest_and_ignores_other_tags(self):
        newest = ["0.1.5", "0.1.4", "0.1.3", "0.1.2"]
        tags = {"0.1.5", "0.1.4", "0.1.3", "0.1.2", "latest", "native-test"}
        self.assertEqual(prune.stale(tags, 2, newest), ["0.1.2", "0.1.3"])

    def test_remote_calls_go_through_jenkins_gate(self):
        done = mock.Mock(returncode=0, stdout=json.dumps({"images": []}))
        with mock.patch.object(prune, "run", return_value=done) as run:
            prune.node_images("brick666")
            prune.node_rmi("brick666", "wigle-sync", "0.1.2")
        self.assertEqual([c.args[0][-2:] for c in run.call_args_list],
                         [["zaphod@brick666", "jenkins-gate crictl-images"],
                          ["zaphod@brick666", "jenkins-gate crictl-rmi docker.io/whitepatrick/wigle-sync:0.1.2"]])

    def test_another_hosts_docker_through_jenkins_gate(self):
        done = mock.Mock(returncode=0, stdout="whitepatrick/overwatch:0.8.1\npostgres:15\n")
        with (mock.patch.object(prune, "DOCKER_SSH", "brick9000"),
              mock.patch.object(prune, "run", return_value=done) as run):
            self.assertEqual(prune.local_images(), {"overwatch": {"whitepatrick/overwatch:0.8.1"}})
        self.assertEqual(run.call_args.args[0][-2:], ["zaphod@brick9000", "jenkins-gate docker-images"])

    def test_node_images_keep_only_our_repos(self):
        out = {"images": [{"repoTags": ["docker.io/whitepatrick/wigle-sync:0.1.7"]},
                          {"repoTags": ["docker.io/library/postgres:15"]},
                          {"repoTags": None}]}
        done = mock.Mock(returncode=0, stdout=json.dumps(out))
        with mock.patch.object(prune, "run", return_value=done):
            self.assertEqual(prune.node_images("n"), {"wigle-sync": {"0.1.7"}})

    def _main(self, argv, hub, nodes, token=None, rmi_error=None, parked=frozenset()):
        tags = {r: hub.get(r, []) for r in prune.REPOS}
        out = io.StringIO()
        with (mock.patch("sys.argv", ["prune_images.py", *argv]),
              mock.patch.object(prune, "hub_tags", side_effect=lambda r: tags[r]),
              mock.patch.object(prune, "hub_token", return_value=token),
              mock.patch.object(prune, "hub_request") as hub_request,
              mock.patch.object(prune, "node_images", side_effect=nodes),
              mock.patch.object(prune, "node_rmi", return_value=rmi_error) as node_rmi,
              mock.patch.object(prune, "local_images", return_value={}),
              mock.patch.object(prune, "skipped_nodes", return_value=dict.fromkeys(parked, "cordoned and NotReady")),
              redirect_stdout(out)):
            code = prune.main()
        return code, out.getvalue(), hub_request, node_rmi

    def test_dry_run_deletes_nothing(self):
        code, out, hub_request, node_rmi = self._main(
            [], {"wigle-sync": ["0.1.7", "0.1.6", "0.1.5"]}, lambda n: {"wigle-sync": {"0.1.5", "0.1.7"}})
        self.assertEqual(code, 0)
        hub_request.assert_not_called()
        node_rmi.assert_not_called()
        self.assertIn("would delete wigle-sync:0.1.5", out)

    def test_every_node_is_visited(self):
        seen = []
        self._main([], {}, lambda n: seen.append(n) or {})
        self.assertEqual(seen, prune.NODES)
        self.assertEqual(len(set(prune.NODES)), len(prune.NODES))  # each once
        # Whether NODES matches the cluster is validate --cluster's job.

    def test_apply_without_hub_credentials_is_exit_2(self):
        code, out, hub_request, node_rmi = self._main(
            ["--apply"], {"wigle-sync": ["0.1.7", "0.1.6", "0.1.5"]}, lambda n: {"wigle-sync": {"0.1.5"}})
        self.assertEqual(code, 2)
        hub_request.assert_not_called()
        self.assertEqual(node_rmi.call_count, len(prune.NODES))  # the nodes are still pruned

    def test_an_unreachable_node_is_exit_1(self):
        def nodes(n):
            raise RuntimeError("no route to host")
        code, out, _, _ = self._main([], {}, nodes)
        self.assertEqual(code, 1)
        self.assertIn("unreachable", out)

    def test_a_parked_node_is_skipped_not_a_failure(self):
        seen = []
        parked = prune.NODES[0]
        code, out, _, _ = self._main([], {}, lambda n: seen.append(n) or {}, parked={parked})
        self.assertEqual(code, 0)
        self.assertNotIn(parked, seen)
        self.assertIn("skipped: cordoned and NotReady", out)

    def test_dev_only_skips_a_parked_node(self):
        parked = prune.NODES[0]
        out = io.StringIO()
        with (mock.patch.object(prune, "old_dev_tags", return_value=set()),
              mock.patch.object(prune, "node_images", return_value={}) as node_images,
              mock.patch.object(prune, "skipped_nodes", return_value={parked: "not in the cluster"}),
              redirect_stdout(out)):
            self.assertEqual(prune.prune_dev(apply=False), 0)
        self.assertNotIn(mock.call(parked), node_images.call_args_list)
        self.assertIn(f"{parked} skipped: not in the cluster", out.getvalue())

    def test_parked_means_cordoned_and_not_ready(self):
        def node(unschedulable, ready):
            return {"spec": {"unschedulable": True} if unschedulable else {},
                    "status": {"conditions": [{"type": "Ready", "status": ready}]}}
        self.assertTrue(prune.parked(node(True, "Unknown")))
        self.assertFalse(prune.parked(node(True, "True")))  # drained for upkeep, still up
        self.assertFalse(prune.parked(node(False, "Unknown")))  # down by accident: a real failure
        self.assertFalse(prune.parked({"metadata": {}}))

    def test_skipped_nodes_without_the_cluster_is_empty(self):
        with mock.patch.object(prune, "run", side_effect=FileNotFoundError):
            self.assertEqual(prune.skipped_nodes(), {})
        with mock.patch.object(prune, "run", return_value=mock.Mock(returncode=1, stdout="")):
            self.assertEqual(prune.skipped_nodes(), {})
        with mock.patch.object(prune, "run", return_value=mock.Mock(returncode=0, stdout="not json")):
            self.assertEqual(prune.skipped_nodes(), {})
        with mock.patch.object(prune, "run", return_value=mock.Mock(returncode=0, stdout='{"items": []}')):
            self.assertEqual(prune.skipped_nodes(), {})  # an empty answer skips nothing

    def test_skipped_nodes_parked_and_absent(self):
        def node(name, cordoned, ready):
            return {"metadata": {"name": name}, "spec": {"unschedulable": cordoned},
                    "status": {"conditions": [{"type": "Ready", "status": ready}]}}
        first, second, *rest = prune.NODES
        items = [node(first, True, "Unknown"), *(node(n, False, "True") for n in rest)]
        answer = mock.Mock(returncode=0, stdout=json.dumps({"items": items}))
        with mock.patch.object(prune, "run", return_value=answer):
            self.assertEqual(prune.skipped_nodes(),
                             {first: "cordoned and NotReady", second: "not in the cluster"})


class ValidateTests(unittest.TestCase):
    def test_argo_problems(self):
        ok = {"metadata": {"name": "loki"}, "spec": {"syncPolicy": {"automated": {}}},
              "status": {"sync": {"status": "Synced"}, "health": {"status": "Healthy"}}}
        self.assertEqual(validate.argo_problems([ok], ["loki"]), [])
        bad = {"metadata": {"name": "x", "labels": {"brick-trial": "true"}, "annotations": {"brick-trial-branch": "b"}},
               "spec": {}, "status": {"sync": {"status": "OutOfSync"}, "health": {"status": "Degraded"}}}
        self.assertEqual(validate.argo_problems([bad], ["loki"]), [
            "argocd app x: OutOfSync (Argo CD's UI shows the diff)", "argocd app x: Degraded",
            "argocd app x: automated sync is off", "argocd app x: on branch b (scripts/trial-branch x main)",
            "helm release loki: no Argo CD Application of that name"])

    def test_pull_command_by_repo_kind(self):
        http = {"repoURL": "https://grafana.github.io/helm-charts", "chart": "loki", "targetRevision": "7.3.0"}
        self.assertEqual(validate.pull_command(http),
                         ["helm", "pull", "loki", "--repo", "https://grafana.github.io/helm-charts", "--version", "7.3.0"])
        oci = {"repoURL": "quay.io/strimzi-helm", "chart": "strimzi-kafka-operator", "targetRevision": "1.3.0"}
        self.assertEqual(validate.pull_command(oci),
                         ["helm", "pull", "oci://quay.io/strimzi-helm/strimzi-kafka-operator", "--version", "1.3.0"])

    def test_every_release_has_its_chart_in_an_argo_app(self):
        config = yaml.safe_load((validate.ROOT / "validate.yaml").read_text())
        charts = validate.argo_charts()
        for r in config["releases"]:
            with self.subTest(r["name"]):
                self.assertIn("targetRevision", charts.get(r["name"], {}), "no Argo CD app pinning its chart")

    def test_roleless_nodes(self):
        def node(name, *roles):
            return {"metadata": {"name": name, "labels": {f"node-role.kubernetes.io/{r}": "" for r in roles}}}
        nodes = [node("cp", "control-plane", "master"), node("w", "worker"), node("bare")]
        self.assertEqual(validate.roleless_nodes(nodes),
                         ["node bare has no role (kubectl label node bare node-role.kubernetes.io/worker=)"])

    def test_a_node_without_labels_has_no_role(self):
        (msg,) = validate.roleless_nodes([{"metadata": {"name": "x"}}])
        self.assertTrue(msg.startswith("node x has no role"), msg)

    def test_reclaim_problems(self):
        def pv(name, policy, claim=None):
            spec = {"persistentVolumeReclaimPolicy": policy}
            if claim:
                spec["claimRef"] = {"namespace": "monitoring", "name": claim}
            return {"metadata": {"name": name}, "spec": spec}
        self.assertEqual(validate.reclaim_problems([pv("a", "Retain", "loki")]), [])
        self.assertEqual(validate.reclaim_problems([pv("b", "Delete", "loki"), pv("c", "Delete")]), [
            'pv b (monitoring/loki): reclaimPolicy Delete, not Retain (README, "Storage")',
            'pv c (no claim): reclaimPolicy Delete, not Retain (README, "Storage")'])

    def test_node_list_drift(self):
        self.assertEqual(validate.node_list_drift(["a", "b"], {"b", "a"}), [])
        self.assertEqual(validate.node_list_drift(["a", "z"], {"a", "b"}),
                         ["scripts/prune_images.py NODES: missing b"])
        self.assertEqual(validate.node_list_drift(["a", "z"], {"a"}), [])  # z out for repair: skipped

    def test_kube_vip_address_also_in_external_ips(self):
        def svc(ips, external, cls=validate.KUBE_VIP_CLASS):
            return {"kind": "Service", "metadata": {"name": "caddy", "namespace": "front-door",
                                                    "annotations": {"kube-vip.io/loadbalancerIPs": ips}},
                    "spec": {"type": "LoadBalancer", "loadBalancerClass": cls, "externalIPs": external}}
        self.assertEqual(validate.vip_problems([svc("10.0.0.5", ["10.0.0.5"]), {"kind": "ConfigMap"}]), [])
        self.assertEqual(validate.vip_problems([svc("10.0.0.5,10.0.0.6", ["10.0.0.5"])]),
                         ["service front-door/caddy: kube-vip address 10.0.0.6 not in spec.externalIPs"])
        self.assertEqual(validate.vip_problems([svc("10.0.0.5", ["10.0.0.5"], cls=None)]),
                         ["service front-door/caddy: has a kube-vip address but not loadBalancerClass "
                          "kube-vip.io/kube-vip-class"])

    def test_kube_vip_is_the_only_load_balancer(self):
        def svc(name, kind, cls=None):
            return {"metadata": {"name": name, "namespace": "ns"}, "spec": {"type": kind, "loadBalancerClass": cls}}
        pods = [{"metadata": {"name": "caddy-1"}}]
        services = [svc("a", "ClusterIP"), svc("b", "LoadBalancer", validate.KUBE_VIP_CLASS)]
        self.assertEqual(validate.load_balancer_problems(services, pods), [])
        self.assertEqual(validate.load_balancer_problems([svc("traefik", "LoadBalancer")],
                                                         pods + [{"metadata": {"name": "svclb-traefik-x"}}]),
                         ["service ns/traefik: a LoadBalancer without loadBalancerClass kube-vip.io/kube-vip-class "
                          "(nothing serves it)",
                          "k3s ServiceLB is running (svclb- pods): `disable: [servicelb]` on the control plane"])

    def test_unknown_keys_and_freeform_blocks(self):
        chart = {"a": {"b": 1, "c": {}}, "config": {"x": 1}}
        ours = {"a": {"b": 2, "typo": 3, "c": {"anything": 1}}, "config": {"free": 1}, "nope": 1}
        self.assertEqual(validate.unknown_keys(ours, chart, {"config"}), ["a.typo", "nope"])

    def test_deep_merge_keeps_subchart_keys_under_partial_overrides(self):
        base = {"service": {"port": 1, "type": "ClusterIP"}, "x": 1}
        merged = validate.deep_merge(base, {"service": {"port": 2}})
        self.assertEqual(merged, {"service": {"port": 2, "type": "ClusterIP"}, "x": 1})


class NewNamespaceTests(unittest.TestCase):
    """A new namespace's objects fail the server dry run until it exists."""

    def test_only_a_missing_namespace_the_repo_creates_is_let_through(self):
        missing = 'Error from server (NotFound): error when creating "x.yaml": namespaces "cameras" not found\n'
        self.assertEqual(validate.only_new_namespaces(missing * 2, {"cameras"}), {"cameras"})
        self.assertEqual(validate.only_new_namespaces(missing, {"media"}), set())  # not ours to create

    def test_any_other_complaint_is_still_a_failure(self):
        mixed = ('namespaces "cameras" not found\n'
                 'The CronJob "x" is invalid: spec.schedule: Invalid value\n')
        self.assertEqual(validate.only_new_namespaces(mixed, {"cameras"}), set())

    def test_the_repos_namespaces_are_found(self):
        config = yaml.safe_load((validate.ROOT / "validate.yaml").read_text())
        self.assertIn("cameras", validate.defined_namespaces(validate.manifests(config)))


class JoinWorkerTests(unittest.TestCase):
    def test_cgroups_needed_until_both_flags_are_on(self):
        self.assertTrue(join_worker.needs_cgroups("console=tty1 rootwait"))
        self.assertTrue(join_worker.needs_cgroups("rootwait cgroup_enable=memory"))
        self.assertFalse(join_worker.needs_cgroups("rootwait cgroup_enable=memory cgroup_memory=1"))

    def test_journald_cap_by_disk(self):
        self.assertEqual(join_worker.journald_cap("/dev/mmcblk0p2"), "1G")
        self.assertEqual(join_worker.journald_cap("/dev/nvme0n1p2"), "2G")

    def test_inotify_limits_above_the_kernel_default(self):
        limits = join_worker.INOTIFY_LIMITS
        self.assertGreater(limits["fs.inotify.max_user_instances"], 128)
        self.assertGreaterEqual(limits["fs.inotify.max_user_watches"], 65536)
        self.assertIn("fs.inotify.max_user_instances = 8192\n", join_worker.INOTIFY_TEXT)

    def test_node_net_keeps_the_rest_of_the_config(self):
        existing = 'node-ip: 10.0.0.9\nkubelet-arg:\n  - "system-reserved=cpu=500m,memory=1Gi"\n'
        out = join_worker.with_node_net(existing, "10.77.0.24", "eth0")
        self.assertEqual(yaml.safe_load(out), {"node-ip": "10.77.0.24", "flannel-iface": "eth0",
                                               "kubelet-arg": ["system-reserved=cpu=500m,memory=1Gi"]})
        self.assertEqual(out, join_worker.with_node_net(out, "10.77.0.24", "eth0"))  # idempotent
        self.assertTrue(join_worker.with_node_net("", "10.77.0.24", "eth0").startswith("# IPv4 only"))
        moved = join_worker.with_node_net(out, "10.77.0.25", "eno2")
        self.assertEqual(moved.count("node-ip:"), 1)
        self.assertEqual(moved.count("# Host-to-host"), 1)
        self.assertIn("flannel-iface: eno2", moved)

    def test_node_net_matches_the_live_nodes(self):
        # As brick666's config.yaml was set by hand on 2026-12-06: a re-run changes nothing.
        live = ("# IPv4 only: the IPv6 address comes from the ISP prefix, which changes after an outage.\n"
                "node-ip: 10.77.0.22\n"
                "# Host-to-host traffic on the GS308 cable (homelab#28); the internet stays on Wi-Fi.\n"
                "flannel-iface: eth0\n")
        self.assertEqual(join_worker.with_node_net(live, "10.77.0.22", "eth0"), live)

    def test_ethernet_port_is_the_first_ethernet_device(self):
        devices = "wifi:wlan0:connected\nethernet:eth0:connected\nloopback:lo:connected (externally)\n"
        self.assertEqual(join_worker.ethernet_port(devices), ("eth0", "connected"))
        self.assertEqual(join_worker.ethernet_port("ethernet:eno2:unavailable"), ("eno2", "unavailable"))
        self.assertIsNone(join_worker.ethernet_port("wifi:wlan0:connected\n"))

    def test_wired_address_only_on_the_switch_subnet(self):
        line = "2: eth0    inet 10.77.0.22/24 brd 10.77.0.255 scope global noprefixroute eth0"
        self.assertEqual(join_worker.wired_address(line), "10.77.0.22")
        self.assertIsNone(join_worker.wired_address("2: eth0    inet 192.168.1.50/24 brd 192.168.1.255 scope global"))
        self.assertIsNone(join_worker.wired_address(""))

    def test_ethernet_profiles_leave_out_brick_wired(self):
        listing = ("802-11-wireless:netplan-wlan0-Home: Net\n802-3-ethernet:Wired connection 1\n"
                   "802-3-ethernet:brick-wired\nloopback:lo\n")
        self.assertEqual(join_worker.ethernet_profiles(listing), ["Wired connection 1"])

    def test_agents_dial_the_control_plane_on_the_switch(self):
        host = urlparse(join_worker.SERVER_URL).hostname
        self.assertIn(ipaddress.ip_address(host), join_worker.WIRED_SUBNET)

    def test_wired_ip_must_be_an_address_on_the_switch(self):
        self.assertEqual(join_worker.wired_ip("10.77.0.24"), "10.77.0.24")
        for bad in ("10.77.0", "192.168.1.50"):
            with self.assertRaises(join_worker.argparse.ArgumentTypeError):
                join_worker.wired_ip(bad)

    def test_node_taint_keeps_the_rest_of_the_config(self):
        taint = join_worker.AMD64_TAINT
        existing = "node-ip: 192.0.2.5\n"
        out = join_worker.with_node_taint(existing, taint)
        self.assertEqual(yaml.safe_load(out), {"node-ip": "192.0.2.5", "node-taint": [taint]})
        self.assertEqual(join_worker.with_node_taint(out, taint), out)  # idempotent
        # Added to a node-taint list that's already there, not a second key.
        other = existing + 'node-taint:\n  - "x=y:NoExecute"\n'
        self.assertEqual(yaml.safe_load(join_worker.with_node_taint(other, taint))["node-taint"],
                         [taint, "x=y:NoExecute"])

    def test_node_net_then_taint_is_one_valid_config(self):
        out = join_worker.with_node_taint(join_worker.with_node_net("", "10.77.0.23", "eno2"),
                                          join_worker.AMD64_TAINT)
        self.assertEqual(yaml.safe_load(out), {"node-ip": "10.77.0.23", "flannel-iface": "eno2",
                                               "node-taint": ["chuck.io/amd64=true:NoSchedule"]})

    def test_arches_are_kubernetes_names(self):
        self.assertEqual(join_worker.ARCHES, {"aarch64": "arm64", "x86_64": "amd64"})

    def test_what_tolerates_the_amd64_taint(self):
        # Multi-arch DaemonSets that must run on an amd64 node tolerate its taint.
        toleration = {"key": join_worker.AMD64_TAINT.split("=")[0], "operator": "Exists", "effect": "NoSchedule"}
        for values, section in (("monitoring/alloy/alloy-values.yaml", "controller"),
                                ("nfd/nfd-values.yaml", "worker")):
            with self.subTest(values=values):
                config = yaml.safe_load((SCRIPTS.parent / values).read_text())
                self.assertIn(toleration, config[section]["tolerations"])

    def test_a_renamed_node_keeps_its_case_fan(self):
        self.assertEqual(join_worker.CASE_FANS["sprawl-worker-1"], join_worker.CASE_FANS["brick666"])

    def test_case_fan_appends_once_and_replaces_old_values(self):
        fan = join_worker.CASE_FANS["brick666"]
        stock = "arm_64bit=1\n[pi5]\ndtoverlay=nospi10\n[all]\n"
        out = join_worker.with_case_fan(stock, fan)
        self.assertTrue(out.startswith(stock.rstrip("\n")))
        self.assertEqual(out.splitlines()[-len(fan):], list(fan))
        self.assertEqual(join_worker.with_case_fan(out, fan), out)  # idempotent
        # A different old value is replaced, not duplicated.
        old = stock + "dtparam=fan_temp0_speed=75\n"
        self.assertEqual(join_worker.with_case_fan(old, fan).count("fan_temp0_speed"), 1)
        # Set by hand already (brick666, 2026-10-15): left alone.
        by_hand = stock + "\n[all]\n" + "\n".join(fan) + "\n"
        self.assertEqual(join_worker.with_case_fan(by_hand, fan), by_hand)
        # Under a section that isn't [all], it isn't in effect everywhere: move it.
        scoped = "[cm5]\n" + "\n".join(fan) + "\n"
        self.assertTrue(join_worker.with_case_fan(scoped, fan).endswith("\n".join(fan) + "\n"))
        self.assertIn("[all]", join_worker.with_case_fan(scoped, fan))

    def test_registry_mirrors_cover_every_upstream_the_cluster_pulls_from(self):
        config = yaml.safe_load(join_worker.REGISTRIES.read_text())
        self.assertEqual(sorted(config["mirrors"]),
                         ["docker.io", "ecr-public.aws.com", "ghcr.io", "quay.io", "registry.k8s.io"])

    def test_wifi_uplink_is_the_active_wireless_connection(self):
        active = ("802-3-ethernet:eno2:Wired connection 1\n"
                  "802-11-wireless:wlan0:netplan-wlan0-HomeNet\n"
                  "loopback:lo:lo\n")
        self.assertEqual(join_worker.wifi_uplink(active), ("wlan0", "netplan-wlan0-HomeNet"))
        self.assertEqual(join_worker.wifi_uplink("802-11-wireless:wlan0:Cafe: Upstairs"),
                         ("wlan0", "Cafe: Upstairs"))  # a colon in the name
        self.assertIsNone(join_worker.wifi_uplink("802-3-ethernet:eth0:Wired connection 1\n"))
        self.assertIsNone(join_worker.wifi_uplink(""))

    def test_has_5ghz_reads_iws_band_list(self):
        both = "Wiphy phy0\n\tBand 1:\n\t\tFrequencies:\n\tBand 2:\n\t\tFrequencies:\n"
        self.assertTrue(join_worker.has_5ghz(both))
        self.assertFalse(join_worker.has_5ghz("Wiphy phy0\n\tBand 1:\n"))  # a Pi Zero W
        self.assertFalse(join_worker.has_5ghz(""))  # iw missing

    def test_radio_rules_name_each_known_dongle_and_unmanage_it(self):
        rules = join_worker.radio_rules()
        udev, nm = rules[join_worker.UDEV_RULES], rules[join_worker.NM_UNMANAGED]
        for vendor, product in join_worker.MONITOR_RADIOS:
            self.assertIn(f'ATTRS{{idVendor}}=="{vendor}", ATTRS{{idProduct}}=="{product}", NAME="wlmon0"', udev)
        self.assertIn("unmanaged-devices=interface-name:wlmon*", nm)
        self.assertTrue(udev.endswith("\n") and nm.endswith("\n"))

    def test_pods_get_the_routers_ipv4_dns(self):
        live = "node-ip: 10.77.0.24\nflannel-iface: eth0\n"
        out = join_worker.with_resolv_conf(live)
        self.assertTrue(out.startswith(live))
        self.assertIn(f"resolv-conf: {join_worker.POD_RESOLV}", out.splitlines())
        self.assertEqual(join_worker.with_resolv_conf(out), out)  # idempotent
        servers = [line.split()[1] for line in join_worker.POD_RESOLV_TEXT.splitlines()
                   if line.startswith("nameserver")]
        self.assertEqual(servers, ["192.168.1.1"])  # no IPv6: the cluster is IPv4 only


def workload(kind, ns, name, claims=(), templates=False):
    w = {"kind": kind, "metadata": {"namespace": ns, "name": name},
         "spec": {"template": {"spec": {"volumes": [{"persistentVolumeClaim": {"claimName": c}} for c in claims]}}}}
    if templates:
        w["spec"]["volumeClaimTemplates"] = [{"metadata": {"name": "data"}}]
    return w


class RebalanceTests(unittest.TestCase):
    def test_newest_worker_never_the_control_plane(self):
        nodes = [{"metadata": {"name": "cp", "creationTimestamp": "2026-12-01T00:00:00Z",
                               "labels": {"node-role.kubernetes.io/control-plane": "true"}}},
                 {"metadata": {"name": "old", "creationTimestamp": "2026-09-01T00:00:00Z"}},
                 {"metadata": {"name": "new", "creationTimestamp": "2026-10-10T00:00:00Z"}}]
        self.assertEqual(rebalance.newest_node(nodes), "new")

    def test_local_volumes_and_blips_stay_put(self):
        pvs = [{"metadata": {"name": "pv1"}, "spec": {"storageClassName": "local-path"}}]
        pvcs = [{"metadata": {"namespace": "chuck", "name": "postgres-pvc"}, "spec": {"volumeName": "pv1"}}]
        claims = rebalance.local_claims(pvcs, pvs)
        plan = {(ns, name): why for _, ns, name, why in rebalance.movable([
            workload("Deployment", "chuck", "postgres", ["postgres-pvc"]),
            workload("Deployment", "chuck", "reader"),
            workload("StatefulSet", "monitoring", "loki", templates=True),
            workload("Deployment", "kube-system", "coredns"),
        ], claims, include_all=False)}
        self.assertEqual(plan[("chuck", "reader")], "")
        self.assertEqual(plan[("chuck", "postgres")], "local volume")
        self.assertEqual(plan[("monitoring", "loki")], "local volume")
        self.assertIn("--all", plan[("kube-system", "coredns")])
        with_all = {name: why for _, _, name, why in rebalance.movable(
            [workload("Deployment", "kube-system", "coredns")], claims, include_all=True)}
        self.assertEqual(with_all["coredns"], "")


if __name__ == "__main__":
    unittest.main()


class DevPruneTests(unittest.TestCase):
    def test_only_old_dev_tags_go(self):
        page = {"next": None, "results": [
            {"name": "dev-old", "last_updated": "2026-10-01T00:00:00.000000Z"},
            {"name": "dev-new", "last_updated": "2026-10-30T00:00:00Z"},
            {"name": "0.1.1", "last_updated": "2026-01-01T00:00:00Z"}]}
        now = datetime(2026, 10, 31, tzinfo=timezone.utc).timestamp()
        with mock.patch.object(prune, "hub_request", return_value=page):
            self.assertEqual(prune.old_dev_tags("overwatch", now), {"dev-old"})


class TrialBranchTests(unittest.TestCase):
    APP = {"metadata": {"name": "overwatch"}, "spec": {"source": {"repoURL": "https://github.com/x/overwatch.git"}}}
    HELM = {"metadata": {"name": "loki", "labels": {"a": "b"}}, "spec": {"sources": [
        {"repoURL": "https://grafana.github.io/helm-charts", "chart": "loki"},
        {"repoURL": "https://github.com/x/brick-k8s-config.git", "ref": "values"}]}}

    def test_a_branch_moves_the_git_source_and_labels_it(self):
        ops = trial.patch(self.APP, "fix-x")
        self.assertEqual(ops[0], {"op": "replace", "path": "/spec/source/targetRevision", "value": "fix-x"})
        self.assertIn({"op": "add", "path": "/metadata/labels/brick-trial", "value": "true"}, ops)
        self.assertIn({"op": "add", "path": "/metadata/annotations/brick-trial-branch", "value": "fix-x"}, ops)

    def test_dev_images_override_the_tags_and_going_back_clears_them(self):
        app = {"metadata": {"name": "overwatch"}, "spec": {"source": {"targetRevision": "main"}}}
        ops = trial.patch(app, "feature/x", ["whitepatrick/overwatch:dev-abc"])
        self.assertIn({"op": "add", "path": "/spec/source/kustomize",
                       "value": {"images": ["whitepatrick/overwatch:dev-abc"]}}, ops)
        app["spec"]["source"]["kustomize"] = {"images": ["whitepatrick/overwatch:dev-abc"]}
        self.assertIn({"op": "remove", "path": "/spec/source/kustomize"}, trial.patch(app, "main"))

    def test_every_app_repo_has_its_images_listed(self):
        # brick-k8s-config#98: presto was missing, so --dev refused it
        import yaml

        apps = set()
        for f in (SCRIPTS.parent / "argocd" / "apps").glob("*.yaml"):
            for doc in yaml.safe_load_all(f.read_text()):
                if not doc or doc.get("kind") != "Application":
                    continue
                spec = doc["spec"]
                for source in [spec["source"]] if "source" in spec else spec.get("sources", []):
                    repo = source["repoURL"].rsplit("/", 1)[-1].removesuffix(".git")
                    if source["repoURL"].startswith(trial.GIT + "operations-ivy/") and repo not in CONFIG_REPOS:
                        apps.add(repo)
        self.assertIn("presto", apps)
        self.assertIn("brick-games", apps)
        self.assertEqual(apps - set(trial.NO_IMAGES), set(trial.IMAGES))

    def test_a_helm_release_moves_its_values_not_its_chart(self):
        self.assertEqual(trial.patch(self.HELM, "b")[0]["path"], "/spec/sources/1/targetRevision")
        self.assertNotIn({"op": "add", "path": "/metadata/labels", "value": {}}, trial.patch(self.HELM, "b"))

    def test_main_removes_the_label_only_if_there(self):
        on = {"metadata": {"name": "o", "labels": {"brick-trial": "true"}, "annotations": {"brick-trial-branch": "b"}},
              "spec": self.APP["spec"]}
        self.assertEqual([o["op"] for o in trial.patch(on, "main")], ["replace", "remove", "remove"])
        self.assertEqual([o["op"] for o in trial.patch(self.APP, "main")], ["replace"])


class ArgoThemeTests(unittest.TestCase):
    BUNDLE = (
        'i.push([e.id,".layout{overflow:hidden}.theme-light .layout{background-color:#dee6eb}'
        '.theme-dark .layout{background-color:#100f0f}@media (max-width:10px){.x{color:#e96d76}}",""]);'
        "i.push([e.id,'.argo-button--base{color:#f8fbfb;background-color:#00a2b3}.status-icon--success"
        "{color:#18be94}.a{font-family:\\'Heebo\\';border:1px solid rgba(73,87,99,.5)}',\"\"]);"
    )

    def test_colors_map_by_role_and_hue(self):
        cases = [
            ("#100f0f", "bg", theme.BG),
            ("#dee6eb", "bg", theme.BG),
            ("#495763", "text", theme.TEXT),
            ("#8fa4b1", "text", theme.DIM),
            ("#ccd6dd", "border", theme.BORDER),
            ("#18be94", "text", theme.OK),
            ("#e96d76", "text", theme.ERROR),
            ("#f4c030", "text", theme.WARN),
            ("#0dadea", "text", theme.BLUE),
            ("rgba(73,87,99,.5)", "border", "rgba(58,67,80,0.5)"),
        ]
        for color, role, expected in cases:
            with self.subTest(color=color, role=role):
                self.assertEqual(theme.remap(color, role, False), expected)

    def test_text_on_an_accent_button_goes_dark(self):
        css = theme.stylesheet(self.BUNDLE, b"font")
        self.assertIn(f".argo-button--base{{color:{theme.BG} !important;background-color:{theme.BLUE} !important}}", css)

    def test_only_color_rules_are_kept_with_media_queries(self):
        css = theme.stylesheet(self.BUNDLE, b"font")
        self.assertIn(f".theme-dark .layout{{background-color:{theme.BG} !important}}", css)
        self.assertIn(f"@media (max-width:10px){{.x{{color:{theme.ERROR} !important}}}}", css)
        self.assertNotIn("overflow:hidden", css)
        self.assertNotIn("Heebo", css)
        self.assertIn("base64,Zm9udA==", css)

    def test_the_inline_status_colors_are_overridden(self):
        css = theme.stylesheet(self.BUNDLE, b"font")
        self.assertIn(f'[style^="color: rgb(24, 190, 148)"],[style*="; color: rgb(24, 190, 148)"]{{color:{theme.OK} !important}}', css)

    def test_the_configmap_is_the_one_argocd_server_mounts(self):
        theme_dir = SCRIPTS.parent / "argocd" / "theme"
        cm = yaml.safe_load((theme_dir / "argocd-styles-cm.yaml").read_text())
        values = yaml.safe_load((SCRIPTS.parent / "argocd" / "argocd-values.yaml").read_text())
        self.assertEqual(cm["metadata"], {"name": "argocd-styles-cm", "namespace": "argocd"})
        # The chart mounts argocd-styles-cm at /shared/app/custom itself.
        self.assertEqual(values["configs"]["cm"]["ui.cssurl"], "./custom/retro-crt.css")
        self.assertNotIn("volumes", values["server"])
        self.assertIn("retro-crt.css", cm["data"])
        font = base64.b64encode((theme_dir / "terminus.woff2").read_bytes()).decode()
        self.assertIn(font, cm["data"]["retro-crt.css"])
