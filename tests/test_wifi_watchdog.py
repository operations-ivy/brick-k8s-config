"""node-health/wifi-watchdog.yaml: the DaemonSet and its inline script (stdlib unittest)."""

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "node-health" / "wifi-watchdog.yaml"

FAKE_IP = '#!/bin/sh\n[ -e "$FAKE/no-route" ] || echo "default via 192.168.1.1 dev wlan0 proto dhcp"\n'
# Each ping call takes the next line of ping-results (0 answers, 1 doesn't);
# past the end, the gateway answers.
FAKE_PING = """#!/bin/sh
n=$(cat "$FAKE/ping-calls" 2>/dev/null || echo 0); n=$((n + 1)); echo $n > "$FAKE/ping-calls"
code=$(sed -n "${n}p" "$FAKE/ping-results")
exit ${code:-0}
"""
FAKE_MODPROBE = '#!/bin/sh\necho "modprobe $*" >> "$FAKE/calls.log"\n'
# NetworkManager: the device is ready (30), on the profile in `active`, with the
# saved profiles in `profiles`; `connection up` fails for the names in up-fails.
FAKE_NMCLI = """#!/bin/sh
case "$*" in
    "-g GENERAL.STATE device show"*) echo "30 (disconnected)" ;;
    "-g GENERAL.CONNECTION device show"*) cat "$FAKE/active" 2>/dev/null ;;
    "-g NAME,TYPE,AUTOCONNECT connection show") cat "$FAKE/profiles" ;;
    "radio wifi") cat "$FAKE/radio" 2>/dev/null || echo enabled ;;
    "radio wifi on"|"radio wifi off")
        echo "nmcli $*" >> "$FAKE/calls.log"
        [ "$3" = on ] && echo enabled > "$FAKE/radio" || echo disabled > "$FAKE/radio" ;;
    "--wait 45 connection up "*)
        echo "nmcli up $5" >> "$FAKE/calls.log"
        grep -qx "$5" "$FAKE/up-fails" 2>/dev/null && exit 10
        exit 0 ;;
    *) echo "unexpected: nmcli $*" >> "$FAKE/calls.log"; exit 2 ;;
esac
"""
PROFILES = "other:802-11-wireless:yes\nhome:802-11-wireless:yes\nspare:802-11-wireless:no\ncni0:bridge:no\n"


def daemonset() -> dict:
    [ds] = [d for d in yaml.safe_load_all(MANIFEST.read_text()) if d]
    return ds


def container() -> dict:
    [c] = daemonset()["spec"]["template"]["spec"]["containers"]
    return c


def script() -> str:
    return container()["args"][0]


def run(ping_results: list[int], checks: int, holders: tuple[str, ...] = ("brcmfmac_cyw",),
        no_route: bool = False, active: str = "", up_fails: tuple[str, ...] = (),
        wired: bool = False, radio: str = "enabled", soft: str = "0") -> tuple[list[str], str]:
    """Run the script for `checks` checks; return the modprobe and nmcli calls and its log.
    `radio` is NetworkManager's global switch, `soft` wlan0's own rfkill switch (1 blocked);
    on the cable, the last call is that switch's state at the end ("soft=0" or "soft=1")."""
    with tempfile.TemporaryDirectory() as tmp:
        fake = Path(tmp)
        for name, body in (("ip", FAKE_IP), ("ping", FAKE_PING), ("modprobe", FAKE_MODPROBE),
                           ("nmcli", FAKE_NMCLI), ("sleep", "#!/bin/sh\n")):
            (fake / name).write_text(body)
            (fake / name).chmod(0o755)
        (fake / "ping-results").write_text("".join(f"{r}\n" for r in ping_results))
        (fake / "profiles").write_text(PROFILES)
        (fake / "up-fails").write_text("".join(f"{n}\n" for n in up_fails))
        if active:
            (fake / "active").write_text(active + "\n")
        if no_route:
            (fake / "no-route").touch()
        (fake / "radio").write_text(radio + "\n")
        (fake / "soft").write_text(soft + "\n")
        if wired:
            (fake / "wired-only").touch()
        for h in holders:
            (fake / "modules" / "brcmfmac" / "holders" / h).mkdir(parents=True)
        env = dict(os.environ, PATH=f"{fake}:{os.environ['PATH']}", FAKE=str(fake),
                   MODULES=str(fake / "modules"), CHECKS=str(checks), WIRED_MARK=str(fake / "wired-only"),
                   WIFI_RFKILL=str(fake / "soft"))
        result = subprocess.run(["bash", "-c", script()], capture_output=True, text=True, env=env, timeout=30)
        log_file = fake / "calls.log"
        calls = log_file.read_text().splitlines() if log_file.exists() else []
        if wired:
            calls.append(f"soft={(fake / 'soft').read_text().strip()}")
    return calls, result.stdout + result.stderr


MODPROBE = ["modprobe -r brcmfmac_cyw brcmfmac", "modprobe brcmfmac"]
RELOAD = [*MODPROBE, "nmcli up other"]  # never saw a profile: the first saved one


