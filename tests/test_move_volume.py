"""scripts/move-volume: the PV and PVC it re-creates, and what it reads."""

import importlib.machinery
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
loader = importlib.machinery.SourceFileLoader("move_volume", str(SCRIPTS / "move-volume"))
mv = importlib.util.module_from_spec(importlib.util.spec_from_loader("move_volume", loader))
sys.modules["move_volume"] = mv  # @dataclass looks its module up there
loader.exec_module(mv)

PATH = "/var/lib/rancher/k3s/storage/pvc-1_monitoring_data"
PV = {
    "metadata": {"name": "pvc-1", "uid": "u1", "resourceVersion": "9",
                 "annotations": {"pv.kubernetes.io/provisioned-by": "rancher.io/local-path",
                                 "pv.kubernetes.io/bound-by-controller": "yes",
                                 "kubectl.kubernetes.io/last-applied-configuration": "{}"}},
    "spec": {"capacity": {"storage": "1Gi"}, "accessModes": ["ReadWriteOnce"],
             "persistentVolumeReclaimPolicy": "Delete", "storageClassName": "local-path",
             "hostPath": {"path": PATH, "type": "DirectoryOrCreate"},
             "claimRef": {"kind": "PersistentVolumeClaim", "namespace": "monitoring", "name": "data",
                          "uid": "c1", "resourceVersion": "8"},
             "nodeAffinity": {"required": {"nodeSelectorTerms": [{"matchExpressions": [
                 {"key": "kubernetes.io/hostname", "operator": "In", "values": ["brick2000"]}]}]}}},
}
PVC = {
    "metadata": {"name": "data", "namespace": "monitoring", "uid": "c1", "labels": {"app": "x"},
                 "annotations": {"pv.kubernetes.io/bind-completed": "yes",
                                 "volume.kubernetes.io/selected-node": "brick2000",
                                 "kubectl.kubernetes.io/last-applied-configuration": '{"spec":{"volumeName":"pvc-1"}}',
                                 "note": "kept"}},
    "spec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}},
             "storageClassName": "local-path", "volumeMode": "Filesystem", "volumeName": "pvc-1"},
}


class MovedTest(unittest.TestCase):
    def test_the_pv_keeps_name_path_and_size_and_moves_its_pin(self):
        new = mv.moved_pv(PV, "brick420")
        self.assertEqual(new["metadata"]["name"], "pvc-1")
        self.assertEqual(mv.pv_path(new), PATH)
        self.assertEqual(mv.pv_node(new), "brick420")
        self.assertEqual(new["spec"]["capacity"], {"storage": "1Gi"})
        self.assertEqual(new["spec"]["persistentVolumeReclaimPolicy"], "Delete")

    def test_the_pv_drops_server_fields_and_waits_for_its_claim(self):
        new = mv.moved_pv(PV, "brick420")
        self.assertNotIn("uid", new["metadata"])
        self.assertEqual(new["spec"]["claimRef"]["name"], "data")
        self.assertNotIn("uid", new["spec"]["claimRef"])
        self.assertEqual(new["metadata"]["annotations"], {"pv.kubernetes.io/provisioned-by": "rancher.io/local-path"})
        self.assertEqual(mv.pv_node(PV), "brick2000")  # the original is left as it was
        self.assertIsNone(mv.pv_node({"spec": {}}))

    def test_the_claim_binds_straight_to_its_volume(self):
        new = mv.moved_pvc(PVC)
        self.assertEqual(new["spec"]["volumeName"], "pvc-1")
        self.assertEqual(new["metadata"]["annotations"], {"note": "kept"})
        self.assertEqual(new["metadata"]["labels"], {"app": "x"})
        self.assertNotIn("uid", new["metadata"])


class ReadTest(unittest.TestCase):
    def test_selector_fits(self):
        labels = {"chuck.io/storage-node": "true", "kubernetes.io/hostname": "brick420"}
        self.assertEqual(mv.selector_fits({"chuck.io/storage-node": "true"}, labels), [])
        self.assertEqual(mv.selector_fits({"disk": "ssd"}, labels), ["disk=ssd"])

    def test_argo_app_from_the_tracking_id(self):
        obj = {"metadata": {"annotations": {mv.TRACKING: "loki:apps/StatefulSet:monitoring/loki"}}}
        self.assertEqual(mv.argo_app(obj), "loki")
        self.assertIsNone(mv.argo_app({"metadata": {}}))

    def test_a_pv_without_a_path_is_refused(self):
        with self.assertRaises(mv.Step):
            mv.pv_path({"metadata": {"name": "x"}, "spec": {}})


class OwnerTest(unittest.TestCase):
    POD = {"metadata": {"name": "p", "ownerReferences": [{"kind": "ReplicaSet", "name": "rs"}]}}

    def owner(self, objects: dict, pod: dict = POD):
        with mock.patch.object(mv, "kjson", lambda *args: objects[args[-2:]]):
            return mv.owner_app("ns", pod)

    def test_a_deployment_through_its_replicaset(self):
        app = self.owner({
            ("replicaset", "rs"): {"metadata": {"ownerReferences": [{"kind": "Deployment", "name": "d"}]}},
            ("deployment", "d"): {"metadata": {"annotations": {mv.TRACKING: "pg:apps/Deployment:ns/d"}},
                                  "spec": {"replicas": 2}}})
        self.assertEqual(app, mv.App("Deployment", "d", 2, "pg"))

    def test_a_statefulset_run_by_a_prometheus_scales_the_prometheus(self):
        pod = {"metadata": {"name": "p", "ownerReferences": [{"kind": "StatefulSet", "name": "s"}]}}
        app = self.owner({
            ("statefulset", "s"): {"metadata": {"ownerReferences": [{"kind": "Prometheus", "name": "k"}]}, "spec": {}},
            ("prometheus", "k"): {"metadata": {"annotations": {mv.TRACKING: "kps:x"}}, "spec": {"replicas": 1}}}, pod)
        self.assertEqual(app, mv.App("Prometheus", "k", 1, "kps"))

    def test_anything_else_is_refused(self):
        pod = {"metadata": {"name": "p", "ownerReferences": [{"kind": "DaemonSet", "name": "ds"}]}}
        with self.assertRaises(mv.Step):
            self.owner({("daemonset", "ds"): {"metadata": {}, "spec": {}}}, pod)


class PodReadyTest(unittest.TestCase):
    def test_ready_only_on_the_node_with_every_container_ready(self):
        pod = {"spec": {"nodeName": "brick420"}, "status": {"containerStatuses": [{"ready": True}]}}
        self.assertTrue(mv.pod_ready(pod, "brick420"))
        self.assertFalse(mv.pod_ready(pod, "brick2000"))
        self.assertFalse(mv.pod_ready({"spec": {"nodeName": "brick420"}, "status": {}}, "brick420"))


if __name__ == "__main__":
    unittest.main()
