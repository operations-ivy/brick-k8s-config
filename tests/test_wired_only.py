"""scripts/wired-only: what it reads from the node and what it sets."""

import importlib.machinery
import importlib.util
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
loader = importlib.machinery.SourceFileLoader("wired_only", str(SCRIPTS / "wired-only"))
wo = importlib.util.module_from_spec(importlib.util.spec_from_loader("wired_only", loader))
sys.modules["wired_only"] = wo
loader.exec_module(wo)


class ReadTest(unittest.TestCase):
    def test_wired_is_the_device_and_its_address_on_the_switch(self):
        self.assertEqual(wo.wired("eth0\n10.77.0.24/24\n"), wo.Link("eth0", "10.77.0.24"))

    def test_not_on_the_switch_or_not_up_is_none(self):
        self.assertIsNone(wo.wired("eth0\n192.168.1.183/24\n"))
        self.assertIsNone(wo.wired("\n\n"))
        self.assertIsNone(wo.wired("eth0\n"))

    def test_the_default_device_is_the_lowest_metric(self):
        routes = ("default via 192.168.1.1 dev wlan0 proto dhcp metric 600\n"
                  "default via 10.77.0.23 dev eth0 proto static metric 700\n")
        self.assertEqual(wo.default_device(routes), "wlan0")
        self.assertEqual(wo.default_device(routes.splitlines()[1]), "eth0")
        self.assertIsNone(wo.default_device(""))


class SetTest(unittest.TestCase):
    def test_on_routes_through_the_gateway_behind_wifi(self):
        args = wo.modify_args(True)
        self.assertEqual(args["ipv4.gateway"], wo.GATEWAY)
        self.assertEqual(args["ipv4.never-default"], "no")
        self.assertGreater(int(args["ipv4.route-metric"]), 600)  # Wi-Fi wins when its radio is on

    def test_off_is_never_default_again(self):
        args = wo.modify_args(False)
        self.assertEqual(args["ipv4.never-default"], "yes")
        self.assertEqual(args["ipv4.gateway"], "")

    def test_only_wlan0s_radio_is_switched(self):
        # Never nmcli radio wifi off: it blocks brick666's monitor dongle too.
        for on, value in ((False, "1"), (True, "0")):
            with self.subTest(on=on):
                cmd = wo.radio_cmd(on)
                self.assertNotIn("radio wifi off", cmd)
                self.assertIn(f"echo {value} > $f", cmd)
                self.assertIn("/sys/class/net/wlan0/phy80211/rfkill*/soft", cmd)
                # NetworkManager's switch goes on before wlan0's is set.
                self.assertLess(cmd.index("nmcli radio wifi on"), cmd.index("echo"))

    def test_the_boot_guard_blocks_wlan0_after_networkmanager(self):
        unit = wo.boot_unit()
        self.assertIn("After=NetworkManager.service", unit)
        self.assertIn(f"ConditionPathExists={wo.WIRED_MARK}", unit)
        self.assertIn("WantedBy=multi-user.target", unit)
        exec_start = next(line for line in unit.splitlines() if line.startswith("ExecStart="))
        # NetworkManager unblocks the radio while it starts: wait for it first.
        self.assertLess(exec_start.index("nm-online -s"), exec_start.index("echo 1"))
        self.assertIn("/sys/class/net/wlan0/phy80211/rfkill*/soft", exec_start)
        self.assertNotIn("radio wifi off", exec_start)
        # systemd would expand a bare $f to nothing.
        self.assertNotRegex(exec_start, r"(?<!\$)\$f")

    def test_the_boot_guard_is_installed_and_removed(self):
        self.assertIn(f"systemctl enable {wo.BOOT_UNIT}", wo.guard_cmd(True))
        self.assertIn(f"tee {wo.BOOT_UNIT_PATH}", wo.guard_cmd(True))
        off = wo.guard_cmd(False)
        self.assertIn(f"systemctl disable {wo.BOOT_UNIT}", off)
        self.assertIn(f"rm -f {wo.BOOT_UNIT_PATH}", off)

    def test_the_gateway_keeps_its_wifi(self):
        with self.assertRaises(wo.Step):
            wo.move(wo.GATEWAY_HOST, dry=True, say=lambda _: None)


if __name__ == "__main__":
    unittest.main()
