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


class FakeKillSwitch:
    def __init__(self, log):
        self.log = log

    async def enable(self, *args, **kwargs):
        self.log.append("kill switch on")

    async def disable(self):
        self.log.append("kill switch off")

    async def enable_ipv6_leak_protection(self):
        self.log.append("ipv6 protection on")

    async def disable_ipv6_leak_protection(self):
        self.log.append("ipv6 protection off")


class FakeSplitTunneling:
    def __init__(self, log):
        self.log = log

    async def clear_config(self):
        self.log.append("split tunneling cleared")


SYS_NET_FOR_TESTS = [""]


class FakeConnection:
    """Proton's NetworkManager connection, reduced to the steps of start()."""

    def __init__(self, server, log, during_setup):
        self._unique_id = "plugin-tunnel"
        self.server, self.log, self.during_setup = server, log, during_setup

    def start_connection_async(self, nm_connection):
        import concurrent.futures
        import threading
        future = concurrent.futures.Future()
        future.set_running_or_notify_cancel()
        pending = getattr(self.during_setup, "pending_activation", None)
        if pending:
            self.log.append("activation requested")
            if pending in ("fails", "late"):  # the app's tunnel holds proton0
                open(os.path.join(SYS_NET_FOR_TESTS[0], "proton0"), "w").close()

            def answer():
                if pending in ("fails", "late"):
                    future.set_exception(RuntimeError("proton0 is in use"))
                else:
                    self.during_setup.own_tunnel_up()
                    future.set_result(object())
            # "late": answers (refusing) only well after the guard stopped waiting.
            threading.Timer(1.0 if pending == "late" else 0.2, answer).start()
            self.during_setup.mark("activation requested")
            return future
        if getattr(self.during_setup, "device_taken_at_activation", lambda: False)():
            self.log.append("activation failed")
            future.set_exception(RuntimeError("proton0 is in use"))
            return future
        self.log.append("activated on proton0")
        getattr(self.during_setup, "own_tunnel_up", lambda: None)()  # NetworkManager brings proton0 up
        future.set_result(object())
        return future

    async def remove_connection(self, nm_connection):
        self.log.append("profile removed")

    async def add_persistence(self):
        self.log.append("shared record written")

    async def remove_persistence(self):
        self.log.append("shared record removed")

    async def start(self):  # like LinuxNetworkManager.start
        await self.during_setup("reachability")
        self.log.append("profile added")
        await self.during_setup("profile")
        future = self.start_connection_async("nm-profile")
        try:
            await asyncio.get_running_loop().run_in_executor(None, future.result)
        except Exception:  # noqa: BLE001 - GLib.GError in Proton's backend
            await self.remove_connection("nm-profile")
            return False
        return True


