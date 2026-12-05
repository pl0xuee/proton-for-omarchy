"""Settings reads and writes against the installed Proton VPN library.

proton-vpn-api-core 6.x replaced split tunneling's config_by_mode dict with
fixed exclude/include groups, made settings groups read-only slots and dropped
Settings.default(). These tests drive the plugin's own code paths on real
library objects (nothing is saved). Skipped when the library is not installed.
"""
import asyncio
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from profiles import ProfileStore  # noqa: E402
from proton_client import ProtonClient  # noqa: E402

try:
    from proton.vpn.core.settings import (CustomDNSEntry, NetShield, Settings,  # noqa: E402
                                          SplitTunnelingConfig, SplitTunnelingMode)
    from proton.vpn.core.settings.custom_dns import CustomDNS  # noqa: E402
except Exception:  # noqa: BLE001 - library missing on CI
    Settings = None

SAVED = {
    "protocol": "wireguard", "killswitch": 0,
    "custom_dns": {"enabled": True, "ip_list": [{"ip": "9.9.9.9", "enabled": True}]},
    "features": {"netshield": 1, "split_tunneling": {
        "enabled": False, "mode": "exclude",
        "config_by_mode": {"exclude": {"mode": "exclude", "app_paths": ["/usr/bin/foo"],
                                       "ip_ranges": ["10.0.0.0/8"]}}}},
}


class FakeConnector:
    is_connection_active = False
    is_connected = False
    is_split_tunneling_available = True
    current_connection = None

    def iter_available_protocols(self, group):
        return []


def _from_dict(data, tier=2):
    """Settings.from_dict takes user_tier on 5.x but not on 6.x."""
    try:
        return Settings.from_dict(data, tier)
    except TypeError:
        return Settings.from_dict(data)


class FakeApi:
    user_tier = 2

    def __init__(self, data):
        self.data = data
        self.saved = None
        # Like Proton's SettingsPersistence: the first load is kept for the process.
        self._settings_persistence = SimpleNamespace(_settings=None)

    def is_user_logged_in(self):
        return True

    async def load_settings(self):
        if self._settings_persistence._settings is not None:
            return self._settings_persistence._settings
        s = _from_dict(self.data, self.user_tier)
        if hasattr(s, "set_defaults"):
            s.set_defaults(self.user_tier, False)
        self._settings_persistence._settings = s
        return s

    async def save_settings(self, settings):
        self.saved = settings
        self.data = settings.to_dict()  # like the library: the next load reads what was saved
        self._settings_persistence._settings = settings


