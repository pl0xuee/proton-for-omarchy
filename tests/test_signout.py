"""Signing out of the plugin ends only the plugin's own session."""
import asyncio
import errno
import inspect
import json
import shutil
import stat
import os
import sys
import tempfile
import time
import unittest
from dataclasses import dataclass
from types import SimpleNamespace
from typing import ClassVar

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
        # The kernel's list of this namespace's devices, and NetworkManager's
        # (not reachable unless a test says so).
        self._devices = (proton_client._interface_names, proton_client._nm_device_names)
        proton_client._interface_names = self.interface_names
        proton_client._nm_device_names = lambda: None
        SYS_NET_FOR_TESTS[0] = self.sys_net
        self.proc = os.path.join(self.tmp.name, "proc")  # stands in for /proc
        os.makedirs(self.proc)
        self._proc = getattr(proton_client, "PROC", None)
        proton_client.PROC = self.proc
        self.mounts = os.path.join(self.tmp.name, "mounts")  # stands in for /proc/self/mounts
        with open(self.mounts, "w") as fh:
            fh.write("proc /proc proc rw,nosuid,nodev,noexec,relatime 0 0\n")
        self._mounts = getattr(proton_client, "PROC_MOUNTS", None)
        proton_client.PROC_MOUNTS = self.mounts
        self.pid_ns = os.path.join(self.tmp.name, "pid_ns")  # stands in for /proc/self/ns/pid
        os.symlink("pid:[4026531836]", self.pid_ns)  # the host's own
        self._pid_ns = getattr(proton_client, "PROC_SELF_PID_NS", None)
        proton_client.PROC_SELF_PID_NS = self.pid_ns
        self.net_ns = os.path.join(self.tmp.name, "net_ns")  # stands in for /proc/self/ns/net
        os.symlink("net:[4026531833]", self.net_ns)  # the host's own
        self._net_ns = getattr(proton_client, "PROC_SELF_NET_NS", None)
        proton_client.PROC_SELF_NET_NS = self.net_ns
        self.settings = os.path.join(self.tmp.name, "settings.json")
        with open(self.settings, "w") as fh:
            fh.write('{"killswitch": 1}')
        self.record_dir = os.path.join(self.tmp.name, "record")  # Proton's connection record
        os.makedirs(self.record_dir)
        # Set-aside records are put back by a background retry in the plugin;
        # here only where a test asks for it, so none acts behind another's back.
        self._retry = getattr(proton_client, "_retry_set_aside", None)
        if self._retry is not None:
            proton_client._retry_set_aside = lambda path: None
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
        if self._retry is not None:
            proton_client._retry_set_aside = self._retry
        proton_client._interface_names, proton_client._nm_device_names = self._devices
        if self._proc is not None:
            proton_client.PROC = self._proc
        if self._mounts is not None:
            proton_client.PROC_MOUNTS = self._mounts
        if self._pid_ns is not None:
            proton_client.PROC_SELF_PID_NS = self._pid_ns
        if self._net_ns is not None:
            proton_client.PROC_SELF_NET_NS = self._net_ns
        if self._runtime is None:
            os.environ.pop("XDG_RUNTIME_DIR", None)
        else:
            os.environ["XDG_RUNTIME_DIR"] = self._runtime
        self.tmp.cleanup()

    def interface_names(self):
        try:
            return os.listdir(self.sys_net)
        except OSError:
            return None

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

    def test_signing_out_tears_down_the_plugins_own_failed_connection(self):
        # Its tunnel dropped (Error, its kill switch on, its id possibly gone with
        # its profile): it goes down with the sign-out, before ownership is forgotten.
        for connection_id in ("plugin-tunnel", None):
            with self.subTest(connection_id=connection_id):
                self.client.api.logged_in = True
                note_owned(connection_id or "plugin-tunnel")
                self.connector.current_connection = tunnel(connection_id)
                self.connector.current_state = SimpleNamespace(
                    type=4, context=SimpleNamespace(connection=self.connector.current_connection))
                calls = []

                async def disconnect():
                    calls.append(proton_client._read_owned_id())
                    return {"disconnected": True}
                self.client.disconnect = disconnect
                asyncio.run(self.client.logout())
                self.assertEqual(calls, [connection_id or "plugin-tunnel"])
                self.assertEqual(proton_client._read_owned_id(), "")
        # Another client's failed connection stays as it is.
        self.client.api.logged_in = True
        self.client.protections = proton_client._SharedProtections()
        self.client.protections.foreign = self.connector.current_connection
        calls.clear()
        asyncio.run(self.client.logout())
        self.assertEqual(calls, [])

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

    def test_connecting_from_the_panel_never_takes_over_a_tunnel_nothing_names(self):
        # proton0 up with no connection on record (another Linux user's, root's, or
        # one still being set up): connecting would take it, and its host-wide kill
        # switch, over.
        from unittest import mock
        logical = SimpleNamespace(name="CH#1")
        target = {"targetType": "fastest", "features": []}
        open(os.path.join(self.sys_net, "proton0"), "w").close()
        with mock.patch.object(ProtonClient, "_resolve", return_value=(logical, target)):
            with self.assertRaises(ProtocolError) as caught:
                asyncio.run(self.client._connect(target))
        self.assertEqual(caught.exception.code, "already_connected")
        self.assertEqual(self.connector.disconnects, 0)
        # A connection the connector knows (this user's, by Proton's record) may be replaced.
        self.up("app-tunnel", ours=False)
        self.client._require_no_unknown_tunnel()
        self.connector.current_connection, self.connector.is_connection_active = None, False
        os.unlink(os.path.join(self.sys_net, "proton0"))
        self.client._require_no_unknown_tunnel()  # nothing up
        os.unlink(self.net_ns)
        os.symlink("net:[4026532755]", self.net_ns)  # devices out of view: proton0 may be up, unseen
        with self.assertRaises(ProtocolError) as caught:
            self.client._require_no_unknown_tunnel()
        self.assertEqual(caught.exception.code, "tunnel_unknown")
        proton_client._nm_device_names = lambda: ["lo", "proton0"]  # NetworkManager can say
        with self.assertRaises(ProtocolError) as caught:
            self.client._require_no_unknown_tunnel()
        self.assertEqual(caught.exception.code, "already_connected")
        proton_client._nm_device_names = lambda: ["lo"]
        self.client._require_no_unknown_tunnel()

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
                              pending_activation=None, app_starts_at=None, panel=False):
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
                if app_connects_at == "certificate":  # while Proton's API answers
                    self.app_tunnel_device_up()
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
            task = asyncio.ensure_future(self.client._connect(target, wait_for_network=not panel))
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

    def test_a_panel_connect_stands_down_for_a_tunnel_that_comes_up_before_its_own(self):
        # Another Linux user's (or root's) client brings proton0 up while the panel's
        # connect fetches the certificate or while Proton sets it up: the panel's
        # connect never asks NetworkManager to activate over it, nor turns the
        # host-wide kill switch on for it.
        for step in ("certificate", "settings", "reachability", "profile"):
            with self.subTest(app_connects_during=step):
                result, log, connector = self.connect_at_login_with(step, panel=True)
                self.assertIsInstance(result, ProtocolError)
                self.assertEqual(result.code, "already_connected")
                self.assertNotIn("activated on proton0", log)
                kill_switch = [e for e in log if "kill switch" in e or "ipv6" in e]
                self.assertEqual(kill_switch, [] if step in ("certificate", "settings") else ["kill switch on"])
                if step == "certificate":  # Proton's connector is never even asked
                    self.assertFalse(self.client._connect_started)
                self.assertNotIn("shared record written", log)
                self.assertNotIn("shared record removed", log)
                self.assertEqual(connector.state, 0)
                self.assertIsNone(self.client._login_guard)
                os.unlink(os.path.join(self.sys_net, "proton0"))
        # The Proton app merely running doesn't stop the user's own connect.
        result, log, connector = self.connect_at_login_with(None, app_starts_at="settings", panel=True)
        self.assertEqual(result, {"server": "CH#1"})
        self.assertIn("activated on proton0", log)

    def test_wireguard_setup_creating_own_proton0_still_connects(self):
        # NetworkManager creates proton0 (and auto-activates it) as soon as
        # Wireguard.setup() calls add_connection_async(), before Proton calls
        # start_connection_async(): the guard must recognise our own proton0
        # instead of refusing it as another client's tunnel.
        import concurrent.futures
        from unittest import mock

        dev_iface = proton_client.NM_DEVICE_INTERFACE
        act_iface = proton_client.NM_ACTIVE_INTERFACE
        wg_type = proton_client.NM_DEVICE_TYPE_WIREGUARD

        for panel in (True, False):
            for nm_state in ("auto_activated", "unactivated_device"):
                with self.subTest(panel=panel, nm_state=nm_state):
                    nm_objects = {}
                    log = []

                    class FakeWireguardConnection(FakeConnection):
                        protocol = "wireguard"

                        def __init__(self, server, log, during_setup):
                            super().__init__(server, log, during_setup)
                            self._unique_id = ""

                        def setup(self):
                            self._unique_id = "wg-own-uuid"
                            log.append("profile added")
                            open(os.path.join(SYS_NET_FOR_TESTS[0], "proton0"), "w").close()
                            if nm_state == "auto_activated":
                                act_path = "/org/freedesktop/NetworkManager/ActiveConnection/9"
                                nm_objects["/dev/proton0"] = {
                                    dev_iface: {"Interface": "proton0", "DeviceType": wg_type,
                                                "ActiveConnection": act_path},
                                }
                                nm_objects[act_path] = {act_iface: {"Uuid": "wg-own-uuid"}}
                            else:
                                nm_objects["/dev/proton0"] = {
                                    dev_iface: {"Interface": "proton0", "DeviceType": wg_type,
                                                "ActiveConnection": "/"},
                                }
                            f = concurrent.futures.Future()
                            f.set_result("nm-profile")
                            return f

                        async def start(self):
                            await self.during_setup("reachability")
                            f_setup = self.setup()
                            try:
                                conn = await asyncio.get_running_loop().run_in_executor(None, f_setup.result)
                            except Exception:  # noqa: BLE001
                                return False
                            f_act = self.start_connection_async(conn)
                            try:
                                await asyncio.get_running_loop().run_in_executor(None, f_act.result)
                            except Exception:  # noqa: BLE001
                                await self.remove_connection(conn)
                                return False
                            return True

                    with mock.patch.object(proton_client, "_nm_managed_objects", lambda: nm_objects), \
                         mock.patch.object(sys.modules[__name__], "FakeConnection", FakeWireguardConnection):
                        result, run_log, connector = self.connect_at_login_with(None, panel=panel)
                    self.assertEqual(result, {"server": "CH#1"})
                    self.assertIn("activated on proton0", run_log)
                    self.assertEqual(connector.state, 2)
                    p0 = os.path.join(self.sys_net, "proton0")
                    if os.path.exists(p0):
                        os.unlink(p0)

    def test_wireguard_setup_still_stands_down_for_another_clients_tunnel(self):
        # If another client's proton0 appears before setup(), setup() refuses before
        # adding the WireGuard profile; if another UUID owns proton0 at activation,
        # start_connection_async() still refuses.
        import concurrent.futures
        from unittest import mock

        dev_iface = proton_client.NM_DEVICE_INTERFACE
        act_iface = proton_client.NM_ACTIVE_INTERFACE
        wg_type = proton_client.NM_DEVICE_TYPE_WIREGUARD

        for mode in ("before_setup", "other_uuid_during_setup"):
            with self.subTest(mode=mode):
                nm_objects = {}
                setup_ran = []

                class FakeWireguardConnection(FakeConnection):
                    protocol = "wireguard"

                    def __init__(self, server, log, during_setup):
                        super().__init__(server, log, during_setup)
                        self._unique_id = ""

                    def setup(self):
                        setup_ran.append(True)
                        self._unique_id = "wg-own-uuid"
                        self.log.append("profile added")
                        if mode == "other_uuid_during_setup":
                            open(os.path.join(SYS_NET_FOR_TESTS[0], "proton0"), "w").close()
                            act_path = "/org/freedesktop/NetworkManager/ActiveConnection/99"
                            nm_objects["/dev/proton0"] = {
                                dev_iface: {"Interface": "proton0", "DeviceType": wg_type,
                                            "ActiveConnection": act_path},
                            }
                            nm_objects[act_path] = {act_iface: {"Uuid": "someone-elses-uuid"}}
                        f = concurrent.futures.Future()
                        f.set_result("nm-profile")
                        return f

                    async def start(self):
                        await self.during_setup("reachability")
                        f_setup = self.setup()
                        try:
                            conn = await asyncio.get_running_loop().run_in_executor(None, f_setup.result)
                        except Exception:  # noqa: BLE001
                            return False
                        f_act = self.start_connection_async(conn)
                        try:
                            await asyncio.get_running_loop().run_in_executor(None, f_act.result)
                        except Exception:  # noqa: BLE001
                            await self.remove_connection(conn)
                            return False
                        return True

                with mock.patch.object(proton_client, "_nm_managed_objects", lambda: nm_objects), \
                     mock.patch.object(sys.modules[__name__], "FakeConnection", FakeWireguardConnection):
                    result, run_log, connector = self.connect_at_login_with(
                        "reachability" if mode == "before_setup" else None, panel=True)
                self.assertIsInstance(result, ProtocolError)
                self.assertEqual(result.code, "already_connected")
                self.assertNotIn("activated on proton0", run_log)
                if mode == "before_setup":
                    self.assertEqual(setup_ran, [])
                else:
                    self.assertIn("profile removed", run_log)
                self.assertEqual(connector.state, 0)
                p0 = os.path.join(self.sys_net, "proton0")
                if os.path.exists(p0):
                    os.unlink(p0)

    def test_non_exception_tunnel_setup_error_is_sanitized(self):
        # Proton's LinuxNetworkManager.start() passes NM.VpnConnectionStateReason.NONE.real
        # (int 1) as EventContext.error on TunnelSetupFailed; sanitizing it prevents
        # Event.check_for_errors() from crashing with TypeError and stalling connect().
        seen = []

        class Conn:
            def _notify_subscribers(self, event):
                seen.append(event)

        conn = Conn()
        guard = proton_client._LoginTunnelGuard(None)
        guard._watch(conn)

        bad_ctx = SimpleNamespace(error=1, reason=None)
        conn._notify_subscribers(SimpleNamespace(context=bad_ctx))
        self.assertIsNone(seen[-1].context.error)
        self.assertEqual(seen[-1].context.reason, 1)

        real_err = RuntimeError("boom")
        good_ctx = SimpleNamespace(error=real_err, reason=None)
        conn._notify_subscribers(SimpleNamespace(context=good_ctx))
        self.assertIs(seen[-1].context.error, real_err)
        self.assertIsNone(seen[-1].context.reason)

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
        self.process(120, "/usr/bin/python", "/usr/bin/protonvpn")  # prints its help
        self.process(121, "/usr/bin/protonvpn", "connect", "--help")
        self.process(122, "/usr/bin/python", "/usr/bin/protonvpn", "-v")
        self.assertFalse(proton_client._other_client_running())
        for args in (("/usr/bin/python3", "/usr/bin/protonvpn-app"), ("/usr/bin/protonvpn", "connect"),
                     ("python3", "-m", "proton.vpn.app.gtk"), ("/usr/bin/python", "-m", "proton.vpn.cli", "connect"),
                     ("/usr/bin/python3", "-s", "/usr/bin/protonvpn-app"),
                     ("python3", "-X", "dev", "-I", "/usr/bin/protonvpn-app"),
                     ("/usr/bin/python", "/usr/bin/protonvpn", "disconnect"),
                     ("/usr/bin/python", "/usr/bin/protonvpn", "-v", "connect", "--country", "CH"),
                     ("/usr/bin/protonvpn", "config", "set", "kill-switch", "standard"),
                     # Starting Proton's connector can reset the kill switch: status does too.
                     ("/usr/bin/python", "/usr/bin/protonvpn", "status"),
                     ("/usr/bin/python", "/usr/bin/protonvpn", "-v", "servers")):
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

    def start_connector(self, during=None):
        """Starts a connector the way Proton's VPNConnector.initialize_state does:
        the first state's tasks (Disconnected, nothing on record), then the kill
        switch setting (off), all through the first state's context."""
        log = []

        @dataclass
        class Context:
            kill_switch: ClassVar[object] = None
            split_tunneling: ClassVar[object] = None

        class Connector:
            async def initialize_state(self):
                Context.kill_switch = FakeKillSwitch(log)
                Context.split_tunneling = FakeSplitTunneling(log)
                await self._update_state(SimpleNamespace(context=Context()))
                await self._apply_kill_switch_setting()

            async def _update_state(self, state):
                self._current_state = state
                await state.context.kill_switch.disable()
                if during:
                    during()
                await state.context.kill_switch.disable_ipv6_leak_protection()
                await state.context.split_tunneling.clear_config()

            async def _apply_kill_switch_setting(self):
                kill_switch = self._current_state.context.kill_switch
                await kill_switch.disable()
                await kill_switch.disable_ipv6_leak_protection()

        original = Connector.__dict__["initialize_state"]

        class Api:
            async def get_vpn_connector(self):
                connector = Connector()
                await connector.initialize_state()
                return connector

        connector = asyncio.run(proton_client._start_connector(Api(), Connector, proton_client._SharedProtections()))
        # The wrappers were for the start alone.
        self.assertIs(Connector.__dict__["initialize_state"], original)
        self.assertNotIn("kill_switch", connector._current_state.context.__dict__)
        self.assertNotIn("split_tunneling", connector._current_state.context.__dict__)
        return log, connector

    def test_starting_the_connector_resets_protections_only_with_no_other_client(self):
        log, _ = self.start_connector()
        self.assertEqual(log, ["kill switch off", "ipv6 protection off", "split tunneling cleared",
                               "kill switch off", "ipv6 protection off"])

    def test_starting_the_connector_leaves_another_clients_protections_alone(self):
        # Another client is connecting (its kill switch on, nothing on record yet), or
        # its tunnel is up: the plugin's start, connect at login on or off, leaves both.
        for other in ("app running", "tunnel up", "app starts meanwhile"):
            with self.subTest(other=other):
                during = None
                if other == "app running":
                    self.app_starts()
                elif other == "tunnel up":
                    self.app_tunnel_device_up()
                else:
                    during = self.app_starts
                log, connector = self.start_connector(during)
                self.assertEqual(log, ["kill switch off"] if during else [])
                # Afterwards the plugin's own actions reach Proton's kill switch again.
                asyncio.run(connector._apply_kill_switch_setting())
                self.assertEqual(log[-2:], ["kill switch off", "ipv6 protection off"])
                shutil.rmtree(self.proc)
                os.makedirs(self.proc)
                if os.path.exists(os.path.join(self.sys_net, "proton0")):
                    os.unlink(os.path.join(self.sys_net, "proton0"))

    def real_connector(self, on_record=None, owned=False, kill_switch=0):
        """Proton's own VPNConnector and state machine, with recording stand-ins for
        the kill switch, split tunneling and the connection found on record."""
        try:
            from proton.vpn.core.vpnconnector import VPNConnector
            from proton.vpn.connection import states, events
            from proton.vpn.core.settings.split_tunneling import SplitTunneling
        except Exception:  # noqa: BLE001
            self.skipTest("Proton VPN library not installed")
        from unittest import mock
        log = []
        record_file = os.path.join(self.record_dir, "connection_persistence.json")
        record_dir = self.record_dir
        after_remove = []
        after_add = []

        class KillSwitch:
            async def enable(self, **kwargs):
                log.append("kill switch on")

            async def disable(self):
                log.append("kill switch off")

            async def enable_ipv6_leak_protection(self):
                log.append("ipv6 protection on")

            async def disable_ipv6_leak_protection(self):
                log.append("ipv6 protection off")

        class Split:
            async def clear_config(self):
                log.append("split tunneling cleared")

            async def set_config(self, config):
                log.append("split tunneling set")

        class Connection:
            _unique_id = "11111111-2222-3333-4444-555555555555"

            def __init__(self):
                self.initial_state = states.Connected(states.StateContext(
                    event=events.Initialized(events.EventContext(connection=self)), connection=self))
                from proton.vpn.connection.persistence import ConnectionPersistence
                self._connection_persistence = ConnectionPersistence(record_dir)  # each its own, as Proton's

            def register(self, callback):
                pass

            def unregister(self, callback):
                pass

            async def stop(self):
                log.append("tunnel stopped")
                self._unique_id = None  # as Proton's NetworkManager backend does


            async def add_persistence(self):
                log.append("record written")
                # As Proton's: the connection's id, saved in a worker thread.
                params = SimpleNamespace(connection_id=self._unique_id,
                                         to_dict=lambda: {"connection_id": self._unique_id})
                await asyncio.get_running_loop().run_in_executor(None, self._connection_persistence.save, params)
                for hook in after_add:
                    hook()

            async def remove_persistence(self):
                log.append("record removed")
                # As Proton's: removed in a worker thread.
                await asyncio.get_running_loop().run_in_executor(None, self._connection_persistence.remove)
                self._unique_id = None  # it removes the NetworkManager profile too
                for hook in after_remove:
                    hook()

            async def update_settings(self, settings):
                log.append("connection settings changed")

            async def update_credentials(self, credentials):
                log.append("connection certificate changed")

        connection = Connection() if on_record else None

        def settings(kill_switch=kill_switch):
            return SimpleNamespace(killswitch=kill_switch, protocol="wireguard", features=SimpleNamespace(
                split_tunneling=SplitTunneling.from_dict({"enabled": True})))

        async def get_settings(_self):
            return settings()

        async def current_connection(_self):
            return connection

        async def no_location_update():
            return None
        session = SimpleNamespace(user_tier=2, session=SimpleNamespace(
            logged_in=True, feature_flags=None, update_and_set_location_if_necessary=no_location_update))
        from proton.utils.environment import VPNExecutionEnvironment
        runtime = VPNExecutionEnvironment().path_runtime
        if runtime.startswith(tempfile.gettempdir() + os.sep):  # this test run's own
            os.makedirs(runtime, exist_ok=True)
        for target, attr, value in ((VPNConnector, "get_settings", get_settings),
                                    (VPNConnector, "_get_current_connection", current_connection),
                                    (VPNConnector, "credentials", None),
                                    (proton_client, "_read_owned_id",
                                     lambda: Connection._unique_id if owned else "")):
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        from proton.vpn.connection.persistence import ConnectionPersistence
        record = ConnectionPersistence(self.record_dir)

        class Api:
            async def get_vpn_connector(self):
                connector = VPNConnector(session, None, usage_reporting=None, registry=None,
                                         kill_switch=KillSwitch(), split_tunneling=Split(),
                                         connection_persistence=record)
                await connector.initialize_state()
                return connector

        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        protections = proton_client._SharedProtections()
        connector = loop.run_until_complete(proton_client._start_connector(Api(), VPNConnector, protections))
        self.assertEqual(VPNConnector.__dict__["initialize_state"].__qualname__, "VPNConnector.initialize_state")

        def disconnected_elsewhere():
            loop.run_until_complete(connector._on_connection_event(
                events.Disconnected(events.EventContext(connection=connection))))
        return SimpleNamespace(log=log, connector=connector, run=loop.run_until_complete, protections=protections,
                               settings=settings, disconnected_elsewhere=disconnected_elsewhere,
                               Connection=Connection, states=states, events=events, after_remove=after_remove,
                               after_add=after_add)

    def test_proton_starting_with_nothing_on_record_resets_protections_only_with_no_other_client(self):
        real = self.real_connector()
        self.assertIn("kill switch off", real.log)
        self.assertIn("split tunneling cleared", real.log)
        self.app_starts()
        self.assertEqual(self.real_connector().log, [])  # another client may be connecting

    def test_proton_following_another_clients_connection_leaves_its_tear_down_to_it(self):
        self.app_starts()
        real = self.real_connector(on_record=True)
        self.assertEqual(real.log, [])
        # The app disconnects, or switches servers (its kill switch on meanwhile).
        real.disconnected_elsewhere()
        self.assertEqual(real.log, [])
        self.assertEqual(int(real.connector.current_state.type), 0)

    def test_another_clients_tunnel_is_left_alone_after_that_client_exits(self):
        # The CLI exits once connected; its tunnel stays up with its kill switch.
        real = self.real_connector(on_record=True)
        self.assertEqual(real.log, [])  # the start
        real.run(real.connector.apply_settings(real.settings()))
        real.run(real.connector.update_credentials())
        self.assertEqual(real.log, [])  # settings and certificates
        self.assertTrue(real.protections.take_held())
        real.disconnected_elsewhere()  # the tunnel drops: its kill switch stays on
        self.assertEqual(real.log, [])

    def left_behind(self, connection_id="11111111-2222-3333-4444-555555555555", device="pvpnksintrf0"):
        """Another client's connection ended without its clean-up: Proton's record
        of it is still there, and so is its kill switch."""
        with open(os.path.join(self.record_dir, "connection_persistence.json"), "w") as fh:
            json.dump({"connection_id": connection_id, "backend": "networkmanager", "protocol": "wireguard",
                       "server": {"server_ip": "203.0.113.1", "openvpn_ports": {"udp": [], "tcp": []},
                                  "wireguard_ports": {"udp": [51820], "tcp": []}, "domain": "x.example",
                                  "x25519pk": "", "server_id": "", "server_name": "CH#1",
                                  "has_ipv6_support": False, "label": ""}}, fh)
        if device:
            open(os.path.join(self.sys_net, device), "w").close()

    def test_a_restart_after_another_clients_tunnel_dropped_leaves_its_kill_switch_on(self):
        # The CLI exited, its tunnel dropped (kill switch left on), then the shell
        # restarted: Proton finds no live connection, so it would reset everything.
        for device in ("pvpnksintrf0", "pvpnrouteintrf1", "ipv6leakintrf0"):
            with self.subTest(device=device):
                self.left_behind(device=device)
                self.assertEqual(self.real_connector().log, [])
                os.unlink(os.path.join(self.sys_net, device))
        # Its protections gone (it tidied up, or a reboot), the reset is Proton's own again.
        self.assertIn("kill switch off", self.real_connector().log)
        # A record of the plugin's own connection is never taken for another client's.
        self.left_behind()
        self.assertIn("kill switch off", self.real_connector(owned=True, kill_switch=1).log)
        # ... but with the Kill Switch Off it proves the connection, not a kill
        # switch still in place: Proton keeps one only while a connection is set
        # up or switched, so it may be another Linux user's.
        self.assertEqual(self.real_connector(owned=True, kill_switch=0).log, [])
        os.unlink(os.path.join(self.sys_net, "pvpnksintrf0"))
        open(os.path.join(self.sys_net, "ipv6leakintrf0"), "w").close()  # IPv6 protection is kept with it Off
        self.assertIn("kill switch off", self.real_connector(owned=True, kill_switch=0).log)

    def test_a_save_after_another_clients_tunnel_dropped_leaves_its_kill_switch_on(self):
        real = self.real_connector(on_record=True)
        real.disconnected_elsewhere()  # the tunnel drops: Proton's record of it stays
        self.left_behind()
        self.assertEqual(int(real.connector.current_state.type), 0)
        real.run(real.connector.apply_settings(real.settings()))
        real.run(real.connector.update_credentials())
        self.assertEqual(real.log, [])
        self.assertTrue(real.protections.take_held())  # the panel says it applies next connection
        # No connection on record any more, the kill switch still there: still
        # nobody's to clear (another Linux user's client brings up the same one).
        os.unlink(os.path.join(self.record_dir, "connection_persistence.json"))
        real.run(real.connector.apply_settings(real.settings()))
        self.assertEqual(real.log, [])
        # Gone (that client tidied up): Proton's own again.
        os.unlink(os.path.join(self.sys_net, "pvpnksintrf0"))
        real.run(real.connector.apply_settings(real.settings()))
        self.assertIn("kill switch off", real.log)

    def test_a_tear_down_stands_down_once_another_connection_is_on_record(self):
        # `protonvpn connect` replaced the plugin's tunnel and has already exited
        # when Proton's Disconnected for the plugin's connection arrives: the record,
        # kill switch and split tunneling are the CLI's connection's now.
        theirs = "aaaaaaaa-0000-0000-0000-000000000000"
        record = os.path.join(self.record_dir, "connection_persistence.json")
        real = self.real_connector(on_record=True, owned=True)
        self.left_behind(connection_id=theirs, device=None)  # written after it appeared
        real.log.clear()
        real.disconnected_elsewhere()
        self.assertEqual(real.log, [])
        # The panel's own disconnect, overtaken the same way.
        os.unlink(record)
        real = self.real_connector(on_record=True, owned=True)
        real.log.clear()
        real.run(real.connector.disconnect())
        self.left_behind(connection_id=theirs, device=None)
        real.disconnected_elsewhere()
        self.assertEqual([e for e in real.log if e != "tunnel stopped"], [])
        # Another client's tunnel the user disconnected from the panel, likewise.
        os.unlink(record)
        real = self.real_connector(on_record=True)
        real.protections.release_foreign(real.connector.current_connection)
        self.left_behind(connection_id=theirs, device=None)
        real.disconnected_elsewhere()
        self.assertEqual(real.log, [])

    def test_a_tear_down_waits_until_whose_record_it_is_can_be_told(self):
        # Proton writes the record in place: another client saving its connection
        # leaves it empty or half-written for a moment.
        from unittest import mock
        record = os.path.join(self.record_dir, "connection_persistence.json")
        for content in ("", '{"connection_id": "aaaaaaaa-00'):
            with self.subTest(content=content):
                real = self.real_connector(on_record=True, owned=True)
                with open(record, "w") as fh:
                    fh.write(content)
                real.log.clear()
                with mock.patch.object(proton_client, "RECORD_SETTLE_DELAY", 0):
                    real.disconnected_elsewhere()
                self.assertEqual(real.log, [])  # still unreadable: left alone
                os.unlink(record)
        # Read again while being written: it settles on the plugin's own record.
        real = self.real_connector(on_record=True, owned=True)
        connection = real.connector.current_connection
        reads = iter([("partial", time.time_ns(), 0), ("valid", connection._unique_id, 2)])
        with mock.patch.object(proton_client._SharedProtections, "_record", lambda _self: next(reads)), \
                mock.patch.object(proton_client, "RECORD_SETTLE_DELAY", 0):
            self.assertFalse(real.run(real.protections.superseded(connection)))

    def test_a_client_starting_after_the_plugins_own_removal_keeps_its_kill_switch(self):
        # The panel's disconnect removes the plugin's own record; a CLI connect that
        # starts right then turns the shared kill switch on before it has a tunnel
        # or a record. The rest of the tear-down leaves it on, and the user is told.
        real = self.real_connector(on_record=True, owned=True)
        connection = real.connector.current_connection
        real.run(connection.add_persistence())  # Connected: its own record
        open(os.path.join(self.sys_net, "pvpnksintrf0"), "w").close()
        told = []
        real.protections.on_kept = lambda: told.append(True)
        real.after_remove.append(lambda: self.process(5151, "/usr/bin/python3", "/usr/bin/protonvpn", "connect"))
        real.log.clear()
        real.run(real.connector.disconnect())
        real.disconnected_elsewhere()
        self.assertIn("record removed", real.log)
        for step in ("kill switch off", "ipv6 protection off", "split tunneling cleared"):
            self.assertNotIn(step, real.log)
        self.assertEqual(told, [True])

    def test_a_partial_record_is_unresolved_even_as_the_baseline(self):
        from unittest import mock
        real = self.real_connector(on_record=True, owned=True)
        connection = real.connector.current_connection
        entry = real.protections._entry(connection)
        partial = ("partial", time.time_ns(), 0)  # caught mid-write when it appeared
        entry["record"] = partial
        with mock.patch.object(proton_client, "RECORD_SETTLE_DELAY", 0):
            with mock.patch.object(proton_client._SharedProtections, "_record", lambda _self: partial):
                self.assertTrue(real.run(real.protections.superseded(connection)))  # never settles
            reads = iter([partial, ("valid", "99999999-0000-0000-0000-000000000000", 5)])
            with mock.patch.object(proton_client._SharedProtections, "_record", lambda _self: next(reads)):
                self.assertTrue(real.run(real.protections.superseded(connection)))  # another's
            reads = iter([partial, ("valid", connection._unique_id, 5)])
            with mock.patch.object(proton_client._SharedProtections, "_record", lambda _self: next(reads)):
                self.assertFalse(real.run(real.protections.superseded(connection)))  # its own

    def failed_before_set_up(self, real):
        """The plugin's connect failed before Proton set the connection up (a
        timeout, a refused activation): Error, and no id."""
        connection = real.Connection()
        connection._unique_id = None
        error = real.states.Error(real.states.StateContext(
            event=real.events.Timeout(real.events.EventContext(connection=connection)), connection=connection))
        real.run(real.connector._update_state(error))
        return connection

    def test_a_failed_connection_without_an_id_leaves_another_clients_tunnel_alone(self):
        A = "aaaaaaaa-0000-0000-0000-000000000000"
        record = os.path.join(self.record_dir, "connection_persistence.json")
        # The app connects after the plugin's connect failed: the panel's disconnect,
        # or a saved setting, leaves its record, kill switch and split tunneling.
        real = self.real_connector()
        self.failed_before_set_up(real)
        self.app_starts()
        self.app_tunnel_device_up()
        self.left_behind(connection_id=A, device="pvpnksintrf0")
        real.log.clear()
        real.run(real.connector.apply_settings(real.settings(kill_switch=0)))
        self.assertEqual(real.log, [])
        self.assertTrue(real.protections.take_held())
        real.run(real.connector.disconnect())
        self.assertEqual(real.log, [])
        with open(record) as fh:
            self.assertEqual(json.load(fh)["connection_id"], A)
        # The app's tunnel was up before the plugin's connect failed: its record is
        # never written over.
        shutil.rmtree(self.proc)
        os.makedirs(self.proc)
        os.unlink(os.path.join(self.sys_net, "proton0"))
        self.app_starts()
        self.app_tunnel_device_up()
        self.left_behind(connection_id=A, device="pvpnksintrf0")
        real = self.real_connector()
        self.failed_before_set_up(real)
        self.assertNotIn("record written", real.log)
        with open(record) as fh:
            self.assertEqual(json.load(fh)["connection_id"], A)

    def test_a_failed_connection_without_an_id_still_cleans_up_with_no_other_client(self):
        real = self.real_connector()
        self.failed_before_set_up(real)
        real.log.clear()
        real.run(real.connector.disconnect())
        for step in ("kill switch off", "ipv6 protection off", "split tunneling cleared"):
            self.assertIn(step, real.log)

    def test_another_clients_tunnel_on_record_when_the_connect_began_is_left_alone(self):
        # The CLI connected and exited; the plugin's connector did not know. The
        # user connects from the panel, then cancels: the CLI's record stays.
        from unittest import mock
        A = "aaaaaaaa-0000-0000-0000-000000000000"
        real = self.real_connector()
        self.app_tunnel_device_up()
        self.left_behind(connection_id=A, device="pvpnksintrf0")
        connection = real.Connection()
        connection._unique_id = None
        real.protections.note(connection)  # Connecting: the record is the CLI's
        connection._unique_id = "bbbbbbbb-0000-0000-0000-000000000000"  # set up
        real.log.clear()
        context = real.states.StateContext
        down = real.events.Down(real.events.EventContext(connection=connection))
        real.run(real.connector._update_state(real.states.Disconnecting(context(event=down, connection=connection))))
        gone = real.events.Disconnected(real.events.EventContext(connection=connection))
        with mock.patch.object(proton_client, "RECORD_SETTLE_DELAY", 0):
            real.run(real.connector._update_state(real.states.Disconnected(context(event=gone, connection=connection))))
        self.assertEqual([e for e in real.log if e != "tunnel stopped"], [])
        with open(os.path.join(self.record_dir, "connection_persistence.json")) as fh:
            self.assertEqual(json.load(fh)["connection_id"], A)

    def test_a_server_switch_with_another_client_open_is_the_plugins_own(self):
        real = self.real_connector(on_record=True, owned=True)
        connection = real.connector.current_connection
        real.run(connection.add_persistence())
        open(os.path.join(self.sys_net, "pvpnksintrf0"), "w").close()
        told = []
        real.protections.on_kept = lambda: told.append(True)
        self.app_starts()  # open in the tray
        enabled = []

        async def enable(_self, *a, **k):
            enabled.append(k.get("permanent"))
        kill_switch = type(real.connector._kill_switch)
        original = kill_switch.__dict__.get("enable")
        kill_switch.enable = enable
        try:
            class Next(real.Connection):
                server = object()
                protocol = "wireguard"
                _unique_id = None

                async def start(self):
                    self._unique_id = "cccccccc-0000-0000-0000-000000000000"
            real.run(real.connector._on_connection_event(real.events.Up(real.events.EventContext(connection=Next()))))
            real.disconnected_elsewhere()
        finally:
            if original is None:
                del kill_switch.enable
            else:
                kill_switch.enable = original
        self.assertEqual(told, [])
        self.assertGreaterEqual(len(enabled), 2)  # the switch's own, then the next connection's

    def test_a_start_that_leaves_a_kill_switch_blocking_traffic_tells_the_user(self):
        for case in ("blocking", "tunnel up", "no protections"):
            with self.subTest(case=case):
                self.left_behind(connection_id="aaaaaaaa-0000-0000-0000-000000000000",
                                 device=None if case == "no protections" else "pvpnksintrf0")
                if case == "tunnel up":
                    self.app_tunnel_device_up()
                told = []
                original = proton_client._SharedProtections.__init__

                def init(_self):
                    original(_self)
                    _self.on_kept = lambda: told.append(True)
                from unittest import mock
                with mock.patch.object(proton_client._SharedProtections, "__init__", init):
                    real = self.real_connector()
                self.assertEqual(told, [True] if case == "blocking" else [])
                if case != "no protections":
                    self.assertNotIn("kill switch off", real.log)
                for name in os.listdir(self.sys_net):
                    os.unlink(os.path.join(self.sys_net, name))

    def test_evidence_that_cannot_be_read_counts_as_another_client(self):
        from unittest import mock
        real_listdir, real_lstat, real_open = os.listdir, os.lstat, open

        def listdir(path):
            if path in (self.proc, self.sys_net):
                raise PermissionError(path)
            return real_listdir(path)

        def lstat(path, *a, **k):
            if path.startswith(self.sys_net):
                raise PermissionError(path)
            return real_lstat(path, *a, **k)
        with mock.patch.object(proton_client.os, "listdir", listdir), \
                mock.patch.object(proton_client.os, "lstat", lstat):
            self.assertTrue(proton_client._other_client_running())
            self.assertTrue(proton_client._tunnel_device_up())
            self.assertTrue(proton_client._protections_in_place())
        # A process whose command line cannot be read may be one, this user's or
        # another's (a client of another user, or run as root, sets the same
        # host-wide kill switch); a process that exited meanwhile is not.
        self.process(4300, "/usr/bin/bash")

        def unreadable(path, *a, **k):
            if path == os.path.join(self.proc, "4300", "cmdline"):
                raise PermissionError(path)
            return real_open(path, *a, **k)
        with mock.patch("builtins.open", unreadable):
            self.assertTrue(proton_client._other_client_running())
            other_user = os.getuid() + 1
            with mock.patch.object(proton_client.os, "getuid", lambda: other_user), \
                    mock.patch.object(proton_client.os, "stat", lambda *a, **k: os.stat_result((0,) * 10)):
                self.assertTrue(proton_client._other_client_running())
        self.assertFalse(proton_client._other_client_running())
        # Other users' processes hidden from view (/proc mounted with hidepid): a
        # client of theirs cannot be seen, so one may be running.
        for options, hidden in (("rw,nosuid,hidepid=2", True), ("rw,hidepid=invisible,gid=54321", True),
                                ("rw,hidepid=1", True), ("rw,hidepid=ptraceable", True),
                                ("rw,hidepid=noaccess", True), ("rw,hidepid=0", False),
                                ("rw,hidepid=off", False), ("rw,subset=pid", False), ("rw,relatime", False)):
            with self.subTest(options=options):
                with open(self.mounts, "w") as fh:
                    fh.write(f"sysfs /sys sysfs rw 0 0\nproc /proc proc {options} 0 0\n")
                self.assertEqual(proton_client._other_client_running(), hidden)
        for unknown in ("sysfs /sys sysfs rw 0 0\n", None):
            with self.subTest(mounts=unknown):
                if unknown is None:
                    os.unlink(self.mounts)
                else:
                    with open(self.mounts, "w") as fh:
                        fh.write(unknown)
                self.assertTrue(proton_client._other_client_running())  # cannot be told
        # Members of the group hidepid exempts (gid=) see every process; the last
        # mount on /proc is the one in view.
        with open(self.mounts, "w") as fh:
            fh.write("proc /proc proc rw,hidepid=invisible,gid=54321 0 0\n")
        with mock.patch.object(proton_client.os, "getgroups", lambda: [7, 54321]):
            self.assertFalse(proton_client._other_client_running())
        with mock.patch.object(proton_client.os, "getgroups", lambda: [7]), \
                mock.patch.object(proton_client.os, "getegid", lambda: 54321):
            self.assertFalse(proton_client._other_client_running())
        for mounts, hidden in (("proc /proc proc rw 0 0\nproc /proc proc rw,hidepid=2 0 0\n", True),
                               ("proc /proc proc rw,hidepid=2 0 0\nproc /proc proc rw 0 0\n", False),
                               ("proc /proc proc rw 0 0\ntmpfs /proc tmpfs rw 0 0\n", True)):
            with self.subTest(mounts=mounts):
                with open(self.mounts, "w") as fh:
                    fh.write(mounts)
                self.assertEqual(proton_client._other_client_running(), hidden)
        with open(self.mounts, "w") as fh:
            fh.write("proc /proc proc rw,nosuid,nodev,noexec,relatime 0 0\n")
        # A read error other than the process having gone may hide one too.
        def failing(path, *a, **k):
            if path == os.path.join(self.proc, "4300", "cmdline"):
                raise OSError(errno.EIO, "I/O error")
            return real_open(path, *a, **k)
        with mock.patch("builtins.open", failing):
            self.assertTrue(proton_client._other_client_running())
        shutil.rmtree(os.path.join(self.proc, "4300"))
        os.makedirs(os.path.join(self.proc, "4301"))  # gone before its command line was read
        self.assertFalse(proton_client._other_client_running())
        self.assertFalse(proton_client._tunnel_device_up())
        self.assertFalse(proton_client._protections_in_place())

    def test_a_sandboxed_bridge_cannot_see_other_clients(self):
        # Only in the host's own PID namespace are the host's processes in view. A
        # sandbox or container with a /proc of its own looks complete, and its
        # NSpid has a single entry (that /proc's view).
        self.assertEqual(proton_client.HOST_PID_NAMESPACE, "pid:[4026531836]")
        for target, hidden in (("pid:[4026531836]", False), ("pid:[4026532756]", True),
                               ("pid:[4026531837]", True), ("net:[4026531836]", True), (None, True)):
            with self.subTest(target=target):
                os.unlink(self.pid_ns)
                if target is not None:
                    os.symlink(target, self.pid_ns)
                self.assertEqual(proton_client._other_client_running(), hidden)
            if target is None:
                os.symlink("pid:[4026531836]", self.pid_ns)
        # A regular file in its place (no namespace link) proves nothing either.
        os.unlink(self.pid_ns)
        with open(self.pid_ns, "w") as fh:
            fh.write("pid:[4026531836]")
        self.assertTrue(proton_client._other_client_running())

    def test_network_devices_out_of_view_may_be_there(self):
        # The devices of this process's own network namespace are the host's (where
        # NetworkManager puts Proton's) only in the host's namespace, proven by its
        # fixed number. Anywhere else only NetworkManager can say; if it can't,
        # any of them may be there.
        from unittest import mock
        self.assertEqual(proton_client.HOST_NET_NAMESPACE, "net:[4026531833]")
        self.assertFalse(proton_client._tunnel_device_up())
        self.assertFalse(proton_client._protections_in_place())
        self.assertFalse(proton_client._protections_unexplained(None))
        nm = []
        proton_client._nm_device_names = lambda: list(nm) if nm is not None else None
        open(os.path.join(self.sys_net, "proton0"), "w").close()  # in this namespace only
        for link in ("net:[4026532755]", None):  # a namespace of its own; unreadable
            with self.subTest(namespace=link):
                os.unlink(self.net_ns)
                if link is not None:
                    os.symlink(link, self.net_ns)
                else:
                    os.symlink(os.path.join(self.tmp.name, "missing"), self.net_ns)
                self.assertFalse(proton_client._host_network_in_view())
                nm[:] = ["lo", "eno1"]  # NetworkManager's: no tunnel, no protections
                self.assertFalse(proton_client._tunnel_device_up())
                self.assertFalse(proton_client._protections_in_place())
                nm[:] = ["lo", "proton0", "pvpnksintrf0"]
                self.assertTrue(proton_client._tunnel_device_up())
                self.assertTrue(proton_client._protections_unexplained(2))
                proton_client._nm_device_names = lambda: None  # not reachable
                self.assertTrue(proton_client._tunnel_device_up())
                self.assertTrue(proton_client._protections_in_place())
                proton_client._nm_device_names = lambda: list(nm)
        # Sharing a namespace with this user's session never shows it is the host's.
        session = os.path.join(self.proc, "1500")
        os.makedirs(os.path.join(session, "ns"))
        os.symlink("net:[4026532755]", os.path.join(session, "ns", "net"))
        os.unlink(self.net_ns)
        os.symlink("net:[4026532755]", self.net_ns)
        real_stat = os.stat

        def stat(path, *a, **k):
            if path == session:
                result = list(real_stat(path))
                result[4] = os.getuid()
                return os.stat_result(result)
            return real_stat(path, *a, **k)
        proton_client._nm_device_names = lambda: None
        with mock.patch.object(proton_client.os, "stat", stat):
            self.assertFalse(proton_client._host_network_in_view())
            self.assertTrue(proton_client._tunnel_device_up())
        shutil.rmtree(session)
        os.unlink(self.net_ns)
        os.symlink("net:[4026531833]", self.net_ns)
        os.unlink(os.path.join(self.sys_net, "proton0"))
        # In the host's namespace, a device list the kernel won't give is asked of
        # NetworkManager, and is unknown if it can't say either.
        shutil.rmtree(self.sys_net)
        self.assertTrue(proton_client._tunnel_device_up())
        self.assertTrue(proton_client._protections_in_place())
        proton_client._nm_device_names = lambda: ["lo"]
        self.assertFalse(proton_client._tunnel_device_up())
        os.makedirs(self.sys_net)

    def test_network_manager_is_asked_read_only_and_an_incomplete_answer_is_unknown(self):
        from unittest import mock
        proton_client._nm_device_names = self._devices[1]
        calls = []

        def objects(devices):
            class Reply:
                def unpack(self):
                    return ({f"/org/freedesktop/NetworkManager/Devices/{n}": d for n, d in enumerate(devices)},)

            class Bus:
                def call_sync(self, *args):
                    calls.append(args[:4])
                    return Reply()
            return Bus()
        try:
            from gi.repository import Gio
        except Exception:  # noqa: BLE001
            self.skipTest("PyGObject not installed")
        nm = "org.freedesktop.NetworkManager.Device"
        for devices, expected in (([{nm: {"Interface": "proton0"}}, {"org.x": {}}], ["proton0"]),
                                  ([{nm: {"Interface": "lo"}}, {nm: {}}], None)):
            with mock.patch.object(Gio, "bus_get_sync", return_value=objects(devices)):
                self.assertEqual(proton_client._nm_device_names(), expected)
        self.assertEqual(calls[0], ("org.freedesktop.NetworkManager", "/org/freedesktop",
                                    "org.freedesktop.DBus.ObjectManager", "GetManagedObjects"))
        with mock.patch.object(Gio, "bus_get_sync", side_effect=RuntimeError("no bus")):
            self.assertIsNone(proton_client._nm_device_names())

    def test_with_no_record_to_go_by_a_takeover_cannot_be_ruled_out(self):
        protections = proton_client._SharedProtections()  # no record handle (another library version)
        connection = SimpleNamespace(_unique_id="aaaaaaaa-0000-0000-0000-000000000000")
        self.assertFalse(asyncio.run(protections.superseded(connection, ending=True)))
        self.app_starts()
        self.assertTrue(asyncio.run(protections.superseded(connection, ending=True)))

    def test_a_save_reads_the_shared_settings_afresh(self):
        # Proton keeps the settings it first read for the life of the process; the
        # official app or CLI may have changed the file since (the Kill Switch,
        # say), and a save writes every setting back.
        persistence = SimpleNamespace(_settings=object())
        self.client.api = SimpleNamespace(_settings_persistence=persistence)
        self.client._forget_cached_settings()
        self.assertIsNone(persistence._settings)
        for method in (ProtonClient.set_setting, ProtonClient._load_settings_cache):
            source = inspect.getsource(method)
            self.assertLess(source.index("self._forget_cached_settings()"),
                            source.index("await self.api.load_settings()"))
        self.client.api = SimpleNamespace()  # another library version: left alone
        self.client._forget_cached_settings()

    def test_this_plugin_run_by_another_user_is_another_client(self):
        from unittest import mock
        bridge = ("/usr/bin/python3", "-I", "-u",
                  "/home/other/.config/omarchy/plugins/pl0xuee.proton-for-omarchy/backend/bridge.py")
        self.process(4400, *bridge)
        real_stat = os.stat
        owner = {"uid": os.getuid()}

        def stat(path, *a, **k):
            if path == os.path.join(self.proc, "4400"):
                result = list(real_stat(path))
                result[4] = owner["uid"]
                return os.stat_result(result)
            return real_stat(path, *a, **k)
        with mock.patch.object(proton_client.os, "stat", stat):
            # This user's other bridge shares the plugin's records: not another client.
            self.assertFalse(proton_client._other_client_running())
            owner["uid"] = os.getuid() + 1  # another Linux user's, or root's
            self.assertTrue(proton_client._other_client_running())
        # Only this plugin's bridge counts.
        for args in (("/usr/bin/python3", "-I", "-u", "/home/other/project/backend/bridge.py"),
                     ("/usr/bin/python3", "/home/other/pl0xuee.proton-for-omarchy/backend/other.py"),
                     ("/usr/bin/bash", "/home/other/pl0xuee.proton-for-omarchy/backend/bridge.py")):
            with self.subTest(args=args):
                self.assertFalse(proton_client._is_plugin_bridge(list(args)))
        self.assertTrue(proton_client._is_plugin_bridge(list(bridge)))

    def test_a_long_command_line_is_read_in_full(self):
        self.process(4310, "/usr/bin/python3", "-X", "dev", "-W", "ignore", "-s", "-E", "-u", "/usr/bin/protonvpn-app")
        self.assertTrue(proton_client._other_client_running())
        shutil.rmtree(os.path.join(self.proc, "4310"))
        self.process(4311, "/usr/bin/python3", "--check-hash-based-pycs", "default", "/usr/bin/protonvpn-app")
        self.assertTrue(proton_client._other_client_running())

    def test_a_check_that_fails_stands_down(self):
        def broken():
            raise RuntimeError("cannot tell")
        guard = proton_client._StepGuard(broken)
        self.assertTrue(asyncio.run(guard.stand_down()))
        self.assertTrue(guard.tripped)

    def test_a_record_that_cannot_be_parsed_at_all_is_unknown(self):
        real = self.real_connector(on_record=True, owned=True)
        with open(os.path.join(self.record_dir, "connection_persistence.json"), "w") as fh:
            fh.write("[" * 200000)
        self.assertEqual(real.protections._record()[0], "partial")
        real.log.clear()
        real.disconnected_elsewhere()
        self.assertEqual([e for e in real.log if e != "tunnel stopped"], [])

    def write_record(self, connection_id):
        record = os.path.join(self.record_dir, "connection_persistence.json")
        with open(record, "w") as fh:
            json.dump({"connection_id": connection_id}, fh)
        return record

    def test_a_record_naming_no_connection_is_not_proof_nobody_owns_it(self):
        # A CLI connect that failed before Proton set it up saves a record naming
        # no connection, its kill switch on, and exits: the start leaves it.
        open(os.path.join(self.sys_net, "pvpnksintrf0"), "w").close()
        self.write_record(None)
        real = self.real_connector()
        self.assertNotIn("kill switch off", real.log)
        self.assertTrue(real.protections.left_by_other_client())
        # The plugin's own connection, overtaken by such a CLI connect: its
        # tear-down leaves the record and the kill switch.
        os.unlink(os.path.join(self.record_dir, "connection_persistence.json"))
        real = self.real_connector(on_record=True, owned=True)
        connection = real.connector.current_connection
        real.run(connection.add_persistence())
        self.write_record(None)
        real.log.clear()
        real.disconnected_elsewhere()
        self.assertEqual([e for e in real.log if e != "tunnel stopped"], [])

    def test_the_plugins_own_record_naming_no_connection_stays_its_own(self):
        # The plugin's connect fails after Proton removed its profile (its id
        # cleared): Error saves a record naming no connection. Its clean-up runs,
        # and so does the start after a shell restart.
        real = self.real_connector(kill_switch=1)
        connection = real.Connection()
        note_owned(connection._unique_id)
        real.protections.note(connection)
        connection._unique_id = None  # Proton removed the profile
        error = real.states.Error(real.states.StateContext(
            event=real.events.TunnelSetupFailed(real.events.EventContext(connection=connection)),
            connection=connection))
        real.run(real.connector._update_state(error))
        with open(os.path.join(self.record_dir, "connection_persistence.json")) as fh:
            self.assertIsNone(json.load(fh)["connection_id"])
        open(os.path.join(self.sys_net, "pvpnksintrf0"), "w").close()
        self.assertFalse(real.protections.left_by_other_client())
        restarted = self.real_connector(kill_switch=1)
        self.assertIn("kill switch off", restarted.log)

    def test_an_ownerless_record_written_by_another_client_after_the_plugins_is_not_claimed(self):
        # The plugin's connect fails before Proton set it up, and its record naming
        # no connection is saved; another client's failed connect saves its own
        # ownerless record before the plugin resumes (in the save itself, or
        # just after it). Neither is the plugin's to claim: its clean-up and a
        # later start leave that client's kill switch on.
        from proton.vpn.connection.persistence import ConnectionPersistence
        theirs = {"connection_id": None, "server": {"server_name": "SE#9"}}

        def another_write():
            with open(os.path.join(self.record_dir, "connection_persistence.json"), "w") as fh:
                json.dump(theirs, fh)

        def identical_write():
            # Byte for byte what Proton's save writes for the same parameters, at
            # the same moment as the plugin's write (a coarse clock), before the
            # plugin reads anything back.
            path = os.path.join(self.record_dir, "connection_persistence.json")
            mine = os.stat(path)
            with open(path, "w") as fh:
                json.dump({"connection_id": None}, fh)
            os.utime(path, ns=(mine.st_atime_ns, mine.st_mtime_ns))
        for when in ("during the save", "after the save", "identical, at the same moment"):
            with self.subTest(when=when):
                record_file = os.path.join(self.record_dir, "connection_persistence.json")
                if os.path.exists(record_file):
                    os.unlink(record_file)
                real = self.real_connector()
                connection = real.Connection()
                note_owned(connection._unique_id)
                real.protections.note(connection)
                connection._unique_id = None  # Proton removed the profile
                if when == "during the save":
                    class Racing(ConnectionPersistence):
                        def save(self, params):
                            super().save(params)
                            another_write()
                    connection._connection_persistence = Racing(self.record_dir)
                elif when == "after the save":
                    real.after_add.append(another_write)
                else:
                    real.after_add.append(identical_write)
                error = real.states.Error(real.states.StateContext(
                    event=real.events.TunnelSetupFailed(real.events.EventContext(connection=connection)),
                    connection=connection))
                real.run(real.connector._update_state(error))
                open(os.path.join(self.sys_net, "pvpnksintrf0"), "w").close()
                self.assertTrue(real.protections.left_by_other_client())
                real.log.clear()
                real.run(real.connector.disconnect())
                self.assertEqual(real.log, [])
                self.assertNotIn("kill switch off", self.real_connector().log)  # after a restart
                real.after_add.clear()
                for name in os.listdir(self.sys_net):
                    os.unlink(os.path.join(self.sys_net, name))

    def test_the_plugins_ownerless_write_never_replaces_another_clients_newer_record(self):
        # The plugin's connect fails before Proton set it up. Its step's check
        # passes, then another client saves its connection before the plugin's
        # write runs (or its own failed connect's record was already there): the
        # plugin leaves that record as it is and claims nothing.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        theirs = "99999999-8888-7777-6666-555555555555"
        for when in ("between the check and the write", "an ownerless one already there"):
            with self.subTest(when=when):
                if os.path.exists(path):
                    os.unlink(path)
                real = self.real_connector()
                connection = real.Connection()
                real.protections.note(connection)
                connection._unique_id = None
                real_token = proton_client.secrets.token_hex
                landed = []

                def token(n, _real=real_token):
                    if not landed and when == "between the check and the write":
                        landed.append(True)
                        self.left_behind(theirs)
                    return _real(n)
                if when == "an ownerless one already there":
                    self.write_record(None)
                before = None
                if when == "an ownerless one already there":
                    with open(path, "rb") as fh:
                        before = fh.read()
                error = real.states.Error(real.states.StateContext(
                    event=real.events.Timeout(real.events.EventContext(connection=connection)),
                    connection=connection))
                with mock.patch.object(proton_client.secrets, "token_hex", token):
                    real.run(real.connector._update_state(error))
                with open(path, "rb") as fh:
                    after = fh.read()
                self.assertNotIn(proton_client.OWN_WRITE_KEY.encode(), after)
                if before is not None:
                    self.assertEqual(after, before)
                else:
                    self.assertEqual(json.loads(after)["connection_id"], theirs)
                self.assertFalse(real.protections._own_empty(real.protections._record()))
                open(os.path.join(self.sys_net, "pvpnksintrf0"), "w").close()
                self.assertTrue(real.protections.left_by_other_client())
                os.unlink(os.path.join(self.sys_net, "pvpnksintrf0"))
    def foreign_record(self, connection_id, later=0):
        """Another client's save, in place (as Proton's), its time moved on so it
        is told apart from the record it replaced even on a coarse clock."""
        path = self.left_behind(connection_id, device=None) or os.path.join(
            self.record_dir, "connection_persistence.json")
        if later:
            os.utime(path, (time.time() + later, time.time() + later))
        with open(path, "rb") as fh:
            return fh.read()

    def test_the_plugins_record_write_is_checked_at_the_write_itself(self):
        # Connecting from the panel over another client's leftover record (the
        # step may replace exactly that record). Another client saves its own
        # connection at the very moment of the plugin's write: just before it,
        # while the plugin's record is in place, or both, or it removes its record
        # meanwhile. The plugin's write never overwrites that client's save.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        for case in ("saved just before", "saved while the plugin's is in place",
                     "saved before and during", "removed while the plugin's is in place"):
            with self.subTest(case=case):
                if os.path.exists(path):
                    os.unlink(path)
                self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
                real = self.real_connector()
                connection = real.Connection()
                real.protections.note(connection)  # the leftover record is its baseline
                connection._unique_id = None
                calls, expected = [], {}
                real_exchange = proton_client._exchange

                def exchange(a, b):
                    calls.append(a)
                    if len(calls) == 1 and case != "saved while the plugin's is in place":
                        expected["bytes"] = self.foreign_record("bbbbbbbb-0000-0000-0000-000000000002", later=5)
                    real_exchange(a, b)
                    if len(calls) == 1 and case in ("saved while the plugin's is in place", "saved before and during"):
                        expected["bytes"] = self.foreign_record("cccccccc-0000-0000-0000-000000000003", later=9)
                    if len(calls) == 1 and case == "removed while the plugin's is in place":
                        os.unlink(path)
                error = real.states.Error(real.states.StateContext(
                    event=real.events.Timeout(real.events.EventContext(connection=connection)),
                    connection=connection))
                with mock.patch.object(proton_client, "_exchange", exchange):
                    real.run(real.connector._update_state(error))
                if case == "removed while the plugin's is in place":
                    self.assertFalse(os.path.exists(path))
                else:
                    with open(path, "rb") as fh:
                        self.assertEqual(fh.read(), expected["bytes"])
                    self.assertFalse(real.protections._own_empty(real.protections._record()))
                self.assertEqual([n for n in os.listdir(self.record_dir) if n.endswith(".tmp")], [])

    def test_the_plugins_record_write_replaces_the_record_its_step_may_replace(self):
        # The same connect from the panel, nobody else writing: the plugin's
        # connection takes the record over, and its later rewrite replaces its own.
        path = os.path.join(self.record_dir, "connection_persistence.json")
        self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
        real = self.real_connector()
        connection = real.Connection()
        connection._unique_id = "dddddddd-0000-0000-0000-000000000004"
        real.protections.note(connection)
        for _ in range(2):
            error = real.states.Error(real.states.StateContext(
                event=real.events.Timeout(real.events.EventContext(connection=connection)),
                connection=connection))
            real.run(real.connector._update_state(error))
            with open(path) as fh:
                self.assertEqual(json.load(fh)["connection_id"], "dddddddd-0000-0000-0000-000000000004")
        self.assertEqual([n for n in os.listdir(self.record_dir) if n.endswith(".tmp")], [])

    def test_the_plugins_record_removal_is_checked_on_the_record_it_takes_out(self):
        # The plugin's own disconnect: another client saves its connection just as
        # the plugin removes the record, either just before the removal or while
        # the record is taken out. That client's record stays.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        for case in ("saved just before", "saved while it is taken out", "nobody else"):
            with self.subTest(case=case):
                real = self.real_connector(on_record=True, owned=True)
                expected = {}
                real_side, real_read = proton_client._side_path, proton_client._read_record_file

                def side(p):
                    if case == "saved just before" and not expected:
                        expected["bytes"] = self.foreign_record("bbbbbbbb-0000-0000-0000-000000000002", later=5)
                    return real_side(p)

                def read(p):
                    if case == "saved while it is taken out" and p != path and not expected:
                        expected["bytes"] = self.foreign_record("cccccccc-0000-0000-0000-000000000003", later=9)
                    return real_read(p)
                with mock.patch.object(proton_client, "_side_path", side), \
                        mock.patch.object(proton_client, "_read_record_file", read):
                    real.disconnected_elsewhere()  # Proton's tear-down of the plugin's connection
                if case == "nobody else":
                    self.assertFalse(os.path.exists(path))
                else:
                    with open(path, "rb") as fh:
                        self.assertEqual(fh.read(), expected["bytes"])
                self.assertEqual([n for n in os.listdir(self.record_dir) if n.endswith(".tmp")], [])
                if os.path.exists(path):
                    os.unlink(path)

    def test_record_writes_and_removals_never_lose_another_clients_record(self):
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: [n for n in os.listdir(self.record_dir) if n.endswith(".tmp")]
        theirs = self.foreign_record("bbbbbbbb-0000-0000-0000-000000000002")
        yes, no = (lambda d, m: True), (lambda d, m: False)

        def broken(d, m):
            raise RuntimeError("cannot tell")
        # No record: put in place complete, in one step (a hard link without renameat2).
        os.unlink(path)
        with mock.patch.object(proton_client, "_renameat2", side_effect=OSError(38, "ENOSYS")):
            self.assertTrue(proton_client._swap_in_record(path, b'{"connection_id": "x"}', no))
            # Over a record, without renameat2: left as it is.
            self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', yes))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b'{"connection_id": "x"}')
        # A check that fails: the record goes back.
        self.foreign_record("bbbbbbbb-0000-0000-0000-000000000002")
        self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', broken))
        self.assertFalse(proton_client._take_out_record(path, broken))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), theirs)
        self.assertEqual(leftovers(), [])
        # Its file mode is kept, as Proton's in-place write keeps it.
        os.chmod(path, 0o640)
        self.assertTrue(proton_client._swap_in_record(path, b'{"w": "mine"}', yes))
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o640)
        # A symlink at the record's path is left alone.
        os.unlink(path)
        os.symlink(os.path.join(self.record_dir, "elsewhere.json"), path)
        self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', yes))
        self.assertTrue(os.path.islink(path))
        os.unlink(path)
        self.assertEqual(leftovers(), [])
        # Putting it back fails after the swap: the other record is kept aside,
        # never deleted, and goes back at the next start once nobody uses it.
        self.foreign_record("bbbbbbbb-0000-0000-0000-000000000002")
        real_exchange, calls = proton_client._exchange, []

        def exchange(a, b):
            calls.append(a)
            if len(calls) == 2:
                raise OSError(5, "EIO")
            real_exchange(a, b)
        with mock.patch.object(proton_client, "_exchange", exchange):
            with self.assertRaises(OSError):
                proton_client._swap_in_record(path, b'{"w": "mine"}', no)
        kept = leftovers()
        self.assertEqual(len(kept), 1)
        with open(os.path.join(self.record_dir, kept[0]), "rb") as fh:
            self.assertEqual(fh.read(), theirs)

    def dead_pid(self):
        pid = 4000000
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return pid
            except OSError:
                pass
            pid += 1

    def stopped_midway(self, path, step):
        """The plugin process stops in the middle of a record write or removal
        (between its swap and its check); what it left is renamed as a process
        that has gone would have left it."""
        def stop(data, mtime):
            raise KeyboardInterrupt  # not caught: the process stops here
        with self.assertRaises(KeyboardInterrupt):
            step(path, stop)
        dead = self.dead_pid()
        left = [n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal"))]
        self.assertEqual(len(left), 2)
        for name in left:
            parts = name.split(".")
            parts[-3] = str(dead)
            os.rename(os.path.join(self.record_dir, name), os.path.join(self.record_dir, ".".join(parts)))

    def test_a_record_write_stopped_midway_is_undone_at_the_next_start(self):
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: [n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal"))]
        swap = lambda p, check: proton_client._swap_in_record(p, b'{"connection_id": "mine"}', check)
        for case in ("untouched", "written by another client since", "decided before it stopped"):
            with self.subTest(case=case):
                theirs = self.foreign_record("bbbbbbbb-0000-0000-0000-000000000002")
                if case == "decided before it stopped":
                    from unittest import mock
                    with mock.patch.object(proton_client, "_done_with", side_effect=KeyboardInterrupt):
                        self.stopped_midway(path, lambda p, check: swap(p, lambda d, m: True))
                else:
                    self.stopped_midway(path, swap)
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), b'{"connection_id": "mine"}')  # the staged record in place
                if case == "written by another client since":
                    newest = self.foreign_record("cccccccc-0000-0000-0000-000000000003", later=9)
                proton_client._recover_side_records(path)
                with open(path, "rb") as fh:
                    found = fh.read()
                if case == "untouched":
                    self.assertEqual(found, theirs)  # the record it displaced is back
                elif case == "written by another client since":
                    self.assertEqual(found, newest)
                else:
                    self.assertEqual(found, b'{"connection_id": "mine"}')
                self.assertEqual(leftovers(), [])

    def test_a_record_removal_stopped_midway_is_undone_at_the_next_start(self):
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: [n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal"))]
        theirs = self.foreign_record("bbbbbbbb-0000-0000-0000-000000000002")
        self.stopped_midway(path, proton_client._take_out_record)
        self.assertFalse(os.path.exists(path))
        proton_client._recover_side_records(path)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), theirs)
        self.assertEqual(leftovers(), [])
        # Taken out, and a record written since: that one is newer, and stays.
        self.stopped_midway(path, proton_client._take_out_record)
        newest = self.foreign_record("cccccccc-0000-0000-0000-000000000003", later=9)
        proton_client._recover_side_records(path)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), newest)
        self.assertEqual(leftovers(), [])

    def test_a_write_into_the_plugins_record_is_never_put_back_over_a_newer_one(self):
        # Another client writes into the plugin's record while it is in place; the
        # plugin swaps the displaced record back and stops before putting that
        # write in place. Before the next start, a client writes again: that
        # write is the newest, and stays. With none since, the earlier write goes in.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: [n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal"))]
        queued = self.writes_land_after_the_check(path)
        for case in ("written again since", "nothing since"):
            with self.subTest(case=case):
                self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
                written = {}

                def not_mine(data, mtime):
                    queued.append(lambda: written.update(
                        n=self.foreign_record("bbbbbbbb-0000-0000-0000-000000000002", later=5)))
                    return False
                with mock.patch.object(proton_client, "_put_newer_back", side_effect=KeyboardInterrupt):
                    self.stopped_midway(path, lambda p, check: proton_client._swap_in_record(p, b'{"w": "mine"}', not_mine))
                if case == "written again since":
                    newest = self.foreign_record("cccccccc-0000-0000-0000-000000000003", later=9)
                proton_client._recover_side_records(path)
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), newest if case == "written again since" else written["n"])
                self.assertEqual(leftovers(), [])

    def test_a_record_removed_since_the_plugin_stopped_stays_removed(self):
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: [n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal"))]
        self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
        swap = lambda p, check: proton_client._swap_in_record(p, b'{"w": "mine"}', check)
        self.stopped_midway(path, swap)
        os.unlink(path)  # removed by a client meanwhile
        proton_client._recover_side_records(path)
        self.assertFalse(os.path.exists(path))
        self.assertEqual(leftovers(), [])
        # The plugin's own record, taken out by its own clean-up, never comes back.
        note_owned("eeeeeeee-0000-0000-0000-000000000005")
        self.write_record("eeeeeeee-0000-0000-0000-000000000005")
        self.stopped_midway(path, proton_client._take_out_record)
        proton_client._recover_side_records(path)
        self.assertFalse(os.path.exists(path))
        self.assertEqual(leftovers(), [])

    def test_an_identical_rewrite_or_a_touch_of_the_plugins_record_is_no_newer_record(self):
        # The plugin's bytes written again, or only its timestamp changed (the two
        # cannot be told apart): no newer record. What is at the path is never
        # moved and the displaced record is never deleted; a write of other bytes
        # supersedes it.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))

        def rewrite():
            with open(path, "wb") as fh:  # the same bytes, written again by a client
                fh.write(b'{"w": "mine"}')
            os.utime(path, (time.time() + 9, time.time() + 9))

        def touch():
            os.utime(path, (time.time() + 9, time.time() + 9))
        for name, change in (("rewrite", rewrite), ("touch", touch)):
            for when in ("live, before the look", "live, after the look", "at the next start"):
                with self.subTest(change=name, when=when):
                    for left in leftovers():
                        os.unlink(os.path.join(self.record_dir, left))
                    if os.path.lexists(path):
                        os.unlink(path)
                    theirs = self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
                    if when.startswith("live"):
                        queued = self.writes_land_after_the_check(path)

                        def not_mine(data, mtime):
                            if when.endswith("after the look"):
                                queued.append(change)
                            else:
                                change()
                            return False
                        try:
                            self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine))
                        finally:
                            mock.patch.stopall()
                        dead = self.dead_pid()
                        for left in leftovers():
                            parts = left.split(".")
                            parts[-3] = str(dead)
                            os.rename(os.path.join(self.record_dir, left),
                                      os.path.join(self.record_dir, ".".join(parts)))
                    else:
                        self.stopped_midway(path, lambda p, check: proton_client._swap_in_record(
                            p, b'{"w": "mine"}', check))
                        change()
                    with mock.patch.object(proton_client, "_exchange", side_effect=AssertionError("moved")):
                        proton_client._recover_side_records(path)
                    with open(path, "rb") as fh:
                        self.assertEqual(fh.read(), b'{"w": "mine"}')
                    kept = [n for n in leftovers() if n.endswith(".tmp")]
                    self.assertEqual(len(kept), 1)
                    with open(os.path.join(self.record_dir, kept[0]), "rb") as fh:
                        self.assertEqual(fh.read(), theirs)
                    with open(path, "wb") as fh:
                        fh.write(b'{"w": "written"}')
                    proton_client._recover_side_records(path)
                    self.assertEqual(leftovers(), [])

    def writes_land_after_the_check(self, path):
        """Writes a step's check queues land just after the plugin's look at the
        path, before it swaps the displaced record back (while the plugin's
        record is still in place)."""
        from unittest import mock
        real, queued = proton_client._same_file, []

        def same(p, identity, reader=None):
            found = real(p, identity, reader)
            if p == path and reader is not None and found is True and queued:
                queued.pop(0)()
            return found
        patcher = mock.patch.object(proton_client, "_same_file", same)
        patcher.start()
        self.addCleanup(patcher.stop)
        return queued

    def acl(self, *entries):
        import struct
        return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *e) for e in entries)

    def test_a_replaced_record_keeps_exactly_its_access(self):
        # The record has its own access ACL and attributes, and the directory has
        # default ACL entries the record never had: the plugin's record carries
        # the record's access exactly, or the record is left in place.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        undefined = 0xFFFFFFFF
        named = self.acl((1, 6, undefined), (2, 6, 12345), (4, 4, undefined), (0x10, 6, undefined),
                         (0x20, 0, undefined))
        default = self.acl((1, 6, undefined), (2, 7, 54321), (4, 4, undefined), (0x10, 7, undefined),
                           (0x20, 4, undefined))
        yes = lambda d, m: True
        self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
        try:
            os.setxattr(path, "user.origin", b"proton")
            os.setxattr(path, "system.posix_acl_access", named)
            os.setxattr(self.record_dir, "system.posix_acl_default", default)
        except OSError:
            self.skipTest("no ACLs or extended attributes here")
        before = proton_client._access_metadata(path)
        self.assertTrue(proton_client._swap_in_record(path, b'{"w": "mine"}', yes))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b'{"w": "mine"}')
        self.assertEqual(proton_client._access_metadata(path), before)
        # No access ACL on the record: none from the directory's defaults either.
        os.removexattr(path, "system.posix_acl_access")
        os.chmod(path, 0o640)
        before = proton_client._access_metadata(path)
        self.assertTrue(proton_client._swap_in_record(path, b'{"w": "mine again"}', yes))
        self.assertEqual(proton_client._access_metadata(path), before)
        self.assertNotIn("system.posix_acl_access", os.listxattr(path))
        # Access that cannot be carried over: the record is left in place.
        with mock.patch.object(proton_client.os, "setxattr", side_effect=PermissionError(1, "EPERM")):
            self.assertFalse(proton_client._swap_in_record(path, b'{"w": "other"}', yes))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b'{"w": "mine again"}')
        # Its access changed between the copy and the swap: the swap is undone.
        real_exchange, calls = proton_client._exchange, []

        def exchange(a, b):
            calls.append(a)
            if len(calls) == 1:
                os.chmod(path, 0o600)
            real_exchange(a, b)
        with mock.patch.object(proton_client, "_exchange", exchange):
            self.assertFalse(proton_client._swap_in_record(path, b'{"w": "other"}', yes))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b'{"w": "mine again"}')
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        os.removexattr(self.record_dir, "system.posix_acl_default")
        self.assertEqual([n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal"))], [])

    def test_the_record_never_sits_at_the_path_with_access_it_did_not_have(self):
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        yes = lambda d, m: True

        def fresh(mode):
            if os.path.lexists(path):
                os.unlink(path)
            self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
            os.chmod(path, mode)

        def content():
            with open(path, "rb") as fh:
                return fh.read()
        real_copy = proton_client._copy_access_metadata
        # A symlink put at the path before the access is copied: nothing of its
        # (mode 0777) is carried over, and the symlink is left as it is.
        fresh(0o600)
        target = os.path.join(self.tmp.name, "elsewhere.json")

        def to_symlink(source, fd):
            os.replace(path, target)
            os.symlink(target, path)
            return real_copy(source, fd)
        with mock.patch.object(proton_client, "_copy_access_metadata", to_symlink), \
                mock.patch.object(proton_client, "_exchange", side_effect=AssertionError("swapped in")):
            self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', yes))
        self.assertTrue(os.path.islink(path))
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
        os.unlink(path)
        # The staged record is open to no one else before it carries the
        # record's access, even under a directory default ACL that grants more.
        undefined = 0xFFFFFFFF
        default = self.acl((1, 6, undefined), (2, 6, 54321), (4, 4, undefined), (0x10, 6, undefined),
                           (0x20, 4, undefined))
        fresh(0o600)
        try:
            os.setxattr(self.record_dir, "system.posix_acl_default", default)
        except OSError:
            self.skipTest("no ACLs here")
        seen = []

        def look(source, fd):
            seen.append(stat.S_IMODE(os.fstat(fd).st_mode))
            return real_copy(source, fd)
        with mock.patch.object(proton_client, "_copy_access_metadata", look):
            self.assertTrue(proton_client._swap_in_record(path, b'{"w": "mine"}', yes))
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0] & 0o077, 0)
        os.removexattr(self.record_dir, "system.posix_acl_default")
        # No record at the look, one (mode 0600) written just before the move: the
        # plugin's record is staged again with that record's access.
        os.unlink(path)
        real_put_back = proton_client._put_back

        def appears(side, dest):
            if not os.path.lexists(dest):
                fresh(0o600)
            return real_put_back(side, dest)
        with mock.patch.object(proton_client, "_put_back", appears):
            self.assertTrue(proton_client._swap_in_record(path, b'{"w": "mine"}', yes))
        self.assertEqual(content(), b'{"w": "mine"}')
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual([n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal"))], [])

    def test_a_newer_record_put_back_keeps_its_own_access_and_is_never_lost(self):
        # While the plugin's record is in place, another client writes a newer
        # record (into it, or a whole file of its own). Putting it back, live or at
        # the next start, never changes its owner, group, attributes or mode, and
        # it is kept aside (with its journal) until it is known to be back.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        real_exchange = proton_client._exchange
        queued = self.writes_land_after_the_check(path)

        def fresh():
            if os.path.lexists(path):
                os.unlink(path)
            self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
            os.chmod(path, 0o640)

        def theirs_in_place():  # Proton's own write, into the file at the path
            with open(path, "w") as fh:
                fh.write('{"w": "newer"}')
            os.chmod(path, 0o604)

        def theirs_whole():  # a whole file of another client's, moved in
            new = os.path.join(self.record_dir, "elsewhere")
            with open(new, "w") as fh:
                fh.write('{"w": "newer"}')
            os.chmod(new, 0o604)
            os.setxattr(new, "user.who", b"them")
            os.replace(new, path)

        def failing_at(n):
            calls = []

            def exchange(a, b):
                calls.append(a)
                if len(calls) == n:
                    raise OSError(errno.EIO, "EIO")
                real_exchange(a, b)
            return exchange

        def as_gone():  # what a process that has gone would have left
            dead = self.dead_pid()
            for name in leftovers():
                parts = name.split(".")
                parts[-3] = str(dead)
                os.rename(os.path.join(self.record_dir, name), os.path.join(self.record_dir, ".".join(parts)))

        def kept_intact(xattr):
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), b'{"w": "newer"}')
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o604)
            if xattr:
                self.assertEqual(os.getxattr(path, "user.who"), b"them")
            self.assertEqual(leftovers(), [])

        for write, xattr in ((theirs_in_place, False), (theirs_whole, True)):
            with self.subTest(write=write.__name__):
                def not_mine(data, mtime):
                    queued.append(write)
                    return False

                def during_the_check(data, mtime):
                    write()
                    return False
                # Live, written during the check: never moved at all.
                fresh()
                with mock.patch.object(proton_client, "_exchange", failing_at(2)):
                    self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', during_the_check))
                kept_intact(xattr)
                # Live, written just before the swap back.
                fresh()
                self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine))
                kept_intact(xattr)
                # Live, and putting it back fails: kept aside, back at the next start.
                fresh()
                with mock.patch.object(proton_client, "_exchange", failing_at(3)):
                    self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine))
                self.assertEqual(len(leftovers()), 2)
                as_gone()
                proton_client._recover_side_records(path)
                kept_intact(xattr)
                # Stopped before the check; written meanwhile: the next start leaves
                # it where it is, never moving it.
                fresh()
                self.stopped_midway(path, lambda p, m: proton_client._swap_in_record(p, b'{"w": "mine"}', m))
                write()
                with mock.patch.object(proton_client, "_exchange", side_effect=AssertionError("moved")):
                    proton_client._recover_side_records(path)
                kept_intact(xattr)
                # Stopped after the swap back; the next start puts it back, and if
                # that fails, the one after.
                for fail in (False, True):
                    fresh()
                    with mock.patch.object(proton_client, "_keep_newer", side_effect=KeyboardInterrupt):
                        with self.assertRaises(KeyboardInterrupt):
                            proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine)
                    as_gone()
                    if fail:
                        with mock.patch.object(proton_client, "_exchange", failing_at(1)):
                            proton_client._recover_side_records(path)
                        self.assertEqual(len(leftovers()), 2)
                    proton_client._recover_side_records(path)
                    kept_intact(xattr)
        self.assertEqual([n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal"))], [])

    def test_a_newer_record_stays_aside_until_it_is_known_to_be_back(self):
        # Writes land at the path in the middle of putting a newer record back, so
        # which record is newest cannot be told: the newer one is kept aside with
        # its journal, at every start, never deleted. Stopped right after it went
        # back, the next start only drops the displaced record.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        real_exchange = proton_client._exchange

        def fresh():
            if os.path.lexists(path):
                os.unlink(path)
            for name in leftovers():
                os.unlink(os.path.join(self.record_dir, name))
            self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")

        def write(text):
            with open(path, "w") as fh:
                fh.write(text)

        def racing(first):
            calls = []

            def exchange(a, b):
                calls.append(a)
                if len(calls) == first:
                    write('{"x": 1}')  # into the displaced record, back at the path
                elif len(calls) == first + 1:
                    write('{"n2": 1}')  # into the newer record, just put back
                real_exchange(a, b)
            return exchange

        def as_gone():
            dead = self.dead_pid()
            for name in leftovers():
                parts = name.split(".")
                parts[-3] = str(dead)
                os.rename(os.path.join(self.record_dir, name), os.path.join(self.record_dir, ".".join(parts)))

        def kept_aside():
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), b'{"x": 1}')
            self.assertEqual(len(leftovers()), 2)
            side = [n for n in leftovers() if n.endswith(".tmp")][0]
            with open(os.path.join(self.record_dir, side), "rb") as fh:
                self.assertEqual(fh.read(), b'{"n2": 1}')

        queued = self.writes_land_after_the_check(path)

        def not_mine(data, mtime):
            queued.append(lambda: write('{"w": "newer"}'))
            return False
        # Live.
        fresh()
        with mock.patch.object(proton_client, "_exchange", racing(3)):
            self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine))
        kept_aside()
        as_gone()
        proton_client._recover_side_records(path)
        kept_aside()
        os.unlink(path)  # and the record removed: still kept
        proton_client._recover_side_records(path)
        self.assertEqual(len(leftovers()), 2)
        # At the next start, from the record swapped out before the check: what
        # was written at the path meanwhile is never moved.
        fresh()
        self.stopped_midway(path, lambda p, m: proton_client._swap_in_record(p, b'{"w": "mine"}', m))
        write('{"w": "newer"}')
        with mock.patch.object(proton_client, "_exchange", side_effect=AssertionError("moved")):
            proton_client._recover_side_records(path)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b'{"w": "newer"}')
        self.assertEqual(leftovers(), [])
        # At the next start, from the staged record written into and swapped back.
        fresh()
        with mock.patch.object(proton_client, "_keep_newer", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine)
        as_gone()
        with mock.patch.object(proton_client, "_exchange", racing(1)):
            proton_client._recover_side_records(path)
        kept_aside()
        # Stopped right after the newer record went back: only the displaced
        # record is dropped.
        fresh()
        calls = []

        def stop_after_third(a, b):
            real_exchange(a, b)
            calls.append(a)
            if len(calls) == 3:
                raise KeyboardInterrupt
        with mock.patch.object(proton_client, "_exchange", stop_after_third):
            with self.assertRaises(KeyboardInterrupt):
                proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine)
        as_gone()
        proton_client._recover_side_records(path)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b'{"w": "newer"}')
        self.assertEqual(leftovers(), [])
        # The same, and written again at the path before the next start: that
        # write stays, and the displaced record is dropped.
        fresh()
        del calls[:]
        with mock.patch.object(proton_client, "_exchange", stop_after_third):
            with self.assertRaises(KeyboardInterrupt):
                proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine)
        as_gone()
        write('{"w": "newest"}')
        proton_client._recover_side_records(path)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b'{"w": "newest"}')
        self.assertEqual(leftovers(), [])
        # The same, and replaced whole at the path before the next start: that
        # record stays, and the displaced record is dropped.
        fresh()
        del calls[:]
        with mock.patch.object(proton_client, "_exchange", stop_after_third):
            with self.assertRaises(KeyboardInterrupt):
                proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine)
        as_gone()
        elsewhere = os.path.join(self.record_dir, "elsewhere")
        with open(elsewhere, "w") as fh:
            fh.write('{"w": "newest"}')
        os.replace(elsewhere, path)
        proton_client._recover_side_records(path)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b'{"w": "newest"}')
        self.assertEqual(leftovers(), [])
        # Stopped before swapping the displaced record back, and the record then
        # removed: it stays removed.
        fresh()
        del calls[:]

        def stop_before_second(a, b):
            calls.append(a)
            if len(calls) == 2:
                raise KeyboardInterrupt
            real_exchange(a, b)
        with mock.patch.object(proton_client, "_exchange", stop_before_second):
            with self.assertRaises(KeyboardInterrupt):
                proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine)
        as_gone()
        os.unlink(path)
        proton_client._recover_side_records(path)
        self.assertFalse(os.path.lexists(path))
        self.assertEqual(leftovers(), [])

    def test_the_next_start_tells_the_set_aside_record_by_its_journal(self):
        # Whatever a stop (of the plugin, or of the next start itself) leaves, the
        # newer record another client wrote is the one at the path afterwards.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        real_keep = proton_client._keep_newer
        queued = self.writes_land_after_the_check(path)

        def fresh(size=0):
            if os.path.lexists(path):
                os.unlink(path)
            self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
            if size:
                with open(path, "ab") as fh:
                    fh.write(b" " * size)

        def in_place():
            with open(path, "w") as fh:
                fh.write('{"w": "newer"}')

        def whole():
            new = os.path.join(self.record_dir, "elsewhere")
            with open(new, "w") as fh:
                fh.write('{"w": "newer"}')
            os.replace(new, path)

        def as_gone():
            dead = self.dead_pid()
            for name in leftovers():
                parts = name.split(".")
                parts[-3] = str(dead)
                os.rename(os.path.join(self.record_dir, name), os.path.join(self.record_dir, ".".join(parts)))

        def newer_kept():
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), b'{"w": "newer"}')
            self.assertEqual(leftovers(), [])

        def stopping_recovery():
            with mock.patch.object(proton_client, "_keep_newer", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    proton_client._recover_side_records(path)
            proton_client._recover_side_records(path)

        for write in (in_place, whole):
            with self.subTest(write=write.__name__):
                def not_mine(data, mtime):
                    queued.append(write)
                    return False
                # Stopped after swapping the displaced record back, before putting
                # the newer one in: a whole file of another client's is not taken
                # for the displaced record.
                fresh()
                with mock.patch.object(proton_client, "_keep_newer", side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine)
                as_gone()
                proton_client._recover_side_records(path)
                newer_kept()
                # And the next start stopped too, then run again.
                fresh()
                with mock.patch.object(proton_client, "_keep_newer", side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine)
                as_gone()
                stopping_recovery()
                newer_kept()
                # Stopped before its check; written meanwhile: the next start leaves
                # it in place.
                fresh()
                self.stopped_midway(path, lambda p, m: proton_client._swap_in_record(p, b'{"w": "mine"}', m))
                write()
                with mock.patch.object(proton_client, "_exchange", side_effect=AssertionError("moved")):
                    proton_client._recover_side_records(path)
                newer_kept()
                # A displaced record too large to read as a record.
                fresh(size=proton_client.RECORD_MAX_BYTES + 10)
                real_exchange, calls = proton_client._exchange, []

                def written_before_swap_back(a, b):
                    calls.append(a)
                    if len(calls) == 2:
                        write()
                    real_exchange(a, b)
                with mock.patch.object(proton_client, "_exchange", written_before_swap_back):
                    self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine))
                newer_kept()
                # The newer record's identity could not be taken at first: taken
                # again at the next start.
                fresh()
                real_identity = proton_client._file_identity
                blind = {"on": False}

                def keep(*args):
                    blind["on"] = True
                    try:
                        return real_keep(*args)
                    finally:
                        blind["on"] = False
                with mock.patch.object(proton_client, "_keep_newer", keep), \
                        mock.patch.object(proton_client, "_file_identity",
                                          lambda p, *a: None if blind["on"] else real_identity(p, *a)):
                    self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine))
                self.assertEqual(len(leftovers()), 2)
                as_gone()
                proton_client._recover_side_records(path)
                newer_kept()

    def test_a_record_that_cannot_be_told_apart_is_never_moved_or_dropped(self):
        # A read that fails (for a moment, or a record its owner made write-only)
        # means "cannot tell", never "changed": nothing is swapped or deleted on
        # it, and the next start finishes the job.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        real_exchange, real_identity = proton_client._exchange, proton_client._file_identity
        state = {"calls": 0, "blind_after": None, "stop_after": None, "before": {}}

        def exchange(a, b):
            state["calls"] += 1
            if state["calls"] in state["before"]:
                state["before"][state["calls"]]()
            real_exchange(a, b)
            if state["calls"] == state["blind_after"]:
                state["blind"] = True
            if state["calls"] == state["stop_after"]:
                raise KeyboardInterrupt

        def identity(p, *a):
            if state.pop("blind", False):
                return None  # this one read fails
            return real_identity(p, *a)

        def arm(blind_after=None, stop_after=None, before=None):
            state.update(calls=0, blind_after=blind_after, stop_after=stop_after, before=before or {})
            state.pop("blind", None)

        def fresh():
            if os.path.lexists(path):
                os.unlink(path)
            self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
            with open(path, "rb") as fh:
                return fh.read()

        def content():
            with open(path, "rb") as fh:
                return fh.read()

        def as_gone():
            dead = self.dead_pid()
            for name in leftovers():
                parts = name.split(".")
                parts[-3] = str(dead)
                os.rename(os.path.join(self.record_dir, name), os.path.join(self.record_dir, ".".join(parts)))

        def in_place():
            with open(path, "w") as fh:
                fh.write('{"w": "newer"}')

        queued = self.writes_land_after_the_check(path)

        def not_mine(data, mtime):
            queued.append(in_place)
            return False
        no = lambda d, m: False
        yes = lambda d, m: True
        with mock.patch.object(proton_client, "_exchange", exchange), \
                mock.patch.object(proton_client, "_file_identity", identity):
            # The plugin's own record, swapped back, cannot be read for a moment:
            # kept aside, not taken for a newer write; the other record stays.
            theirs = fresh()
            arm(blind_after=2)
            self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', no))
            self.assertEqual(content(), theirs)
            self.assertEqual(len(leftovers()), 2)
            as_gone()
            arm()
            state["blind"] = True  # and at the next start, for a moment, again
            proton_client._recover_side_records(path)
            self.assertEqual(content(), theirs)
            self.assertEqual(len(leftovers()), 2)
            proton_client._recover_side_records(path)
            self.assertEqual(content(), theirs)
            self.assertEqual(leftovers(), [])
            # Stopped before the check, written meanwhile; at the next start the
            # displaced record cannot be read at first: read again before the
            # newer write is put in.
            fresh()
            arm()
            self.stopped_midway(path, lambda p, m: proton_client._swap_in_record(p, b'{"w": "mine"}', m))
            in_place()
            state["blind"] = True
            proton_client._recover_side_records(path)
            self.assertEqual(content(), b'{"w": "newer"}')
            self.assertEqual(leftovers(), [])
            # The displaced record cannot be read just after the newer write went
            # in: the newer one stays in place, the other is kept aside.
            fresh()
            arm(blind_after=3)
            self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine))
            self.assertEqual(content(), b'{"w": "newer"}')
            self.assertEqual(len(leftovers()), 2)
            as_gone()
            arm()
            proton_client._recover_side_records(path)
            self.assertEqual(content(), b'{"w": "newer"}')
            self.assertEqual(leftovers(), [])
            # A whole file put at the path after the swap back; the plugin stops
            # after putting it back in place: the next start tells it is newer
            # still and leaves it, without moving anything.
            fresh()

            def whole():
                new = os.path.join(self.record_dir, "elsewhere")
                with open(new, "w") as fh:
                    fh.write('{"w": "newest"}')
                os.replace(new, path)
            arm(stop_after=4, before={3: whole})
            with self.assertRaises(KeyboardInterrupt):
                proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine)
            as_gone()
            arm(stop_after=0)
            proton_client._recover_side_records(path)
            self.assertEqual(state["calls"], 0)
            self.assertEqual(content(), b'{"w": "newest"}')
            self.assertEqual(leftovers(), [])
        # A record its owner made write-only: live, the plugin's never stays in
        # its place; stopped right after the swap, what is at the path cannot be
        # read to be told apart, so it is left there and the other kept aside.
        theirs = fresh()
        os.chmod(path, 0o200)
        try:
            open(path, "rb").close()
            readable = True
        except PermissionError:
            readable = False
        if readable:
            os.chmod(path, 0o600)
            self.skipTest("running with the power to read any file")
        self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', yes))
        self.assertEqual(leftovers(), [])
        with mock.patch.object(proton_client, "_exchange", exchange):
            arm(stop_after=1)
            with self.assertRaises(KeyboardInterrupt):
                proton_client._swap_in_record(path, b'{"w": "mine"}', yes)
        as_gone()
        with mock.patch.object(proton_client, "_exchange", side_effect=AssertionError("moved")):
            proton_client._recover_side_records(path)
        self.assertEqual(len(leftovers()), 2)
        side = [n for n in leftovers() if n.endswith(".tmp")][0]
        os.chmod(os.path.join(self.record_dir, side), 0o600)
        with open(os.path.join(self.record_dir, side), "rb") as fh:
            self.assertEqual(fh.read(), theirs)

    def test_an_access_edit_of_the_plugins_record_counts_as_another_write(self):
        # Another client changes only the access of the plugin's record (its mode,
        # an attribute, an ACL), not a byte of it, live (before or after the
        # plugin's look at it) or before the next start: the edited record stays
        # in place exactly as edited, never swapped out as untouched, and the
        # record it displaced, the last bytes a client wrote, stays aside: never
        # deleted until the path is written again. Meanwhile the plugin writes
        # nothing over it.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        undefined = 0xFFFFFFFF
        named = self.acl((1, 6, undefined), (2, 6, 12345), (4, 6, undefined), (0x10, 6, undefined),
                         (0x20, 0, undefined))

        def by_mode():
            os.chmod(path, 0o640)

        def by_attribute():
            os.setxattr(path, "user.edited", b"yes")

        def by_acl():
            os.setxattr(path, "system.posix_acl_access", named)
        for name, edit in (("mode", by_mode), ("attribute", by_attribute), ("acl", by_acl)):
            for when in ("live, before the look", "live, after the look", "at the next start"):
                with self.subTest(edit=name, when=when):
                    for left in leftovers():
                        os.unlink(os.path.join(self.record_dir, left))
                    if os.path.lexists(path):
                        os.unlink(path)
                    theirs = self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
                    os.chmod(path, 0o644)
                    try:
                        os.setxattr(path, "user.probe", b"1")
                        os.removexattr(path, "user.probe")
                    except OSError:
                        self.skipTest("no extended attributes here")
                    original = proton_client._access_metadata(path)
                    if when.startswith("live"):
                        queued = self.writes_land_after_the_check(path)

                        def not_mine(data, mtime):
                            if when.endswith("after the look"):
                                queued.append(edit)
                            else:
                                edit()
                            return False
                        try:
                            self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine))
                        except OSError:
                            self.skipTest("no ACLs here")
                        finally:
                            mock.patch.stopall()
                    else:
                        self.stopped_midway(path, lambda p, m: proton_client._swap_in_record(p, b'{"w": "mine"}', m))
                        try:
                            edit()
                        except OSError:
                            self.skipTest("no ACLs here")
                        with mock.patch.object(proton_client, "_exchange", side_effect=AssertionError("moved")):
                            proton_client._recover_side_records(path)
                    with open(path, "rb") as fh:
                        self.assertEqual(fh.read(), b'{"w": "mine"}')
                    edited = proton_client._access_metadata(path)
                    self.assertNotEqual(edited, original)  # the edit, as it was made
                    kept = [n for n in leftovers() if n.endswith(".tmp")]
                    self.assertEqual(len(kept), 1)
                    with open(os.path.join(self.record_dir, kept[0]), "rb") as fh:
                        self.assertEqual(fh.read(), theirs)
                    # Not deleted at the next start either; and the plugin's next
                    # write leaves the record as it is.
                    dead = self.dead_pid()
                    for left in leftovers():
                        parts = left.split(".")
                        parts[-3] = str(dead)
                        os.rename(os.path.join(self.record_dir, left),
                                  os.path.join(self.record_dir, ".".join(parts)))
                    proton_client._recover_side_records(path)
                    self.assertEqual(len(leftovers()), 2)
                    self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine again"}', lambda d, m: True))
                    self.assertFalse(proton_client._take_out_record(path, lambda d, m: True))
                    with open(path, "rb") as fh:
                        self.assertEqual(fh.read(), b'{"w": "mine"}')
                    self.assertEqual(proton_client._access_metadata(path), edited)
                    # Once a client writes the record, the displaced one is done with.
                    with open(path, "wb") as fh:
                        fh.write(b'{"w": "written"}')
                    proton_client._recover_side_records(path)
                    self.assertEqual(leftovers(), [])

    def test_an_unreadable_newer_record_is_left_in_place_at_the_next_start(self):
        # Written at the path after the plugin stopped, then made write-only by
        # its owner: it cannot be told apart, so it stays the active record; the
        # displaced one is kept aside, never put over it.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        for how in ("in place", "as a whole file"):
            with self.subTest(how=how):
                for name in leftovers():
                    os.unlink(os.path.join(self.record_dir, name))
                if os.path.lexists(path):
                    os.chmod(path, 0o600)
                    os.unlink(path)
                theirs = self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
                self.stopped_midway(path, lambda p, m: proton_client._swap_in_record(p, b'{"w": "mine"}', m))
                if how == "in place":
                    with open(path, "wb") as fh:
                        fh.write(b'{"w": "newer"}')
                else:
                    new = os.path.join(self.record_dir, "elsewhere")
                    with open(new, "wb") as fh:
                        fh.write(b'{"w": "newer"}')
                    os.replace(new, path)
                os.chmod(path, 0o200)
                try:
                    open(path, "rb").close()
                    os.chmod(path, 0o600)
                    self.skipTest("running with the power to read any file")
                except PermissionError:
                    pass
                for _ in range(2):  # and again at the start after
                    with mock.patch.object(proton_client, "_exchange", side_effect=AssertionError("moved")):
                        proton_client._recover_side_records(path)
                os.chmod(path, 0o600)
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), b'{"w": "newer"}')
                # In place, its inode is the plugin's and what it holds cannot be
                # told; as a whole file it is newer for sure, but it cannot be read
                # to be told complete: either way the displaced record is kept.
                kept = [n for n in leftovers() if n.endswith(".tmp")]
                self.assertEqual(len(kept), 1)
                with open(os.path.join(self.record_dir, kept[0]), "rb") as fh:
                    self.assertEqual(fh.read(), theirs)

    def test_what_cannot_be_confirmed_is_left_where_it_is(self):
        # Each step that cannot confirm what a file is leaves it where it is: the
        # active record stays active, a set-aside record stays aside.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))

        def fresh():
            for name in leftovers():
                os.unlink(os.path.join(self.record_dir, name))
            if os.path.lexists(path):
                os.unlink(path)
            return self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")

        def content():
            with open(path, "rb") as fh:
                return fh.read()
        no = lambda d, m: False
        real_same = proton_client._same_file

        # The plugin's record in place cannot be read when it is looked at: it is
        # left there, the other kept aside, and the next start puts that back.
        theirs = fresh()
        blind = [True]

        def same(p, identity, reader=None):
            if p == path and reader is not None and blind:
                blind.pop()
                return None
            return real_same(p, identity, reader)
        with mock.patch.object(proton_client, "_same_file", same), \
                mock.patch.object(proton_client, "_exchange", wraps=proton_client._exchange) as exchange:
            self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', no))
        self.assertEqual(exchange.call_count, 1)
        self.assertEqual(content(), b'{"w": "mine"}')
        self.assertEqual(len(leftovers()), 2)
        dead = self.dead_pid()
        for name in leftovers():
            parts = name.split(".")
            parts[-3] = str(dead)
            os.rename(os.path.join(self.record_dir, name), os.path.join(self.record_dir, ".".join(parts)))
        proton_client._recover_side_records(path)
        self.assertEqual(content(), theirs)
        self.assertEqual(leftovers(), [])

        # The displaced record cannot be read back to be told untouched: removed
        # at the path meanwhile, it stays removed and the older one goes; written
        # there meanwhile, the newer one stays and the older one is kept aside.
        real_inode = proton_client._identity_or_inode
        only_inode = lambda p: {"ino": real_inode(p)["ino"]}
        for case in ("removed", "written", "a link put there"):
            with self.subTest(case=case):
                fresh()

                def not_mine(data, mtime):
                    if case == "removed":
                        os.unlink(path)
                    elif case == "a link put there":
                        os.unlink(path)
                        os.symlink(os.path.join(self.record_dir, "elsewhere"), path)
                    else:
                        with open(path, "wb") as fh:
                            fh.write(b'{"w": "newer"}')
                    return False
                with mock.patch.object(proton_client, "_identity_or_inode",
                                       real_inode if case == "a link put there" else only_inode):
                    self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine))
                if case == "removed":
                    self.assertFalse(os.path.lexists(path))
                    self.assertEqual(leftovers(), [])
                elif case == "a link put there":
                    self.assertTrue(os.path.islink(path))  # not a record: left, the other kept aside
                    self.assertEqual(len(leftovers()), 2)
                    os.unlink(path)
                else:
                    self.assertEqual(content(), b'{"w": "newer"}')
                    self.assertEqual(len(leftovers()), 2)

        # At the next start, the same: written at the path after the plugin
        # stopped, with the displaced record unreadable: the newer one stays, the
        # displaced one is kept aside.
        fresh()
        self.stopped_midway(path, lambda p, m: proton_client._swap_in_record(p, b'{"w": "mine"}', m))
        with open(path, "wb") as fh:
            fh.write(b'{"w": "newer"}')
        side = os.path.join(self.record_dir, [n for n in leftovers() if n.endswith(".tmp")][0])
        os.chmod(side, 0o200)
        try:
            open(side, "rb").close()
            readable = True
        except PermissionError:
            readable = False
        if not readable:
            with mock.patch.object(proton_client, "_exchange", side_effect=AssertionError("moved")):
                proton_client._recover_side_records(path)
            self.assertEqual(content(), b'{"w": "newer"}')
            self.assertEqual(len(leftovers()), 2)
            os.chmod(side, 0o600)

        # The staged record does not read back as the bytes written: nothing moves.
        theirs = fresh()
        real_fd = proton_client._fd_identity
        with mock.patch.object(proton_client, "_fd_identity",
                               lambda fd: dict(real_fd(fd), sha256="0" * 64)), \
                mock.patch.object(proton_client, "_exchange", side_effect=AssertionError("moved")):
            self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', lambda d, m: True))
        self.assertEqual(content(), theirs)
        self.assertEqual(leftovers(), [])

    def test_an_identity_read_while_its_access_changes_is_no_identity(self):
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
        real = proton_client._xattrs

        def xattrs(fd):
            os.fchmod(fd, 0o640)  # changed by its owner during the read
            return real(fd)
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fchmod(fd, 0o600)
            self.assertIsNotNone(proton_client._fd_identity(fd))
            with mock.patch.object(proton_client, "_xattrs", xattrs):
                self.assertIsNone(proton_client._fd_identity(fd))
        finally:
            os.close(fd)
        # And a path that cannot be looked at is not taken for one that is gone.
        with mock.patch.object(proton_client.os, "lstat", side_effect=PermissionError(13, "EACCES")):
            self.assertFalse(proton_client._gone(path))
        self.assertFalse(proton_client._gone(path))
        self.assertTrue(proton_client._gone(path + ".nothing"))

    def test_the_plugin_never_writes_over_a_record_it_set_aside(self):
        # A record step that kept a record aside without the process stopping
        # (a journal it could not write): the plugin's next write or removal
        # first puts that one back, so its own pending write is never taken for
        # another client's at the next start, and the other record is never lost.
        import fcntl
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        no = lambda d, m: False
        yes = lambda d, m: True
        real_journal = proton_client._write_journal
        for later in ("write", "removal"):
            with self.subTest(later=later):
                for left in leftovers():
                    os.unlink(os.path.join(self.record_dir, left))
                if os.path.lexists(path):
                    os.unlink(path)
                theirs = self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")

                def journal(j, entry):
                    if "displaced" in entry:
                        raise OSError(errno.ENOSPC, "no space")
                    real_journal(j, entry)
                with mock.patch.object(proton_client, "_write_journal", journal):
                    with self.assertRaises(OSError):
                        proton_client._swap_in_record(path, b'{"w": "mine"}', no)
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), b'{"w": "mine"}')  # still in place, the other aside
                self.assertEqual(len(leftovers()), 2)
                if later == "write":
                    self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine again"}', lambda d, m: d == b'{"w": "mine"}'))
                    # Put back first: the plugin's record was never its to replace.
                    with open(path, "rb") as fh:
                        self.assertEqual(fh.read(), theirs)
                else:
                    self.assertFalse(proton_client._take_out_record(path, lambda d, m: d == b'{"w": "mine"}'))
                    with open(path, "rb") as fh:
                        self.assertEqual(fh.read(), theirs)
                self.assertEqual(leftovers(), [])
                proton_client._recover_side_records(path)
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), theirs)

        # Left by a plugin process still running (one it cannot put back): the
        # record is left as it is until that one is.
        for left in leftovers():
            os.unlink(os.path.join(self.record_dir, left))
        theirs = self.foreign_record("bbbbbbbb-0000-0000-0000-000000000002")
        self.stopped_midway(path, lambda p, m: proton_client._swap_in_record(p, b'{"w": "mine"}', m))
        parent = os.getppid()
        for left in leftovers():
            parts = left.split(".")
            parts[-3] = str(parent)
            os.rename(os.path.join(self.record_dir, left), os.path.join(self.record_dir, ".".join(parts)))
        self.assertFalse(proton_client._swap_in_record(path, b'{"w": "other"}', yes))
        self.assertFalse(proton_client._take_out_record(path, yes))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b'{"w": "mine"}')
        self.assertEqual(len(leftovers()), 2)
        dead = self.dead_pid()
        for left in leftovers():
            parts = left.split(".")
            parts[-3] = str(dead)
            os.rename(os.path.join(self.record_dir, left), os.path.join(self.record_dir, ".".join(parts)))

        # While another plugin process holds the lock, a step waits, then leaves
        # the record as it is; it never writes past a recovery that was skipped.
        lock = os.open(os.path.join(self.tmp.name, proton_client.RECOVERY_LOCK), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            proton_client._recover_side_records(path)  # skipped: another process is at it
            with mock.patch.object(proton_client, "LOCK_WAIT", 0.1):
                self.assertFalse(proton_client._swap_in_record(path, b'{"w": "other"}', yes))
                self.assertFalse(proton_client._take_out_record(path, yes))
            self.assertEqual(len(leftovers()), 2)
        finally:
            os.close(lock)
        # Once it is free, the next step puts the set-aside record back first.
        self.assertFalse(proton_client._swap_in_record(path, b'{"w": "other"}', no))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), theirs)
        self.assertEqual(leftovers(), [])

    def test_a_newer_record_is_put_back_only_over_a_record_told_apart(self):
        # Written into the plugin's record while in place; the displaced record,
        # swapped back, cannot be read when it is to be swapped out again: nothing
        # moves, the newer record stays aside, and the next start puts it back.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        theirs = self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
        displaced_ino = os.stat(path).st_ino
        queued = self.writes_land_after_the_check(path)

        def write():
            with open(path, "wb") as fh:
                fh.write(b'{"w": "newer"}')

        def not_mine(data, mtime):
            queued.append(write)
            return False
        patched = proton_client._same_file

        def same(p, identity, reader=None):
            if p == path and isinstance(identity, dict) and identity.get("ino") == displaced_ino:
                return None
            return patched(p, identity, reader)
        with mock.patch.object(proton_client, "_same_file", same), \
                mock.patch.object(proton_client, "_exchange", wraps=proton_client._exchange) as exchange:
            self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine))
        self.assertEqual(exchange.call_count, 2)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), theirs)
        self.assertEqual(len(leftovers()), 2)
        mock.patch.stopall()
        dead = self.dead_pid()
        for left in leftovers():
            parts = left.split(".")
            parts[-3] = str(dead)
            os.rename(os.path.join(self.record_dir, left), os.path.join(self.record_dir, ".".join(parts)))
        proton_client._recover_side_records(path)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b'{"w": "newer"}')
        self.assertEqual(leftovers(), [])

        # The displaced record, swapped back, has only its access changed before
        # the newer one goes back: both are a client's latest (its bytes, the
        # other's access); the path stays as it is, the newer record aside.
        os.unlink(path)
        theirs = self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
        os.chmod(path, 0o644)
        real_exchange, calls = proton_client._exchange, []
        queued = self.writes_land_after_the_check(path)

        def not_mine(data, mtime):
            queued.append(write)
            return False

        def exchange(a, b):
            real_exchange(a, b)
            calls.append(a)
            if len(calls) == 2:
                os.chmod(path, 0o640)
        with mock.patch.object(proton_client, "_exchange", exchange):
            self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', not_mine))
        self.assertEqual(len(calls), 2)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), theirs)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o640)
        kept = [n for n in leftovers() if n.endswith(".tmp")]
        self.assertEqual(len(kept), 1)
        with open(os.path.join(self.record_dir, kept[0]), "rb") as fh:
            self.assertEqual(fh.read(), b'{"w": "newer"}')

    def test_a_journal_with_large_attributes_is_read_whole(self):
        path = os.path.join(self.record_dir, "connection_persistence.json")
        theirs = self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
        try:
            os.setxattr(path, "user.large", os.urandom(3000))
        except OSError:
            self.skipTest("no large extended attributes here")
        self.stopped_midway(path, lambda p, m: proton_client._swap_in_record(p, b'{"w": "mine"}', m))
        journal = [n for n in os.listdir(self.record_dir) if n.endswith(".journal")][0]
        self.assertGreater(os.path.getsize(os.path.join(self.record_dir, journal)), 4096)
        proton_client._recover_side_records(path)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), theirs)
        self.assertEqual([n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal"))], [])

    def test_a_set_aside_record_stays_until_its_replacement_is_complete(self):
        # Another client creating or rewriting the record leaves it empty or half
        # written for a moment (or for good, if it is stopped): the record set
        # aside, the last complete one, is kept with its journal until what
        # replaced it reads whole; removed instead, it is put back.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        partial, whole = b'{"connection_id": "cccc', b'{"connection_id": "cccc"}'

        def fresh():
            for name in leftovers():
                os.unlink(os.path.join(self.record_dir, name))
            if os.path.lexists(path):
                os.unlink(path)
            return self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")

        def write(data, create=False):
            if create and os.path.lexists(path):
                os.unlink(path)
            with open(path, "wb") as fh:
                fh.write(data)

        def as_gone():
            dead = self.dead_pid()
            for name in leftovers():
                parts = name.split(".")
                parts[-3] = str(dead)
                os.rename(os.path.join(self.record_dir, name), os.path.join(self.record_dir, ".".join(parts)))

        def kept(theirs):
            side = [n for n in leftovers() if n.endswith(".tmp")]
            self.assertEqual(len(side), 1)
            self.assertEqual(len(leftovers()), 2)
            with open(os.path.join(self.record_dir, side[0]), "rb") as fh:
                self.assertEqual(fh.read(), theirs)

        def content():
            with open(path, "rb") as fh:
                return fh.read()
        queued = self.writes_land_after_the_check(path)
        for step in ("removal", "removal, at the next start", "write", "write, at the next start",
                     "write, after the look"):
            for then in ("completed", "removed"):
                for start in (b"", partial):
                    with self.subTest(step=step, then=then, start=start):
                        theirs = fresh()
                        if step == "removal":
                            def not_mine(data, mtime):
                                write(start, create=True)  # created at the path meanwhile
                                return False
                            with mock.patch.object(proton_client, "COMPLETE_WAIT", 0.05):
                                self.assertFalse(proton_client._take_out_record(path, not_mine))
                        elif step == "removal, at the next start":
                            self.stopped_midway(path, proton_client._take_out_record)
                            write(start, create=True)
                            proton_client._recover_side_records(path)
                        elif step == "write":
                            def not_mine(data, mtime):
                                write(start)  # rewritten in place, half done
                                return False
                            self.assertFalse(proton_client._swap_in_record(path, b"{}", not_mine))
                        elif step == "write, at the next start":
                            self.stopped_midway(path, lambda p, m: proton_client._swap_in_record(p, b"{}", m))
                            write(start)
                            proton_client._recover_side_records(path)
                        else:
                            def not_mine(data, mtime):
                                queued.append(lambda: write(start))
                                return False
                            self.assertFalse(proton_client._swap_in_record(path, b"{}", not_mine))
                        if step == "write, after the look":
                            # Written into the plugin's record once it was looked at:
                            # not whole, it is never put over the complete record.
                            active, aside = theirs, start
                        else:
                            active, aside = start, theirs
                        self.assertEqual(content(), active)
                        kept(aside)
                        as_gone()
                        proton_client._recover_side_records(path)  # still being written
                        self.assertEqual(content(), active)
                        kept(aside)
                        if then == "completed":
                            write(whole)
                            proton_client._recover_side_records(path)
                            self.assertEqual(content(), whole)
                            self.assertEqual(leftovers(), [])
                        else:
                            # The newer record removed by its client: the record stays
                            # removed, the older one is not brought back.
                            os.unlink(path)
                            proton_client._recover_side_records(path)
                            self.assertFalse(os.path.lexists(path))
                            self.assertEqual(leftovers(), [])

    def test_a_newer_record_stays_aside_until_what_replaced_it_is_complete(self):
        # Written into the plugin's record while in place; then the record at the
        # path is rewritten again, half done, just before or just after the newer
        # one would go back: the newer record stays aside until that is whole.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        newer, partial, whole = b'{"w": "newer"}', b'{"connection_id": "dd', b'{"connection_id": "dd"}'
        real_exchange = proton_client._exchange
        for when in (2, 3):  # after the swap back; just before the newer one goes back
            with self.subTest(when=when):
                for name in leftovers():
                    os.unlink(os.path.join(self.record_dir, name))
                if os.path.lexists(path):
                    os.unlink(path)
                self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
                queued = self.writes_land_after_the_check(path)

                def write(data):
                    with open(path, "wb") as fh:
                        fh.write(data)

                def not_mine(data, mtime):
                    queued.append(lambda: write(newer))
                    return False
                calls = []

                def exchange(a, b):
                    calls.append(a)
                    if len(calls) == when == 3:
                        write(partial)
                    real_exchange(a, b)
                    if len(calls) == when == 2:
                        write(partial)
                with mock.patch.object(proton_client, "_exchange", exchange):
                    self.assertFalse(proton_client._swap_in_record(path, b"{}", not_mine))
                # Just after: the half-written record is at the path, the newer one
                # aside. Just before: the half-written one is never put over the
                # complete newer one; it stays aside until it is whole.
                active, aside = (partial, newer) if when == 2 else (newer, partial)
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), active)
                side = [n for n in leftovers() if n.endswith(".tmp")]
                self.assertEqual(len(side), 1)
                with open(os.path.join(self.record_dir, side[0]), "rb") as fh:
                    self.assertEqual(fh.read(), aside)
                mock.patch.stopall()
                dead = self.dead_pid()
                for name in leftovers():
                    parts = name.split(".")
                    parts[-3] = str(dead)
                    os.rename(os.path.join(self.record_dir, name), os.path.join(self.record_dir, ".".join(parts)))
                proton_client._recover_side_records(path)
                self.assertEqual(len(leftovers()), 2)
                write(whole)
                proton_client._recover_side_records(path)
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), whole)
                self.assertEqual(leftovers(), [])

    def test_a_complete_record_is_a_whole_json_object(self):
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        for data, complete in ((b"{}", True), (b'{"connection_id": "x"}', True), (b"", False),
                               (b'{"connection_id": "x', False), (b"[]", False), (b'"x"', False),
                               (b"\xff\xfe", False)):
            with open(path, "wb") as fh:
                fh.write(data)
            self.assertIs(proton_client._complete_record(path), complete, data)
        os.unlink(path)
        self.assertFalse(proton_client._complete_record(path))
        os.symlink(os.path.join(self.record_dir, "elsewhere"), path)
        with open(os.path.join(self.record_dir, "elsewhere"), "wb") as fh:
            fh.write(b"{}")
        self.assertFalse(proton_client._complete_record(path))  # not a record file
        os.unlink(path)
        # Being written: read again until whole, for as long as it is waited for.
        with open(path, "wb") as fh:
            fh.write(b'{"connection_id": "x')

        def finish(seconds):
            with open(path, "wb") as fh:
                fh.write(b'{"connection_id": "x"}')
        with mock.patch.object(proton_client.time, "sleep", finish):
            self.assertFalse(proton_client._complete_record(path))
            self.assertTrue(proton_client._complete_record(path, 1.0))
        # A removal whose record is recreated meanwhile waits for that write.
        os.unlink(path)
        theirs = self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")

        def not_mine(data, mtime):
            with open(path, "wb") as fh:
                fh.write(b'{"connection_id": "x')
            return False
        with mock.patch.object(proton_client.time, "sleep", finish):
            self.assertFalse(proton_client._take_out_record(path, not_mine))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b'{"connection_id": "x"}')
        self.assertEqual([n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal"))], [])
        self.assertNotEqual(theirs, b'{"connection_id": "x"}')

    def test_a_newer_record_written_on_after_it_was_set_aside_is_put_back(self):
        # A client opened the plugin's record (truncating it) just before the swap
        # back and writes on through that open file once it is set aside: the
        # journaled identity is behind; the next start reads it again and puts
        # that client's record in place, never leaving it aside for good.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
        whole = b'{"connection_id": "eeee"}'
        held = {}
        queued = self.writes_land_after_the_check(path)

        def not_mine(data, mtime):
            queued.append(lambda: held.setdefault("fh", open(path, "wb")))
            return False
        real_put = proton_client._put_newer_back

        def put_newer_back(*a, **k):
            held["fh"].write(whole)  # through the file opened before the move
            held["fh"].flush()
            return real_put(*a, **k)
        try:
            with mock.patch.object(proton_client, "_put_newer_back", put_newer_back):
                self.assertFalse(proton_client._swap_in_record(path, b"{}", not_mine))
        finally:
            held["fh"].close()
            mock.patch.stopall()
        self.assertEqual(len(leftovers()), 2)
        dead = self.dead_pid()
        for name in leftovers():
            parts = name.split(".")
            parts[-3] = str(dead)
            os.rename(os.path.join(self.record_dir, name), os.path.join(self.record_dir, ".".join(parts)))
        proton_client._recover_side_records(path)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), whole)
        self.assertEqual(leftovers(), [])

        # Written on only partly (that client stopped midway, or not done yet):
        # never put over the complete record; once whole, it is.
        os.unlink(path)
        theirs = self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
        held.clear()
        queued = self.writes_land_after_the_check(path)
        try:
            with mock.patch.object(proton_client, "_put_newer_back", lambda *a, **k: False):
                self.assertFalse(proton_client._swap_in_record(path, b"{}", not_mine))
            held["fh"].write(whole[:9])
            held["fh"].flush()
        finally:
            mock.patch.stopall()
        dead = self.dead_pid()
        for name in leftovers():
            parts = name.split(".")
            parts[-3] = str(dead)
            os.rename(os.path.join(self.record_dir, name), os.path.join(self.record_dir, ".".join(parts)))
        with mock.patch.object(proton_client, "_exchange", side_effect=AssertionError("published")):
            proton_client._recover_side_records(path)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), theirs)
        self.assertEqual(len(leftovers()), 2)
        held["fh"].write(whole[9:])
        held["fh"].close()
        proton_client._recover_side_records(path)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), whole)
        self.assertEqual(leftovers(), [])

    def test_a_decided_record_is_discarded_only_while_it_is_still_the_one_decided_on(self):
        # A record the plugin decided to remove or replace, written into after the
        # decision by a client that opened it before it was moved: never deleted
        # on the old decision. Its owner is checked again; another client's record
        # is put back in place (live, the plugin keeps it aside for that).
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        client = b'{"connection_id": "cccccccc-0000-0000-0000-000000000003"}'
        real_journal = proton_client._write_journal

        def as_gone():
            dead = self.dead_pid()
            for name in leftovers():
                parts = name.split(".")
                parts[-3] = str(dead)
                os.rename(os.path.join(self.record_dir, name), os.path.join(self.record_dir, ".".join(parts)))

        def fresh():
            for name in leftovers():
                os.unlink(os.path.join(self.record_dir, name))
            if os.path.lexists(path):
                os.unlink(path)
            return self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
        for step in ("removal", "write"):
            for after in ("live", "stopped"):
                with self.subTest(step=step, after=after):
                    fresh()

                    def journal(j, entry):
                        real_journal(j, entry)
                        if entry.get("committed"):
                            side = j[:-len(proton_client.JOURNAL_SUFFIX)] + proton_client.SIDE_SUFFIX
                            with open(side, "wb") as fh:  # through the file opened before
                                fh.write(client)
                            if after == "stopped":
                                raise KeyboardInterrupt
                    with mock.patch.object(proton_client, "_write_journal", journal):
                        if after == "stopped":
                            with self.assertRaises(KeyboardInterrupt):
                                if step == "removal":
                                    proton_client._take_out_record(path, lambda d, m: True)
                                else:
                                    proton_client._swap_in_record(path, b"{}", lambda d, m: True)
                        elif step == "removal":
                            self.assertFalse(proton_client._take_out_record(path, lambda d, m: True))
                        else:
                            self.assertFalse(proton_client._swap_in_record(path, b"{}", lambda d, m: True))
                    if after == "stopped":
                        self.assertEqual(len(leftovers()), 2)  # kept, never deleted
                    as_gone()
                    proton_client._recover_side_records(path)
                    with open(path, "rb") as fh:
                        self.assertEqual(fh.read(), client)
                    self.assertEqual(leftovers(), [])
        # Unchanged since the decision, or the plugin's own record written there:
        # it goes.
        for written in (None, b'{"connection_id": "eeeeeeee-0000-0000-0000-000000000005"}'):
            with self.subTest(written=written):
                fresh()
                proton_client._write_owned_id("eeeeeeee-0000-0000-0000-000000000005")

                def journal(j, entry):
                    real_journal(j, entry)
                    if entry.get("committed"):
                        if written:
                            side = j[:-len(proton_client.JOURNAL_SUFFIX)] + proton_client.SIDE_SUFFIX
                            with open(side, "wb") as fh:
                                fh.write(written)
                        raise KeyboardInterrupt
                with mock.patch.object(proton_client, "_write_journal", journal), \
                        self.assertRaises(KeyboardInterrupt):
                    proton_client._take_out_record(path, lambda d, m: True)
                as_gone()
                proton_client._recover_side_records(path)
                self.assertFalse(os.path.lexists(path))
                self.assertEqual(leftovers(), [])
                proton_client._write_owned_id("")
        # Written while it was being decided on: not the record decided on, so
        # it goes back.
        theirs = fresh()

        def written_meanwhile(data, mtime):
            side = [n for n in leftovers() if n.endswith(".tmp")][0]
            with open(os.path.join(self.record_dir, side), "wb") as fh:
                fh.write(client)
            return True
        self.assertFalse(proton_client._take_out_record(path, written_meanwhile))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), client)
        self.assertEqual(leftovers(), [])
        self.assertNotEqual(theirs, client)

    def test_a_record_written_after_a_decided_replacement_goes_in_only_when_safe(self):
        # The plugin's record went in; the one it replaced was written into after
        # that decision. At the next start it goes in only while whole, only over
        # the plugin's record untouched, and never at the cost of a record written
        # meanwhile; the plugin's own record written there just goes.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        client = b'{"connection_id": "cccccccc-0000-0000-0000-000000000003"}'
        other = b'{"connection_id": "dddddddd-0000-0000-0000-000000000004"}'
        mine = b'{"connection_id": "eeeeeeee-0000-0000-0000-000000000005"}'
        staged = b'{"staged": true}'
        real_journal = proton_client._write_journal
        real_exchange = proton_client._exchange

        def stop_after_commit(written):
            for name in leftovers():
                os.unlink(os.path.join(self.record_dir, name))
            if os.path.lexists(path):
                os.unlink(path)
            self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")

            def journal(j, entry):
                real_journal(j, entry)
                if entry.get("committed"):
                    side = j[:-len(proton_client.JOURNAL_SUFFIX)] + proton_client.SIDE_SUFFIX
                    with open(side, "wb") as fh:
                        fh.write(written)
                    raise KeyboardInterrupt
            with mock.patch.object(proton_client, "_write_journal", journal), \
                    self.assertRaises(KeyboardInterrupt):
                proton_client._swap_in_record(path, staged, lambda d, m: True)
            dead = self.dead_pid()
            for name in leftovers():
                parts = name.split(".")
                parts[-3] = str(dead)
                os.rename(os.path.join(self.record_dir, name), os.path.join(self.record_dir, ".".join(parts)))

        def read(name):
            with open(name, "rb") as fh:
                return fh.read()

        def side():
            return os.path.join(self.record_dir, [n for n in leftovers() if n.endswith(".tmp")][0])

        with self.subTest("the plugin's own record"):
            proton_client._write_owned_id("eeeeeeee-0000-0000-0000-000000000005")
            stop_after_commit(mine)
            proton_client._recover_side_records(path)
            self.assertEqual(read(path), staged)
            self.assertEqual(leftovers(), [])
            proton_client._write_owned_id("")
        with self.subTest("not yet whole"):
            stop_after_commit(client[:9])
            proton_client._recover_side_records(path)
            self.assertEqual(read(path), staged)
            self.assertEqual(len(leftovers()), 2)
            with open(side(), "wb") as fh:
                fh.write(client)
            proton_client._recover_side_records(path)
            self.assertEqual(read(path), client)
            self.assertEqual(leftovers(), [])
        with self.subTest("written in place too"):
            stop_after_commit(client)
            with open(path, "wb") as fh:
                fh.write(other)
            proton_client._recover_side_records(path)
            self.assertEqual(read(path), other)  # whole, written later: it supersedes
            self.assertEqual(leftovers(), [])
        with self.subTest("written in place, not yet whole"):
            stop_after_commit(client)
            with open(path, "wb") as fh:
                fh.write(other[:9])
            proton_client._recover_side_records(path)
            self.assertEqual(read(path), other[:9])
            self.assertEqual(read(side()), client)  # kept until that write is whole
            with open(path, "wb") as fh:
                fh.write(other)
            proton_client._recover_side_records(path)
            self.assertEqual(read(path), other)
            self.assertEqual(leftovers(), [])
        with self.subTest("not yet whole, written in place"):
            stop_after_commit(client[:9])
            with open(path, "wb") as fh:
                fh.write(other[:9])
            proton_client._recover_side_records(path)
            self.assertEqual(read(path), other[:9])
            self.assertEqual(read(side()), client[:9])  # neither whole: both stay
            with open(path, "wb") as fh:
                fh.write(other)
            proton_client._recover_side_records(path)
            self.assertEqual(read(path), other)  # whole, written later: it supersedes
            self.assertEqual(leftovers(), [])
        with self.subTest("not yet whole, written on after the path was"):
            stop_after_commit(client)
            with open(path, "wb") as fh:
                fh.write(other)
                fh.flush()
                os.utime(fh.fileno(), ns=(1, 1_000_000_000))
            with open(side(), "r+b") as fh:  # a client writing on through its old file
                fh.truncate()
                fh.write(client[:9])
                fh.flush()
                os.utime(fh.fileno(), ns=(1, 2_000_000_000))
            proton_client._recover_side_records(path)
            self.assertEqual(read(path), other)
            self.assertEqual(read(side()), client[:9])  # the latest write: never dropped
            with open(path, "wb") as fh:  # written again, after it
                fh.write(other)
            proton_client._recover_side_records(path)
            self.assertEqual(leftovers(), [])
        with self.subTest("removed meanwhile"):
            stop_after_commit(client[:9])
            os.unlink(path)
            proton_client._recover_side_records(path)
            self.assertFalse(os.path.lexists(path))  # it stays removed
            self.assertEqual(leftovers(), [])
        with self.subTest("written in place as it goes in"):
            stop_after_commit(client)

            once = []

            def exchange(a, b):
                if not once:
                    once.append(1)
                    with open(path, "wb") as fh:
                        fh.write(other)
                real_exchange(a, b)
            with mock.patch.object(proton_client, "_exchange", exchange):
                proton_client._recover_side_records(path)
            self.assertEqual(read(path), other)  # written last: the one kept
            self.assertEqual(leftovers(), [])
        # Written while it was being decided on (replacing): not the record
        # decided on, so it goes back.
        for name in leftovers():
            os.unlink(os.path.join(self.record_dir, name))
        os.unlink(path)
        self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")

        def written_meanwhile(data, mtime):
            with open(side(), "wb") as fh:
                fh.write(client)
            return True
        self.assertFalse(proton_client._swap_in_record(path, staged, written_meanwhile))
        self.assertEqual(read(path), client)
        self.assertEqual(leftovers(), [])

    def test_a_newer_record_written_on_is_superseded_by_a_later_write_at_the_path(self):
        # Kept aside while half-written (journaled so), then finished through the
        # file opened before; then the record in place is written again, whole.
        # The later write supersedes it; one the set-aside record was written
        # after keeps it aside, until the path is written again.
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        newest = b'{"connection_id": "cccccccc-0000-0000-0000-000000000003"}'
        later = b'{"connection_id": "dddddddd-0000-0000-0000-000000000004"}'
        for order in ("path last", "aside last"):
            with self.subTest(order=order):
                for name in leftovers():
                    os.unlink(os.path.join(self.record_dir, name))
                self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
                displaced = proton_client._file_identity(path)
                side = f"{path}.{self.dead_pid()}.{'ab' * 8}{proton_client.SIDE_SUFFIX}"
                with open(side, "wb") as fh:
                    fh.write(b"{}")
                staged = dict(proton_client._file_identity(side), kind="swap")
                with open(side, "r+b") as fh:
                    fh.write(newest[:9])
                newer = proton_client._file_identity(side)
                proton_client._write_journal(proton_client._journal_path(side),
                                             dict(staged, displaced=displaced, newer=newer))
                with open(side, "r+b") as fh:  # finished through the file opened before
                    fh.write(newest)
                    fh.flush()
                    os.utime(fh.fileno(), ns=(1, 1_000_000_000 if order == "path last" else 3_000_000_000))
                with open(path, "r+b") as fh:  # the record in place, written again
                    fh.truncate()
                    fh.write(later)
                    fh.flush()
                    os.utime(fh.fileno(), ns=(1, 2_000_000_000))
                proton_client._recover_side_records(path)
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), later)
                if order == "path last":
                    self.assertEqual(leftovers(), [])
                else:
                    self.assertEqual(len(leftovers()), 2)
                    with open(side, "rb") as fh:
                        self.assertEqual(fh.read(), newest)
                    with open(path, "r+b") as fh:  # written again: resolved
                        fh.truncate()
                        fh.write(later)
                    proton_client._recover_side_records(path)
                    self.assertEqual(leftovers(), [])

    def test_a_record_that_cannot_be_told_as_decided_on_is_never_discarded(self):
        # Changing as the plugin reads what it decides on (no identity to bind the
        # decision to): the decision is not acted on; the record goes back.
        import sys
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        real_identity = proton_client._file_identity

        def identity(name, *a, **k):
            if name.endswith(proton_client.SIDE_SUFFIX) \
                    and sys._getframe(1).f_code.co_name in ("_take_out_record_once", "_swap_in_record_once"):
                return None
            return real_identity(name, *a, **k)
        for step in ("removal", "write"):
            with self.subTest(step=step):
                theirs = self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
                with mock.patch.object(proton_client, "_file_identity", identity):
                    if step == "removal":
                        self.assertFalse(proton_client._take_out_record(path, lambda d, m: True))
                    else:
                        self.assertFalse(proton_client._swap_in_record(path, b"{}", lambda d, m: True))
                proton_client._recover_side_records(path)
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), theirs)
                self.assertEqual(leftovers(), [])

    def test_a_record_goes_back_over_the_plugins_only_once_whole_or_left_so(self):
        # Undoing the plugin's write: a record a client is still writing is never
        # put over the plugin's complete one half-written; it goes back once
        # whole, or, left broken (unchanged for over a second), exactly as it was.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        whole = b'{"connection_id": "cccccccc-0000-0000-0000-000000000003"}'
        half = whole[:20]
        real_exchange = proton_client._exchange

        def fresh(data):
            for name in leftovers():
                os.unlink(os.path.join(self.record_dir, name))
            with open(path, "wb") as fh:
                fh.write(data)

        def read(name):
            with open(name, "rb") as fh:
                return fh.read()

        def side():
            return os.path.join(self.record_dir, [n for n in leftovers() if n.endswith(".tmp")][0])
        published = []

        def exchange(a, b):
            published.append(proton_client._complete_record(a))
            real_exchange(a, b)
        # Live: finished while the plugin waits; back only then.
        fresh(half)
        finished = []

        def sleep(seconds):
            if not finished:
                finished.append(1)
                with open(side(), "r+b") as fh:
                    fh.write(whole)
        with mock.patch.object(proton_client, "_exchange", exchange), \
                mock.patch.object(proton_client.time, "sleep", sleep):
            self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', lambda d, m: False))
        self.assertEqual(published, [True, True])  # the plugin's in; theirs back, whole
        self.assertEqual(read(path), whole)
        self.assertEqual(leftovers(), [])
        # At the next start: aside while it is being written, back once whole.
        fresh(half)
        self.stopped_midway(path, lambda p, m: proton_client._swap_in_record(p, b'{"w": "mine"}', m))
        with mock.patch.object(proton_client, "_exchange", side_effect=AssertionError("published")):
            proton_client._recover_side_records(path)
        self.assertEqual(read(path), b'{"w": "mine"}')
        self.assertEqual(len(leftovers()), 2)
        with open(side(), "r+b") as fh:
            fh.write(whole)
        proton_client._recover_side_records(path)
        self.assertEqual(read(path), whole)
        self.assertEqual(leftovers(), [])
        # Left broken: back exactly as it was.
        fresh(half)
        self.stopped_midway(path, lambda p, m: proton_client._swap_in_record(p, b'{"w": "mine"}', m))
        old = time.time_ns() - 10 * 10**9
        os.utime(side(), ns=(old, old))
        proton_client._recover_side_records(path)
        self.assertEqual(read(path), half)
        self.assertEqual(leftovers(), [])

    def test_a_decision_journaled_before_decisions_were_bound_is_checked_again(self):
        # A committed journal from an earlier version holds no identity: whether
        # the file was written after the decision cannot be told, so it goes only
        # if it is the plugin's own; another client's record goes back.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        real_journal = proton_client._write_journal

        def legacy(j, entry):
            if entry.get("committed"):
                entry = {k: v for k, v in entry.items() if k != "decided"}
                real_journal(j, entry)
                raise KeyboardInterrupt
            real_journal(j, entry)
        for step in ("removal", "write"):
            for whose in ("theirs", "the plugin's"):
                with self.subTest(step=step, whose=whose):
                    for name in leftovers():
                        os.unlink(os.path.join(self.record_dir, name))
                    if os.path.lexists(path):
                        os.unlink(path)
                    if whose == "theirs":
                        record = self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
                    else:
                        record = b'{"connection_id": "eeeeeeee-0000-0000-0000-000000000005"}'
                        with open(path, "wb") as fh:
                            fh.write(record)
                        proton_client._write_owned_id("eeeeeeee-0000-0000-0000-000000000005")
                    with mock.patch.object(proton_client, "_write_journal", legacy), \
                            self.assertRaises(KeyboardInterrupt):
                        if step == "removal":
                            proton_client._take_out_record(path, lambda d, m: True)
                        else:
                            proton_client._swap_in_record(path, b'{"staged": true}', lambda d, m: True)
                    dead = self.dead_pid()
                    for name in leftovers():
                        parts = name.split(".")
                        parts[-3] = str(dead)
                        os.rename(os.path.join(self.record_dir, name), os.path.join(self.record_dir, ".".join(parts)))
                    proton_client._recover_side_records(path)
                    if whose == "theirs":
                        with open(path, "rb") as fh:
                            self.assertEqual(fh.read(), record)
                    elif step == "removal":
                        self.assertFalse(os.path.lexists(path))
                    else:
                        with open(path, "rb") as fh:
                            self.assertEqual(fh.read(), b'{"staged": true}')
                    self.assertEqual(leftovers(), [])
                    proton_client._write_owned_id("")

    def test_nothing_at_the_record_path_makes_a_read_wait_or_run_long(self):
        # A FIFO (or a link to one) at the record path is never waited on, and a
        # file larger than any record is never read through: startup, holding
        # the record lock, cannot stall on either.
        import signal
        path = os.path.join(self.record_dir, "connection_persistence.json")

        def stalled(signum, frame):
            raise AssertionError("stalled")
        previous = signal.signal(signal.SIGALRM, stalled)
        signal.alarm(10)
        try:
            real = self.real_connector(on_record=True, owned=True)
            self.stopped_midway(path, lambda p, m: proton_client._swap_in_record(p, b'{"w": "mine"}', m))
            os.unlink(path)
            os.mkfifo(path)
            self.assertIsNone(proton_client._open_regular(path))
            self.assertIsNone(proton_client._read_record_file(path))
            self.assertFalse(proton_client._complete_record(path))
            self.assertEqual(real.protections._record()[0], "partial")
            proton_client._recover_side_records(path)
            os.unlink(path)
            fifo = os.path.join(self.record_dir, "elsewhere")
            os.mkfifo(fifo)
            os.symlink(fifo, path)
            self.assertIsNone(proton_client._read_record_file(path))
            self.assertEqual(real.protections._record()[0], "partial")
            os.unlink(path)
            os.unlink(fifo)
            big = os.path.join(self.record_dir, "big")
            with open(big, "wb") as fh:
                fh.truncate(64 * proton_client.IDENTITY_MAX)
            read, real_pread = [], os.pread

            def pread(fd, n, offset):
                chunk = real_pread(fd, n, offset)
                read.append(len(chunk))
                return chunk
            from unittest import mock
            with mock.patch.object(proton_client.os, "pread", pread):
                self.assertIsNone(proton_client._file_identity(big))
            self.assertLessEqual(sum(read), proton_client.IDENTITY_MAX + (1 << 16))  # never read through
            with open(big, "r+b") as fh:
                fh.truncate(proton_client.IDENTITY_MAX + 1)
            self.assertIsNone(proton_client._file_identity(big))
            with open(big, "r+b") as fh:
                fh.truncate(proton_client.IDENTITY_MAX)
            self.assertIsNotNone(proton_client._file_identity(big))
            os.unlink(big)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

    def test_a_set_aside_record_is_superseded_only_by_a_later_write(self):
        # Written on after it was set aside, and the path written too: the later
        # write wins; a tie, which cannot be told apart, keeps the one aside.
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        mine, theirs, later = b'{"w": "mine"}', b'{"w": "theirs"}', b'{"w": "later"}'

        def write(name, data, at):
            with open(name, "r+b" if os.path.exists(name) else "wb") as fh:
                fh.truncate()
                fh.write(data)
                fh.flush()
                os.utime(fh.fileno(), ns=(1, at))
        for order, side_at, path_at in (("path later", 1, 2), ("aside later", 2, 1), ("a tie", 2, 2)):
            for step in ("rolled back", "put in"):
                with self.subTest(order=order, step=step):
                    for name in leftovers():
                        os.unlink(os.path.join(self.record_dir, name))
                    side = f"{path}.{self.dead_pid()}.{'cd' * 8}{proton_client.SIDE_SUFFIX}"
                    if step == "rolled back":
                        # The plugin's record in place, the displaced one aside.
                        write(path, mine, 10**9)
                        staged = dict(proton_client._file_identity(path), kind="swap")
                        write(side, theirs, 10**9)
                        entry = dict(staged, displaced=proton_client._file_identity(side))
                        proton_client._write_journal(proton_client._journal_path(side), entry)
                        write(side, later + b" ", side_at * 10**9 + 5)
                        write(path, later, path_at * 10**9 + 5)
                        proton_client._recover_side_records(path)
                    else:
                        # Just after a newer record went in: aside, what was written
                        # at the path since, half done.
                        other = os.path.join(self.record_dir, "displaced")
                        write(other, theirs, 10**9)
                        displaced = proton_client._file_identity(other)
                        write(path, mine, 10**9)
                        newer = proton_client._file_identity(path)
                        write(side, later[:5], side_at * 10**9 + 5)
                        write(path, later, path_at * 10**9 + 5)
                        dropped = proton_client._newer_put_in(side, path, displaced, newer)
                        if dropped:
                            os.unlink(side)
                        os.unlink(other)
                    with open(path, "rb") as fh:
                        self.assertEqual(fh.read(), later)
                    self.assertEqual(os.path.exists(side), order != "path later")

    def test_a_record_a_previous_run_left_aside_goes_back_by_itself(self):
        # A previous plugin process stopped midway, the record it displaced still
        # being written at the next start (or the lock held then by another plugin
        # process, or found first by a record step of this one): it goes back by
        # itself once it can, not only when another record step happens to run.
        import fcntl
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        swap = lambda p, check: proton_client._swap_in_record(p, b'{"w": "mine"}', check)
        real_settled = proton_client._settled_record
        for found in ("at startup, still being written", "at startup, the lock held",
                      "by a record step, still being written"):
            with self.subTest(found=found):
                for name in leftovers():
                    os.unlink(os.path.join(self.record_dir, name))
                theirs = self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
                proton_client._retry_set_aside = lambda path: None
                self.stopped_midway(path, swap)
                proton_client._retry_set_aside = self._retry
                self.assertNotIn(path, proton_client._RETRYING)  # only what follows starts it
                writing = [True] if "written" in found else []
                held = None
                if "lock held" in found:
                    held = os.open(os.path.join(os.environ["XDG_RUNTIME_DIR"], proton_client.RECOVERY_LOCK),
                                   os.O_RDWR | os.O_CREAT, 0o600)
                    fcntl.flock(held, fcntl.LOCK_EX)
                settled = lambda *a, **k: False if writing else real_settled(*a, **k)
                with mock.patch.object(proton_client, "RETRY_DELAYS", (0.05,)), \
                        mock.patch.object(proton_client, "_settled_record", settled):
                    if found.startswith("at startup"):
                        proton_client._recover_side_records(path)
                    else:
                        self.assertFalse(proton_client._take_out_record(path, lambda d, m: True))
                    with open(path, "rb") as fh:
                        self.assertEqual(fh.read(), b'{"w": "mine"}')  # kept aside for now
                    self.assertEqual(len(leftovers()), 2)
                    writing.clear()
                    if held is not None:
                        os.close(held)
                    deadline = time.monotonic() + 10
                    while (leftovers() or path in proton_client._RETRYING) and time.monotonic() < deadline:
                        time.sleep(0.05)
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), theirs)
                self.assertEqual(leftovers(), [])
                self.assertNotIn(path, proton_client._RETRYING)

    def test_a_record_another_plugin_process_left_aside_goes_back_once_it_has_gone(self):
        # Another plugin process holds a record set aside, then goes without
        # putting it back (killed, say): it is put back by itself here. While
        # that process runs, its record is never touched. A pid of a process that
        # started after the record was set aside is a pid reused: that record
        # goes back too.
        import subprocess
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        swap = lambda p, check: proton_client._swap_in_record(p, b'{"w": "mine"}', check)
        for case in ("it goes", "its pid reused"):
            with self.subTest(case=case):
                for name in leftovers():
                    os.unlink(os.path.join(self.record_dir, name))
                theirs = self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
                proton_client._retry_set_aside = lambda path: None
                self.stopped_midway(path, swap)
                proton_client._retry_set_aside = self._retry
                self.assertNotIn(path, proton_client._RETRYING)
                other = subprocess.Popen(["sleep", "30"])
                self.addCleanup(lambda: (other.kill(), other.wait()))
                for name in leftovers():
                    parts = name.split(".")
                    parts[-3] = str(other.pid)
                    os.rename(os.path.join(self.record_dir, name), os.path.join(self.record_dir, ".".join(parts)))
                started_after = proton_client._started_after
                reused = [False]
                with mock.patch.object(proton_client, "RETRY_DELAYS", (0.05,)), \
                        mock.patch.object(proton_client, "_started_after",
                                          lambda pid, when: reused[0] or started_after(pid, when)):
                    proton_client._recover_side_records(path)
                    time.sleep(0.3)
                    with open(path, "rb") as fh:
                        self.assertEqual(fh.read(), b'{"w": "mine"}')  # its process runs: untouched
                    self.assertEqual(len(leftovers()), 2)
                    self.assertIn(path, proton_client._RETRYING)  # watched
                    if case == "it goes":
                        other.kill()
                        other.wait()
                    else:
                        reused[0] = True
                    deadline = time.monotonic() + 10
                    while (leftovers() or path in proton_client._RETRYING) and time.monotonic() < deadline:
                        time.sleep(0.05)
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), theirs)
                self.assertEqual(leftovers(), [])
                other.kill()
                other.wait()
        # This process's own pid, on a record a previous one set aside (after a
        # reboot): put back at startup, while this process's own stays.
        proton_client._retry_set_aside = lambda path: None
        for previous in (True, False):
            with self.subTest(case="this process's pid", previous=previous):
                theirs = self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
                self.stopped_midway(path, swap)
                for name in leftovers():
                    parts = name.split(".")
                    parts[-3] = str(os.getpid())
                    os.rename(os.path.join(self.record_dir, name), os.path.join(self.record_dir, ".".join(parts)))
                with mock.patch.object(proton_client, "_started_after", lambda pid, when: previous):
                    proton_client._recover_side_records(path)
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), theirs if previous else b'{"w": "mine"}')
                self.assertEqual(len(leftovers()), 0 if previous else 2)
                for name in leftovers():
                    os.unlink(os.path.join(self.record_dir, name))

    def test_a_process_is_told_from_one_that_reused_its_pid_by_its_start(self):
        import subprocess
        self.assertFalse(proton_client._started_after(os.getpid(), time.time_ns()))
        self.assertTrue(proton_client._started_after(os.getpid(), 0))
        before = time.time_ns() - 5 * 10**9
        other = subprocess.Popen(["sleep", "30"])
        try:
            self.assertTrue(proton_client._started_after(other.pid, before))
            self.assertFalse(proton_client._started_after(other.pid, time.time_ns()))
        finally:
            other.kill()
            other.wait()
        self.assertFalse(proton_client._started_after(other.pid, 0))  # gone: cannot be told

    def test_the_put_back_retry_rides_out_errors_and_logs_a_lasting_state_once(self):
        import errno
        import threading
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        proton_client._retry_set_aside = self._retry
        wait = lambda: [time.sleep(0.05) for _ in iter(lambda: path in proton_client._RETRYING
                                                       and time.monotonic() < deadline, False)]
        # A record that cannot be put back (no journal): one warning, however many tries.
        stuck = f"{path}.{self.dead_pid()}.{'ab' * 8}{proton_client.SIDE_SUFFIX}"
        with open(stuck, "wb") as fh:
            fh.write(b'{"x": 1}')
        with mock.patch.object(proton_client, "RETRY_DELAYS", (0.02,)), \
                self.assertLogs("proton-for-omarchy", "WARNING") as logs:
            proton_client._retry_set_aside(path)
            time.sleep(0.5)
            proton_client.log.warning("marker")
            os.unlink(stuck)
            deadline = time.monotonic() + 10
            wait()
        self.assertEqual(sum("no journal" in line for line in logs.output), 1)
        self.assertNotIn(path, proton_client._RETRYING)
        # An error listing or locking: tried again, not given up.
        theirs = self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
        self.stopped_midway(path, lambda p, check: proton_client._swap_in_record(p, b'{"w": "mine"}', check))
        real_lock, real_groups = proton_client._lock_records, proton_client._set_aside_groups
        fails = {"lock": 1, "list": 1}

        def lock(wait):
            if fails["lock"]:
                fails["lock"] -= 1
                raise OSError(errno.EMFILE, "too many open files")
            return real_lock(wait)

        def groups(p):
            if fails["list"] and threading.current_thread().name == "record-put-back":
                fails["list"] -= 1
                return None
            return real_groups(p)
        with mock.patch.object(proton_client, "RETRY_DELAYS", (0.02,)), \
                mock.patch.object(proton_client, "_lock_records", lock), \
                mock.patch.object(proton_client, "_set_aside_groups", groups):
            proton_client._retry_set_aside(path)
            deadline = time.monotonic() + 10
            wait()
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), theirs)
        self.assertEqual(leftovers(), [])
        self.assertEqual(fails, {"lock": 0, "list": 0})
        # Nowhere to keep the lock: the retry ends, and can be started again.
        self.stopped_midway(path, lambda p, check: proton_client._swap_in_record(p, b'{"w": "mine"}', check))
        with mock.patch.object(proton_client, "RETRY_DELAYS", (0.02,)), \
                mock.patch.object(proton_client, "_lock_records", lambda wait: -1):
            proton_client._retry_set_aside(path)
            deadline = time.monotonic() + 10
            wait()
        self.assertNotIn(path, proton_client._RETRYING)
        self.assertEqual(len(leftovers()), 2)

    def test_a_record_left_aside_by_a_step_goes_back_by_itself(self):
        # The plugin's record went in and the displaced one is still being
        # written when the step gives up: it goes back by itself once whole, not
        # only at the plugin's next record step.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        whole = b'{"connection_id": "cccccccc-0000-0000-0000-000000000003"}'
        with open(path, "wb") as fh:
            fh.write(whole[:20])
        proton_client._retry_set_aside = self._retry
        writing = [True]
        real_settled = proton_client._settled_record
        settled = lambda *a, **k: False if writing else real_settled(*a, **k)
        with mock.patch.object(proton_client, "RETRY_DELAYS", (0.05,)), \
                mock.patch.object(proton_client, "_settled_record", settled):
            self.assertFalse(proton_client._swap_in_record(path, b'{"w": "mine"}', lambda d, m: False))
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), b'{"w": "mine"}')
            side = os.path.join(self.record_dir, [n for n in leftovers() if n.endswith(".tmp")][0])
            with open(side, "r+b") as fh:
                fh.write(whole)
            writing.clear()
            deadline = time.monotonic() + 10
            while (leftovers() or path in proton_client._RETRYING) and time.monotonic() < deadline:
                time.sleep(0.05)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), whole)
        self.assertEqual(leftovers(), [])

    def test_a_removal_never_brings_back_a_record_a_newer_one_took_the_place_of(self):
        # The record taken out is not the plugin's to remove; a client is writing a
        # new one at the path and then removes it (live, while the plugin waits
        # for it, or before the next start): the older record stays removed.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")

        def not_mine(data, mtime):
            with open(path, "wb") as fh:
                fh.write(b'{"connection_id": "ffff')
            return False
        with mock.patch.object(proton_client.time, "sleep", lambda seconds: os.path.lexists(path) and os.unlink(path)):
            self.assertFalse(proton_client._take_out_record(path, not_mine))
        self.assertFalse(os.path.lexists(path))
        self.assertEqual(leftovers(), [])
        # Written whole, then removed, after the plugin stopped waiting.
        self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
        with mock.patch.object(proton_client, "COMPLETE_WAIT", 0.0):
            self.assertFalse(proton_client._take_out_record(path, not_mine))
        self.assertEqual(len(leftovers()), 2)
        with open(path, "wb") as fh:
            fh.write(b'{"connection_id": "ffff"}')
        os.unlink(path)
        dead = self.dead_pid()
        for name in leftovers():
            parts = name.split(".")
            parts[-3] = str(dead)
            os.rename(os.path.join(self.record_dir, name), os.path.join(self.record_dir, ".".join(parts)))
        proton_client._recover_side_records(path)
        self.assertFalse(os.path.lexists(path))
        self.assertEqual(leftovers(), [])

    def test_a_write_to_a_record_taken_out_outlasts_an_older_one_in_place(self):
        # A removal takes out another client's record. That client then puts a
        # complete record at the path and writes on into the one it opened before
        # (now aside): the write aside is the newer, and is never discarded for
        # the older complete record in place, live or at the next start. Once the
        # path is written after it, it is superseded.
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))
        aside = lambda: [os.path.join(self.record_dir, n) for n in leftovers() if n.endswith(".tmp")]

        def put_at_path(data, when):
            new = path + ".client"
            with open(new, "wb") as fh:
                fh.write(data)
            os.utime(new, (when, when))
            os.rename(new, path)

        def recover():
            dead = self.dead_pid()
            for name in leftovers():
                parts = name.split(".")
                parts[-3] = str(dead)
                os.rename(os.path.join(self.record_dir, name), os.path.join(self.record_dir, ".".join(parts)))
            proton_client._recover_side_records(path)

        for when in ("live", "at the next start"):
            with self.subTest(when=when):
                for name in leftovers():
                    os.unlink(os.path.join(self.record_dir, name))
                self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")
                opened = open(path, "r+b")
                self.addCleanup(opened.close)

                def write_on():
                    put_at_path(b'{"connection_id": "older"}', time.time() - 10)
                    opened.seek(0)
                    opened.truncate()
                    opened.write(b'{"connection_id": "newest"}')
                    opened.flush()

                def not_mine(data, mtime):
                    write_on()
                    return False
                if when == "live":
                    with mock.patch.object(proton_client, "COMPLETE_WAIT", 0.0):
                        self.assertFalse(proton_client._take_out_record(path, not_mine))
                else:
                    self.stopped_midway(path, proton_client._take_out_record)
                    write_on()
                recover()
                kept = aside()
                self.assertEqual(len(kept), 1)
                with open(kept[0], "rb") as fh:
                    self.assertEqual(fh.read(), b'{"connection_id": "newest"}')
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), b'{"connection_id": "older"}')
                # Written at the path after it: superseded, and the path stays.
                put_at_path(b'{"connection_id": "later"}', time.time() + 10)
                proton_client._recover_side_records(path)
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), b'{"connection_id": "later"}')
                self.assertEqual(leftovers(), [])
                opened.close()

    def test_a_newer_write_set_aside_is_superseded_only_by_a_later_one_in_place(self):
        path = os.path.join(self.record_dir, "connection_persistence.json")
        side = path + ".1.aaaaaaaaaaaaaaaa.tmp"
        for case in ("in place is older", "in place at the same moment", "in place is later"):
            with self.subTest(case=case):
                with open(path, "wb") as fh:
                    fh.write(b'{"connection_id": "displaced"}')
                displaced = proton_client._file_identity(path)
                with open(side, "wb") as fh:
                    fh.write(b'{"connection_id": "newer"}')
                now = time.time()
                os.utime(side, (now, now))
                newer = proton_client._file_identity(side)
                new = path + ".client"
                with open(new, "wb") as fh:
                    fh.write(b'{"connection_id": "in place"}')
                at = {"in place is older": now - 10, "in place at the same moment": now,
                      "in place is later": now + 10}[case]
                os.utime(new, ns=(int(at * 1e9) if case != "in place at the same moment" else os.lstat(side).st_mtime_ns,) * 2)
                os.rename(new, path)
                superseded = proton_client._put_newer_back(side, path, displaced, newer)
                self.assertEqual(superseded, case == "in place is later")
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), b'{"connection_id": "in place"}')  # never moved
                with open(side, "rb") as fh:
                    self.assertEqual(fh.read(), b'{"connection_id": "newer"}')
                os.unlink(side)

    def test_a_write_into_the_displaced_record_outlasts_an_earlier_one_in_place(self):
        # The plugin's record goes in; a client writes the path in place, then
        # writes on into the record it displaced (through a file it opened before):
        # that write is the newest, and is never discarded for the earlier one in
        # place, however the displaced record came to be identified.
        import hashlib
        from unittest import mock
        path = os.path.join(self.record_dir, "connection_persistence.json")
        side = path + ".1.aaaaaaaaaaaaaaaa.tmp"
        leftovers = lambda: sorted(n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal")))

        def in_place(target, data, when):
            with open(target, "r+b") as fh:
                fh.seek(0)
                fh.truncate()
                fh.write(data)
            os.utime(target, ns=(int(when * 1e9),) * 2)

        def clear():
            for name in leftovers() + [os.path.basename(path)]:
                if os.path.lexists(os.path.join(self.record_dir, name)):
                    os.unlink(os.path.join(self.record_dir, name))

        now = time.time()
        for variant in ("undecided", "committed"):
            with self.subTest(at="the next start", variant=variant):
                clear()
                with open(side, "wb") as fh:
                    fh.write(b'{"connection_id": "displaced"}')
                os.utime(side, ns=(int((now - 100) * 1e9),) * 2)
                decided = proton_client._file_identity(side)
                with open(path, "wb") as fh:
                    fh.write(b'{"w": "mine"}')
                os.utime(path, ns=(int((now - 50) * 1e9),) * 2)
                entry = dict({"kind": "swap", "sha256": hashlib.sha256(b'{"w": "mine"}').hexdigest()},
                             **proton_client._file_identity(path))
                if variant == "committed":
                    entry = dict(entry, committed=True, decided=decided)
                in_place(path, b'{"connection_id": "earlier"}', now - 10)
                in_place(side, b'{"connection_id": "newest"}', now - 5)
                proton_client._recover_one(path, side, entry)
                with open(side, "rb") as fh:
                    self.assertEqual(fh.read(), b'{"connection_id": "newest"}')
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), b'{"connection_id": "earlier"}')
        for decision in (True, False):
            with self.subTest(at="the step", replaceable=decision):
                clear()
                with open(path, "wb") as fh:
                    fh.write(b'{"connection_id": "displaced"}')
                os.utime(path, ns=(int((now - 100) * 1e9),) * 2)
                opened = open(path, "r+b")
                self.addCleanup(opened.close)

                def write_both():
                    in_place(path, b'{"connection_id": "earlier"}', time.time() - 10)
                    opened.seek(0)
                    opened.truncate()
                    opened.write(b'{"connection_id": "newest"}')
                    opened.flush()
                real_exchange = proton_client._exchange
                calls = []

                def exchange(a, b):
                    real_exchange(a, b)
                    calls.append(1)
                    if len(calls) == 1 and not decision:
                        write_both()  # before the displaced record is identified
                with mock.patch.object(proton_client, "_exchange", exchange):
                    proton_client._swap_in_record(
                        path, b'{"w": "mine"}', lambda d, m: (write_both(), True)[1] if decision else False)
                kept = [os.path.join(self.record_dir, n) for n in leftovers() if n.endswith(".tmp")]
                self.assertEqual(len(kept), 1)
                with open(kept[0], "rb") as fh:
                    self.assertEqual(fh.read(), b'{"connection_id": "newest"}')
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), b'{"connection_id": "earlier"}')
                opened.close()
        with self.subTest(at="the newer record put in"):
            clear()
            with open(side, "wb") as fh:
                fh.write(b'{"connection_id": "displaced, written on"}')
            os.utime(side, ns=(int((now - 5) * 1e9),) * 2)
            displaced = proton_client._file_identity(side)
            with open(path, "wb") as fh:
                fh.write(b'{"connection_id": "newer"}')
            os.utime(path, ns=(int((now - 10) * 1e9),) * 2)
            newer = proton_client._file_identity(path)
            self.assertFalse(proton_client._newer_put_in(side, path, displaced, newer))
            os.utime(path, ns=(int((now + 10) * 1e9),) * 2)
            self.assertTrue(proton_client._newer_put_in(side, path, displaced, newer))

    def test_a_removal_takes_out_only_a_record_file(self):
        import threading
        path = os.path.join(self.record_dir, "connection_persistence.json")
        os.mkfifo(path)
        done = []
        worker = threading.Thread(target=lambda: done.append(proton_client._take_out_record(path, lambda d, m: True)),
                                  daemon=True)
        worker.start()
        worker.join(5)
        if not done:  # unblock the reader before failing
            fd = os.open(os.path.join(self.record_dir, [n for n in os.listdir(self.record_dir)
                                                        if n.endswith(".tmp")][0]), os.O_WRONLY | os.O_NONBLOCK)
            os.close(fd)
            worker.join(5)
        self.assertEqual(done, [False])
        self.assertTrue(stat.S_ISFIFO(os.lstat(path).st_mode))
        self.assertEqual([n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal"))], [])
        from unittest import mock
        with mock.patch.object(proton_client.os, "rename", side_effect=AssertionError("moved")):
            self.assertFalse(proton_client._take_out_record(path, lambda d, m: True))  # never even moved

    def test_a_set_aside_record_never_loses_its_journal(self):
        from unittest import mock
        side = os.path.join(self.record_dir, "connection_persistence.json.1.0123456789abcdef.tmp")
        journal = proton_client._journal_path(side)
        for name in (side, journal):
            with open(name, "wb") as fh:
                fh.write(b"{}")
        real = os.unlink

        def unlink(p, *a, **k):
            if p == side:
                raise PermissionError(13, "EACCES")
            return real(p, *a, **k)
        with mock.patch.object(proton_client.os, "unlink", unlink):
            proton_client._done_with(side, journal)
        self.assertTrue(os.path.exists(side))
        self.assertTrue(os.path.exists(journal))
        proton_client._done_with(side, journal)
        self.assertFalse(os.path.exists(side))
        self.assertFalse(os.path.exists(journal))
        # Put back by a second link (no renameat2 here), the set-aside name failing
        # to go: its journal stays.
        path = os.path.join(self.record_dir, "connection_persistence.json")
        theirs = self.foreign_record("aaaaaaaa-0000-0000-0000-000000000001")

        def unlink_tmp(p, *a, **k):
            if str(p).endswith(".tmp"):
                raise PermissionError(13, "EACCES")
            return real(p, *a, **k)
        with mock.patch.object(proton_client, "_renameat2", side_effect=OSError(errno.ENOSYS, "no")), \
                mock.patch.object(proton_client.os, "unlink", unlink_tmp):
            self.assertFalse(proton_client._take_out_record(path, lambda d, m: False))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), theirs)
        left = [n for n in os.listdir(self.record_dir) if n.endswith((".tmp", ".journal"))]
        self.assertEqual(len(left), 2)
        # And a newer record journaled on another inode is never read again in
        # its place.
        side = os.path.join(self.record_dir, [n for n in left if n.endswith(".tmp")][0])
        journal = proton_client._journal_path(side)
        displaced = proton_client._file_identity(path)
        newer = dict(proton_client._file_identity(side), ino=os.stat(side).st_ino + 1)
        with mock.patch.object(proton_client, "_write_journal", side_effect=AssertionError("journaled")):
            self.assertIs(proton_client._newer_now(side, path, journal, {"kind": "swap"}, displaced, newer), newer)

    def test_recovery_runs_in_one_plugin_process_at_a_time_and_never_hangs(self):
        import fcntl
        path = os.path.join(self.record_dir, "connection_persistence.json")
        theirs = self.foreign_record("bbbbbbbb-0000-0000-0000-000000000002")
        self.stopped_midway(path, proton_client._take_out_record)
        lock = os.open(os.path.join(self.tmp.name, proton_client.RECOVERY_LOCK), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            proton_client._recover_side_records(path)  # another process is at it
            self.assertFalse(os.path.exists(path))
        finally:
            os.close(lock)
        proton_client._recover_side_records(path)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), theirs)
        # A FIFO for a journal, or a pid too large for the system: left, no hang.
        dead = self.dead_pid()
        side = f"{path}.{dead}.0123456789abcdef.tmp"
        with open(side, "wb") as fh:
            fh.write(theirs)
        os.mkfifo(f"{path}.{dead}.0123456789abcdef.journal")
        with open(f"{path}.99999999999999.0123456789abcdef.tmp", "wb") as fh:
            fh.write(theirs)
        proton_client._recover_side_records(path)
        self.assertTrue(os.path.exists(side))

    def test_set_aside_records_of_a_live_process_or_with_no_journal_are_left(self):
        path = os.path.join(self.record_dir, "connection_persistence.json")
        theirs = self.foreign_record("bbbbbbbb-0000-0000-0000-000000000002")
        os.unlink(path)
        live = f"{path}.{os.getppid()}.0123456789abcdef.tmp"
        unjournaled = f"{path}.{self.dead_pid()}.fedcba9876543210.tmp"
        orphan = f"{path}.{self.dead_pid()}.00112233445566ff.journal"
        for name in (live, unjournaled):
            with open(name, "wb") as fh:
                fh.write(theirs)
        with open(f"{path}.{os.getppid()}.0123456789abcdef.journal", "w") as fh:
            json.dump({"kind": "take"}, fh)
        with open(orphan, "w") as fh:
            json.dump({"kind": "take"}, fh)
        proton_client._recover_side_records(path)
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(live))
        self.assertTrue(os.path.exists(unjournaled))
        self.assertFalse(os.path.exists(orphan))  # nothing set aside with it

    def test_the_plugins_ownerless_write_replaces_a_record_from_before_this_boot(self):
        path = self.write_record("11111111-2222-3333-4444-555555555555")
        os.utime(path, (time.time() - 600, time.time() - 600))
        self.boot(60)
        real = self.real_connector()
        connection = real.Connection()
        real.protections.note(connection)
        connection._unique_id = None
        error = real.states.Error(real.states.StateContext(
            event=real.events.Timeout(real.events.EventContext(connection=connection)), connection=connection))
        real.run(real.connector._update_state(error))
        with open(path) as fh:
            self.assertIn(proton_client.OWN_WRITE_KEY, json.load(fh))
        self.assertTrue(real.protections._own_empty(real.protections._record()))

    def test_marker_writes_from_several_threads_never_collide(self):
        import threading as threads
        errors = []

        def write(n):
            for i in range(50):
                proton_client._write_marker({"id": f"{n}-{i}", "empty": {"sha256": "0" * 64}})
                if not proton_client._read_marker():
                    errors.append(n)
        workers = [threads.Thread(target=write, args=(n,)) for n in range(6)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertEqual(errors, [])
        runtime = os.path.dirname(proton_client._owned_marker_path())
        self.assertEqual([n for n in os.listdir(runtime) if n.endswith(".tmp")], [])

    def test_an_ownerless_record_is_claimed_only_while_it_is_exactly_the_plugins_write(self):
        real = self.real_connector()
        connection = real.Connection()
        connection._unique_id = None
        real.run(connection.add_persistence())  # outside a guarded step: nothing noted
        record = real.protections._record()
        self.assertFalse(real.protections._own_empty(record))
        os.unlink(os.path.join(self.record_dir, "connection_persistence.json"))
        real.protections.note(connection)
        error = real.states.Error(real.states.StateContext(
            event=real.events.Timeout(real.events.EventContext(connection=connection)), connection=connection))
        real.run(real.connector._update_state(error))
        record = real.protections._record()
        self.assertTrue(real.protections._own_empty(record))
        # Proton's own reader takes it as the record it saved (the extra key is skipped).
        from unittest import mock
        from proton.vpn.connection.persistence import ConnectionPersistence
        path = os.path.join(self.record_dir, "connection_persistence.json")
        with open(path) as fh:
            saved = json.load(fh)
        self.assertIsNone(saved["connection_id"])
        self.assertEqual(len(saved[proton_client.OWN_WRITE_KEY]), 32)
        with mock.patch("proton.vpn.connection.persistence.ConnectionParameters.from_dict",
                        side_effect=lambda d: d):
            self.assertIsNone(ConnectionPersistence(self.record_dir).load()["connection_id"])
        # Rewritten in place with other bytes, its time kept (a coarse clock): no longer the plugin's.
        path = os.path.join(self.record_dir, "connection_persistence.json")
        stat_before = os.stat(path)
        with open(path, "w") as fh:
            fh.write('{"connection_id" :null}')  # the same size as the plugin's, other bytes
        os.utime(path, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
        self.assertFalse(real.protections._own_empty(real.protections._record()))

    def test_a_connection_on_record_without_a_valid_id_is_not_taken_for_the_plugins(self):
        real = self.real_connector()
        connection = SimpleNamespace(_unique_id=None)
        self.write_record(None)
        self.assertTrue(real.protections._found_not_own(connection))
        connection._unique_id = "x" * 100  # not an id NetworkManager gives
        self.assertTrue(real.protections._found_not_own(connection))

    def test_the_record_is_found_without_the_connectors_own_reference(self):
        protections = proton_client._SharedProtections()
        connector = SimpleNamespace(_update_state=None)
        protections.install(connector)
        self.assertTrue(isinstance(getattr(protections._persistence, "_connection_file_path", None), str))

    def test_a_record_gone_while_another_client_runs_is_not_the_plugins_to_clean_up(self):
        self.left_behind(connection_id="11111111-2222-3333-4444-555555555555", device=None)
        record = os.path.join(self.record_dir, "connection_persistence.json")
        for client in ("running", "gone"):
            with self.subTest(client=client):
                real = self.real_connector(on_record=True, owned=True)
                os.unlink(record)  # removed since: a client connecting has none yet
                if client == "running":
                    self.app_starts()
                real.log.clear()
                real.run(real.connector.disconnect())
                real.disconnected_elsewhere()
                if client == "running":
                    self.assertEqual([e for e in real.log if e != "tunnel stopped"], [])
                else:
                    self.assertIn("kill switch off", real.log)
                shutil.rmtree(self.proc)
                os.makedirs(self.proc)
                self.left_behind(connection_id="11111111-2222-3333-4444-555555555555", device=None)

    def test_a_record_that_broke_since_the_connection_appeared_keeps_everything(self):
        # A client killed mid-write leaves the record empty for good. Proton's own
        # load reads that as no record, but whose it was cannot be told: the
        # writer was another client, whose protections may still be in place.
        record = os.path.join(self.record_dir, "connection_persistence.json")
        for app in (False, True):
            with self.subTest(app_open=app):
                real = self.real_connector(on_record=True, owned=True)
                with open(record, "w") as fh:
                    fh.write("")
                os.utime(record, (time.time() - 5, time.time() - 5))
                if app:
                    self.app_starts()
                real.log.clear()
                real.run(real.connector.disconnect())
                real.disconnected_elsewhere()
                self.assertEqual([e for e in real.log if e != "tunnel stopped"], [])
                if os.path.exists(record):
                    os.unlink(record)
                shutil.rmtree(self.proc)
                os.makedirs(self.proc)

    def test_the_login_guards_record_step_is_undone_after_the_connect(self):
        connection = SimpleNamespace()

        async def remove_persistence():
            return None
        connection.remove_persistence = remove_persistence
        guard = proton_client._LoginTunnelGuard(None)
        guard.install(SimpleNamespace(current_connection=connection, _registry=None))
        self.assertIsNot(connection.remove_persistence, remove_persistence)
        guard.restore()
        self.assertIs(connection.remove_persistence, remove_persistence)

    def broken_when_it_appeared(self, real):
        """Proton's record was already unreadable, left broken long ago, when the
        connection appeared."""
        record = os.path.join(self.record_dir, "connection_persistence.json")
        with open(record, "w") as fh:
            fh.write("{not json")
        os.utime(record, (time.time() - 60, time.time() - 60))
        connection = real.connector.current_connection
        real.protections._entry(connection)["record"] = real.protections._record()
        self.assertEqual(real.protections._record()[0], "partial")

    def boot(self, seconds_ago):
        with open(os.path.join(self.proc, "stat"), "w") as fh:
            fh.write(f"cpu  1 2 3\nbtime {int(time.time()) - seconds_ago}\nprocesses 5\n")

    def test_an_unreadable_record_from_before_this_boot_never_stops_a_tear_down(self):
        real = self.real_connector(on_record=True, owned=True)
        self.boot(30)
        self.broken_when_it_appeared(real)  # broken 60 s ago: before this boot
        real.log.clear()
        real.disconnected_elsewhere()
        for step in ("record removed", "kill switch off", "split tunneling cleared"):
            self.assertIn(step, real.log)

    def test_an_unreadable_record_from_this_boot_already_there_keeps_everything(self):
        # Whose it is cannot be told, even with no other client seen running.
        real = self.real_connector(on_record=True, owned=True)
        self.boot(600)
        self.broken_when_it_appeared(real)
        real.log.clear()
        real.disconnected_elsewhere()
        self.assertEqual([e for e in real.log if e != "tunnel stopped"], [])

    def test_an_unreadable_record_already_there_still_asks_for_another_client(self):
        # Already broken when the connection appeared: no sign by itself, but a
        # client that runs, or a tunnel that is up, may own the protections.
        for other in ("app", "tunnel"):
            with self.subTest(other=other):
                real = self.real_connector(on_record=True, owned=True)
                self.broken_when_it_appeared(real)
                if other == "app":
                    self.app_starts()
                else:
                    self.app_tunnel_device_up()
                real.log.clear()
                real.disconnected_elsewhere()
                for step in ("record removed", "kill switch off", "split tunneling cleared"):
                    self.assertNotIn(step, real.log)
                shutil.rmtree(self.proc)
                os.makedirs(self.proc)
                for name in os.listdir(self.sys_net):
                    os.unlink(os.path.join(self.sys_net, name))

    def test_an_unreadable_record_from_this_boot_keeps_a_left_on_kill_switch(self):
        # No connection of the plugin's: a start, or a save, leaves protections in
        # place while the record cannot be read, however long it has been so.
        # One from before this boot names no connection of this boot: only a
        # permanent kill switch this user's setting accounts for is theirs then.
        record = os.path.join(self.record_dir, "connection_persistence.json")
        with open(os.path.join(self.proc, "stat"), "w") as fh:
            fh.write(f"cpu  1 2 3\nbtime {int(time.time()) - 600}\nprocesses 5\n")
        for age, device, setting, kept in ((5, "pvpnksintrf0", 0, True), (5, "pvpnksintrf1", 2, True),
                                           (None, "pvpnksintrf0", 0, True), (None, "pvpnksintrf0", 2, True),
                                           (None, "pvpnksintrf1", 0, True), (None, "pvpnksintrf1", 2, False)):
            with self.subTest(age=age, device=device, setting=setting):
                open(os.path.join(self.sys_net, device), "w").close()
                with open(record, "w") as fh:
                    fh.write("")
                if age is None:  # from before this boot: names no connection of this boot
                    os.utime(record, (0, 0))
                else:
                    os.utime(record, (time.time() - age, time.time() - age))
                real = self.real_connector(kill_switch=setting)
                self.assertEqual(real.log == [], kept)
                self.assertEqual(real.protections.left_by_other_client(), kept)
                os.unlink(os.path.join(self.sys_net, device))

    def test_a_record_rewritten_while_read_counts_as_being_written(self):
        from unittest import mock
        from proton.vpn.connection.persistence import ConnectionPersistence
        self.left_behind(device=None)
        protections = proton_client._SharedProtections()
        protections._persistence = ConnectionPersistence(self.record_dir)
        self.assertEqual(protections._record()[0], "valid")
        real_stat = os.stat
        stamps = iter([1, 2])

        def stat(path, *a, **kw):
            result = real_stat(path, *a, **kw)
            if str(path).endswith("connection_persistence.json"):
                return SimpleNamespace(st_mtime_ns=next(stamps), st_size=result.st_size)
            return result
        with mock.patch.object(proton_client.os, "stat", stat):
            self.assertEqual(protections._record()[0], "partial")

    def test_ownership_is_asked_again_before_each_shared_operation(self):
        protections = proton_client._SharedProtections()
        answers = iter([False, True, False])

        async def superseded(connection, ending=False):
            return next(answers)
        protections.superseded = superseded
        guard = proton_client._StepGuard(protections._unless_superseded(None, "conn"))
        self.assertEqual([asyncio.run(guard.stand_down()) for _ in range(3)], [False, True, True])

    def test_a_takeover_between_two_tear_down_steps_stops_the_rest(self):
        # The plugin's tear-down removed its record; the CLI connects and writes its
        # own before Proton turns the kill switch off: that and what follows wait.
        real = self.real_connector(on_record=True, owned=True)
        real.after_remove.append(lambda: self.left_behind(
            connection_id="aaaaaaaa-0000-0000-0000-000000000000", device=None))
        real.log.clear()
        real.run(real.connector.disconnect())
        real.disconnected_elsewhere()
        self.assertEqual([e for e in real.log if e != "tunnel stopped"], ["record removed"])

    def test_another_record_written_right_after_the_plugins_own_is_never_taken_as_its(self):
        real = self.real_connector(on_record=True, owned=True)
        connection = real.connector.current_connection
        real.after_add.append(lambda: self.left_behind(
            connection_id="aaaaaaaa-0000-0000-0000-000000000000", device=None))
        error = real.states.Error(real.states.StateContext(
            event=real.events.Timeout(real.events.EventContext(connection=connection)), connection=connection))
        real.run(real.connector._update_state(error))  # writes its record; the CLI's lands next
        real.log.clear()
        real.run(real.connector.apply_settings(real.settings(kill_switch=1)))
        self.assertEqual(real.log, [])

    def test_a_tunnel_up_after_the_plugins_own_removal_is_another_clients(self):
        # The CLI turned its kill switch on and brought proton0 up, its record not
        # written yet, between the plugin's record removal and its kill switch step.
        from unittest import mock
        real = self.real_connector(on_record=True, owned=True)
        real.after_remove.append(self.app_tunnel_device_up)
        real.log.clear()
        real.run(real.connector.disconnect())
        with mock.patch.object(proton_client, "RECORD_SETTLE_DELAY", 0):
            real.disconnected_elsewhere()
        self.assertEqual([e for e in real.log if e != "tunnel stopped"], ["record removed"])

    def test_the_tear_down_knows_its_connection_after_proton_cleared_its_id(self):
        real = self.real_connector(on_record=True, owned=True)
        connection = real.connector.current_connection
        real.run(real.connector.disconnect())  # stop(): Proton clears the id
        self.assertIsNone(connection._unique_id)
        self.left_behind(connection_id="aaaaaaaa-0000-0000-0000-000000000000", device=None)
        self.assertTrue(real.run(real.protections.superseded(connection)))

    def test_the_plugins_own_record_removal_never_stops_the_rest_of_its_tear_down(self):
        # A record from before a reboot was there when it connected: removing its
        # own record is no sign of another client.
        self.left_behind(connection_id="aaaaaaaa-0000-0000-0000-000000000000", device=None)
        real = self.real_connector(on_record=True, owned=True)
        connection = real.connector.current_connection
        real.run(connection.add_persistence())  # Connected: its own record
        real.log.clear()
        real.run(real.connector.disconnect())
        real.disconnected_elsewhere()
        for step in ("record removed", "kill switch off", "ipv6 protection off", "split tunneling cleared"):
            self.assertIn(step, real.log)

    def test_a_record_that_was_already_there_never_stops_a_tear_down(self):
        # Shut down while connected: the old record stays. A connect that then fails
        # or is cancelled still turns its kill switch off.
        self.left_behind(connection_id="aaaaaaaa-0000-0000-0000-000000000000", device=None)
        real = self.real_connector(on_record=True, owned=True)
        real.disconnected_elsewhere()
        self.assertIn("record removed", real.log)
        self.assertIn("kill switch off", real.log)

    def test_the_plugins_failed_connection_overtaken_by_another_leaves_it_alone(self):
        # The plugin's connection failed (Error: kill switch on, its record saved);
        # then the CLI connected and exited. Proton's Error has no way out on its
        # own, so the plugin stays there: settings, certificates and a late Error
        # step must not reach the CLI's connection.
        real = self.real_connector(on_record=True, owned=True)
        connection = real.connector.current_connection
        error = real.states.Error(real.states.StateContext(
            event=real.events.Timeout(real.events.EventContext(connection=connection)), connection=connection))
        real.run(real.connector._update_state(error))
        self.assertIn("record written", real.log)
        self.left_behind(connection_id="aaaaaaaa-0000-0000-0000-000000000000", device=None)
        real.log.clear()
        real.run(real.connector.apply_settings(real.settings(kill_switch=1)))
        real.run(real.connector.update_credentials())
        real.run(real.connector._update_state(error))  # another Error for it, late
        self.assertEqual(real.log, [])

    def test_a_record_from_before_this_boot_is_nobodys_now(self):
        # Shut down while connected with a permanent kill switch: the record stays,
        # the plugin's marker went with the boot, and the kill switch comes back.
        self.left_behind(device="pvpnksintrf1")
        record = os.path.join(self.record_dir, "connection_persistence.json")
        os.utime(record, (1000, 1000))
        with open(os.path.join(self.proc, "stat"), "w") as fh:
            fh.write("cpu  1 2 3\nbtime 2000\nprocesses 5\n")
        self.assertIn("kill switch on", self.real_connector(kill_switch=2).log)  # Proton's own start
        self.client.protections = proton_client._SharedProtections()
        from proton.vpn.connection.persistence import ConnectionPersistence
        self.client.protections._persistence = ConnectionPersistence(self.record_dir)
        self.client.protections.kill_switch_setting = 2
        self.connector.is_connection_active = False
        self.client._require_no_tunnel()  # connect at login goes ahead
        # A permanent kill switch the user's setting does not account for is
        # another Linux user's, or root's: left alone.
        self.assertEqual(self.real_connector(kill_switch=1).log, [])
        self.client.protections.kill_switch_setting = 1
        with self.assertRaises(ProtocolError):
            self.client._require_no_tunnel()
        self.client.protections.kill_switch_setting = 2
        os.utime(record, (3000, 3000))  # written this boot: another client's
        self.assertTrue(self.client.protections.left_by_other_client())

    def test_the_plugins_connection_is_its_own_from_the_moment_it_has_an_id(self):
        # A connect at login that fails (Error, kill switch on, record saved) is
        # retried by the panel: never mistaken for another client's.
        from unittest import mock
        connection = SimpleNamespace(_unique_id="bbbbbbbb-0000-0000-0000-000000000000")
        protections = proton_client._SharedProtections()
        protections.adopt(connection)  # brought up by the plugin's own connect
        for state_type, marked in ((1, True), (2, True), (4, True), (0, False), (3, False)):
            with self.subTest(state=state_type):
                written = []
                with mock.patch.object(proton_client, "_write_owned_id", written.append):
                    protections._mark_own(SimpleNamespace(type=state_type), connection)
                self.assertEqual(written, [connection._unique_id] if marked else [])
        # One it follows, or never brought up, is never marked.
        for other, foreign in ((SimpleNamespace(_unique_id="cccccccc-0000-0000-0000-000000000000"), True),
                               (SimpleNamespace(_unique_id="dddddddd-0000-0000-0000-000000000000"), False)):
            if foreign:
                protections.foreign = other
                protections.adopt(other)
            written = []
            with mock.patch.object(proton_client, "_write_owned_id", written.append):
                protections._mark_own(SimpleNamespace(type=2), other)
            self.assertEqual(written, [])

    def test_only_the_users_kill_switch_change_clears_a_kill_switch_left_on(self):
        real = self.real_connector()
        self.left_behind()
        real.log.clear()
        real.run(real.connector.apply_settings(real.settings()))  # an unrelated setting
        self.assertEqual(real.log, [])
        real.protections.taking_over = True  # the Kill Switch changed from the panel
        real.run(real.connector.apply_settings(real.settings()))
        self.assertIn("kill switch off", real.log)
        real.log.clear()
        self.app_starts()  # ... but never while that client runs
        real.run(real.connector.apply_settings(real.settings()))
        self.assertEqual(real.log, [])
        source = inspect.getsource(ProtonClient.set_setting)
        self.assertIn('protections.taking_over = key == "killswitch"', source)
        self.assertIn("protections.taking_over = False", source)

    def test_whose_record_it_is_decides_only_with_protections_in_place(self):
        protections = proton_client._SharedProtections()

        class Record:
            def __init__(self, result):
                self.result = result

            def load(self):
                if isinstance(self.result, Exception):
                    raise self.result
                return self.result
        theirs = SimpleNamespace(connection_id="aaaaaaaa-0000-0000-0000-000000000000")
        protections._persistence = Record(theirs)
        self.assertFalse(protections.left_by_other_client())  # no kill switch left behind
        open(os.path.join(self.sys_net, "pvpnksintrf1"), "w").close()
        self.assertTrue(protections.left_by_other_client())
        # A record naming no connection is no proof that nobody owns them.
        # No record: whose they are is unknown (another Linux user's or root's
        # client never writes this user's), unless the user's own Permanent
        # setting accounts for them.
        for result, setting, expected in ((None, None, True), (None, 1, True), (None, 2, False),
                                          (SimpleNamespace(connection_id=""), None, True),
                                          (SimpleNamespace(connection_id=""), 2, True),
                                          (OSError("unreadable"), None, True), (theirs, 2, True)):
            with self.subTest(result=result, setting=setting):
                protections._persistence = Record(result)
                protections.kill_switch_setting = setting
                self.assertEqual(protections.left_by_other_client(), expected)

    def test_another_users_protections_with_no_record_are_left_alone(self):
        # Another Linux user's (or root's) client is connecting, or connected: its
        # kill switch and IPv6 leak protection are host-wide, but it never writes
        # this user's connection record, and its process may not be visible.
        for device in ("pvpnksintrf0", "pvpnrouteintrf0", "ipv6leakintrf0", "pvpnksintrf1"):
            with self.subTest(device=device):
                path = os.path.join(self.sys_net, device)
                open(path, "w").close()
                real = self.real_connector()
                self.assertEqual(real.log, [])  # the start
                real.run(real.connector.apply_settings(real.settings()))  # an unrelated setting
                self.assertEqual(real.log, [])
                self.assertTrue(real.protections.take_held())
                self.client.protections = proton_client._SharedProtections()
                self.client.protections._persistence = SimpleNamespace(load=lambda: None)
                self.client.protections.kill_switch_setting = 1
                self.connector.is_connection_active = False
                with self.assertRaises(ProtocolError) as caught:  # connect at login
                    self.client._require_no_tunnel()
                self.assertEqual(caught.exception.code, "other_client_blocking")
                # Not even the user's own Kill Switch change from the panel: nothing
                # shows these are this user's (that one is for what this user's
                # other clients left on record).
                real.protections.taking_over = True
                real.run(real.connector.apply_settings(real.settings()))
                self.assertEqual(real.log, [])
                os.unlink(path)
        # A permanent kill switch with the user's setting Permanent is their own:
        # it comes back with every boot, before any connection.
        open(os.path.join(self.sys_net, "pvpnksintrf1"), "w").close()
        real = self.real_connector(kill_switch=2)
        self.assertIn("kill switch on", real.log)
        self.assertFalse(real.protections.left_by_other_client())
        self.client.protections.kill_switch_setting = 2
        self.client._require_no_tunnel()
        # ... but not anything beside it: a non-permanent one, a routed one (only
        # there while a connection is set up or up) or IPv6 leak protection
        # (never permanent).
        for extra in ("pvpnksintrf0", "pvpnrouteintrf0", "pvpnrouteintrf1", "ipv6leakintrf0", "ipv6leakintrf1"):
            with self.subTest(extra=extra):
                open(os.path.join(self.sys_net, extra), "w").close()
                self.assertEqual(self.real_connector(kill_switch=2).log, [])
                with self.assertRaises(ProtocolError):
                    self.client._require_no_tunnel()
                os.unlink(os.path.join(self.sys_net, extra))
        # With no record to go by at all, whose they are cannot be told.
        self.client.protections._persistence = None
        self.assertTrue(self.client.protections.left_by_other_client())
        os.unlink(os.path.join(self.sys_net, "pvpnksintrf1"))
        self.assertFalse(self.client.protections.left_by_other_client())  # nothing in place

    def test_the_kill_switch_setting_reaches_the_protection_checks(self):
        from unittest import mock
        protections = self.client.protections = proton_client._SharedProtections()
        self.client._note_kill_switch({"killswitch": 2})
        self.assertEqual(protections.kill_switch_setting, 2)
        self.client._note_kill_switch(None)
        self.assertIsNone(protections.kill_switch_setting)
        for method in (ProtonClient._load_settings_cache, ProtonClient.set_setting):
            source = inspect.getsource(method)
            self.assertIn("self._note_kill_switch(self._settings_cache)", source)
        # The step's own setting, which Proton applies, counts too.
        state = SimpleNamespace(type=0, context=SimpleNamespace(connection=None, kill_switch_setting=1))
        protections._other_client_check(state)
        self.assertEqual(protections.kill_switch_setting, 1)
        # Unreadable protection devices count as unexplained.
        with mock.patch.object(proton_client.os, "listdir", side_effect=PermissionError):
            self.assertTrue(proton_client._protections_unexplained(2))

    def test_connect_at_login_stands_down_for_another_clients_kill_switch_left_on(self):
        protections = self.client.protections = proton_client._SharedProtections()
        protections._persistence = SimpleNamespace(
            load=lambda: SimpleNamespace(connection_id="aaaaaaaa-0000-0000-0000-000000000000"))
        self.connector.is_connection_active = False
        self.client._require_no_tunnel()  # nothing left on: connecting is fine
        open(os.path.join(self.sys_net, "pvpnksintrf0"), "w").close()
        with self.assertRaises(ProtocolError) as caught:
            self.client._require_no_tunnel()
        self.assertEqual(caught.exception.code, "other_client_blocking")  # the user is told

    def test_the_library_still_keeps_the_record_and_protection_devices_as_guarded(self):
        try:
            from proton.vpn.core.vpnconnector import VPNConnector
            from proton.vpn.connection.vpnconnection import VPNConnection
            from proton.vpn.backend.networkmanager.killswitch.default import killswitch_connection_handler as nm
            from proton.vpn.backend.networkmanager.killswitch.wireguard import killswitch_connection_handler as wg
        except Exception:  # noqa: BLE001
            self.skipTest("Proton VPN library not installed")
        self.assertIn("self._connection_persistence = connection_persistence",
                      inspect.getsource(VPNConnector.__init__))
        self.assertIn("connection_id=self._unique_id", inspect.getsource(VPNConnection.add_persistence))
        names = inspect.getsource(nm) + inspect.getsource(wg)
        for prefix in proton_client.PROTECTION_DEVICE_PREFIXES:
            self.assertIn(prefix, names)
        import re
        found = set(re.findall(r"\w*intrf", names))
        self.assertTrue(found)
        for name in found:  # no protection device with a name the guard does not know
            self.assertTrue(name.startswith(proton_client.PROTECTION_DEVICE_PREFIXES), name)

    def test_disconnecting_another_clients_tunnel_from_the_panel_tidies_up_only_without_it(self):
        for client in ("gone", "running"):
            with self.subTest(client=client):
                real = self.real_connector(on_record=True)
                if client == "running":
                    self.app_starts()  # it tidies up after its own tunnel
                real.protections.release_foreign(real.connector.current_connection)
                # A cancelled or timed-out disconnect or replace returns before the
                # tunnel ends: the user's request still holds when it does.
                real.disconnected_elsewhere()
                if client == "gone":
                    for step in ("record removed", "kill switch off", "ipv6 protection off",
                                 "split tunneling cleared"):
                        self.assertIn(step, real.log)
                else:
                    self.assertEqual(real.log, [])

    def test_the_panels_disconnect_and_connect_release_another_clients_tunnel(self):
        protections = self.client.protections = proton_client._SharedProtections()
        foreign = protections.foreign = SimpleNamespace()
        seen = []

        class Disconnected:
            pass
        self.client.mods = dict(self.client.mods or {}, states=SimpleNamespace(Disconnected=Disconnected))
        self.client.import_error = None
        self.client.connector = SimpleNamespace(current_state=object(), current_connection=foreign)

        async def disconnect(states):
            seen.append(protections.releasing)
            return {"disconnected": True}
        self.client._disconnect = disconnect
        asyncio.run(ProtonClient.disconnect(self.client))  # the real one: setUp stands in for it
        self.assertEqual(seen, [foreign])
        self.assertIs(protections.releasing, foreign)  # until it has ended
        source = inspect.getsource(ProtonClient._connect)
        self.assertIn("if protections is not None and not wait_for_network:\n"
                      "            protections.release_foreign(self.connector.current_connection)", source)

    def test_a_connection_the_plugin_brought_up_is_marked_its_own(self):
        # Even when the connect that asked for it was cancelled before it came up.
        from unittest import mock
        real = self.real_connector()
        written = []
        connection = real.Connection()
        connection._unique_id = None  # Proton sets it up while connecting

        async def connecting_tasks(_self):
            return None
        with mock.patch.object(proton_client, "_write_owned_id", written.append), \
                mock.patch.object(real.states.Connecting, "run_tasks", connecting_tasks):
            real.run(real.connector._update_state(real.states.Connecting(real.states.StateContext(
                event=real.events.Up(real.events.EventContext(connection=connection)),
                connection=connection))))  # the plugin's connect: Connecting first
            self.assertEqual(written, [])
            connection._unique_id = real.Connection._unique_id
            real.run(real.connector._update_state(real.states.Connected(real.states.StateContext(
                event=real.events.Connected(real.events.EventContext(connection=connection)),
                connection=connection))))
        self.assertEqual(written, [real.Connection._unique_id])
        self.assertFalse(real.protections.is_foreign(connection))

    def test_following_another_clients_connection_never_marks_it_the_plugins(self):
        # The app's WireGuard connection, found on record: its local agent reports
        # Connected again (a port forwarding update, say). Proton runs no step for
        # that, so nothing stands down, and the connection stays the app's.
        from unittest import mock
        real = self.real_connector(on_record=True)
        connection = real.connector.current_connection
        self.assertTrue(real.protections.is_foreign(connection))
        written = []
        with mock.patch.object(proton_client, "_write_owned_id", written.append):
            real.run(real.connector._on_connection_event(
                real.events.Connected(real.events.EventContext(connection=connection))))
        self.assertEqual(written, [])
        self.assertFalse(real.protections.brought_up(connection))
        # Even with a marker naming it (one written by an older version), signing
        # out never takes it for the plugin's own.
        self.client.connector, self.client.protections = real.connector, real.protections
        with mock.patch.object(proton_client, "_read_owned_id", lambda: connection._unique_id):
            self.assertFalse(self.client._owns_current_connection())

    def test_connect_at_login_never_replaces_another_clients_failed_connection(self):
        protections = self.client.protections = proton_client._SharedProtections()
        foreign = protections.foreign = SimpleNamespace()
        for state_type, refused in ((4, True), (1, True), (0, False)):
            with self.subTest(state=state_type):
                self.client.connector = SimpleNamespace(
                    is_connection_active=False, current_connection=foreign,
                    current_state=SimpleNamespace(type=state_type))
                if refused:
                    with self.assertRaises(ProtocolError) as caught:
                        self.client._require_no_tunnel()
                    self.assertEqual(caught.exception.code, "other_client")
                else:
                    self.client._require_no_tunnel()

    def test_a_disconnect_during_a_server_switch_disconnects_the_new_connection_too(self):
        client = self.client
        sequence = [SimpleNamespace(type=0, context=SimpleNamespace(reconnection=object())),
                    SimpleNamespace(type=0, context=SimpleNamespace(reconnection=None))]
        calls = []

        async def wait_state(types, timeout, old_conn=None):
            await asyncio.sleep(0)
            return sequence[len(calls) - 1]

        async def connector_disconnect():
            calls.append("down")
        client._wait_state = wait_state
        client.connector = SimpleNamespace(disconnect=connector_disconnect)
        self.assertEqual(asyncio.run(ProtonClient._disconnect(client, None)), {"disconnected": True})
        self.assertEqual(calls, ["down", "down"])
        sequence[1] = sequence[0]  # still switching after the second try: not reported as disconnected
        calls.clear()
        with self.assertRaises(ProtocolError):
            asyncio.run(ProtonClient._disconnect(client, None))

    def test_the_plugins_own_tear_down_leaves_protections_on_while_another_client_may_connect(self):
        # Its own record removed, the official app running may already have the
        # shared kill switch on for a connection it is starting: it stays on, and
        # the user is told.
        real = self.real_connector(on_record=True, owned=True)
        open(os.path.join(self.sys_net, "pvpnksintrf0"), "w").close()
        told = []
        real.protections.on_kept = lambda: told.append(True)
        self.app_starts()
        real.log.clear()
        real.run(real.connector.disconnect())  # the panel's disconnect: Disconnecting first
        self.assertEqual(int(real.connector.current_state.type), 3)
        real.disconnected_elsewhere()  # the tunnel is down
        self.assertIn("record removed", real.log)
        for step in ("kill switch off", "ipv6 protection off", "split tunneling cleared"):
            self.assertNotIn(step, real.log)
        self.assertEqual(told, [True])

    def test_the_plugins_own_tear_down_runs_in_full_with_no_other_client(self):
        real = self.real_connector(on_record=True, owned=True)
        open(os.path.join(self.sys_net, "pvpnksintrf0"), "w").close()
        told = []
        real.protections.on_kept = lambda: told.append(True)
        real.log.clear()
        real.run(real.connector.disconnect())
        real.disconnected_elsewhere()
        for step in ("record removed", "kill switch off", "ipv6 protection off", "split tunneling cleared"):
            self.assertIn(step, real.log)
        self.assertEqual(told, [])

    def test_another_client_replacing_the_plugins_tunnel_keeps_its_kill_switch(self):
        # `protonvpn connect` takes the plugin's tunnel down and turns its own kill
        # switch on: the plugin's connection just ends, and its tear-down waits.
        for client in ("running", "gone"):
            with self.subTest(client=client):
                real = self.real_connector(on_record=True, owned=True)
                if client == "running":
                    self.app_starts()
                real.log.clear()
                real.disconnected_elsewhere()
                if client == "running":
                    self.assertEqual(real.log, [])
                else:  # nothing else there: the plugin's own tear-down, as before
                    self.assertIn("kill switch off", real.log)
                    self.assertIn("record removed", real.log)
                shutil.rmtree(self.proc)
                os.makedirs(self.proc)

    def test_settings_and_certificates_leave_another_clients_protections_alone(self):
        real = self.real_connector()
        self.app_tunnel_device_up()  # the app connected after the plugin started
        real.log.clear()
        real.run(real.connector.apply_settings(real.settings()))
        self.assertEqual(real.log, [])
        os.unlink(os.path.join(self.sys_net, "proton0"))
        real.run(real.connector.apply_settings(real.settings()))
        self.assertIn("kill switch off", real.log)  # no other client: Proton's own behaviour
        # Following the app's connection while it runs: none of it changes.
        self.app_starts()
        real = self.real_connector(on_record=True)
        real.run(real.connector.apply_settings(real.settings()))
        real.run(real.connector.update_credentials())
        self.assertEqual(real.log, [])

    def test_a_kill_switch_change_with_another_client_open_is_saved_for_the_next_connection(self):
        # The app sits in the tray, no tunnel up: it may be connecting with the kill
        # switch on, so the change waits, and the panel is told (heldForOtherClient).
        self.app_starts()
        real = self.real_connector()
        real.run(real.connector.apply_settings(real.settings(kill_switch=0)))
        real.run(real.connector.apply_settings(real.settings(kill_switch=2)))
        self.assertEqual(real.log, [])
        self.assertTrue(real.protections.take_held())
        self.assertFalse(real.protections.held)
        # With no other client, it applies straight away and nothing is held.
        shutil.rmtree(self.proc)
        os.makedirs(self.proc)
        real.run(real.connector.apply_settings(real.settings(kill_switch=2)))
        self.assertIn("kill switch on", real.log)
        self.assertFalse(real.protections.take_held())

    def test_overlapping_guarded_steps_unwrap_in_either_order(self):
        target = SimpleNamespace(step="real")
        for first_done in ("first", "second"):
            with self.subTest(first_done=first_done):
                a, b = [], []
                proton_client._shadow(target, "step", "first", a)
                proton_client._shadow(target, "step", "second", b)
                self.assertEqual(target.step, "second")
                done = (a, b) if first_done == "first" else (b, a)
                proton_client._undo_all(done[0])
                self.assertEqual(target.step, "second" if first_done == "first" else "first")
                proton_client._undo_all(done[1])
                self.assertEqual(target.step, "real")
                self.assertEqual(proton_client._SHADOWS, {})
        bare = SimpleNamespace()
        undo = []
        proton_client._shadow(bare, "step", "guarded", undo)
        proton_client._undo_all(undo)
        self.assertNotIn("step", bare.__dict__)

    def test_settings_after_the_plugins_own_connection_ended_leave_another_clients_alone(self):
        real = self.real_connector(on_record=True, owned=True)
        real.disconnected_elsewhere()  # the plugin's own tunnel ended
        self.app_tunnel_device_up()  # and the app connected since
        real.log.clear()
        real.run(real.connector.apply_settings(real.settings()))
        self.assertEqual(real.log, [])

    def test_settings_reach_the_plugins_own_connection(self):
        real = self.real_connector(on_record=True, owned=True)
        self.app_starts()
        real.log.clear()
        real.run(real.connector.apply_settings(real.settings()))
        real.run(real.connector.update_credentials())
        self.assertIn("kill switch off", real.log)
        self.assertIn("connection settings changed", real.log)
        self.assertIn("connection certificate changed", real.log)

    def test_the_plugin_starts_its_connector_through_the_guard(self):
        source = inspect.getsource(ProtonClient.start)
        self.assertIn("_start_connector(self.api,", source)
        self.assertNotIn("self.api.get_vpn_connector()", source)

    def test_the_library_still_starts_connectors_the_way_guarded(self):
        try:
            from proton.vpn.core.api import ProtonVPNAPI
            from proton.vpn.core.vpnconnector import VPNConnector
            from proton.vpn.connection import states
        except Exception:  # noqa: BLE001
            self.skipTest("Proton VPN library not installed")
        self.assertIn("VPNConnector.get(", inspect.getsource(ProtonVPNAPI.get_vpn_connector))
        self.assertIn("await connector.initialize_state()", inspect.getsource(VPNConnector.get.__func__))
        self.assertIn("initialize_state", VPNConnector.__dict__)
        source = inspect.getsource(VPNConnector.initialize_state)
        self.assertLess(source.index("self._set_ks_impl("), source.index("await self._update_state(state)"))
        self.assertLess(source.index("await self._update_state(state)"),
                        source.index("await self._apply_kill_switch_setting("))
        self.assertIn("kill_switch = self._current_state.context.kill_switch",
                      inspect.getsource(VPNConnector._apply_kill_switch_setting))
        self.assertIn("await self._current_state.run_tasks()", inspect.getsource(VPNConnector._update_state))
        # A context's own attribute stands in for the class-wide kill switch.
        context = states.StateContext()
        context.kill_switch = "guarded"
        self.assertEqual(context.kill_switch, "guarded")
        del context.__dict__["kill_switch"]
        self.assertIs(context.kill_switch, states.StateContext.kill_switch)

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

    def test_connect_at_login_stands_down_for_protections_that_appear_before_its_own(self):
        # Another Linux user's client turns the host-wide kill switch on after connect
        # at login checked, before Proton turned this connection's own on: every
        # later step leaves it alone. Once its own is on, what is in place may be
        # its own, so its own steps go ahead.
        log = []
        unverified = [False]
        guard = proton_client._LoginTunnelGuard(None)
        guard.unverified = lambda: unverified[0]
        self.assertFalse(guard.check())
        unverified[0] = True
        self.assertTrue(guard.check())
        ks = proton_client._GuardedKillSwitch(FakeKillSwitch(log), guard)
        asyncio.run(ks.enable())
        self.assertEqual(log, [])  # stood down, and stays so
        guard = proton_client._LoginTunnelGuard(None)
        guard.unverified = lambda: unverified[0]
        unverified[0] = False
        ks = proton_client._GuardedKillSwitch(FakeKillSwitch(log), guard)
        asyncio.run(ks.enable())
        self.assertTrue(guard.own_protections)
        unverified[0] = True  # its own kill switch, with no record yet
        self.assertFalse(guard.check())
        asyncio.run(ks.disable())
        self.assertEqual(log[-1:], ["kill switch off"])
        # The plugin wires the check to its record of whose protections are in place.
        source = inspect.getsource(ProtonClient)
        self.assertIn('guard.unverified = lambda: shared._protections_owner() in ("client", "unknown")', source)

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
