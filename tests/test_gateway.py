"""scripts/gateway: the nft rules it writes and what it reads from the host."""

import importlib.machinery
import importlib.util
import ipaddress
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
loader = importlib.machinery.SourceFileLoader("gateway", str(SCRIPTS / "gateway"))
gateway = importlib.util.module_from_spec(importlib.util.spec_from_loader("gateway", loader))
loader.exec_module(gateway)


class RulesTest(unittest.TestCase):
    def test_masquerades_only_the_wired_subnet_out_the_uplink(self):
        text = gateway.rules(ipaddress.ip_network("10.77.0.0/24"), "wlo1")
        self.assertIn('ip saddr 10.77.0.0/24 ip daddr != 10.77.0.0/24 oifname "wlo1" masquerade', text)

    def test_reloading_replaces_its_own_table_and_nothing_else(self):
        text = gateway.rules(gateway.WIRED_SUBNET, "wlo1")
        self.assertNotIn("flush ruleset", text)  # would wipe k3s' iptables-nft tables
        self.assertIn("delete table ip brick_gateway", text)
        self.assertLess(text.index("table ip brick_gateway\n"), text.index("delete table"))

    def test_the_unit_loads_and_removes_the_table(self):
        text = gateway.unit()
        self.assertIn(f"ExecStart=/usr/sbin/nft -f {gateway.RULES}", text)
        self.assertIn("ExecStop=/usr/sbin/nft delete table ip brick_gateway", text)


class HostTest(unittest.TestCase):
    def test_uplink_is_the_lowest_metric_default(self):
        routes = ("default via 192.168.1.1 dev wlo1 proto dhcp src 192.168.1.165 metric 600\n"
                  "default via 10.77.0.1 dev eno2 proto static metric 100\n")
        self.assertEqual(gateway.uplink(routes), "eno2")
        self.assertEqual(gateway.uplink(routes.splitlines()[0]), "wlo1")
        self.assertIsNone(gateway.uplink(""))

    def test_wired_device_is_the_one_on_the_switch(self):
        addresses = ("1: lo    inet 127.0.0.1/8 scope host lo\n"
                     "2: eno2    inet 10.77.0.23/24 brd 10.77.0.255 scope global eno2\n"
                     "3: wlo1    inet 192.168.1.165/24 brd 192.168.1.255 scope global dynamic wlo1\n")
        self.assertEqual(gateway.wired_device(addresses), "eno2")
        self.assertIsNone(gateway.wired_device(addresses.splitlines()[2]))


class DryRunTest(unittest.TestCase):
    def test_a_dry_run_writes_and_restarts_nothing(self):
        answers = {"ip -o -4 addr show": "2: eno2    inet 10.77.0.23/24 scope global eno2\n",
                   "ip -o -4 route show default": "default via 192.168.1.1 dev wlo1 metric 600\n"}
        calls = []

        def fake_ssh(host, command, stdin=None, check=True):
            calls.append(command)
            return answers.get(command, "")

        with mock.patch.object(gateway, "ssh", fake_ssh):
            gateway.gateway("bricktop", dry=True, say=lambda _: None)
        self.assertFalse([c for c in calls if "tee" in c or "systemctl" in c or "sysctl -q" in c], calls)


if __name__ == "__main__":
    unittest.main()