class MachineConnector(FakeConnector):
    """Proton's VPNConnector and state machine, in the order they run: events
    are handled one at a time under the connector's lock, a Down while
    connecting goes through Disconnecting, and the connection's Disconnected
    event arrives later as a queued task (Publisher.notify), as in the library."""

    def __init__(self, states, log, during_setup, report):
        super().__init__()
        self.states, self.log, self.during_setup, self.report = states, log, during_setup, report
        self._registry = SimpleNamespace(get=lambda protocol: FakeConnection)
        self._lock = asyncio.Lock()
        self.queued = set()
        self.state = 0

    def _set(self, kind):
        self.state = kind
        self.report(SimpleNamespace(type=kind, context=SimpleNamespace(
            connection=self.current_connection, event=None)))

    def _queue(self, name):
        task = asyncio.get_running_loop().create_task(self._event(name))
        self.queued.add(task)
        task.add_done_callback(self.queued.discard)

    async def _event(self, name):
        async with self._lock:
            if name == "down" and self.state in (1, 2):
                # Disconnecting.run_tasks: stop() removes the NM connection, or finds none
                # active; the connection's Disconnected event follows as a queued task.
                self._set(3)
                self._queue("disconnected")
            elif name in ("down", "disconnected") and self.state != 0:
                await self._disconnected()

    async def _disconnected(self):
        connection = self.current_connection
        if connection is not None:  # Disconnected.run_tasks
            await connection.remove_persistence()
        await self.states.StateContext.kill_switch.disable()
        await self.states.StateContext.kill_switch.disable_ipv6_leak_protection()
        if self.states.StateContext.split_tunneling:
            await self.states.StateContext.split_tunneling.clear_config()
        self.is_connection_active = False
        self._set(0)  # subscribers hear of Disconnected after its tasks
        self.current_connection = None
        self.states.StateContext.kill_switch = FakeKillSwitch(self.log)  # _set_ks_impl

    async def connect(self, server, protocol=None):
        await self.during_setup("settings")
        # _set_ks_setting picks a fresh kill switch implementation, then the connection is built.
        self.states.StateContext.kill_switch = FakeKillSwitch(self.log)
        protocol_type = self._registry.get(protocol)
        connection = protocol_type(server, self.log, self.during_setup)
        async with self._lock:
            if self.state == 4:  # Up in Error: Disconnecting, then Disconnected with a reconnection
                self._set(3)
                await self.during_setup("old connection stopped")
                await self.current_connection.remove_persistence()
                await self.states.StateContext.kill_switch.enable(permanent=False)
                self._set(0)
            self.current_connection = connection
            self._set(1)  # Connecting.run_tasks
            await self.states.StateContext.kill_switch.enable(server, permanent=False)
            if await connection.start():
                self.is_connection_active = True
                self._set(2)  # Connected.run_tasks with the kill switch setting off
                await self.states.StateContext.kill_switch.enable_ipv6_leak_protection()
                await self.states.StateContext.kill_switch.disable()
                await connection.add_persistence()
            else:
                await connection.add_persistence()  # Error.run_tasks
                self._set(4)

    async def disconnect(self):
        self.disconnects += 1
        await self._event("down")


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
        SYS_NET_FOR_TESTS[0] = self.sys_net
        self.proc = os.path.join(self.tmp.name, "proc")  # stands in for /proc
        os.makedirs(self.proc)
        self._proc = getattr(proton_client, "PROC", None)
        proton_client.PROC = self.proc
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
        if self._proc is not None:
            proton_client.PROC = self._proc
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

    def process(self, pid, *args):
        os.makedirs(os.path.join(self.proc, str(pid)), exist_ok=True)
        with open(os.path.join(self.proc, str(pid), "cmdline"), "wb") as fh:
            fh.write(b"\0".join(a.encode() for a in args) + b"\0")

    def app_starts(self):
        """The official app starts: it can turn the shared kill switch on before its tunnel exists."""
        self.process(4242, "/usr/bin/python3", "/usr/bin/protonvpn-app")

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

    def connect_at_login_with(self, app_connects_at, cancel_at=None, after_failed=False, fail_at=None,
                              pending_activation=None, app_starts_at=None):
        """Runs a connect at login through the connector's whole set-up; the
        official app brings its tunnel up at the given step."""
        from unittest import mock
        log = []

        class StateContext:
            kill_switch = FakeKillSwitch(log)
            split_tunneling = FakeSplitTunneling(log)
        states = SimpleNamespace(StateContext=StateContext, Connecting=type("Connecting", (), {}))

        seen = []

        async def during_setup(step):
            seen.append(step)
            if step == app_connects_at:
                self.app_tunnel_device_up()
            if step == app_starts_at:
                self.app_starts()
            if step == cancel_at:
                await asyncio.sleep(5)  # a slow reachability check
            if step == fail_at:
                raise RuntimeError("the reachability check failed")

        def own_tunnel_up():
            open(os.path.join(self.sys_net, "proton0"), "w").close()
        during_setup.own_tunnel_up = own_tunnel_up

        def device_taken_at_activation():
            # The app's tunnel takes proton0 in the instant after the last check.
            if app_connects_at != "activation":
                return False
            self.app_tunnel_device_up()
            return True
        during_setup.device_taken_at_activation = device_taken_at_activation
        # NetworkManager answers the activation request a moment later: "fails" while
        # the app's tunnel holds proton0, or "succeeds", bringing the plugin's own up.
        during_setup.pending_activation = pending_activation
        during_setup.mark = seen.append
        connector = MachineConnector(states, log, during_setup, self.client.status_update)
        connector.current_state = None
        if after_failed:  # the last connect failed, so Proton's connector is in Error
            connector.state = 4
            connector.current_connection = SimpleNamespace(remove_persistence=self._old_record_removal(log))
        registry = connector._registry
        self.client.connector = connector
        self.client.api._connector = connector
        self.client.mods = {"states": states}

        class Refresher:
            async def update_certificate_if_necessary(inner):
                return None

            async def get_up_to_date_client_config(inner):
                return object()

            async def enable(inner):
                return None

            async def disable(inner):
                return None

        async def load_settings():
            return SimpleNamespace(protocol="wireguard")

        async def network_up(name):
            return None
        self.client.api.refresher = Refresher()
        self.client.api.load_settings = load_settings
        connector.get_vpn_server = lambda logical, config: "server"
        self.client._wait_for_network = network_up
        logical = SimpleNamespace(name="CH#1")
        target = {"targetType": "fastest", "features": []}
        async def run():
            task = asyncio.ensure_future(self.client._connect(target, wait_for_network=True))
            if pending_activation is not None:
                while "activation requested" not in seen:
                    await asyncio.sleep(0)
                task.cancel()  # the user cancels while NetworkManager is still answering
            elif cancel_at is not None:
                while (app_connects_at or app_starts_at) not in seen:
                    await asyncio.sleep(0)
                await asyncio.sleep(0.01)
                task.cancel()  # the user cancels, or picks a server, mid set-up
            try:
                outcome = await task
            except (ProtocolError, asyncio.CancelledError) as exc:
                outcome = exc
            if isinstance(outcome, asyncio.CancelledError):
                await self.client.settle_after_abort()  # what the bridge does after a cancel
            while any(not t.done() for t in connector.queued):  # Proton's queued events finish
                await asyncio.sleep(0.001)
            return outcome
        with mock.patch.object(ProtonClient, "_resolve", return_value=(logical, target)):
            result = asyncio.run(run())
        # Nothing of the guard is left in Proton's connector afterwards.
        self.assertIs(connector._registry, registry)
        self.assertIsInstance(StateContext.kill_switch, FakeKillSwitch)
        self.assertIsInstance(StateContext.split_tunneling, FakeSplitTunneling)
        return result, log, connector

    def test_connect_at_login_stands_down_for_a_tunnel_that_comes_up_during_set_up(self):
        for step in ("reachability", "profile"):
            with self.subTest(app_connects_during=step):
                result, log, connector = self.connect_at_login_with(step)
                self.assertIsInstance(result, ProtocolError)
                self.assertEqual(result.code, "already_connected")
                self.assertNotIn("activated on proton0", log)  # the app's tunnel is not taken over
                self.assertIn("profile removed", log)
                # The kill switch was on before the app's tunnel came up; the app has
                # set it up for its own tunnel since, so the plugin leaves it.
                self.assertEqual([e for e in log if "kill switch" in e or "ipv6" in e], ["kill switch on"])
                self.assertNotIn("split tunneling cleared", log)
                self.assertNotIn("shared record written", log)
                self.assertNotIn("shared record removed", log)
                self.assertEqual(connector.state, 0)  # the plugin's connector is back to disconnected
                self.assertFalse(connector.is_connection_active)
                os.unlink(os.path.join(self.sys_net, "proton0"))

    def test_connect_at_login_never_turns_the_kill_switch_on_over_another_tunnel(self):
        result, log, connector = self.connect_at_login_with("settings")
        self.assertIsInstance(result, ProtocolError)
        self.assertEqual(result.code, "already_connected")
        self.assertNotIn("activated on proton0", log)
        self.assertEqual([e for e in log if "kill switch" in e or "ipv6" in e], [])
        self.assertEqual(connector.state, 0)

    def test_cancelling_a_login_connect_that_stood_down_leaves_the_apps_kill_switch(self):
        # The guard stands down at the kill switch, then the connect is cancelled while
        # Proton still checks the server: its tear-down goes Connecting, Disconnecting,
        # then a queued Disconnected, which must find the kill switch still guarded.
        result, log, connector = self.connect_at_login_with("settings", cancel_at="reachability")
        self.assertIsInstance(result, asyncio.CancelledError)
        self.assertNotIn("activated on proton0", log)
        self.assertEqual([e for e in log if "kill switch" in e or "ipv6" in e], [])
        self.assertNotIn("split tunneling cleared", log)
        self.assertNotIn("shared record removed", log)
        self.assertEqual(connector.state, 0)
        self.assertIsNone(self.client._login_guard)

    def test_a_login_connect_ending_before_activation_leaves_a_tunnel_that_came_up_meanwhile(self):
        # The app's tunnel comes up after the kill switch check, during Proton's
        # reachability check, and the connect ends there, before activation: the
        # tear-down's own steps check again.
        for ending in ("cancelled", "failed"):
            with self.subTest(ending=ending):
                if ending == "cancelled":
                    result, log, connector = self.connect_at_login_with("reachability", cancel_at="reachability")
                    self.assertIsInstance(result, asyncio.CancelledError)
                else:
                    result, log, connector = self.connect_at_login_with("reachability", fail_at="reachability")
                    self.assertIsInstance(result, ProtocolError)
                    self.assertEqual(result.code, "already_connected")
                self.assertNotIn("activated on proton0", log)
                self.assertEqual([e for e in log if "kill switch" in e or "ipv6" in e], ["kill switch on"])
                self.assertNotIn("split tunneling cleared", log)
                self.assertNotIn("shared record removed", log)
                self.assertNotIn("shared record written", log)
                self.assertEqual(connector.state, 0)
                self.assertIsNone(self.client._login_guard)
                os.unlink(os.path.join(self.sys_net, "proton0"))

    def test_a_failed_activation_is_not_counted_as_the_plugins_tunnel(self):
        # The plugin's activation fails while the app's tunnel holds proton0: a
        # failed activation does not make proton0 the plugin's own.
        result, log, connector = self.connect_at_login_with("activation")
        self.assertIsInstance(result, ProtocolError)
        self.assertEqual(result.code, "already_connected")
        self.assertIn("activation failed", log)
        self.assertIn("profile removed", log)
        self.assertEqual([e for e in log if "kill switch" in e or "ipv6" in e], ["kill switch on"])
        self.assertNotIn("split tunneling cleared", log)
        self.assertNotIn("shared record written", log)
        self.assertNotIn("shared record removed", log)
        self.assertEqual(connector.state, 0)
        self.assertIsNone(self.client._login_guard)

    def test_a_tear_down_waits_for_networkmanagers_answer_before_touching_anything(self):
        # Cancelled while NetworkManager still answers the activation request: whose
        # proton0 is up is unknown until it answers.
        result, log, connector = self.connect_at_login_with(None, pending_activation="fails")
        self.assertIsInstance(result, asyncio.CancelledError)
        self.assertEqual([e for e in log if "kill switch" in e or "ipv6" in e], ["kill switch on"])
        self.assertNotIn("split tunneling cleared", log)
        self.assertNotIn("shared record removed", log)
        self.assertNotIn("shared record written", log)
        self.assertEqual(connector.state, 0)
        self.assertIsNone(self.client._login_guard)
        os.unlink(os.path.join(self.sys_net, "proton0"))

    def test_without_an_answer_from_networkmanager_a_tunnel_that_is_up_is_left_alone(self):
        from unittest import mock
        with mock.patch.object(proton_client, "ACTIVATION_ANSWER_TIMEOUT", 0.05):
            result, log, connector = self.connect_at_login_with(None, pending_activation="late")
        self.assertIsInstance(result, asyncio.CancelledError)
        self.assertEqual([e for e in log if "kill switch" in e or "ipv6" in e], ["kill switch on"])
        self.assertNotIn("split tunneling cleared", log)
        self.assertNotIn("shared record removed", log)
        self.assertEqual(connector.state, 0)
        self.assertIsNone(self.client._login_guard)
        os.unlink(os.path.join(self.sys_net, "proton0"))

    def test_a_tear_down_after_an_accepted_activation_cleans_up_the_plugins_own_tunnel(self):
        result, log, connector = self.connect_at_login_with(None, pending_activation="succeeds")
        self.assertIsInstance(result, asyncio.CancelledError)
        # The answer made proton0 the plugin's own, so Proton's tear-down runs in full.
        self.assertEqual(log[-4:], ["shared record removed", "kill switch off", "ipv6 protection off",
                                    "split tunneling cleared"])
        self.assertEqual(connector.state, 0)
        self.assertIsNone(self.client._login_guard)

    def test_other_proton_clients_are_recognised_by_program_name(self):
        self.process(os.getpid(), "/usr/bin/python3", "/usr/bin/protonvpn-app")  # this process: never counted
        self.process(100, "/usr/bin/python3", "backend/bridge.py")
        self.process(101, "grep", "protonvpn-app")
        self.process(102, "vim", "/usr/bin/protonvpn")
        self.process(103, "python", "-c", "import proton.vpn.app")
        self.process(104, "python3", "-X", "protonvpn-app", "backend/bridge.py")
        self.process(105, "python3", "-m", "proton.vpn.application")
        for i, command in enumerate(("status", "info", "servers", "countries", "cities", "signin")):
            self.process(110 + i, "/usr/bin/python", "/usr/bin/protonvpn", command)  # only reads
        self.process(120, "/usr/bin/python", "/usr/bin/protonvpn")  # prints its help
        self.process(121, "/usr/bin/protonvpn", "connect", "--help")
        self.process(122, "/usr/bin/python", "/usr/bin/protonvpn", "-v", "status")
        self.assertFalse(proton_client._other_client_running())
        for args in (("/usr/bin/python3", "/usr/bin/protonvpn-app"), ("/usr/bin/protonvpn", "connect"),
                     ("python3", "-m", "proton.vpn.app.gtk"), ("/usr/bin/python", "-m", "proton.vpn.cli", "connect"),
                     ("/usr/bin/python3", "-s", "/usr/bin/protonvpn-app"),
                     ("python3", "-X", "dev", "-I", "/usr/bin/protonvpn-app"),
                     ("/usr/bin/python", "/usr/bin/protonvpn", "disconnect"),
                     ("/usr/bin/python", "/usr/bin/protonvpn", "-v", "connect", "--country", "CH"),
                     ("/usr/bin/protonvpn", "config", "set", "kill-switch", "standard")):
            with self.subTest(args=args):
                self.process(200, *args)
                self.assertTrue(proton_client._other_client_running())

    def test_connect_at_login_leaves_connecting_to_another_running_proton_client(self):
        self.app_starts()
        result, log, connector = self.connect_at_login_with(None)
        self.assertIsInstance(result, ProtocolError)
        self.assertEqual(result.code, "other_client")
        self.assertEqual(log, [])  # nothing touched, the kill switch included
        self.assertEqual(connector.disconnects, 0)

    def test_standing_down_says_whether_the_kill_switch_stays_on(self):
        log = []
        guard = proton_client._LoginTunnelGuard(None)
        ks = proton_client._GuardedKillSwitch(FakeKillSwitch(log), guard)
        asyncio.run(ks.enable())
        self.assertTrue(guard.kill_switch_on)
        asyncio.run(ks.disable())  # turned off before another client appeared
        self.assertFalse(guard.kill_switch_on)
        self.app_starts()
        self.assertEqual(proton_client._stand_down_error(guard).code, "other_client")
        guard.kill_switch_on = True
        self.assertEqual(proton_client._stand_down_error(guard).code, "other_client_blocking")
        self.assertEqual(proton_client._stand_down_error().code, "other_client")
        self.app_tunnel_device_up()  # its tunnel is up: nothing is blocked, nothing to report
        self.assertEqual(proton_client._stand_down_error(guard).code, "already_connected")

    def test_a_tear_down_leaves_a_kill_switch_another_client_may_have_turned_on(self):
        # The app starts during Proton's reachability check and turns the shared kill
        # switch on, but its tunnel device does not exist yet; the login connect is
        # then cancelled, or fails, before activation.
        for ending in ("cancelled", "failed"):
            with self.subTest(ending=ending):
                if ending == "cancelled":
                    result, log, connector = self.connect_at_login_with(
                        None, cancel_at="reachability", app_starts_at="reachability")
                    self.assertIsInstance(result, asyncio.CancelledError)
                else:
                    result, log, connector = self.connect_at_login_with(
                        None, fail_at="reachability", app_starts_at="reachability")
                    self.assertIsInstance(result, ProtocolError)
                    # Proton's own kill switch for this connection stays on: the user is told.
                    self.assertEqual(result.code, "other_client_blocking")
                self.assertFalse(os.path.exists(os.path.join(self.sys_net, "proton0")))
                self.assertEqual([e for e in log if "kill switch" in e or "ipv6" in e], ["kill switch on"])
                self.assertNotIn("split tunneling cleared", log)
                self.assertNotIn("shared record removed", log)
                self.assertEqual(connector.state, 0)
                self.assertIsNone(self.client._login_guard)
                os.unlink(os.path.join(self.proc, "4242", "cmdline"))

    @staticmethod
    def _old_record_removal(log):
        async def remove_persistence():
            log.append("shared record removed")
        return remove_persistence

    def test_connect_at_login_after_a_failed_connect_keeps_the_apps_connection_record(self):
        # Proton first tears the failed connection down, removing the shared record,
        # which by then is the app's if the app connected meanwhile.
        result, log, connector = self.connect_at_login_with("old connection stopped", after_failed=True)
        self.assertIsInstance(result, ProtocolError)
        self.assertEqual(result.code, "already_connected")
        self.assertNotIn("shared record removed", log)
        self.assertNotIn("activated on proton0", log)
        self.assertEqual([e for e in log if "kill switch" in e or "ipv6" in e], [])
        self.assertEqual(connector.state, 0)

    def test_connect_at_login_connects_when_no_other_tunnel_comes_up(self):
        result, log, connector = self.connect_at_login_with(None)
        self.assertEqual(result, {"server": "CH#1"})
        # With its own proton0 up, Proton's Connected steps all still run.
        self.assertEqual(log, ["kill switch on", "profile added", "activated on proton0",
                               "ipv6 protection on", "kill switch off", "shared record written"])
        self.assertEqual(connector.state, 2)
        self.assertEqual(proton_client._read_owned_id(), "plugin-tunnel")
        self.assertIsNone(self.client._login_guard)
        # And disconnecting it later tears down as Proton always does.
        del log[:]

        async def disconnect():
            await connector.disconnect()
            while any(not t.done() for t in connector.queued):
                await asyncio.sleep(0.001)
        asyncio.run(disconnect())
        self.assertEqual(log, ["shared record removed", "kill switch off", "ipv6 protection off",
                               "split tunneling cleared"])
        self.assertEqual(connector.state, 0)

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

    def test_the_library_still_sets_connections_up_in_the_order_guarded(self):
        try:
            from proton.vpn.core.vpnconnector import VPNConnector
            from proton.vpn.connection import states
            from proton.vpn.backend.networkmanager.core.networkmanager import LinuxNetworkManager
            from proton.vpn.backend.networkmanager.protocol.protun.protun import Protun
            from gi.repository import GLib
        except Exception:  # noqa: BLE001
            self.skipTest("Proton VPN library not installed")
        # The kill switch is picked before the connection is built from the registry.
        source = inspect.getsource(VPNConnector.connect)
        self.assertLess(source.index("_set_ks_setting"), source.index("self._registry.get(protocol)"))
        self.assertTrue(hasattr(states.StateContext, "kill_switch"))
        self.assertTrue(hasattr(states.StateContext, "split_tunneling"))
        # Connecting turns the kill switch on, then starts the connection.
        source = inspect.getsource(states.Connecting.run_tasks)
        self.assertLess(source.index("self.context.kill_switch.enable"), source.index("self.context.connection.start()"))
        # start() activates through the connection's own method, and a GLib error
        # there removes the profile it added.
        source = inspect.getsource(LinuxNetworkManager.start)
        activation = source.index("self.start_connection_async(connection)")
        self.assertLess(source.index("self.setup()"), activation)
        self.assertIn("except GLib.GError", source[activation:])
        self.assertIn("self.remove_connection(connection)", source[activation:])
        self.assertIs(GLib.GError, GLib.Error)
        self.assertIn("nm_client.start_connection_async", inspect.getsource(Protun.start_connection_async))
        # The steps the guard leaves alone after standing down.
        self.assertIn("self.context.connection.add_persistence()", inspect.getsource(states.Error.run_tasks))
        # A Down while connecting goes through Disconnecting, whose stop() sends the
        # connection's Disconnected event; from Error it is Disconnected straight away.
        self.assertIn("return Disconnecting(", inspect.getsource(states.Connecting._on_event))
        self.assertIn("events.Disconnected", inspect.getsource(LinuxNetworkManager.stop))
        error_down = inspect.getsource(states.Error._on_event)
        self.assertIn("return Disconnected(", error_down[error_down.index("events.Down"):][:200])
        self.assertFalse(states.Disconnected.notify_early)  # subscribers hear of it after its tasks
        source = inspect.getsource(states.Disconnected.run_tasks)
        for step in ("self.context.connection.remove_persistence()", "self.context.kill_switch.disable()",
                     "self.context.split_tunneling.clear_config()"):
            self.assertIn(step, source)


if __name__ == "__main__":
    unittest.main()
