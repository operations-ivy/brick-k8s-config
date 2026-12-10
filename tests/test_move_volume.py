"""scripts/move-volume: the PV and PVC it re-creates, and what it reads."""

import importlib.machinery
import importlib.util
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
loader = importlib.machinery.SourceFileLoader("move_volume", str(SCRIPTS / "move-volume"))
mv = importlib.util.module_from_spec(importlib.util.spec_from_loader("move_volume", loader))
sys.modules["move_volume"] = mv  # @dataclass looks its module up there
loader.exec_module(mv)

PATH = "/var/lib/rancher/k3s/storage/pvc-1_monitoring_data"
PV = {
    "metadata": {"name": "pvc-1", "uid": "u1", "resourceVersion": "9",
                 "annotations": {"pv.kubernetes.io/provisioned-by": "rancher.io/local-path",
                                 "pv.kubernetes.io/bound-by-controller": "yes"}},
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


if __name__ == "__main__":
    unittest.main()
