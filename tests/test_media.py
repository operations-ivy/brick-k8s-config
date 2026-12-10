"""media/: the movies-480p CronJob and its script (stdlib unittest)."""

import importlib.util
import types
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
MEDIA = ROOT / "media"


def docs(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


def audio_track(probe_output: str) -> str:
    """Run the script's audio_track with a fake ffprobe that prints probe_output."""
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "out").write_text(probe_output)
        fake = Path(tmp) / "ffprobe"
        fake.write_text('#!/bin/sh\ncat "$(dirname "$0")/out"\n')
        fake.chmod(0o755)
        env = dict(os.environ, PATH=f"{tmp}:{os.environ['PATH']}")
        result = subprocess.run(["bash", "-c", 'source "$1"; audio_track x.mkv', "bash", str(MEDIA / "convert-480p.sh")],
                                capture_output=True, text=True, env=env)
    return result.stdout.strip()


class MediaTest(unittest.TestCase):
    def test_configmap_carries_the_scripts(self):
        [cm] = docs(MEDIA / "movies-script.yaml")
        for name in ("convert-480p.sh", "convert-server.py", "convert-worker.sh"):
            with self.subTest(script=name):
                self.assertEqual(cm["data"][name], (MEDIA / name).read_text(), "run scripts/media-configmap")

    def test_scripts_parse(self):
        for name in ("convert-480p.sh", "convert-worker.sh"):
            with self.subTest(script=name):
                result = subprocess.run(["bash", "-n", str(MEDIA / name)], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_workers_are_gentle_and_fenced(self):
        by_name = {(d["kind"], d["metadata"]["name"]): d for d in docs(MEDIA / "convert-workers.yaml")}
        server = by_name[("Deployment", "movies-convert-server")]["spec"]["template"]["spec"]
        worker = by_name[("Deployment", "movies-convert-worker")]["spec"]["template"]["spec"]
        self.assertEqual(server["nodeSelector"], {"kubernetes.io/hostname": "brick2000"})
        self.assertEqual(worker["nodeSelector"], {"kubernetes.io/hostname": "bricktop"})
        # Heavy compute runs on bricktop (the user, 2026-11-30): it tolerates the amd64 taint.
        self.assertIn({"key": "chuck.io/amd64", "operator": "Equal", "value": "true", "effect": "NoSchedule"},
                      worker["tolerations"])
        for pod in (server, worker):
            self.assertEqual(pod["priorityClassName"], "media-batch")
            self.assertTrue(pod["securityContext"]["runAsNonRoot"])
        # Only the workers reach the server.
        ingress = by_name[("NetworkPolicy", "movies-convert-server")]["spec"]["ingress"]
        self.assertEqual(ingress[0]["from"], [{"podSelector": {"matchLabels": {"app": "movies-convert-worker"}}}])

    def test_english_audio_is_chosen(self):
        cases = (("1,jpn\n2,eng\n", "0:2"), ("1,ENG\n2,jpn\n", "0:1"),
                 # No English track: nothing, so encode falls back to the first audio track.
                 ("1,jpn\n", ""), ("1\n", ""))
        for probe, expected in cases:
            with self.subTest(probe=probe):
                self.assertEqual(audio_track(probe), expected)

    def test_cronjob_is_gentle_and_pinned(self):
        by_kind = {d["kind"]: d for d in docs(MEDIA / "movies.yaml")}
        cron = by_kind["CronJob"]["spec"]
        pod = cron["jobTemplate"]["spec"]["template"]["spec"]
        [container] = pod["containers"]
        self.assertEqual(cron["concurrencyPolicy"], "Forbid")
        self.assertEqual(pod["priorityClassName"], by_kind["PriorityClass"]["metadata"]["name"])
        self.assertLess(by_kind["PriorityClass"]["value"], 0)
        self.assertEqual(by_kind["PriorityClass"]["preemptionPolicy"], "Never")
        # As many threads as cores, and never more than brick2000's four.
        [threads] = [e["value"] for e in container["env"] if e["name"] == "THREADS"]
        self.assertEqual(container["resources"]["limits"]["cpu"], threads)
        self.assertLessEqual(int(threads), 4)
        self.assertIn("@sha256:", container["image"])
        self.assertEqual(pod["nodeSelector"], {"kubernetes.io/hostname": "brick2000"})
        [movies] = [v for v in pod["volumes"] if "hostPath" in v]
        self.assertEqual(movies["hostPath"]["path"], "/extra/movies")

    def test_deployed_by_cluster_manifests(self):
        app = yaml.safe_load((ROOT / "argocd/apps/cluster-manifests.yaml").read_text())
        self.assertIn("media/*.yaml", app["spec"]["source"]["directory"]["include"])



def output_rels(rels: list[str]) -> list[str]:
    """The script's 480p names for rels, as one run would give them."""
    script = 'source "$1"; shift; claim_names "$@"; for r in "$@"; do output_rel "$r"; echo; done'
    result = subprocess.run(["bash", "-c", script, "bash", str(MEDIA / "convert-480p.sh"), *rels],
                            capture_output=True, text=True, check=True)
    return result.stdout.splitlines()


class SameNameTest(unittest.TestCase):
    """Two videos of one name in one folder must not share one 480p copy (issue #112)."""

    def test_the_first_keeps_the_name_the_others_keep_their_extension(self):
        rels = ["show/X.mp4", "show/X.mkv", "show/x.AVI", "other/X.mp4", "show/Y.mkv", "Möbius.mkv", "möbius.mp4"]
        self.assertEqual(output_rels(rels), [
            "show/X.mp4.mp4",
            "show/X.mp4",  # X.mkv: first in byte order, so it keeps X.mp4
            "show/x.AVI.mp4",
            "other/X.mp4",  # another folder: no clash
            "show/Y.mp4",  # no clash: the name every copy had before
            "Möbius.mp4",
            "möbius.mp4.mp4",
        ])

    def test_server_names_copies_as_the_script_does(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "library", Path(tmp) / "480p"
            rels = ["show/X.mp4", "show/X.mkv", "show/x.AVI", "show/Y.mkv", "show/.X.avi", "Möbius.mkv", "möbius.mp4"]
            for rel in rels:
                (src / rel).parent.mkdir(parents=True, exist_ok=True)
                (src / rel).write_bytes(b"video")
            server = load_server(src, dst)
            videos = [r for r in rels if not Path(r).name.startswith(".")]
            self.assertEqual([str(server.output(r).relative_to(dst)) for r in videos], output_rels(videos))
            # Both get converted, to different copies.
            (dst / "show").mkdir(parents=True)
            (dst / "show/X.mp4").write_bytes(b"the mkv's copy")
            pending = server.pending(time.time())
            self.assertIn("show/X.mp4", pending)
            self.assertNotIn("show/X.mkv", pending)


def load_server(src: Path, dst: Path) -> types.ModuleType:
    """convert-server.py as a module, pointed at temporary folders."""
    spec = importlib.util.spec_from_file_location("convert_server", MEDIA / "convert-server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.SRC, module.DST, module.SETTLE = src, dst, 0
    return module


class ConvertServerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src, self.dst = Path(tmp.name) / "library", Path(tmp.name) / "480p"
        for rel in ("show/A - 01.mkv", "show/A - 02.mkv", "show/A - 03.mkv", "show/B - 01.mp4", "show/notes.txt",
                    "show/.hidden.mkv"):
            (self.src / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.src / rel).write_bytes(b"video " + rel.encode())
        self.server = load_server(self.src, self.dst)

    def serve(self) -> str:
        """The server on a free local port, for this test; its base URL."""
        httpd = self.server.ThreadingHTTPServer(("127.0.0.1", 0), self.server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def test_pending_skips_done_failed_and_in_progress_newest_name_first(self):
        (self.dst / "show").mkdir(parents=True)
        (self.dst / "show/A - 01.mp4").write_bytes(b"done")
        (self.dst / "show/A - 02.mp4.failed").touch()
        (self.dst / "show/.A - 03.mp4.part").touch()  # the CronJob is on it
        self.assertEqual(self.server.pending(time.time()), ["show/B - 01.mp4"])

    def test_a_copy_marked_redo_is_converted_again_and_replaced_in_place(self):
        (self.dst / "show").mkdir(parents=True)
        # Every video has a copy; only B's is marked, so only B is to do.
        for name in ("A - 01", "A - 02", "A - 03", "B - 01"):
            (self.dst / f"show/{name}.mp4").write_bytes(b"old copy")
        (self.dst / "show/B - 01.mp4.redo").touch()
        self.assertEqual(self.server.pending(time.time()), ["show/B - 01.mp4"])
        cid = self.server.claim(time.time())
        url = f"{self.serve()}/done/{cid}"
        with urllib.request.urlopen(urllib.request.Request(url, data=b"new copy", method="PUT")):
            pass
        self.assertEqual((self.dst / "show/B - 01.mp4").read_bytes(), b"new copy")
        self.assertFalse((self.dst / "show/B - 01.mp4.redo").exists())
        self.assertEqual(self.server.pending(time.time()), [])

    def test_mpeg_files_are_converted_too(self):
        (self.src / "show/D - 01.mpg").write_bytes(b"mpeg-2")
        (self.src / "show/D - 02.MPEG").write_bytes(b"mpeg-2")
        pending = self.server.pending(time.time())
        self.assertIn("show/D - 01.mpg", pending)
        self.assertIn("show/D - 02.MPEG", pending)
        self.assertIn("-iname '*.mpg' -o -iname '*.mpeg'", (MEDIA / "convert-480p.sh").read_text())

    def test_each_claim_takes_a_different_video(self):
        first, second = self.server.claim(time.time()), self.server.claim(time.time())
        self.assertNotEqual(first, second)
        self.assertEqual(self.server.claimed_rel(first), "show/B - 01.mp4")
        self.assertEqual(self.server.claimed_rel(second), "show/A - 03.mkv")
        self.assertIsNone(self.server.claimed_rel("../../etc/passwd"))

    def test_a_stale_claim_is_handed_out_again(self):
        cid = self.server.claim(time.time())
        later = time.time() + self.server.CLAIM_HOURS * 3600 + 60
        self.assertIn(self.server.claimed_rel(cid), self.server.pending(later))

    def test_claim_fetch_and_return_over_http(self):
        base = self.serve()
        with urllib.request.urlopen(urllib.request.Request(base + "/claim", method="POST")) as r:
            cid = r.read().decode()
        with urllib.request.urlopen(f"{base}/file/{cid}") as r:
            self.assertEqual(r.read(), b"video show/B - 01.mp4")
        with urllib.request.urlopen(urllib.request.Request(f"{base}/done/{cid}", data=b"480p copy", method="PUT")):
            pass
        self.assertEqual((self.dst / "show/B - 01.mp4").read_bytes(), b"480p copy")
        self.assertFalse((self.dst / ".claims" / cid).exists())
        self.assertNotIn("show/B - 01.mp4", self.server.pending(time.time()))

    def test_info_names_the_claimed_original_and_its_size(self):
        base = self.serve()
        cid = self.server.claim(time.time())
        with urllib.request.urlopen(f"{base}/info/{cid}") as r:
            self.assertEqual(r.read().decode(), f"{len(b'video show/B - 01.mp4')} show/B - 01.mp4")
        with self.assertRaises(urllib.error.HTTPError) as unknown:
            urllib.request.urlopen(f"{base}/info/{'0' * 40}")
        self.assertEqual(unknown.exception.code, 404)

    def run_worker(self, replica: Path) -> str:
        """convert-worker.sh against this server until its first copy is back,
        with an encode that copies; the path it encoded that first one from
        (it carries on with the rest of the backlog meanwhile)."""
        base = self.serve()
        tmp = self.src.parent
        seen = tmp / "encoded-from"
        fake = tmp / "fake-encode.sh"
        fake.write_text('encode() { echo "$1" >> "$SEEN"; cp "$1" "$2"; }\n')
        env = dict(os.environ, SERVER=base, WORK=str(tmp / "work"), SCRIPT=str(fake), REPLICA=str(replica),
                   RATE="10M", IDLE="60", SEEN=str(seen))
        worker = subprocess.Popen(["bash", str(MEDIA / "convert-worker.sh")], env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # Cleanups run last first: kill, then wait.
        self.addCleanup(worker.wait)
        self.addCleanup(worker.kill)
        copy = self.dst / "show/B - 01.mp4"
        deadline = time.monotonic() + 20
        while not copy.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(copy.read_bytes(), b"video show/B - 01.mp4")
        return seen.read_text().splitlines()[0]

    def test_worker_reads_the_original_from_its_replica(self):
        replica = self.src.parent / "replica"
        (replica / "show").mkdir(parents=True)
        (replica / "show/B - 01.mp4").write_bytes(b"video show/B - 01.mp4")
        self.assertEqual(self.run_worker(replica), str(replica / "show/B - 01.mp4"))

    def test_worker_fetches_what_its_replica_lacks_or_has_another_size_of(self):
        replica = self.src.parent / "replica"
        (replica / "show").mkdir(parents=True)
        (replica / "show/B - 01.mp4").write_bytes(b"an older, shorter copy")
        self.assertEqual(self.run_worker(replica), str(self.src.parent / "work/in"))


class ReplicaTest(unittest.TestCase):
    """media/extra-replica.yaml: bricktop's nightly copy of brick2000's /extra."""

    def setUp(self):
        self.by_name = {(d["kind"], d["metadata"]["name"]): d for d in docs(MEDIA / "extra-replica.yaml")}

    def test_brick2000_serves_extra_read_only(self):
        pod = self.by_name[("Deployment", "extra-rsync")]["spec"]["template"]["spec"]
        self.assertEqual(pod["nodeSelector"], {"kubernetes.io/hostname": "brick2000"})
        [extra] = [m for m in pod["containers"][0]["volumeMounts"] if m["mountPath"] == "/extra"]
        self.assertTrue(extra["readOnly"])
        conf = self.by_name[("ConfigMap", "extra-rsync")]["data"]["rsyncd.conf"]
        self.assertIn("read only = yes", conf)
        ingress = self.by_name[("NetworkPolicy", "extra-rsync")]["spec"]["ingress"]
        self.assertEqual(ingress[0]["from"], [{"podSelector": {"matchLabels": {"app": "extra-replica"}}}])

    def test_bricktop_pulls_nightly_capped_and_never_deletes(self):
        cron = self.by_name[("CronJob", "extra-replica")]["spec"]
        pod = cron["jobTemplate"]["spec"]["template"]["spec"]
        [container] = pod["containers"]
        self.assertEqual(pod["nodeSelector"], {"kubernetes.io/hostname": "bricktop"})
        self.assertEqual(cron["concurrencyPolicy"], "Forbid")
        self.assertIn("--bwlimit=2000", container["args"])
        # An unplugged drive leaves /extra empty: --delete would empty the replica.
        self.assertFalse(any(a.startswith("--delete") for a in container["args"]))
        # Retried while brick2000's policy doesn't know the new pod yet.
        self.assertIn('rsync "$@"', container["command"][2])
        [replica] = pod["volumes"]
        self.assertEqual(replica["hostPath"]["path"], "/srv/ssd2/extra")
        rsync_pod = self.by_name[("Deployment", "extra-rsync")]["spec"]["template"]["spec"]
        for image in (container["image"], rsync_pod["containers"][0]["image"]):
            self.assertIn("@sha256:", image)

    def test_workers_read_the_replicas_library(self):
        by_name = {(d["kind"], d["metadata"]["name"]): d for d in docs(MEDIA / "convert-workers.yaml")}
        pod = by_name[("Deployment", "movies-convert-worker")]["spec"]["template"]["spec"]
        [replica] = [v for v in pod["volumes"] if v["name"] == "replica"]
        self.assertEqual(replica["hostPath"]["path"], "/srv/ssd2/extra/movies/library")
        env = {e["name"]: e["value"] for e in pod["containers"][0]["env"]}
        self.assertEqual(env["REPLICA"], "/replica")


class DriveGuardTest(unittest.TestCase):
    """docs/stability.md workstream 2: nothing runs on, or writes to, a missing /extra."""

    def run_replica(self, rsync_body: str) -> tuple[subprocess.CompletedProcess, list[str]]:
        """The replica's command with a fake rsync: its result, and each rsync call."""
        cron = {(d["kind"], d["metadata"]["name"]): d for d in docs(MEDIA / "extra-replica.yaml")}[("CronJob", "extra-replica")]
        [container] = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]
        with tempfile.TemporaryDirectory() as tmp:
            tools = Path(tmp)
            rsync, calls = tools / "rsync", tools / "calls"
            calls.touch()
            rsync.write_text(f'#!/bin/sh\necho "rsync $*" >> {calls}\n{rsync_body}')
            rsync.chmod(0o755)
            env = dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}")
            result = subprocess.run([*container["command"], *container["args"]], capture_output=True, text=True, env=env)
            return result, calls.read_text().splitlines()

    def test_the_replica_copies_nothing_without_the_drive_marker(self):
        result, calls = self.run_replica('case "$*" in *.brick-mounted*) exit 23 ;; esac\n')
        self.assertEqual(result.returncode, 1)
        self.assertIn("isn't mounted", result.stderr)
        self.assertEqual(len(calls), 1)  # the marker check only, no copy

    def test_the_replica_copies_with_the_drive_marker(self):
        result, calls = self.run_replica("exit 0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 2)
        self.assertIn("rsync://extra-rsync:8730/extra/", calls[1])

    def test_convert_stops_without_the_drive_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "library", Path(tmp) / "480p"
            env = dict(os.environ, SRC=str(src), DST=str(dst), MARKER=str(Path(tmp) / ".brick-mounted"))
            result = subprocess.run(["bash", str(MEDIA / "convert-480p.sh")], capture_output=True, text=True, env=env)
            self.assertEqual(result.returncode, 1)
            self.assertIn("drive not mounted", result.stderr)
            self.assertFalse(src.exists() or dst.exists())

    def test_brick2000_pods_never_create_extra_folders_and_long_runners_check_the_marker(self):
        long_running = set()
        for path in (*MEDIA.glob("*.yaml"), ROOT / "cameras" / "cameras.yaml"):
            for doc in docs(path):
                spec = doc.get("spec", {})
                pod = spec.get("jobTemplate", {}).get("spec", spec).get("template", {}).get("spec")
                if not pod:
                    continue
                extra = [v for v in pod.get("volumes", []) if v.get("hostPath", {}).get("path", "").startswith("/extra")]
                for volume in extra:
                    with self.subTest(workload=doc["metadata"]["name"], volume=volume["name"]):
                        self.assertEqual(volume["hostPath"]["type"], "Directory")
                if extra and doc["kind"] == "Deployment":
                    probe = pod["containers"][0]["livenessProbe"]["exec"]["command"]
                    self.assertIn(".brick-mounted", " ".join(probe))
                    long_running.add(doc["metadata"]["name"])
        self.assertEqual(long_running, {"extra-rsync", "media-samba", "movies-convert-server"})


class SidecarTest(unittest.TestCase):
    """Posters, subtitles and metadata follow the videos to 480p (media-ingest ships them)."""

    def test_sidecars_are_copied_and_refreshed_junk_is_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "library", Path(tmp) / "480p"
            for rel in ("tv/Show/poster.jpg", "tv/Show/info.json", "tv/Show/ep1.srt", "movies/X.nfo",
                        "movies/X.PNG", "tv/Show/notes.txt", "tv/Show/.hidden.jpg"):
                (src / rel).parent.mkdir(parents=True, exist_ok=True)
                (src / rel).write_text(rel)
            env = dict(os.environ, SRC=str(src), DST=str(dst))

            def run():
                return subprocess.run(["bash", str(MEDIA / "convert-480p.sh")], capture_output=True, text=True,
                                      env=env, check=True).stdout

            self.assertIn("sidecars=5", run())
            self.assertFalse((dst / "tv/Show/.hidden.jpg").exists())
            got = sorted(p.relative_to(dst).as_posix() for p in dst.rglob("*") if p.is_file() and p.name[0] != ".")
            self.assertEqual(got, ["movies/X.PNG", "movies/X.nfo", "tv/Show/ep1.srt", "tv/Show/info.json",
                                   "tv/Show/poster.jpg"])
            self.assertIn("sidecars=0", run())
            (src / "tv/Show/poster.jpg").write_text("new")
            later = time.time() + 5
            os.utime(src / "tv/Show/poster.jpg", (later, later))
            self.assertIn("sidecars=1", run())
            self.assertEqual((dst / "tv/Show/poster.jpg").read_text(), "new")


FAKE_PROBE = """#!/bin/sh
cat "$(dirname "$0")/lang"
"""

# ffmpeg that records its arguments.
FAKE_FFMPEG = """#!/bin/sh
echo "$*" >> "$(dirname "$0")/ffmpeg.log"
exit 0
"""


class RedoTest(unittest.TestCase):
    """The CronJob makes a copy marked .redo again and swaps it in place."""

    def test_a_marked_copy_is_made_again_an_unmarked_one_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, dst, tools = root / "library", root / "480p", root / "bin"
            for d in (src / "movies", dst / "movies", tools):
                d.mkdir(parents=True)
            for name in ("Kept", "Redone"):
                (src / f"movies/{name}.mkv").write_text("original")
                os.utime(src / f"movies/{name}.mkv", (0, 0))  # long settled
                (dst / f"movies/{name}.mp4").write_text("old copy")
            (dst / "movies/Redone.mp4.redo").touch()
            (tools / "ffprobe").write_text("#!/bin/sh\necho 1,eng\n")
            # ffmpeg that writes "new copy" to its last argument, the output.
            (tools / "ffmpeg").write_text('#!/bin/sh\nfor last; do :; done\necho "new copy" > "$last"\n')
            for tool in ("ffprobe", "ffmpeg"):
                (tools / tool).chmod(0o755)
            env = dict(os.environ, SRC=str(src), DST=str(dst), PATH=f"{tools}:{os.environ['PATH']}")
            out = subprocess.run(["bash", str(MEDIA / "convert-480p.sh")], capture_output=True, text=True,
                                 env=env, check=True).stdout
            self.assertIn("converted=1", out)
            self.assertEqual((dst / "movies/Redone.mp4").read_text(), "new copy\n")
            self.assertFalse((dst / "movies/Redone.mp4.redo").exists())
            self.assertEqual((dst / "movies/Kept.mp4").read_text(), "old copy")


class EncodeTest(unittest.TestCase):
    """Every 480p copy is a fresh x264 encode, even of a video already 480p
    H.264: copied streams smeared in RetroArch's player (2026-11-30)."""

    def run_script(self, call: str, lang: str = "1,eng\n") -> tuple[subprocess.CompletedProcess, list[str]]:
        with tempfile.TemporaryDirectory() as tmp:
            tools = Path(tmp)
            (tools / "lang").write_text(lang)
            for name, text in (("ffprobe", FAKE_PROBE), ("ffmpeg", FAKE_FFMPEG)):
                (tools / name).write_text(text)
                (tools / name).chmod(0o755)
            env = dict(os.environ, PATH=f"{tmp}:{os.environ['PATH']}")
            result = subprocess.run(["bash", "-c", f'source "$1"; {call}', "bash", str(MEDIA / "convert-480p.sh")],
                                    capture_output=True, text=True, env=env)
            log = tools / "ffmpeg.log"
            return result, log.read_text().splitlines() if log.exists() else []

    def test_every_video_is_encoded_with_x264(self):
        result, [args] = self.run_script("encode in.mkv out.mp4 -sn")
        self.assertEqual(result.returncode, 0)
        self.assertIn("-c:v libx264", args)
        self.assertNotIn("-c:v copy", args)

    def test_the_english_audio_track_is_kept(self):
        cases = (("1,jpn\n2,eng\n", "-map 0:2"), ("1,jpn\n", "-map 0:a:0?"))
        for lang, expected in cases:
            with self.subTest(lang=lang):
                _, [args] = self.run_script("encode in.mkv out.mp4 -sn", lang=lang)
                self.assertIn(expected, args)


if __name__ == "__main__":
    unittest.main()