class WatchdogScriptTest(unittest.TestCase):
    def test_healthy_never_reloads(self):
        calls, log = run([], checks=60, active="home")
        self.assertEqual(calls, [])
        self.assertNotIn("down", log)

    def test_three_minutes_down_reloads_once(self):
        calls, log = run([1] * 12, checks=13)
        self.assertEqual(calls, RELOAD)
        self.assertIn("wlan0 is down", log)
        self.assertIn("connected wlan0 to other", log)
        self.assertIn("wlan0 is back", log)

    def test_eleven_failed_checks_do_not_reload(self):
        calls, _ = run([1] * 11, checks=20)
        self.assertEqual(calls, [])

    def test_a_blip_resets_the_count(self):
        calls, _ = run([1] * 11 + [0] + [1] * 11, checks=30)
        self.assertEqual(calls, [])

    def test_still_down_waits_out_the_cooldown(self):
        # Reloads at check 12; the next may come only after 40 more checks.
        calls, _ = run([1] * 100, checks=51)
        self.assertEqual(calls, RELOAD)
        calls, _ = run([1] * 100, checks=52)
        self.assertEqual(calls, RELOAD * 2)

    def test_no_default_route_counts_as_down(self):
        calls, _ = run([], checks=12, no_route=True)
        self.assertEqual(calls, RELOAD)

    def test_bookworm_holder(self):
        calls, _ = run([1] * 12, checks=12, holders=("brcmfmac_wcc",))
        self.assertEqual(calls[:2], ["modprobe -r brcmfmac_wcc brcmfmac", "modprobe brcmfmac"])

    def test_no_holders(self):
        calls, log = run([1] * 12, checks=12, holders=())
        self.assertEqual(calls[:2], ["modprobe -r brcmfmac", "modprobe brcmfmac"])
        self.assertIn("holders: none", log)

    def test_brings_back_the_profile_it_was_on(self):
        calls, log = run([0] + [1] * 12, checks=13, active="home")
        self.assertEqual(calls, [*MODPROBE, "nmcli up home"])
        self.assertIn("connected wlan0 to home", log)

    def test_tries_the_other_saved_wifi_profiles_in_turn(self):
        # Not "spare" (no autoconnect) or cni0 (not Wi-Fi).
        calls, log = run([0] + [1] * 12, checks=13, active="home", up_fails=("home",))
        self.assertEqual(calls, [*MODPROBE, "nmcli up home", "nmcli up other"])
        self.assertIn("connected wlan0 to other", log)

    def test_gives_up_after_three_rounds(self):
        calls, log = run([1] * 12, checks=12, up_fails=("home", "other"))
        self.assertEqual(calls, [*MODPROBE] + ["nmcli up other", "nmcli up home"] * 3)
        self.assertIn("couldn't connect wlan0 (tried: other home)", log)


class WatchdogManifestTest(unittest.TestCase):
    def test_the_wired_mark_is_on_the_host(self):
        self.assertIn("WIRED_MARK=${WIRED_MARK:-/etc/brick/wired-only}", script())

    def test_runs_on_every_pi_and_stays_on_a_notready_one(self):
        spec = daemonset()["spec"]["template"]["spec"]
        self.assertEqual(spec["tolerations"], [{"operator": "Exists"}])
        self.assertTrue(spec["hostPID"])
        self.assertTrue(container()["securityContext"]["privileged"])

    def test_stays_off_amd64_nodes(self):
        # brcmfmac and wlan0 are the Pis'; bricktop's Intel Wi-Fi is wlo1.
        spec = daemonset()["spec"]["template"]["spec"]
        self.assertEqual(spec["nodeSelector"], {"kubernetes.io/arch": "arm64"})

    def test_enters_the_hosts_namespaces(self):
        self.assertEqual(container()["command"][:3], ["nsenter", "-t", "1"])

    def test_script_has_no_kubernetes_variable_references(self):
        # Kubernetes replaces $(NAME) in args with an env var of that name.
        self.assertEqual(re.findall(r"\$\([A-Za-z_][A-Za-z0-9_]*\)", script()), [])

    def test_argo_cd_deploys_it(self):
        app = yaml.safe_load((ROOT / "argocd" / "apps" / "cluster-manifests.yaml").read_text())
        self.assertIn("node-health/*.yaml", app["spec"]["source"]["directory"]["include"])


class WiredTest(unittest.TestCase):
    """On the cable: Wi-Fi is the fallback, not the thing to heal. Only wlan0's
    own radio is switched (brick666's monitor dongle stays on)."""

    def test_three_minutes_without_the_cable_turn_wifi_on_and_connect(self):
        calls, log = run([1] * 12, checks=12, wired=True, soft="1")
        self.assertIn("nmcli up other", calls)
        self.assertEqual(calls[-1], "soft=0")
        self.assertFalse([c for c in calls if c.startswith(("modprobe", "nmcli radio"))])
        self.assertIn("falling back to Wi-Fi", log)

    def test_a_node_turned_off_the_old_way_gets_networkmanagers_switch_back(self):
        calls, _ = run([1] * 12, checks=12, wired=True, radio="disabled", soft="1")
        self.assertEqual(calls[0], "nmcli radio wifi on")
        self.assertEqual(calls[-1], "soft=0")

    def test_less_than_that_changes_nothing(self):
        calls, _ = run([1] * 11, checks=11, wired=True, soft="1")
        self.assertEqual(calls, ["soft=1"])

    def test_five_good_minutes_turn_wifi_off_again(self):
        calls, log = run([0] * 20, checks=20, wired=True, soft="0")
        self.assertEqual(calls, ["soft=1"])  # wlan0's alone, never nmcli radio wifi off
        self.assertIn("back on the cable", log)

    def test_a_good_cable_with_wifi_off_is_left_alone(self):
        for radio in ("enabled", "disabled"):  # off its own way, or the old way
            with self.subTest(radio=radio):
                calls, _ = run([0] * 30, checks=30, wired=True, radio=radio, soft="1")
                self.assertEqual(calls, ["soft=1"])

    def test_one_failure_resets_the_good_streak(self):
        calls, _ = run([0] * 19 + [1] + [0] * 19, checks=39, wired=True, soft="0")
        self.assertEqual(calls, ["soft=0"])


if __name__ == "__main__":
    unittest.main()
