"""experiments/room-temp.yaml: the room-temperature experiment's CronJob and
its script (stdlib unittest)."""

import functools
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "experiments" / "room-temp.yaml"


@functools.cache
def docs() -> dict[str, dict]:
    return {doc["kind"]: doc for doc in yaml.safe_load_all(MANIFEST.read_text())}


@functools.cache
def record():
    """record.py, loaded from its ConfigMap."""
    source = docs()["ConfigMap"]["data"]["record.py"]
    module = types.ModuleType("record")
    exec(compile(source, "record.py", "exec"), module.__dict__)
    return module


def fake_fetch(readings: dict[str, dict[datetime, float]]):
    """A query_range stand-in: each column's readings, by its query."""
    by_query = {record().COLUMNS[column]: series for column, series in readings.items()}

    def fetch(query, start, end):
        return {int(moment.timestamp()): value for moment, value in by_query.get(query, {}).items()
                if start <= moment <= end}
    return fetch


class Manifests(unittest.TestCase):
    def test_deployed_by_cluster_manifests(self):
        app = yaml.safe_load((ROOT / "argocd/apps/cluster-manifests.yaml").read_text())
        self.assertIn("experiments/*.yaml", app["spec"]["source"]["directory"]["include"])

    def test_the_job_writes_to_srv_extra_on_bricktop_with_a_pinned_image(self):
        pod = docs()["CronJob"]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        [container] = pod["containers"]
        self.assertIn("@sha256:", container["image"])
        self.assertEqual(pod["nodeSelector"], {"kubernetes.io/hostname": "bricktop"})
        [data] = [volume for volume in pod["volumes"] if "hostPath" in volume]
        self.assertEqual(data["hostPath"]["path"], "/srv/extra/experiments/room-temp")
        self.assertEqual(pod["securityContext"]["runAsUser"], 1000)

    def test_the_job_and_the_script_agree_on_the_dates(self):
        [container] = docs()["CronJob"]["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]
        env = {item["name"]: item["value"] for item in container["env"]}
        self.assertEqual(datetime.fromisoformat(env["START"]), record().START)
        self.assertEqual(datetime.fromisoformat(env["END"]), record().END)
        self.assertEqual(Path(env["CSV"]), record().CSV)

    def test_the_first_weeks_file_is_left_alone(self):
        self.assertNotEqual(record().CSV.name, "readings.csv")

    def test_both_sticks_and_brick1982s_original_reading(self):
        self.assertEqual(list(record().COLUMNS), ["brick1982_f", "presto_f", "brick1982_raw_f"])


class Recording(unittest.TestCase):
    def setUp(self):
        self.csv = Path(self.enterContext(tempfile.TemporaryDirectory())) / "readings.csv"
        self.start = record().START

    def minute(self, count: int) -> datetime:
        return self.start + timedelta(minutes=count)

    def lines(self) -> list[str]:
        return self.csv.read_text().splitlines()

    def test_first_run_writes_a_header_and_every_minute_since_start(self):
        fetch = fake_fetch({"brick1982_f": {self.minute(offset): 81.0 + offset for offset in range(5)},
                            "presto_f": {self.minute(offset): 75.5 for offset in range(5)},
                            "brick1982_raw_f": {self.minute(offset): 84.0 for offset in range(5)}})
        written = record().run(self.minute(6), self.csv, fetch)  # minutes 0-4 are past SETTLE
        self.assertEqual(written, 5)
        self.assertEqual(self.lines()[0], "time,brick1982_f,presto_f,brick1982_raw_f")
        self.assertEqual(self.lines()[1], f"{self.start.isoformat()},81.00,75.50,84.00")

    def test_a_later_run_carries_on_after_the_last_row(self):
        fetch = fake_fetch({"brick1982_f": {self.minute(offset): 81.0 for offset in range(20)},
                            "presto_f": {self.minute(offset): 75.0 for offset in range(20)}})
        record().run(self.minute(6), self.csv, fetch)
        written = record().run(self.minute(12), self.csv, fetch)
        self.assertEqual(written, 6)  # minutes 5-10
        times = [line.split(",")[0] for line in self.lines()[1:]]
        self.assertEqual(len(times), len(set(times)))
        self.assertEqual(times[-1], self.minute(10).isoformat())

    def test_a_stick_with_no_reading_is_left_blank_and_a_minute_with_neither_is_skipped(self):
        fetch = fake_fetch({"brick1982_f": {self.minute(0): 81.0, self.minute(1): 81.0},
                            "presto_f": {self.minute(0): 75.0}})
        record().run(self.minute(4), self.csv, fetch)
        self.assertEqual(self.lines()[1:], [f"{self.minute(0).isoformat()},81.00,75.00,",
                                             f"{self.minute(1).isoformat()},81.00,,"])

    def test_nothing_is_recorded_past_the_end(self):
        end = record().END
        fetch = fake_fetch({"presto_f": {end + timedelta(minutes=offset): 75.0 for offset in range(-2, 3)}})
        record().run(end + timedelta(hours=1), self.csv, fetch)
        self.assertEqual(self.lines()[-1].split(",")[0], end.isoformat())

    def test_long_gaps_are_fetched_in_chunks(self):
        calls = []

        def fetch(query, start, end):
            calls.append((start, end))
            return {}
        record().run(self.start + timedelta(days=1), self.csv, fetch)
        self.assertTrue(all(end - start < record().CHUNK for start, end in calls))
        self.assertGreater(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
