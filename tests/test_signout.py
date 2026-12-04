"""Signing out of the plugin ends only the plugin's own session."""
import asyncio
import inspect
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from profiles import ProfileStore  # noqa: E402
import proton_client  # noqa: E402
from proton_client import ProtonClient  # noqa: E402
from protocol import ProtocolError  # noqa: E402


class FakePersistence:
    """Proton's SettingsPersistence: delete() removes the shared settings file."""

    def __init__(self, path):
        self.path = path
        self._settings = object()

    def delete(self):
        os.unlink(self.path)
        self._settings = None


class FakeConnector:
    def __init__(self):
        self.current_connection = None
        self.is_connection_active = False
        self.disconnects = 0

    async def disconnect(self):
        self.disconnects += 1
        self.current_connection, self.is_connection_active = None, False


class FakeApi:
    def __init__(self, persistence, connector):
        self._settings_persistence = persistence
        self._connector = connector
        self.logged_in = True
        self.server_list = None

    def is_user_logged_in(self):
        return self.logged_in

    async def get_vpn_connector(self):
        return self._connector

    async def logout(self):  # like ProtonVPNAPI.logout
        self.logged_in = False
        await asyncio.get_running_loop().run_in_executor(None, self._settings_persistence.delete)
        vpn_connector = await self.get_vpn_connector()
        await vpn_connector.disconnect()


def note_owned(connection_id):
    getattr(proton_client, "_write_owned_id", lambda _id: None)(connection_id)


def tunnel(connection_id):
    return SimpleNamespace(_unique_id=connection_id)


class SignOutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._runtime = os.environ.get("XDG_RUNTIME_DIR")
        os.environ["XDG_RUNTIME_DIR"] = self.tmp.name
        self.sys_net = os.path.join(self.tmp.name, "net")  # stands in for /sys/class/net
        os.makedirs(self.sys_net)
        self._sys_net = getattr(proton_client, "SYS_NET", None)
        proton_client.SYS_NET = self.sys_net
        self.settings = os.path.join(self.tmp.name, "settings.json")
        with open(self.settings, "w") as fh:
            fh.write('{"killswitch": 1}')
        self.client = ProtonClient(lambda t, d: None, ProfileStore(os.path.join(self.tmp.name, "state.json")))
        self.persistence = FakePersistence(self.settings)
        self.connector = FakeConnector()
        self.client.api = FakeApi(self.persistence, self.connector)
        self.client.connector = self.connector

        async def disconnect():  # the panel's disconnect, without Proton's state machine
            await self.connector.disconnect()
            return {"disconnected": True}
        self.client.disconnect = disconnect

    def tearDown(self):
        if self._sys_net is not None:
            proton_client.SYS_NET = self._sys_net
        if self._runtime is None:
            os.environ.pop("XDG_RUNTIME_DIR", None)
        else:
            os.environ["XDG_RUNTIME_DIR"] = self._runtime
        self.tmp.cleanup()

    def up(self, connection_id, ours):
        self.connector.current_connection, self.connector.is_connection_active = tunnel(connection_id), True
        if ours:
            note_owned(connection_id)

    def test_signing_out_leaves_a_tunnel_the_proton_app_started(self):
        note_owned("an-earlier-plugin-tunnel")
        self.up("app-tunnel", ours=False)  # restored by Proton's connector from the shared record
        asyncio.run(self.client.logout())
        self.assertTrue(self.connector.is_connection_active)
        self.assertEqual(self.connector.disconnects, 0)
        self.assertFalse(self.client.api.logged_in)

    def test_signing_out_disconnects_the_plugins_own_tunnel(self):
        self.up("plugin-tunnel", ours=True)
        asyncio.run(self.client.logout())
        self.assertFalse(self.connector.is_connection_active)
        self.assertEqual(self.connector.disconnects, 1)
        self.assertEqual(proton_client._read_owned_id(), "")  # forgotten with the sign-out

    def test_connect_at_login_never_replaces_a_tunnel_that_is_up(self):
        from unittest import mock
        logical = SimpleNamespace(name="CH#1")
        target = {"targetType": "fastest", "features": []}
        with mock.patch.object(ProtonClient, "_resolve", return_value=(logical, target)):
            self.up("app-tunnel", ours=False)
            with self.assertRaises(ProtocolError) as caught:
                asyncio.run(self.client._connect(target, wait_for_network=True))
            self.assertEqual(caught.exception.code, "already_connected")
            self.connector.current_connection, self.connector.is_connection_active = None, False

            async def app_connects_meanwhile(name):
                self.up("app-tunnel", ours=False)
            self.client._wait_for_network = app_connects_meanwhile
            with self.assertRaises(ProtocolError) as caught:
                asyncio.run(self.client._connect(target, wait_for_network=True))
            self.assertEqual(caught.exception.code, "already_connected")
        self.assertEqual(self.connector.disconnects, 0)

    def test_signing_out_keeps_the_proton_apps_settings_file(self):
        asyncio.run(self.client.logout())
        self.assertTrue(os.path.exists(self.settings))
        self.assertIsNone(self.persistence._settings)  # the cached copy is dropped
        self.persistence.delete()  # Proton's own behaviour is back afterwards
        self.assertFalse(os.path.exists(self.settings))

    def app_tunnel_device_up(self):
        """The official app brings up its tunnel; this process's connector never hears of it."""
        open(os.path.join(self.sys_net, "proton0"), "w").close()

    def test_connect_at_login_sees_a_tunnel_another_client_started(self):
        from unittest import mock
        logical = SimpleNamespace(name="CH#1")
        target = {"targetType": "fastest", "features": []}
        connected = []

        class Refresher:
            async def update_certificate_if_necessary(inner):
                return None

            async def get_up_to_date_client_config(inner):
                return object()

        async def load_settings():
            return SimpleNamespace(protocol="wireguard")

        async def connect(server, protocol=None):
            connected.append(server)
        self.client.api.refresher = Refresher()
        self.client.api.load_settings = load_settings
        self.connector.get_vpn_server = lambda logical, config: "server"
        self.connector.connect = connect

        async def network_up(name):
            return None
        self.client._wait_for_network = network_up
        with mock.patch.object(ProtonClient, "_resolve", return_value=(logical, target)):
            self.app_tunnel_device_up()  # up after this backend started
            with self.assertRaises(ProtocolError) as caught:
                asyncio.run(self.client._connect(target, wait_for_network=True))
            self.assertEqual(caught.exception.code, "already_connected")
            os.unlink(os.path.join(self.sys_net, "proton0"))

            async def app_connects_while_the_certificate_is_fetched():
                self.app_tunnel_device_up()
                return object()
            self.client.api.refresher.get_up_to_date_client_config = app_connects_while_the_certificate_is_fetched
            with self.assertRaises(ProtocolError) as caught:
                asyncio.run(self.client._connect(target, wait_for_network=True))
            self.assertEqual(caught.exception.code, "already_connected")
        self.assertEqual(connected, [])  # the official tunnel was never taken over

    def test_the_library_still_has_the_hook_used(self):
        try:
            from proton.vpn.core.api import ProtonVPNAPI
            from proton.vpn.core.settings import SettingsPersistence
        except Exception:  # noqa: BLE001
            self.skipTest("Proton VPN library not installed")
        source = inspect.getsource(ProtonVPNAPI.logout)
        self.assertIn("_settings_persistence.delete", source)
        self.assertIn("self.get_vpn_connector()", source)
        from proton.vpn.connection.vpnconnection import VPNConnection
        self.assertIn("self._unique_id", inspect.getsource(VPNConnection.__init__))
        # Every protocol's tunnel runs on the device connect at login checks.
        from proton.vpn.backend.networkmanager.protocol.openvpn.openvpn import OpenVPN
        from proton.vpn.backend.networkmanager.protocol.wireguard.wireguard import Wireguard
        for protocol in (OpenVPN, Wireguard):
            self.assertEqual(protocol.VIRTUAL_DEVICE_NAME, proton_client.TUNNEL_DEVICE)
        try:
            from proton.vpn.backend.networkmanager.protocol.protun.protun import Protun
        except ImportError:
            return
        self.assertEqual(Protun.VIRTUAL_DEVICE_NAME, proton_client.TUNNEL_DEVICE)
        self.assertIn("self._settings = None", inspect.getsource(SettingsPersistence.delete))


if __name__ == "__main__":
    unittest.main()