@unittest.skipIf(Settings is None, "Proton VPN library not installed")
class SettingsCompatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        store = ProfileStore(os.path.join(self.tmp.name, "state.json"))
        self.client = ProtonClient(lambda t, d: None, store)
        self.client.api = FakeApi(SAVED)
        self.client.connector = FakeConnector()
        self.client.mods = {"CustomDNSEntry": CustomDNSEntry, "CustomDNS": CustomDNS, "NetShield": NetShield,
                            "SplitTunnelingConfig": SplitTunnelingConfig, "SplitTunnelingMode": SplitTunnelingMode}

    def tearDown(self):
        self.tmp.cleanup()

    def run_async(self, coro):
        return asyncio.run(coro)

    def test_a_save_after_a_disconnect_keeps_what_another_client_saved_meanwhile(self):
        # Changing the Kill Switch while connected disconnects first, which can take
        # a while; the official app saves NetShield meanwhile. The plugin's save
        # goes onto the file as it is by then.
        self.client.connector.is_connection_active = True
        self.client.connector.is_connected = True
        api = self.client.api

        async def disconnect():
            api.data = dict(api.data, features=dict(api.data["features"], netshield=2))
            self.client.connector.is_connection_active = self.client.connector.is_connected = False
        self.client.disconnect = disconnect
        reply = self.run_async(self.client.set_setting("killswitch", 1, True, False))
        self.assertTrue(reply["disconnected"])
        self.assertEqual(int(api.saved.killswitch), 1)
        self.assertEqual(int(api.saved.features.netshield), 2)

    def test_reads_saved_settings(self):
        d = self.client._settings_dict(self.run_async(self.client.api.load_settings()))
        self.assertEqual(d["splitTunneling"]["exclude"], {"apps": ["/usr/bin/foo"], "ips": ["10.0.0.0/8"]})
        self.assertEqual(d["splitTunneling"]["include"], {"apps": [], "ips": []})
        self.assertEqual(d["customDns"]["ips"], [{"ip": "9.9.9.9", "enabled": True}])
        self.assertEqual(d["netshield"], 1)

    def test_split_tunneling_write(self):
        self.run_async(self.client.set_setting(
            "split_tunneling", {"enabled": True, "mode": "include", "apps": [], "ips": ["192.168.0.0/16"]},
            False, False))
        saved = self.client._settings_dict(self.client.api.saved)
        self.assertTrue(saved["splitTunneling"]["enabled"])
        self.assertEqual(saved["splitTunneling"]["mode"], "include")
        self.assertEqual(saved["splitTunneling"]["include"]["ips"], ["192.168.0.0/16"])
        self.assertEqual(saved["splitTunneling"]["exclude"]["apps"], ["/usr/bin/foo"])  # other mode kept
        # It must also survive the library's own round trip to disk.
        again = _from_dict(self.client.api.saved.to_dict())
        self.assertEqual(self.client._settings_dict(again)["splitTunneling"], saved["splitTunneling"])

    def test_custom_dns_write(self):
        self.run_async(self.client.set_setting(
            "custom_dns", {"enabled": True, "ips": [{"ip": "1.1.1.1"}, {"ip": "2606:4700::1111", "enabled": False}]},
            False, False))
        dns = self.client._settings_dict(self.client.api.saved)["customDns"]
        self.assertEqual(dns, {"enabled": True, "ips": [{"ip": "1.1.1.1", "enabled": True},
                                                         {"ip": "2606:4700::1111", "enabled": False}]})
        again = _from_dict(self.client.api.saved.to_dict())
        self.assertEqual(self.client._settings_dict(again)["customDns"], dns)

    def test_a_setting_left_undone_for_another_client_is_reported(self):
        import proton_client
        protections = self.client.protections = proton_client._SharedProtections()
        protections.held = True  # left from an earlier certificate refresh: not this save's
        reply = self.run_async(self.client.set_setting("killswitch", 0, False, False))
        self.assertFalse(reply["heldForOtherClient"])
        save = self.client.api.save_settings

        async def save_while_another_client_is_active(settings):
            await save(settings)
            protections.held = True  # the guard left the kill switch as it was
        self.client.api.save_settings = save_while_another_client_is_active
        reply = self.run_async(self.client.set_setting("killswitch", 2, False, False))
        self.assertTrue(reply["heldForOtherClient"])
        self.assertFalse(reply["appliedLive"])
        self.assertFalse(protections.held)

    def test_a_save_never_disconnects_another_clients_tunnel(self):
        import proton_client
        protections = self.client.protections = proton_client._SharedProtections()
        foreign = protections.foreign = object()
        self.client.connector.current_connection = foreign
        self.client.connector.is_connection_active = True
        self.client.connector.is_connected = True

        async def no_disconnect():
            raise AssertionError("an adopted tunnel was disconnected")
        self.client.disconnect = no_disconnect
        for force in (False, True):
            reply = self.run_async(self.client.set_setting("killswitch", 2, force, False))
            self.assertTrue(reply["heldForOtherClient"])
            self.assertFalse(reply["disconnected"])
            self.assertFalse(reply["requiresReconnect"])
            self.assertFalse(reply["appliedLive"])
        self.assertEqual(self.client.api.saved.killswitch, 2)  # saved for the next connection
        reply = self.run_async(self.client.set_setting("ipv6", True, False, False))
        self.assertFalse(reply["requiresReconnect"])
        self.assertEqual(self.client.requires_reconnect, set())

    def test_recommended_keeps_rules_but_switches_them_off(self):
        self.run_async(self.client.set_setting("recommended", None, False, False))
        d = self.client._settings_dict(self.client.api.saved)
        self.assertFalse(d["customDns"]["enabled"])
        self.assertEqual(d["customDns"]["ips"], [{"ip": "9.9.9.9", "enabled": True}])
        self.assertFalse(d["splitTunneling"]["enabled"])
        self.assertEqual(d["splitTunneling"]["exclude"]["apps"], ["/usr/bin/foo"])

    def test_netshield_and_bool_writes(self):
        self.run_async(self.client.set_setting("netshield", 2, False, False))
        self.run_async(self.client.set_setting("ipv6", False, False, False))
        d = self.client._settings_dict(self.run_async(self.client.api.load_settings()))
        self.assertEqual((d["netshield"], d["ipv6"]), (2, False))


if __name__ == "__main__":
    unittest.main()
