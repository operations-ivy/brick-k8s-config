"""scripts/rename-volumes: what it keeps, the order it works in, and how it recovers."""

import importlib.machinery
import importlib.util
import json
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
loader = importlib.machinery.SourceFileLoader("rename_volumes", str(SCRIPTS / "rename-volumes"))
rv = importlib.util.module_from_spec(importlib.util.spec_from_loader("rename_volumes", loader))
loader.exec_module(rv)

ROOT = "/var/lib/rancher/k3s/storage"


def volume(name, node="old", policy="Retain", phase="Bound"):
    return {"metadata": {"name": f"pv-{name}", "annotations": {}}, "status": {"phase": phase},
            "spec": {"storageClassName": "local-path", "persistentVolumeReclaimPolicy": policy,
                     "local": {"path": f"{ROOT}/{name}"}, "claimRef": {"namespace": "monitoring", "name": name},
                     "nodeAffinity": {"required": {"nodeSelectorTerms": [{"matchExpressions": [
                         {"key": "kubernetes.io/hostname", "operator": "In", "values": [node]}]}]}}}}


def claim(name, **labels):
    return {"metadata": {"name": name, "namespace": "monitoring", "labels": labels},
            "spec": {"accessModes": ["ReadWriteOnce"], "storageClassName": "local-path", "volumeName": f"pv-{name}"},
            "status": {"phase": "Bound"}}


def node(name, ready="True", **labels):
    return {"metadata": {"name": name, "labels": labels}, "status": {"conditions": [{"type": "Ready", "status": ready}]}}


STORAGE = {"chuck.io/storage-node": "true"}


class PureTest(unittest.TestCase):
    def test_only_the_nodes_bound_volumes(self):
        pvs = [volume("a"), volume("b", node="other"), volume("c", phase="Released")]
        self.assertEqual([pv["metadata"]["name"] for pv in rv.volumes_on("old", pvs)], ["pv-a"])

    def test_a_volume_that_would_be_deleted_is_unsafe(self):
        self.assertEqual(rv.unsafe([volume("a"), volume("b", policy="Delete")]), ["pv-b"])

    def test_argo_pauses_root_first_and_each_app_once(self):
        self.assertEqual(rv.argo_order(["loki", None, "tempo", "loki"]), ["root", "loki", "tempo"])

    def test_the_second_place_gets_only_small_volumes(self):
        targets = ["old:/srv/data/copy", "bricktop:/srv/copy"]
        self.assertEqual(rv.copies_for(1_000_000, targets, 500), targets)
        self.assertEqual(rv.copies_for(3_451_800_000, targets, 500), targets[:1])

    def test_what_an_app_asks_of_its_node(self):
        self.assertEqual(rv.node_selector({"spec": {"template": {"spec": {"nodeSelector": STORAGE}}}}), STORAGE)
        self.assertEqual(rv.node_selector({"spec": {"nodeSelector": STORAGE}}), STORAGE)  # a Prometheus
        self.assertEqual(rv.node_selector({"spec": {"template": {"spec": {}}}}), {})

    def test_a_cronjob_on_the_volume_is_named(self):
        def job(name, claim_name):
            volumes = [{"persistentVolumeClaim": {"claimName": claim_name}}]
            return {"metadata": {"name": name}, "spec": {"schedule": "30 3 * * *", "jobTemplate": {
                "spec": {"template": {"spec": {"volumes": volumes}}}}}}
        self.assertEqual(rv.cronjobs_on("games", [job("scan", "games"), job("other", "photos")]), ["scan (30 3 * * *)"])

    def test_a_copy_needs_a_host_and_a_real_folder(self):
        self.assertEqual(rv.split_target("old:/srv/copy"), ("old", "/srv/copy"))
        for bad in ("/srv/copy", "old:", "old:copy", "old:/"):
            with self.subTest(target=bad), self.assertRaises(rv.Step):
                rv.split_target(bad)


    def test_a_dropped_terminal_is_an_interrupt(self):
        with self.assertRaisesRegex(KeyboardInterrupt, "SIGHUP"):
            rv.interrupted(signal.SIGHUP, None)

    def test_a_checksum_that_couldnt_read_everything_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "a b").write_text("x")

            def check(script):
                return subprocess.run(["bash", "-c", script], capture_output=True, text=True)
            script = rv.checksum_script(folder)
            self.assertEqual(check(script).returncode, 0)
            self.assertNotEqual(check(script.replace("xargs -0 -r sha256sum", "xargs -0 -r false")).returncode, 0)


class FlowTest(unittest.TestCase):
    """stop and start against a fake cluster that logs every change."""

    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory())) / "old.json"
        self.log, self.said = [], []
        self.pvs = [volume("loki"), volume("kafka-1")]
        self.claims = {"loki": claim("loki"), "kafka-1": claim("kafka-1", **{rv.STRIMZI: "kafka"})}
        self.nodes = [node("new", **STORAGE)]
        self.sums = {}
        self.running = True
        self.apps = {}
        self.when_scaled = "Retain"
        self.pods = [{"metadata": {"name": "loki-0"}, "status": {"phase": "Running"}}]
        self.finished = []
        app = rv.mv.App("StatefulSet", "loki", 1, "loki")
        fakes = {"kjson": self.kjson, "kubectl": self.kubectl, "users": lambda *_: (self.pods if self.running else []) + self.finished,
                 "owner_app": lambda _, pod: self.apps.get(pod["metadata"]["name"], app), "tree": lambda *_: (3, 1000), "ssh": lambda *_: "",
                 "scale": self.scale, "pod_ready": lambda *_: True,
                 "set_auto_sync": lambda name, on: self.log.append(f"argo {name} {'on' if on else 'off'}")}
        for name, fake in fakes.items():
            self.enterContext(mock.patch.object(rv.mv, name, fake))
        self.enterContext(mock.patch.object(rv.signal, "signal"))
        self.enterContext(mock.patch.object(rv, "checksums", lambda host, folder: self.sums.get(host, "same")))
        self.enterContext(mock.patch.object(rv, "copy_out", lambda *args: self.log.append(f"copy {args[2]}")))

    def kjson(self, *args):
        if "pvc" in args:
            return self.claims[args[-1]]
        if "cronjobs" in args:
            return {"items": []}
        if "statefulset" in args:
            return {"spec": {"persistentVolumeClaimRetentionPolicy": {"whenScaled": self.when_scaled},
                             "template": {"spec": {"nodeSelector": STORAGE}}}}
        if "deployment" in args:
            return {"spec": {"template": {"spec": {}}}}
        return {"items": self.nodes if "nodes" in args else self.pvs}

    def kubectl(self, *args, stdin=None):
        body = json.loads(stdin) if stdin else None
        if body and body["kind"] == "PersistentVolume":
            others = [pv for pv in self.pvs if pv["metadata"]["name"] != body["metadata"]["name"]]
            self.pvs = [*others, body | {"status": {"phase": "Bound"}}]
        self.log.append(f"create {body['kind']}" if body else " ".join(word for word in args if not word.startswith("-")))
        return ""

    def scale(self, namespace, app, replicas):
        self.running = replicas > 0
        self.log.append(f"scale {app.name} {replicas}")

    def stop(self):
        rv.stop("old", ["old:/srv/data/copy", "bricktop:/srv/copy"], 500, self.state, self.said.append)

    def test_stop_pauses_then_stops_then_copies_and_leaves_kafka(self):
        self.stop()
        self.assertEqual(self.log, ["argo root off", "argo loki off", "scale loki 0", "copy old", "copy bricktop"])
        saved = json.loads(self.state.read_text())
        self.assertTrue(saved["copied"])
        self.assertEqual([entry["checksum"] for entry in saved["volumes"]], ["same"])

    def test_a_bad_copy_puts_everything_back(self):
        self.sums["bricktop"] = "different"
        with self.assertRaisesRegex(rv.Step, "bricktop differs"):
            self.stop()
        self.assertEqual(self.log[-3:], ["scale loki 1", "argo loki on", "argo root on"])
        self.assertFalse(self.state.exists())

    def test_ctrl_c_puts_everything_back(self):
        with mock.patch.object(rv, "copy_out", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.stop()
        self.assertEqual(self.log[-3:], ["scale loki 1", "argo loki on", "argo root on"])

    def test_stop_refuses_volumes_that_could_be_deleted(self):
        self.pvs = [volume("loki", policy="Delete")]
        with self.assertRaisesRegex(rv.Step, "not on Retain"):
            self.stop()
        self.assertEqual(self.log, [])

    def test_start_recreates_on_the_new_name_and_resumes_root_last(self):
        self.stop()
        self.log.clear()
        rv.start("old", "new", self.state, self.said.append)
        self.assertEqual(self.log, ["monitoring delete pvc loki", "delete pv pv-loki", "create PersistentVolume",
                                    "create PersistentVolumeClaim", "scale loki 1", "argo loki on", "argo root on"])
        self.assertEqual({pv["metadata"]["name"]: rv.mv.pv_node(pv) for pv in self.pvs}, {"pv-loki": "new", "pv-kafka-1": "old"})
        self.assertFalse(self.state.exists())

    def test_start_skips_a_volume_already_there(self):
        self.stop()
        self.pvs = [volume("loki", node="new")]
        self.log.clear()
        rv.start("old", "new", self.state, self.said.append)
        self.assertEqual(self.log, ["scale loki 1", "argo loki on", "argo root on"])

    def test_start_redoes_only_the_volume_a_failed_run_left(self):
        self.pvs.append(volume("tempo"))
        self.claims["tempo"] = claim("tempo")
        self.stop()
        self.pvs = [volume("loki", node="new"), volume("tempo", node="new", phase="Available")]
        self.log.clear()
        rv.start("old", "new", self.state, self.said.append)
        self.assertEqual([line for line in self.log if line.startswith("delete pv")], ["delete pv pv-tempo"])

    def test_a_failed_recovery_shows_the_cause_and_keeps_the_plan_for_undo(self):
        self.nodes = [node("old", **STORAGE)]
        self.sums["bricktop"] = "different"
        works = self.scale

        def broken(namespace, app, replicas):
            if replicas:
                raise rv.Step("API down")
            works(namespace, app, replicas)
        with mock.patch.object(rv.mv, "scale", broken), self.assertRaisesRegex(rv.Step, "not put back: loki"):
            self.stop()
        self.assertTrue(any("bricktop differs" in line for line in self.said))
        self.assertEqual(self.log[-2:], ["argo loki on", "argo root on"])  # tried all the same
        rv.undo("old", self.state, self.said.append)
        self.assertIn("scale loki 1", self.log)
        self.assertFalse(self.state.exists())

    def test_undo_refuses_once_the_node_is_renamed(self):
        self.stop()
        with self.assertRaisesRegex(rv.Step, "isn't in the cluster"):
            rv.undo("old", self.state, self.said.append)
        self.assertTrue(self.state.exists())

    def test_a_shared_volume_stops_and_starts_every_app_once(self):
        self.pods.append({"metadata": {"name": "viewer-0"}, "status": {"phase": "Running"}})
        self.apps["viewer-0"] = rv.mv.App("Deployment", "viewer", 1, "loki")
        self.stop()
        self.assertEqual(self.log[:4], ["argo root off", "argo loki off", "scale loki 0", "scale viewer 0"])
        self.log.clear()
        rv.start("old", "new", self.state, self.said.append)
        self.assertEqual([line for line in self.log if line.startswith("scale")], ["scale loki 1", "scale viewer 1"])

    def test_a_finished_jobs_pod_is_ignored_and_a_running_one_refused(self):
        job = {"metadata": {"name": "scan-1", "ownerReferences": [{"kind": "Job"}]}, "status": {"phase": "Succeeded"}}
        self.finished = [job]
        self.stop()
        self.state.unlink()
        self.log.clear()
        self.running, job["status"]["phase"] = True, "Running"
        with self.assertRaisesRegex(rv.Step, "Job is running"):
            self.stop()
        self.assertEqual(self.log, [])

    def test_stop_refuses_an_app_that_deletes_its_claims(self):
        self.when_scaled = "Delete"
        with self.assertRaisesRegex(rv.Step, "whenScaled"):
            self.stop()
        self.assertEqual(self.log, [])

    def test_start_touches_nothing_until_all_is_well(self):
        self.stop()
        self.log.clear()
        cases = {"still there": [node("old"), node("new", **STORAGE)], "isn't Ready": [node("new", "False", **STORAGE)],
                 "lacks": [node("new")]}
        for message, nodes in cases.items():
            with self.subTest(message), self.assertRaisesRegex(rv.Step, message):
                self.nodes = nodes
                rv.start("old", "new", self.state, self.said.append)
        self.nodes, self.sums["new"] = [node("new", **STORAGE)], "changed"
        with self.assertRaisesRegex(rv.Step, "isn't what stop left"):
            rv.start("old", "new", self.state, self.said.append)
        self.assertEqual(self.log, [])


if __name__ == "__main__":
    unittest.main()
