"""Adapter between python-proton-vpn-api-core and the Proton for Omarchy bridge.

Everything here runs on the bridge's single asyncio loop. `proton.*` is
imported lazily inside `ProtonClient.start()` so the bridge can still answer
`ping`/`diagnostics` (and report a missing dependency) when the Proton stack is
absent or broken.

The client never logs or stores credentials: login/2FA secrets are passed
straight into the API call and the local references are dropped.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import inspect
import ipaddress
import json
import logging
import os
import secrets
import stat
import threading
import time
from typing import Any, Callable

import keyring_guard
import split_tunnel
from protocol import ProtocolError, clean_text, connect_target, scrub_text
from server_index import FEATURE_BITS, Record, ServerIndex, feature_tags
from telemetry import TrafficMeter, detect_interface, read_totals
from updates import plugin_version

log = logging.getLogger("proton-for-omarchy.client")

CONNECT_TIMEOUT = 40.0
# Connect at login: wait this long for the network (DHCP, Wi-Fi) to come up
# before handing over to Proton, whose own reachability check gives up at once.
NETWORK_WAIT = 60.0
# Upper bound for a step that talks to Proton's API while holding the bridge
# lock (server refresh, certificate and config before connecting), so one slow
# request can never hold up a disconnect or sign-out indefinitely.
API_STEP_TIMEOUT = 25.0
SERVER_LIST_STARTUP_WAIT = 10.0
NETWORK_PROBE_TIMEOUT = 2.0
NETWORK_PROBE_INTERVAL = 2.0
# How long a tear-down step waits for NetworkManager to answer the plugin's own
# activation request before treating a proton0 that is up as another client's.
ACTIVATION_ANSWER_TIMEOUT = 10.0
DISCONNECT_TIMEOUT = 20.0
FIDO2_TIMEOUT = 120.0
MAX_DNS = 10

STATE_NAMES = {0: "disconnected", 1: "connecting", 2: "connected", 3: "disconnecting", 4: "error"}

ERROR_EVENTS = {
    "TwoFARequired": ("twofa_required", "Traffic blocked: hardware key authentication required"),
    "MaximumSessionsReached": ("max_sessions", "Maximum number of VPN sessions reached for your plan"),
    "AuthDenied": ("auth_denied", "The VPN server rejected the connection credentials"),
    "Timeout": ("timeout", "The VPN server did not respond in time"),
    "ExpiredCertificate": ("expired_certificate", "The VPN certificate expired; reconnect to refresh it"),
    "NotYetValidCertificate": ("clock_skew", "The VPN certificate is not valid yet; check the system clock"),
    "TunnelSetupFailed": ("tunnel_failed", "Could not set up the VPN tunnel"),
    "DeviceDisconnected": ("device_disconnected", "The VPN network device disappeared"),
    "UnexpectedError": ("unexpected", "Unexpected VPN error"),
}

# Settings that only take effect on a new connection.
RECONNECT_KEYS = {"protocol", "ipv6", "custom_dns"}
PAID_KEYS = {"netshield", "vpn_accelerator", "moderate_nat", "port_forwarding", "custom_dns", "split_tunneling"}
BOOL_FEATURE_KEYS = {"vpn_accelerator": "vpn_accelerator", "moderate_nat": "moderate_nat",
                     "port_forwarding": "port_forwarding"}


def _parse_modified(value) -> int:
    """ServerList.last_modified_time is an HTTP date string (or a number)."""
    try:
        if isinstance(value, (int, float)) and value > 0:
            return int(value * 1000)
        if isinstance(value, str) and value:
            from email.utils import parsedate_to_datetime
            ms = int(parsedate_to_datetime(value).timestamp() * 1000)
            if ms > 86_400_000:  # the library uses the epoch as "never fetched"
                return ms
    except Exception:  # noqa: BLE001
        pass
    return _now_ms()

MAX_LATENCY = 30
LATENCY_CONCURRENCY = 8
LATENCY_TIMEOUT = 1.0


def _now_ms() -> int:
    return int(time.time() * 1000)


def _logout_this_session_only(api):
    """While Proton's logout runs, keep what the Proton app shares with the
    plugin: Proton's logout deletes the settings file and disconnects the
    current tunnel, but the app uses the same settings file, and the tunnel may
    be one the app started (the plugin disconnects its own tunnel itself before
    this). The plugin's sign-out only ends the plugin's own session. Returns
    the undo. Hooks the library does not have (another version) are left
    alone, and Proton's own behaviour applies for them."""
    undo = []
    persistence = getattr(api, "_settings_persistence", None)
    if persistence is not None and callable(getattr(persistence, "delete", None)) \
            and hasattr(persistence, "_settings"):
        def forget_in_memory():
            persistence._settings = None  # the cached copy only; the file stays
        persistence.delete = forget_in_memory
        undo.append(lambda: persistence.__dict__.pop("delete", None))
    if callable(getattr(api, "get_vpn_connector", None)):
        class _LeaveTunnel:
            async def disconnect(self):
                return None

        async def connector_for_logout():
            return _LeaveTunnel()
        api.get_vpn_connector = connector_for_logout
        undo.append(lambda: api.__dict__.pop("get_vpn_connector", None))

    def restore():
        for step in undo:
            step()
    return restore


# Every Proton VPN tunnel (WireGuard, OpenVPN, Stealth), whichever client started
# it, runs on this one NetworkManager device, so it shows a tunnel the process's
# own connector does not know about (one the official app started later).
TUNNEL_DEVICE = "proton0"


PROC_SELF_NET_NS = "/proc/self/ns/net"
# The host's network namespace has this fixed inode number on kernels that number
# their initial namespaces (NET_NS_INIT_INO); on older ones it has none. No other
# namespace can have it (theirs are numbered from 0xF0000000 up).
HOST_NET_NAMESPACE = f"net:[{0xEFFFFFF9}]"
NM_BUS_NAME = "org.freedesktop.NetworkManager"
NM_DEVICE_INTERFACE = "org.freedesktop.NetworkManager.Device"
NM_ACTIVE_INTERFACE = "org.freedesktop.NetworkManager.Connection.Active"
NM_DEVICE_TYPE_WIREGUARD = 29
NM_ANSWER_MS = 2000


def _host_network_in_view() -> bool:
    """Whether this process is in the host's own network namespace, where Proton's
    devices are (NetworkManager, reached over the system bus, is the host's
    whatever namespace a process is in). Proven only by the host's fixed namespace
    number: sharing a namespace with other processes, this user's session
    included, never shows it is the host's."""
    try:
        return os.readlink(PROC_SELF_NET_NS) == HOST_NET_NAMESPACE
    except OSError:
        return False


def _interface_names() -> list[str] | None:
    """The network devices of this process's own namespace, from the kernel itself
    (not /sys/class/net, which shows the namespace of whoever mounted it)."""
    import socket  # noqa: PLC0415
    try:
        return [name for _, name in socket.if_nameindex()]
    except OSError:
        return None


def _nm_managed_objects() -> dict | None:
    """NetworkManager's managed D-Bus objects (read-only), or None when it
    cannot be asked or does not answer in time."""
    try:
        from gi.repository import Gio, GLib  # noqa: PLC0415 - Proton's library needs it too
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        reply = bus.call_sync(NM_BUS_NAME, "/org/freedesktop", "org.freedesktop.DBus.ObjectManager",
                              "GetManagedObjects", None, GLib.VariantType("(a{oa{sa{sv}}})"),
                              Gio.DBusCallFlags.NO_AUTO_START, NM_ANSWER_MS, None)
        objs = reply.unpack()[0]
        return objs if isinstance(objs, dict) else None
    except Exception:  # noqa: BLE001 - no bus, no NetworkManager, no answer
        return None


def _nm_device_names() -> list[str] | None:
    """The devices NetworkManager has, which is where Proton puts its tunnel and
    protections, asked over the system bus (read-only). None when it cannot be
    asked or does not answer in time."""
    objs = _nm_managed_objects()
    if objs is None:
        return None
    names = []
    for interfaces in objs.values():
        device = interfaces.get(NM_DEVICE_INTERFACE)
        if device is not None:
            name = device.get("Interface")
            if not isinstance(name, str):
                return None  # a device whose name cannot be read: the list is incomplete
            names.append(name)
    return names


def _nm_tunnel_is_own(own_uuid: str, allow_unactivated_wireguard: bool = False) -> bool:
    """Whether NetworkManager's proton0 device belongs to this connection's own
    profile. WireGuard profiles cause NetworkManager to create and auto-activate
    proton0 during setup(), before start_connection_async() is called."""
    if not own_uuid:
        return False
    objs = _nm_managed_objects()
    if objs is None:
        return False
    found = None
    for interfaces in objs.values():
        device = interfaces.get(NM_DEVICE_INTERFACE)
        if device is not None and device.get("Interface") == TUNNEL_DEVICE:
            if found is not None:
                return False
            found = device
    if found is None:
        return False  # proton0 exists outside NetworkManager
    active_path = found.get("ActiveConnection")
    if isinstance(active_path, str) and active_path and active_path != "/":
        active_obj = objs.get(active_path)
        active = active_obj.get(NM_ACTIVE_INTERFACE) if isinstance(active_obj, dict) else None
        return isinstance(active, dict) and active.get("Uuid") == own_uuid
    if allow_unactivated_wireguard and active_path == "/" \
            and found.get("DeviceType") == NM_DEVICE_TYPE_WIREGUARD:
        return True
    return False


def _net_devices() -> list[str] | None:
    """The host's network device names, or None when they cannot be told: then
    any of them may be there. In the host's own namespace the kernel lists them;
    anywhere else (a sandbox, a container, or a kernel that does not number the
    host's namespace) only NetworkManager can say."""
    if _host_network_in_view():
        names = _interface_names()
        if names is not None:
            return names
    return _nm_device_names()


def _tunnel_device_up() -> bool:
    """Whether proton0 is there; if that cannot be told, it may be."""
    names = _net_devices()
    return names is None or TUNNEL_DEVICE in names


# Proton's kill switch is one set of NetworkManager connections shared by every
# Proton client, and it cannot tell who turned it on: a client that finds it on
# leaves it as it is. The official app turns it on before its tunnel device
# appears, so while another Proton client runs, the shared kill switch may be its.
OTHER_CLIENT_NAMES = frozenset({"protonvpn-app", "protonvpn"})  # the official app, the CLI
OTHER_CLIENT_MODULES = {"proton.vpn.app": "protonvpn-app", "proton.vpn.cli": "protonvpn"}
PROC = "/proc"
PROC_MOUNTS = "/proc/self/mounts"
PROC_SELF_PID_NS = "/proc/self/ns/pid"
# The kernel's own PID namespace, the host's, has this fixed inode number
# (PROC_PID_INIT_INO); every other one, a sandbox's or a container's, has another.
HOST_PID_NAMESPACE = f"pid:[{0xEFFFFFFC}]"
CMDLINE_MAX_BYTES = 65536
CMDLINE_MAX_ARGS = 256


def _client_may_connect(name: str, rest: list[str]) -> bool:
    """Whether the process can change what Proton clients share. Every CLI command
    can, `protonvpn status` included: starting Proton's connector resets the kill
    switch and split tunneling when no connection is recorded. Only its help can't."""
    if name != "protonvpn":
        return True  # the app: running is enough, it may connect at any moment
    if "--help" in rest or "-h" in rest:
        return False
    return any(not a.startswith("-") for a in rest)  # no command: it prints its help


PYTHON_VALUE_OPTIONS = ("-W", "-X", "--check-hash-based-pycs")  # the interpreter's options that take a value


def _is_other_client(args: list[str]) -> bool:
    if not args:
        return False
    first = os.path.basename(args[0])
    if first in OTHER_CLIENT_NAMES:
        return _client_may_connect(first, args[1:])
    if not first.startswith("python"):
        return False
    for i in range(1, len(args)):  # the interpreter's own options come first
        arg = args[i]
        if arg == "-m":  # python -m proton.vpn.app.gtk
            module = args[i + 1] if i + 1 < len(args) else ""
            for prefix, name in OTHER_CLIENT_MODULES.items():
                if module == prefix or module.startswith(prefix + "."):
                    return _client_may_connect(name, args[i + 2:])
            return False
        if arg == "-c":
            return False
        if arg.startswith("-") or (i > 1 and args[i - 1] in PYTHON_VALUE_OPTIONS):
            continue  # an option, or the value of -W / -X
        name = os.path.basename(arg)  # python -s /usr/bin/protonvpn-app
        return name in OTHER_CLIENT_NAMES and _client_may_connect(name, args[i + 1:])
    return False


def _processes_hidden() -> bool:
    """Whether /proc hides other users' processes (mounted with hidepid): then a
    Proton client another user runs cannot be seen, let alone told apart. One
    that cannot be told is taken as hiding them."""
    try:
        with open(PROC_MOUNTS, "rb") as fh:
            mounts = fh.read(1 << 20).decode("utf-8", "replace").splitlines()
    except OSError:
        return True
    options = None
    for line in mounts:  # the last mount on /proc is the one in view
        fields = line.split()
        if len(fields) >= 4 and fields[1] == "/proc":
            options = fields[3].split(",") if fields[2] == "proc" else None
    if options is None:
        return True  # no proc on /proc: nothing in view can be told
    if any(o in ("hidepid=0", "hidepid=off") for o in options) \
            or not any(o.startswith("hidepid=") for o in options):
        return False
    # Members of the group named by gid= see every process.
    exempt = [o[4:] for o in options if o.startswith("gid=")]
    try:
        groups = {os.getegid(), *os.getgroups()}
        return not any(int(g) in groups for g in exempt)
    except (OSError, ValueError):
        return True


def _host_processes_out_of_view() -> bool:
    """Whether the host's processes may be out of view: unless this process is in
    the host's own PID namespace, a sandbox or container shows only its own (its
    /proc can look complete, NSpid a single entry). A /proc that belongs to
    another namespace than this process's has no /proc/self, and one that cannot
    be read cannot prove anything either: both count as out of view."""
    try:
        return os.readlink(PROC_SELF_PID_NS) != HOST_PID_NAMESPACE
    except OSError:
        return True


def _other_client_running() -> bool:
    """Whether another Proton VPN client (the official app, or a CLI command other
    than its help) is running, or may be: the kill switch is one for the whole
    host, so a client of any user counts, and a process that cannot be read, or
    processes hidden from view, may be one. Each process's program, module or
    CLI command is compared in memory; nothing is logged or kept."""
    me = str(os.getpid())
    uid = os.getuid()
    if _processes_hidden() or _host_processes_out_of_view():
        return True  # another user's client cannot be seen: one may be running
    try:
        entries = os.listdir(PROC)
    except OSError:
        return True  # cannot be told: one may be running
    for name in entries:
        if not name.isdigit() or name == me:
            continue
        try:
            with open(os.path.join(PROC, name, "cmdline"), "rb") as fh:
                raw = fh.read(CMDLINE_MAX_BYTES)
        except (FileNotFoundError, ProcessLookupError):
            continue  # it exited meanwhile
        except OSError:
            # Unreadable (a client run by another user, or as root, sets the same
            # host-wide kill switch): whose it is cannot be told.
            return True
        args = [a.decode("utf-8", "replace") for a in raw.split(b"\0")[:CMDLINE_MAX_ARGS] if a]
        if _is_other_client(args):
            return True
        if _is_plugin_bridge(args):
            # This plugin, run by another Linux user (or root): a Proton client of
            # its own. This user's other bridges share the plugin's records.
            try:
                if os.stat(os.path.join(PROC, name)).st_uid != uid:
                    return True
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError:
                return True
    return False


def _is_plugin_bridge(args: list[str]) -> bool:
    """This plugin's bridge (python3 -I -u <plugin>/backend/bridge.py)."""
    if not args or not os.path.basename(args[0]).startswith("python"):
        return False
    for arg in args[1:]:
        if arg.startswith("-"):
            continue
        parts = arg.split("/")
        return len(parts) >= 3 and parts[-1] == "bridge.py" and parts[-2] == "backend" \
            and "proton-for-omarchy" in parts[-3]
    return False


def _another_client_active() -> bool:
    return _tunnel_device_up() or _other_client_running()


# The dummy interfaces Proton's kill switch and IPv6 leak protection bring up
# (its NetworkManager and WireGuard kill switches alike), routed and permanent
# variants included: while one is there, that protection is in place.
PROTECTION_DEVICE_PREFIXES = ("pvpnksintrf", "pvpnrouteintrf", "ipv6leakintrf")
# The one a Permanent Kill Switch brings back at every boot, before any connection
# (Proton's routed kill switch is there only while a connection is set up or up,
# and its IPv6 leak protection is never permanent).
PERMANENT_KILL_SWITCH_DEVICE = "pvpnksintrf1"
KILL_SWITCH_DEVICE_PREFIXES = ("pvpnksintrf", "pvpnrouteintrf")  # the kill switch itself, not IPv6
# Proton's connection record is a few hundred bytes; a read that catches it being
# written is tried again a few times before ownership counts as unknown.
OWN_WRITE_KEY = "proton_for_omarchy_write"  # a random value in the plugin's own ownerless record
RECORD_MAX_BYTES = 65536
RECORD_SETTLE_TRIES = 10
RECORD_SETTLE_DELAY = 0.05
# Proton's write takes microseconds: a record still unreadable a second after it
# was last written is no write in progress but one left broken (a client killed
# mid-write), which Proton's own load reads as no record at all.
RECORD_STALE_NS = 1_000_000_000


def _boot_time() -> float | None:
    """When this boot began (the kernel's btime), or None if unknown."""
    try:
        with open(os.path.join(PROC, "stat"), encoding="ascii") as fh:
            for line in fh:
                if line.startswith("btime "):
                    return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _this_boot(written_ns) -> bool:
    """Whether a record written at this time (ns) is from this boot, or may be."""
    boot = _boot_time()
    return boot is None or written_ns is None or written_ns >= boot * 1e9


def _protections_in_place() -> bool:
    names = _net_devices()
    if names is None:
        return True  # cannot be told: they may be
    return any(name.startswith(PROTECTION_DEVICE_PREFIXES) for name in names)


def _protections_unexplained(kill_switch_setting) -> bool:
    """Protections in place that this user's Kill Switch setting does not
    account for, with no connection on record to say whose they are. Proton
    names the devices of a permanent kill switch with a 1 and the others with a
    0, and the kill switch is host-wide: another Linux user's or root's client,
    connecting or not, brings up the same ones. Only the full permanent one,
    while this user's setting is Permanent, is accounted for: it comes back with
    every boot and before any connection. Anything that cannot be read counts."""
    names = _net_devices()
    if names is None:
        return True
    try:
        permanent = kill_switch_setting is not None and int(kill_switch_setting) == 2
    except (TypeError, ValueError):
        permanent = False
    for name in names:
        if name.startswith(PROTECTION_DEVICE_PREFIXES) and not (permanent and name == PERMANENT_KILL_SWITCH_DEVICE):
            return True
    return False


def _stand_down_error(guard: "_LoginTunnelGuard | None" = None) -> ProtocolError:
    if guard._other_tunnel_up() if guard is not None else _tunnel_device_up():
        return ProtocolError("already_connected", "A VPN connection is already up")
    if guard is not None and guard.kill_switch_on:
        # Proton turned the kill switch on for this connection before the other
        # client appeared. It may be that client's by now too, so it stays on:
        # traffic is blocked, which the user is told about.
        return ProtocolError("other_client_blocking",
                             "Another Proton VPN client is running; the kill switch stays on")
    return ProtocolError("other_client", "Another Proton VPN client is running")


def _refused_activation(message: str):
    """An already-failed NetworkManager activation, the kind Proton's backend
    handles by removing the profile it just added and reporting the failure."""
    import concurrent.futures
    try:
        from gi.repository import GLib
        error: Exception = GLib.Error(message)
    except Exception:  # noqa: BLE001 - no GLib: Proton's backend is not this one either
        error = RuntimeError(message)
    future = concurrent.futures.Future()
    future.set_running_or_notify_cancel()
    future.set_exception(error)
    return future


class _StepGuard:
    """Stands in for the login guard for one of Proton's automatic steps: each
    call that would change what Proton clients share asks first, and once
    another client is seen, the calls that follow leave it as it is."""

    def __init__(self, other_client: Callable[[], bool]) -> None:
        self._other_client = other_client
        self.tripped = False
        self.kill_switch_on = False

    async def stand_down(self) -> bool:
        if not self.tripped:
            try:
                seen = self._other_client()
                if inspect.isawaitable(seen):
                    seen = await seen
            except Exception:  # noqa: BLE001 - whose it is cannot be told: left alone
                log.warning("could not tell whether another Proton VPN client is involved")
                seen = True
            if seen:
                self.tripped = True
        return self.tripped


_MISSING = object()
# Wrappers on one object's attribute, as layers: two steps can overlap (a setting
# saved while a certificate refresh runs) and finish in either order.
_SHADOWS: dict[tuple[int, str], list] = {}


def _shadow(obj, name: str, value, undo: list) -> None:
    """Sets an attribute on this one object (a context, a connection, the
    connector). Its undo takes off this layer only: the attribute becomes the
    newest layer still on, or what was there before the first one."""
    key = (id(obj), name)
    entry = _SHADOWS.get(key)
    if entry is None:  # [the object (keeps its id taken), what was there, layers]
        entry = _SHADOWS[key] = [obj, obj.__dict__.get(name, _MISSING), []]
    entry[2].append(value)
    setattr(obj, name, value)

    def restore():
        layers = entry[2]
        for i in range(len(layers) - 1, -1, -1):
            if layers[i] is value:
                del layers[i]
                break
        else:
            return
        top = layers[-1] if layers else entry[1]
        if top is _MISSING:
            obj.__dict__.pop(name, None)
        else:
            setattr(obj, name, top)
        if not layers:
            _SHADOWS.pop(key, None)
    undo.append(restore)


class _SharedProtections:
    """Keeps the plugin's connector from changing what another Proton client set
    up: the shared kill switch and IPv6 leak protection, split tunneling and the
    connection record, which Proton's connector changes on its own as it starts,
    follows a connection and applies settings.

    - As it starts, with no connection on record (another client still
      connecting, say), the first state's tasks turn the kill switch off and clear
      split tunneling: left as they are while a Proton tunnel is up or another
      client runs.
    - A connection found on record at the start that the plugin did not start is
      another client's: the connector follows it, but none of its automatic
      steps (the start, the tear-down when it ends, settings, certificates)
      touches it, whether or not that client still runs. Only the user
      disconnecting or replacing it from the panel tears it down, and then only
      when that client is not running to do so itself. If it drops, Proton's
      record of it stays, and while its kill switch or IPv6 protection is in
      place, steps with no connection of the plugin's own leave them alone,
      after a shell restart too (left_by_other_client).
    - A setting saved, or a certificate refreshed, while the plugin has no
      connection of its own up (or follows another client's): Proton applies it
      to the kill switch, split tunneling and the current connection, which are
      then left as they are while another client is active.

    The plugin's own connections, and every step while no other client is
    active, reach Proton's kill switch directly, as before."""

    def __init__(self) -> None:
        self.foreign = None  # the other client's connection, found on record at the start
        self.releasing = None  # ... once the user disconnected or replaced it from the panel
        self.held = False  # a setting or certificate step was left undone for another client
        self._persistence = None  # Proton's connection record, shared by every client
        self.taking_over = False  # the user changes the Kill Switch from the panel
        self._last_type: int | None = None
        self._snapshots: list[dict] = []  # per connection: the record when it appeared, its id
        self._started = False
        self._start_undo: list[Callable[[], None]] | None = None
        self.on_kept: Callable[[], None] | None = None  # told when a tear-down left protections on
        self._own: list = []  # connections this process's connector brought up
        self.kill_switch_setting = None  # this user's (Proton's KillSwitchSetting), once known

    def _other_client_check(self, state, applying: bool = False,
                            ended_elsewhere: bool = False) -> Callable[[], bool] | None:
        """What tells that another client is involved in a step for this state,
        or None for a step on the plugin's own connection (its own tear-down
        included), which is left to Proton."""
        context = getattr(state, "context", None)
        connection = getattr(context, "connection", None)
        setting = getattr(context, "kill_switch_setting", None)
        if setting is not None:
            self.kill_switch_setting = setting  # what this step applies
        if ended_elsewhere and connection is not None and connection is not self.foreign:
            # The plugin's own connection ended without a disconnect of its own:
            # another client replacing it (a CLI connect, say) has its kill switch
            # on by now, so Proton's tear-down is left to that client while it runs.
            return _other_client_running
        if connection is None or (applying and int(getattr(state, "type", -1)) == 0):
            return self._another_client_involved  # no connection of the plugin's own is up
        if connection is self.foreign:
            if self.releasing is connection:
                # The user disconnects or replaces it from the panel: Proton's
                # clean-up runs unless that client is there to do its own.
                return _other_client_running
            # Nothing else of the plugin's touches it, whether or not that client
            # still runs (the CLI exits once connected): a tunnel that drops keeps
            # that client's kill switch on, as a kill switch should.
            return _always
        return None

    def _found_not_own(self, connection) -> bool:
        """A connection found on record at the start that the plugin did not
        start: its id is not the plugin's, or it has none (or an invalid one) and
        the record is not the plugin's own failed connect."""
        connection_id = _connection_id(connection)
        if connection_id:
            return connection_id != _read_owned_id()
        return not self._own_empty(self._record())

    def adopt(self, connection) -> None:
        """A connection this process's connector brought up (it starts in
        Connecting, which only the plugin's own connect or server switch
        reaches), or one found at the start that the plugin's marker names."""
        if connection is not None and connection is not self.foreign \
                and not any(c is connection for c in self._own):
            self._own.append(connection)
            del self._own[:-8]

    def brought_up(self, connection) -> bool:
        return connection is not None and connection is not self.foreign \
            and any(c is connection for c in self._own)

    def _mark_own(self, state, connection) -> None:
        """A connection the plugin's connector brought up is the plugin's own,
        marked as such as soon as it has an id (connecting, connected, or failed
        with Proton's record of it saved), even when the connect that asked for it
        was cancelled meanwhile: it is never taken for another client's. Only a
        connection bound to the plugin's own connect is marked, never one it
        follows (another client's, whose updates run no step to stand down)."""
        if not self.brought_up(connection) or int(getattr(state, "type", -1)) not in (1, 2, 4):
            return
        connection_id = _connection_id(connection)
        if connection_id and connection_id != _read_owned_id():
            _write_owned_id(connection_id)

    def is_foreign(self, connection) -> bool:
        return connection is not None and connection is self.foreign

    def left_by_other_client(self) -> bool:
        """Another client's connection ended without its own clean-up (it dropped
        while the plugin left it alone, or that client was stopped), and its kill
        switch or IPv6 leak protection is still in place. Proton's connection
        record, which only a clean-up removes, still names that connection, and
        it outlives a shell restart, which the plugin's memory of it does not."""
        return self._protections_owner() in ("client", "unknown")

    def _protections_owner(self) -> str | None:
        """Whose the protections in place are: None (none in place, or no record
        to go by), "own" (the plugin's), "client" (another client of this user,
        by Proton's record of its connection, which only this user's clients
        write) or "unknown" (no connection of this boot on record, and not what
        this user's Kill Switch setting brings up: another Linux user's or root's
        client, say)."""
        if not _protections_in_place():
            return None
        if self._persistence is None:
            return "unknown"  # no record to go by: whose they are cannot be told
        verdict = self._record_verdict()
        if verdict is True:
            return "client"
        if verdict is False:
            # The record names the plugin's connection, which proves that
            # connection, not the devices: with the Kill Switch Off, Proton keeps a
            # kill switch only while a connection is being set up or switched, so
            # one still in place may be another Linux user's.
            return "unknown" if self._kill_switch_off_but_on() else "own"
        return "unknown" if self._unexplained() else None

    def _kill_switch_off_but_on(self) -> bool:
        try:
            off = self.kill_switch_setting is not None and int(self.kill_switch_setting) == 0
        except (TypeError, ValueError):
            off = False
        if not off:
            return False
        names = _net_devices()
        if names is None:
            return True
        return any(name.startswith(KILL_SWITCH_DEVICE_PREFIXES) for name in names)

    def _record_verdict(self):
        """True: the record names another client's connection of this boot (or
        cannot be read). False: the plugin's own. None: no connection of this
        boot on record."""
        record = self._record()
        if record[0] == "partial":
            # Being written, or left unreadable (a client killed mid-write, a read
            # error): whose it is cannot be told, so it stays. Only one from before
            # this boot names no connection of this boot.
            return True if _this_boot(record[1]) else None
        if record[0] != "valid":
            # No connection on record: another Linux user's or root's client
            # (the kill switch is host-wide), connecting or connected, never
            # writes this user's record.
            return None
        if not record[1]:
            # Complete, but naming no connection: a connect that failed before
            # Proton set it up saves that. The plugin's own is noted as such;
            # another client's, or one whose writer cannot be told, keeps them.
            if self._own_empty(record):
                return False
            return True if _this_boot(record[2]) else None
        if record[1] == _read_owned_id():
            return False
        # A record from before this boot names no connection of this boot: the
        # plugin's own, say, from a shutdown while connected, whose marker went
        # with the boot. A permanent kill switch that came back is the setting's.
        return True if _this_boot(record[2]) else None

    def _unexplained(self) -> bool:
        return _protections_unexplained(self.kill_switch_setting)

    def _record(self) -> tuple:
        """Proton's record: ("absent",), ("valid", connection id, written at in
        ns), or ("partial", written at, size) for one that cannot be read. Proton
        writes it in place (truncate, then write), so a read can catch it empty
        or half-written while another client saves its connection."""
        persistence = self._persistence
        path = getattr(persistence, "_connection_file_path", None) if persistence is not None else None
        if not isinstance(path, str):
            try:  # a stand-in without a file
                record = persistence.load() if persistence is not None else None
            except Exception:  # noqa: BLE001
                return ("partial", None, None)
            if record is None:
                return ("absent",)
            current = getattr(record, "connection_id", None)
            return ("valid", current if isinstance(current, str) else "", None)
        try:
            before = os.stat(path)
        except FileNotFoundError:
            return ("absent",)
        except OSError:
            return ("partial", None, None)
        try:
            fd = _open_regular(path) if stat.S_ISREG(before.st_mode) else None
            if fd is None:
                raise ValueError("not a record file")  # never waited on: a FIFO, a device
            with os.fdopen(fd, "rb") as fh:
                data = json.loads(fh.read(RECORD_MAX_BYTES).decode("utf-8"))
            after = os.stat(path)
            current = data.get("connection_id") if isinstance(data, dict) else None
        except Exception:  # noqa: BLE001 - unreadable (a nested one, say): whose it is is unknown
            return ("partial", before.st_mtime_ns, before.st_size)
        if (after.st_mtime_ns, after.st_size) != (before.st_mtime_ns, before.st_size):
            return ("partial", after.st_mtime_ns, after.st_size)  # rewritten while read
        # Complete, but naming no connection (""): nobody's, so no sign of another.
        return ("valid", current if isinstance(current, str) else "", after.st_mtime_ns)

    @staticmethod
    def _broken_as_absent(record: tuple) -> tuple:
        """A record unreadable for over a second, as Proton's own load reads it
        (no record). The plugin never takes that as proof that nobody owns it."""
        if record[0] == "partial" and record[1] is not None and time.time_ns() - record[1] > RECORD_STALE_NS:
            return ("absent",)
        return record

    def _own_empty(self, record: tuple) -> bool:
        path = getattr(self._persistence, "_connection_file_path", None) if self._persistence is not None else None
        return _own_empty_record(record, path)

    def _entry(self, connection) -> dict | None:
        return next((e for e in self._snapshots if e["connection"] is connection), None)

    def note(self, connection) -> None:
        """The record as it was when this connection first appeared, and the
        connection's id while it has one: Proton clears it (stop, removing the
        record) before the rest of a tear-down, which still needs it."""
        if connection is None:
            return
        entry = self._entry(connection)
        if entry is None:
            entry = {"connection": connection, "record": self._record(), "id": "", "removed": False}
            self._snapshots.append(entry)
            del self._snapshots[:-8]  # the current connection and a few before it
        self._id_of(connection, entry)

    def _id_of(self, connection, entry: dict | None = None) -> str:
        entry = entry if entry is not None else self._entry(connection)
        live = _connection_id(connection)
        if entry is None:
            return live
        if live:
            entry["id"] = live
        return entry["id"]

    async def superseded(self, connection, ending: bool = False) -> bool:
        """Since this connection appeared, Proton's record changed for another one:
        another client connected (the CLI may have exited already), so the record
        and the protections are that connection's, never this one's to clean up,
        change or write over. Unless ownership is clear, the step waits for it:
        a record being written is read again, and one that still cannot be read,
        or that is gone while another client runs (connecting, its record not yet
        written), counts as another connection's. So does a tunnel that is up,
        or another client that runs, after this connection removed its own
        record (another client's, or one connecting, its record not yet
        written). A record that was already there when this
        connection appeared (one from before a reboot) is no sign.

        While the connection ends (its tear-down, or Error; not a server switch,
        whose next connection Proton protects anyway), some records that have
        not changed are no sign of its own either: none, for a connection that
        never had an id (it failed before Proton set it up, or Proton removed
        its profile), so while another client is involved, nothing is its own to
        change; and one from this boot naming another connection, which was
        there when this connection appeared, while a tunnel is up or another
        client runs (a tunnel the connector did not know about)."""
        entry = self._entry(connection)
        connection_id = self._id_of(connection, entry)
        if not connection_id:
            return ending and self._another_client_involved()
        if self._persistence is None:
            # No record to go by (another library version): whether another
            # connection took over cannot be told while another client is active.
            return _another_client_active()
        before = entry["record"] if entry is not None else None
        removed = entry is not None and entry["removed"]
        others = before is not None and before[0] == "valid" and bool(before[1]) \
            and before[1] not in (connection_id, _read_owned_id()) and _this_boot(before[2])
        suspect = ending and (removed or others)
        for attempt in range(RECORD_SETTLE_TRIES):
            raw = self._record()
            if before is not None and raw == before and raw[0] != "partial":
                if suspect and _other_client_running():
                    # This connection removed its own record (or the record is
                    # another connection's), and another client runs: it may be
                    # connecting, its kill switch already on and its record not yet
                    # written, so ownership is unresolved.
                    return True
                if not (suspect and _tunnel_device_up()):
                    return False
                # proton0 after this connection's own stop: once it has had a
                # moment to go, it is another client's tunnel.
            else:
                # A partial record is unresolved even when it is the baseline: it
                # is read again until it settles.
                if self._broken_as_absent(raw) != raw:
                    # Unreadable for over a second: no write in progress, but whose
                    # it is cannot be told. One that broke since this connection
                    # appeared was another writer's; one that was already like this
                    # is no sign by itself, but another client that is active may
                    # own the protections all the same.
                    if before is not None and raw == before:
                        # Only one from before this boot is nobody's by itself.
                        return _this_boot(raw[1]) or _another_client_active()
                    return True
                record = raw
                if record[0] == "valid":
                    if not record[1]:  # naming no connection: not this one's write
                        return not self._own_empty(record)
                    return record[1] not in (connection_id, _read_owned_id())
                if record[0] == "absent":
                    # A record that named a connection has gone (or broke): a client
                    # connecting has none yet, so while one runs it may be its turn.
                    return before is not None and before[0] == "valid" and _other_client_running()
            if attempt + 1 < RECORD_SETTLE_TRIES:
                await asyncio.sleep(RECORD_SETTLE_DELAY)
        return True  # still unreadable, or a tunnel still up: whose it is is unknown

    def _unless_superseded(self, check, connection, ending: bool = False) -> Callable[[], Any]:
        """Every step for this connection stands down, whoever's it was and
        whatever ended it, once another connection is on record. Asked again
        before each shared operation (another client can take over between two
        of them); once it stands down, the step stays stood down (_StepGuard)."""
        async def other_client() -> bool:
            if check is not None and check():
                return True
            return await self.superseded(connection, ending)
        return other_client

    def rebase(self, connection, removed: bool) -> None:
        """The step's own record change for this connection (Proton removing it
        in a tear-down, or writing it): the new baseline, so the next check does
        not take it for another client's. Each counts only if it took place: a
        removal if the record is gone, a write if it names this connection."""
        entry = self._entry(connection)
        if entry is None:
            return
        record = self._record()
        if removed and record == ("absent",):
            entry["record"], entry["removed"] = record, True
        elif not removed and record[0] == "valid" and (
                (record[1] and record[1] in (self._id_of(connection, entry), _connection_id(connection)))
                or self._own_empty(record)):
            # Its own write: naming this connection, or naming none and bound to
            # the plugin's own ownerless write (_own_write). Any other is left unresolved.
            entry["record"], entry["removed"] = record, False

    def _another_client_involved(self) -> bool:
        if self.taking_over:
            # The user's own Kill Switch change: theirs to make over what this
            # user's other clients left, never over protections nobody of this
            # user's can be shown to own (another Linux user's, or root's).
            return _another_client_active() or self._protections_owner() == "unknown"
        return _another_client_active() or self.left_by_other_client()

    def release_foreign(self, connection) -> None:
        """The user disconnects or replaces the connection from the panel. It
        stays released until it has ended: a cancel, a timeout or a later action
        can finish the user's request after the call that made it returned."""
        if self.is_foreign(connection):
            self.releasing = connection

    def _guard(self, context, connection, connector, check, undo: list) -> _StepGuard:
        guard = _StepGuard(check)
        for attr, factory in (("kill_switch", _GuardedKillSwitch), ("split_tunneling", _GuardedSplitTunneling)):
            inner = getattr(context, attr, None)
            if inner is not None:
                _shadow(context, attr, factory(inner, guard), undo)
        inner = getattr(connector, "_split_tunneling", None) if connector is not None else None
        if inner is not None:  # apply_settings uses the connector's own
            _shadow(connector, "_split_tunneling", _GuardedSplitTunneling(inner, guard), undo)
        if connection is not None:
            for name in ("add_persistence", "remove_persistence", "update_settings", "update_credentials"):
                original = getattr(connection, name, None)
                if callable(original):
                    step = _unless_tripped(guard, original)
                    if name in ("add_persistence", "remove_persistence"):
                        step = self._rebasing(step, guard, connection, name == "remove_persistence")
                    _shadow(connection, name, step, undo)
            persistence = getattr(connection, "_connection_persistence", None)
            if persistence is not None:
                self._bind_record_writes(persistence, connection, undo)
        return guard

    def _bind_record_writes(self, persistence, connection, undo: list) -> None:
        """The record is written and removed for this connection only over a record
        the step may replace, decided on that very record at the write itself
        (_swap_in_record, _take_out_record), never on an earlier look at the path."""
        def replaceable(record: tuple) -> bool:
            written = record[2] if record[0] == "valid" else record[1]
            if not _this_boot(written):
                return True  # from before this boot: nobody's connection now
            if record[0] != "valid":
                return False  # being written, or broken: whose it is is unknown
            entry = self._entry(connection)
            if entry is not None and entry.get("record") == record:
                return True  # unchanged since this connection appeared, or its own last write
            return bool(record[1]) and record[1] in self._own_ids(connection)

        save = getattr(persistence, "save", None)
        if callable(save):
            def bound_save(params, _save=save):
                if _own_write(persistence, params, replaceable):
                    return None
                return _save(params)
            _shadow(persistence, "save", bound_save, undo)
        remove = getattr(persistence, "remove", None)
        if callable(remove):
            def bound_remove(_remove=remove):
                if _own_remove(persistence, replaceable):
                    return None
                return _remove()
            _shadow(persistence, "remove", bound_remove, undo)

    def _own_ids(self, connection) -> set:
        """Ids of connections the plugin brought up (this one, and those before it
        on a server switch), and the one its marker names."""
        ids = {_connection_id(connection), self._id_of(connection), _read_owned_id()}
        ids.update(_connection_id(c) for c in list(self._own))
        ids.discard("")
        return ids

    def _rebasing(self, step, guard: _StepGuard, connection, removed: bool):
        async def call(*args, **kwargs):
            result = await step(*args, **kwargs)
            if not guard.tripped:
                self.rebase(connection, removed)
            return result
        return call

    def install(self, connector) -> None:
        protections = self
        self._persistence = getattr(connector, "_connection_persistence", None)
        if self._persistence is None:
            try:  # another version of the library: the record is still where Proton keeps it
                from proton.vpn.connection.persistence import ConnectionPersistence
                self._persistence = ConnectionPersistence()
            except Exception:  # noqa: BLE001
                log.warning("Proton's connection record cannot be found")
        record_path = getattr(self._persistence, "_connection_file_path", None)
        if isinstance(record_path, str):
            try:
                _recover_side_records(record_path)
            except Exception:  # noqa: BLE001
                log.warning("could not look for set-aside connection records")
        update = connector._update_state

        async def update_state(state, *args, **kwargs):
            context = getattr(state, "context", None)
            connection = getattr(context, "connection", None)
            starting = not protections._started
            if starting:
                protections._started = True
                if connection is not None and protections._found_not_own(connection):
                    protections.foreign = connection
                else:
                    protections.adopt(connection)  # the marker names it: the plugin's own
            previous, protections._last_type = protections._last_type, int(getattr(state, "type", -1))
            if protections._last_type == 1:
                protections.adopt(connection)
            # Connecting or connected straight to disconnected, with no Disconnecting
            # in between (the plugin's own disconnect, a server switch, a cancel go
            # through it): ended by something else.
            ended_elsewhere = previous in (1, 2) and protections._last_type == 0
            check = protections._other_client_check(state, ended_elsewhere=ended_elsewhere)
            if connection is not None:
                protections.note(connection)
                check = protections._unless_superseded(check, connection, _ending(state))
            if check is None or context is None:
                return await update(state, *args, **kwargs)
            undo: list[Callable[[], None]] = []
            guard = protections._guard(context, connection, None, check, undo)
            if starting and protections._start_undo is not None:
                protections._start_undo.extend(undo)  # kept until the start is over
                result = await update(state, *args, **kwargs)
                if guard.tripped and protections._last_type == 0:
                    protections._kept(state)
                return result
            try:
                result = await update(state, *args, **kwargs)
                if not guard.tripped:
                    protections._mark_own(state, connection)
                return result
            finally:
                _undo_all(undo)
                if guard.tripped and protections._last_type == 0 and connection is not None \
                        and connection is not protections.foreign:
                    protections._kept(state)

        def guarded(method_name: str):
            original = getattr(connector, method_name)

            async def call(*args, **kwargs):
                state = connector.current_state
                check = protections._other_client_check(state, applying=True) if state is not None else None
                connection = getattr(getattr(state, "context", None), "connection", None)
                if connection is not None:  # the plugin's own one in Error, say, overtaken
                    check = protections._unless_superseded(check, connection, _ending(state))
                if check is None:
                    return await original(*args, **kwargs)
                undo: list[Callable[[], None]] = []
                guard = protections._guard(state.context, state.context.connection, connector, check, undo)
                try:
                    return await original(*args, **kwargs)
                finally:
                    _undo_all(undo)
                    if guard.tripped:
                        protections.held = True
            return call

        connector._update_state = update_state
        for name in ("apply_settings", "update_credentials"):
            if callable(getattr(connector, name, None)):
                setattr(connector, name, guarded(name))

    def _kept(self, state) -> None:
        """A clean-up (the plugin's own connection ending, or the start) stood
        down for another client: the kill switch, if on, stays on. With no
        tunnel up it blocks traffic, so the user is told; not for a permanent
        Kill Switch, which the panel shows anyway, or a server switch."""
        context = getattr(state, "context", None)
        if getattr(context, "reconnection", None) is not None \
                or int(getattr(context, "kill_switch_setting", 0) or 0) == 2:
            return
        if self.on_kept is not None and _protections_in_place() and not _tunnel_device_up():
            try:
                self.on_kept()
            except Exception:  # noqa: BLE001
                log.warning("could not report protections left on")

    def take_held(self) -> bool:
        held, self.held = self.held, False
        return held

    def end_start(self) -> None:
        undo, self._start_undo = self._start_undo or [], None
        _undo_all(undo)


def _ending(state) -> bool:
    """A connection ending (its tear-down, or Error), not a server switch."""
    context = getattr(state, "context", None)
    return int(getattr(state, "type", -1)) in (0, 4) and getattr(context, "reconnection", None) is None


def _always() -> bool:
    return True


def _undo_all(undo: list) -> None:
    for step in reversed(undo):
        step()


def _unless_tripped(guard: _StepGuard, original):
    async def call(*args, **kwargs):
        if await guard.stand_down():
            return None
        return await original(*args, **kwargs)
    return call


async def _start_connector(api, connector_cls, protections: _SharedProtections):
    """api.get_vpn_connector(), with the shared protections guarded from its
    first state on. Proton's connector runs that state's tasks as it starts and
    then applies the kill switch setting, all within initialize_state: the first
    state's wrappers stay until it returns."""
    original = connector_cls.__dict__.get("initialize_state") if connector_cls is not None else None
    if not callable(original):
        return await api.get_vpn_connector()  # another library version: Proton's own behaviour

    async def initialize_state(connector, *args, **kwargs):
        protections._start_undo = []
        protections.install(connector)
        try:
            return await original(connector, *args, **kwargs)
        finally:
            protections.end_start()

    connector_cls.initialize_state = initialize_state
    try:
        return await api.get_vpn_connector()
    finally:
        connector_cls.initialize_state = original


class _LoginTunnelGuard:
    """Keeps a connect at login from taking over a tunnel another client (the
    official app) brings up while the connection is being set up, or undoing
    what another Proton client that starts meanwhile has set up.

    Proton's connector sets the connection up asynchronously: it reads the
    settings, turns on the kill switch for the new server, checks the server is
    reachable and adds the NetworkManager profile, and only then activates it on
    proton0. The guard checks for proton0, and for another running Proton client
    (which can turn the shared kill switch on before its tunnel appears), at every
    step that would touch what another client set up: the kill switch, split
    tunneling, the shared connection record, and the step that would ask
    NetworkManager to activate the connection. Once it has seen another client,
    activation is refused (Proton then removes the
    profile it added) and the kill switch, split tunneling and Proton's shared
    connection record are left as that client set them while the plugin's own
    connector returns to disconnected. The guard stays in place until the
    connector reports Disconnected: after a cancel mid set-up, Proton's tear-down
    finishes in a queued event after the connect itself has returned."""

    def __init__(self, states_module, tunnel_only: bool = False) -> None:
        # A connect from the panel: the user's own action, so only a tunnel (one
        # nothing on record names) stops it, not another client merely running.
        self.tunnel_only = tunnel_only
        self.tripped = False
        self.activated = False
        self.started = False   # the connector reported Connecting for this connect
        self.settled = False   # ... and then Disconnected: Proton's tear-down is over
        self.in_connect = True  # the connect that installed it has not returned yet
        self.kill_switch_on = False  # Proton turned the kill switch on for this connection
        self.own_protections = False  # ... at least once: what is in place may be its own from then on
        self.unverified: Callable[[], bool] | None = None  # protections in place nobody can be shown to own
        self._activation = None  # NetworkManager's answer to this connection's activation
        self._setup_future = None
        self._setup_uuid = ""
        self._setup_creates_device = False
        self._answer_deadline: float | None = None
        self._context = getattr(states_module, "StateContext", None)
        self._undo: list[Callable[[], None]] = []

    def _setup_failed(self) -> bool:
        future = self._setup_future
        return future is not None and future.done() and (future.cancelled() or future.exception() is not None)

    def _other_tunnel_up(self) -> bool:
        names = _net_devices()
        if names is None:
            return True
        if TUNNEL_DEVICE not in names:
            return False
        if self._setup_uuid and not self._setup_failed():
            return not _nm_tunnel_is_own(self._setup_uuid, self._setup_creates_device)
        return True

    def check(self) -> bool:
        """True once another client (its tunnel, or the client running) was seen
        before this connection's own activation (after it, proton0 is the plugin's own tunnel). Every
        step that would touch what another client set up asks again: a tunnel
        can come up between two steps, a cancelled set-up's tear-down included."""
        if self.tripped or self._settle_activation():
            return self.tripped
        if self._activation is not None:
            return False  # NetworkManager is still answering: proton0 may be this connection's
        if self.tunnel_only:
            self.tripped = self._other_tunnel_up()
        elif self._other_tunnel_up() or _other_client_running():
            self.tripped = True
        elif not self.own_protections and self.unverified is not None and self.unverified():
            # Protections that appeared since connect at login checked (another
            # Linux user's client, say): until this connection has turned on its
            # own, whatever is in place is someone else's.
            self.tripped = True
        return self.tripped

    async def stand_down(self) -> bool:
        """check() for a step that would undo or overwrite something: if
        NetworkManager has not answered this connection's activation yet (a cancel
        can start the tear-down then), whose proton0 is up is unknown, so the step
        waits for the answer first. Without an answer in time, a proton0 that is up
        is taken to be another client's and left alone."""
        future = self._activation
        if future is not None and not future.done() and not self.tripped:
            loop = asyncio.get_running_loop()
            if self._answer_deadline is None:  # one wait in all, however many steps ask
                self._answer_deadline = loop.time() + ACTIVATION_ANSWER_TIMEOUT
            answer = asyncio.wrap_future(future)
            # A late answer after a timeout is read here, not logged as never retrieved.
            answer.add_done_callback(lambda f: f.cancelled() or f.exception())
            try:
                await asyncio.wait_for(asyncio.shield(answer), max(0.0, self._answer_deadline - loop.time()))
            except asyncio.TimeoutError:
                if self._activation is future:
                    self._activation = None  # unanswered: no longer treated as this connection's
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a refused activation; settled below
                pass
        return self.check()

    def _settle_activation(self) -> bool:
        """Whether NetworkManager accepted this connection's activation. Only then
        is proton0 the plugin's own; if it refused (another tunnel took the device,
        say), the steps that follow keep checking for another client's tunnel."""
        future = self._activation
        if not self.activated and future is not None and future.done():
            self._activation = None
            if not future.cancelled() and future.exception() is None:
                self.activated = True
            else:
                self._setup_creates_device = False
        return self.activated

    def done_with_connector(self) -> bool:
        """Whether the wrappers can go: the connection is the plugin's own (it was
        activated), or Proton's tear-down after standing down has finished. A Down
        while connecting reaches Disconnected only through a queued event, which
        must still find the kill switch and split tunneling wrapped."""
        return self.settled or (self._settle_activation() and not self.tripped)

    def observe(self, kind: int) -> None:
        if kind == 1:
            self.started = True
        elif kind == 0 and self.started:
            self.settled = True

    def install(self, connector) -> None:
        # Starting from a failed connection, Proton tears that one down first and
        # removes the shared connection record with it, which by then may be the
        # app's: that is skipped too if the app's tunnel is up.
        current = getattr(connector, "current_connection", None)
        original = getattr(current, "remove_persistence", None) if current is not None else None
        if callable(original):
            guard = self

            async def remove_persistence(*args, **kwargs):
                if await guard.stand_down():
                    return None
                return await original(*args, **kwargs)
            _shadow(current, "remove_persistence", remove_persistence, self._undo)  # for this connect only
        registry = getattr(connector, "_registry", None)
        if registry is None or not callable(getattr(registry, "get", None)):
            return
        guard = self

        class _Registry:
            def get(self, *args, **kwargs):
                protocol_type = registry.get(*args, **kwargs)
                if protocol_type is None:
                    return None

                def build(*a, **kw):
                    connection = protocol_type(*a, **kw)
                    guard._watch(connection)
                    return connection
                return build

            def __getattr__(self, name):
                return getattr(registry, name)

        wrapped = _Registry()
        connector._registry = wrapped

        def undo():
            if getattr(connector, "_registry", None) is wrapped:
                connector._registry = registry
        self._undo.append(undo)

    def _watch(self, connection) -> None:
        """Hooks the connection Proton just built: by now the connector has
        picked its kill switch for this connection, which is wrapped too."""
        guard = self
        notify = getattr(connection, "_notify_subscribers", None)
        if callable(notify):
            def _sanitized_notify(event, *args, **kwargs):
                # Proton's LinuxNetworkManager.start() passes NM.VpnConnectionStateReason.NONE.real
                # (int 1) as EventContext.error on TunnelSetupFailed, which crashes Event.check_for_errors()
                # with TypeError instead of transitioning the state machine to Error.
                ctx = getattr(event, "context", None)
                err = getattr(ctx, "error", None)
                if err is not None and not isinstance(err, BaseException):
                    if getattr(ctx, "reason", None) is None:
                        ctx.reason = err
                    ctx.error = None
                return notify(event, *args, **kwargs)
            connection._notify_subscribers = _sanitized_notify
        setup = getattr(connection, "setup", None)
        if callable(setup):
            def guarded_setup(*args, **kwargs):
                if guard.check():
                    return _refused_activation("Another Proton VPN tunnel is already up")
                future = setup(*args, **kwargs)
                guard._setup_future = future
                guard._setup_uuid = _connection_id(connection)
                guard._setup_creates_device = getattr(connection, "protocol", "") == "wireguard"
                return future
            connection.setup = guarded_setup
        start = getattr(connection, "start_connection_async", None)
        if callable(start):
            def start_connection_async(nm_connection, *args, **kwargs):
                if guard.check():
                    return _refused_activation("Another Proton VPN tunnel is already up")
                future = start(nm_connection, *args, **kwargs)
                guard._activation = future
                return future
            connection.start_connection_async = start_connection_async
        for name in ("add_persistence", "remove_persistence"):
            original = getattr(connection, name, None)
            if callable(original):
                setattr(connection, name, self._unless_other_tunnel(original))
        if self._context is None:
            return
        for attr, factory in (("kill_switch", _GuardedKillSwitch), ("split_tunneling", _GuardedSplitTunneling)):
            inner = getattr(self._context, attr, None)
            if inner is None or isinstance(inner, (_GuardedKillSwitch, _GuardedSplitTunneling)):
                continue
            wrapped = factory(inner, self)
            setattr(self._context, attr, wrapped)

            def undo(attr=attr, inner=inner, wrapped=wrapped):
                if getattr(self._context, attr, None) is wrapped:
                    setattr(self._context, attr, inner)
            self._undo.append(undo)

    def _unless_other_tunnel(self, original):
        guard = self

        async def call(*args, **kwargs):
            if await guard.stand_down():
                return None
            return await original(*args, **kwargs)
        return call

    def restore(self) -> None:
        undo, self._undo = self._undo, []
        for step in reversed(undo):
            step()


class _GuardedKillSwitch:
    """Proton's kill switch, left alone once the login guard saw another
    client's tunnel (that client set the kill switch up for its own tunnel)."""

    def __init__(self, inner, guard: _LoginTunnelGuard) -> None:
        self._inner = inner
        self._guard = guard

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def enable(self, *args, **kwargs):
        if await self._guard.stand_down():
            return None
        result = await self._inner.enable(*args, **kwargs)
        self._guard.kill_switch_on = self._guard.own_protections = True
        return result

    async def disable(self, *args, **kwargs):
        if await self._guard.stand_down():
            return None
        result = await self._inner.disable(*args, **kwargs)
        self._guard.kill_switch_on = False
        return result

    async def enable_ipv6_leak_protection(self, *args, **kwargs):
        if await self._guard.stand_down():
            return None
        return await self._inner.enable_ipv6_leak_protection(*args, **kwargs)

    async def disable_ipv6_leak_protection(self, *args, **kwargs):
        if await self._guard.stand_down():
            return None
        return await self._inner.disable_ipv6_leak_protection(*args, **kwargs)


class _GuardedSplitTunneling:
    """Split tunneling's configuration, not cleared by a connect at login that
    stood down for another client's tunnel."""

    def __init__(self, inner, guard: _LoginTunnelGuard) -> None:
        self._inner = inner
        self._guard = guard

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def clear_config(self, *args, **kwargs):
        if await self._guard.stand_down():
            return None
        return await self._inner.clear_config(*args, **kwargs)

    async def set_config(self, *args, **kwargs):
        if await self._guard.stand_down():
            return None
        return await self._inner.set_config(*args, **kwargs)


OWNED_MARKER = "proton-for-omarchy-owned.json"


def _owned_marker_path() -> str:
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    return os.path.join(runtime, OWNED_MARKER) if runtime and os.path.isdir(runtime) else ""


def _connection_id(connection) -> str:
    """NetworkManager's id of a Proton connection (a random UUID), or ""."""
    value = getattr(connection, "_unique_id", None)
    return value if isinstance(value, str) and 0 < len(value) <= 64 else ""


_MARKER_LOCK = threading.RLock()  # the event loop and Proton's worker threads both write it


def _read_marker() -> dict:
    path = _owned_marker_path()
    if not path:
        return {}
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return {}
            data = json.loads(fh.read(512))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_owned_id() -> str:
    """The id of the last connection this plugin started in this login session."""
    value = _read_marker().get("id")
    return value if isinstance(value, str) and 0 < len(value) <= 64 else ""


def _open_regular(path: str, follow: bool = True) -> int | None:
    """`path` opened for reading only if it is a regular file, never waiting on
    what is there (a FIFO, a device): None otherwise."""
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | (0 if follow else os.O_NOFOLLOW)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            return fd
    except OSError:
        pass
    os.close(fd)
    return None


def _read_record_file(path: str) -> tuple | None:
    """The record file's bytes, written at (ns) and size, read with nothing
    rewriting it meanwhile; None if it cannot be read like that (or is not a
    regular file, or is larger than any record)."""
    try:
        before = os.stat(path)
        if not stat.S_ISREG(before.st_mode):
            return None
        fd = _open_regular(path)
        if fd is None:
            return None
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(RECORD_MAX_BYTES + 1)
        after = os.stat(path)
    except OSError:
        return None
    if (before.st_mtime_ns, before.st_size, before.st_ino) != (after.st_mtime_ns, after.st_size, after.st_ino) \
            or len(data) != after.st_size:
        return None
    return data, after.st_mtime_ns, after.st_size


def _own_empty_record(record: tuple, path) -> bool:
    """Whether a complete record naming no connection is the plugin's own write
    (a connect of its own that failed before Proton set it up): the file holds
    exactly the bytes that write put there, which carry a random value of the
    plugin's that no other client writes. Any other ownerless record's writer is
    unknown, however alike it looks."""
    if record[0] != "valid" or record[1] or record[2] is None or not isinstance(path, str):
        return False
    written = _read_marker().get("empty")
    if not isinstance(written, dict) or not isinstance(written.get("sha256"), str):
        return False
    current = _read_record_file(path)
    if current is None:
        return False
    data, mtime, _size = current
    return mtime == record[2] and hashlib.sha256(data).hexdigest() == written["sha256"]


def _proton_record_path(persistence, method: str) -> str:
    """The record's path when this persistence object's `method` is Proton's own
    (so the plugin can do exactly what it does); "" for another library version."""
    try:
        from proton.vpn.connection.persistence import ConnectionPersistence
    except Exception:  # noqa: BLE001
        return ""
    path = getattr(persistence, "_connection_file_path", None)
    if getattr(type(persistence), method, None) is not getattr(ConnectionPersistence, method, None) \
            or not isinstance(path, str):
        return ""
    return path


def _record_from_bytes(data: bytes, mtime: int) -> tuple:
    """A record's bytes read as _SharedProtections._record reads the file."""
    try:
        parsed = json.loads(data.decode("utf-8"))
        current = parsed.get("connection_id") if isinstance(parsed, dict) else None
    except Exception:  # noqa: BLE001
        return ("partial", mtime, len(data))
    return ("valid", current if isinstance(current, str) else "", mtime)


def _own_bytes(data: bytes, written) -> bool:
    """Whether these are the exact bytes of the plugin's own ownerless write."""
    return isinstance(written, dict) and isinstance(written.get("sha256"), str) \
        and hashlib.sha256(data).hexdigest() == written["sha256"]


def _own_write(persistence, params, replaceable) -> bool:
    """The plugin's own record write, in place of Proton's save (the same JSON, in
    the same worker thread). It replaces only no record, or one `replaceable`
    accepts (or the plugin's own ownerless write), decided on the record it
    actually replaces (_swap_in_record): another client's record, saved at any
    moment before, stays. A record naming no connection carries one more key,
    which Proton's reader skips: a random value, whose bytes' hash is noted before
    the write, so it is bound to that very write. True when the save is handled
    here (written or left); False leaves it to a save that is not Proton's own
    (another library version), and such records stay unclaimed."""
    path = _proton_record_path(persistence, "save")
    if not path:
        return False
    body = dict(params.to_dict())
    named = body.get("connection_id")
    ownerless = not (isinstance(named, str) and named)
    if ownerless:
        body[OWN_WRITE_KEY] = secrets.token_hex(16)
    data = json.dumps(body).encode("utf-8")
    with _MARKER_LOCK:
        earlier = _read_marker().get("empty")
        if ownerless:
            marker = {"empty": {"sha256": hashlib.sha256(data).hexdigest()}}
            owned = _read_owned_id()
            if owned:
                marker["id"] = owned
            _write_marker(marker)
    try:
        placed = _swap_in_record(
            path, data, lambda old, mtime: _own_bytes(old, earlier)
            or replaceable(_record_from_bytes(old, mtime)))
    except OSError as exc:
        log.warning("left the connection record as it is: %s", type(exc).__name__)
        placed = False
    if not placed:
        log.info("left the connection record to the client that wrote it")
    return True


def _own_remove(persistence, replaceable) -> bool:
    """The plugin's own record removal, in place of Proton's: only a record
    `replaceable` accepts (or its own ownerless write), decided on the record it
    actually takes out (_take_out_record). False leaves it to a removal that is
    not Proton's own."""
    path = _proton_record_path(persistence, "remove")
    if not path:
        return False
    earlier = _read_marker().get("empty")
    try:
        removed = _take_out_record(
            path, lambda old, mtime: _own_bytes(old, earlier) or replaceable(_record_from_bytes(old, mtime)))
    except OSError as exc:
        log.warning("left the connection record as it is: %s", type(exc).__name__)
        removed = False
    if not removed:
        log.info("left the connection record to the client that wrote it")
    return True


RENAME_NOREPLACE, RENAME_EXCHANGE = 1, 2
_renameat2_fn = None


def _renameat2(a: str, b: str, flags: int) -> None:
    """renameat2(2): RENAME_EXCHANGE swaps two paths' files in one step;
    RENAME_NOREPLACE moves a file only to a path where nothing is. OSError
    (ENOSYS, EINVAL) where the C library or the filesystem has no such thing."""
    global _renameat2_fn
    import ctypes
    if _renameat2_fn is None:
        try:
            fn = ctypes.CDLL(None, use_errno=True).renameat2
        except (AttributeError, OSError) as exc:
            raise OSError(errno.ENOSYS, "renameat2 is not available") from exc
        fn.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        fn.restype = ctypes.c_int
        _renameat2_fn = fn
    if _renameat2_fn(-100, os.fsencode(a), -100, os.fsencode(b), flags) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), b)


def _exchange(a: str, b: str) -> None:
    _renameat2(a, b, RENAME_EXCHANGE)


def _put_back(side: str, path: str) -> bool:
    """Move a record set aside back to its path, only if no record is there now
    (one written meanwhile is newer). True if it went back."""
    try:
        _renameat2(side, path, RENAME_NOREPLACE)
        return True
    except FileExistsError:
        return False
    except OSError as exc:
        if exc.errno not in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
            raise
    os.link(side, path)  # FileExistsError: a newer record is there
    _unlink_quietly(side)
    return True


def _unlink_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        log.warning("could not remove a set-aside record: %s", type(exc).__name__)


SIDE_SUFFIX = ".tmp"
JOURNAL_SUFFIX = ".journal"
JOURNAL_NEW = ".new"
RECOVERY_LOCK = "proton-for-omarchy-records.lock"
IDENTITY_MAX = 1 << 20  # far above any record (RECORD_MAX_BYTES): a file larger is never read through
JOURNAL_MAX = 4 << 20  # a journal holds up to three identities, extended attributes included
LOCK_WAIT = 3.0  # seconds a record write or removal waits for another one
COMPLETE_WAIT = 1.0  # seconds a removal waits for a record another client is writing


def _side_path(path: str) -> str:
    return f"{path}.{os.getpid()}.{secrets.token_hex(8)}{SIDE_SUFFIX}"


def _journal_path(side: str) -> str:
    return side[:-len(SIDE_SUFFIX)] + JOURNAL_SUFFIX


def _write_journal(journal: str, entry: dict) -> None:
    """What a set-aside record is, noted (whole, in one step) before each step
    that changes it, so a plugin process stopped midway can be undone at the next
    start."""
    new = journal + JOURNAL_NEW
    fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(entry))
    os.replace(new, journal)


def _done_with(side: str, journal: str) -> None:
    _unlink_quietly(side)
    if not os.path.lexists(side):
        _unlink_quietly(journal)  # after the side file, and only once it is gone


def _fd_access(fd: int) -> list:
    """Who may use the file open as `fd`, and how: owner, group, mode and every
    extended attribute (its ACL among them), as the journal keeps it."""
    st = os.fstat(fd)
    return [st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode),
            sorted([name, value.hex()] for name, value in _xattrs(fd).items())]


def _fd_identity(fd: int) -> dict | None:
    """The identity of the file open as `fd`, read from its start: its inode,
    written at (ns), the hash of all its bytes, and its access."""
    before = os.fstat(fd)
    if not stat.S_ISREG(before.st_mode):
        return None
    digest, offset = hashlib.sha256(), 0
    while offset <= IDENTITY_MAX and (chunk := os.pread(fd, 1 << 16, offset)):
        digest.update(chunk)
        offset += len(chunk)
    if offset > IDENTITY_MAX:
        return None  # larger than any record: never read through
    access = _fd_access(fd)
    after = os.fstat(fd)
    if (before.st_mtime_ns, before.st_size, before.st_ctime_ns) != (after.st_mtime_ns, after.st_size, after.st_ctime_ns):
        return None
    return {"ino": after.st_ino, "mtime": after.st_mtime_ns, "sha256": digest.hexdigest(), "access": access}


def _file_identity(path: str, reader: int | None = None) -> dict | None:
    """A record file's identity: its inode, written at (ns) and the hash of all
    its bytes, whatever its size. None if it is not a regular file, cannot be
    read, or was written while read. `reader`, the plugin's staged record opened
    before it took the record's access, reads that file even where the access
    it carries (write-only, say) would not let it be opened again."""
    try:
        if reader is not None and os.lstat(path).st_ino == os.fstat(reader).st_ino:
            return _fd_identity(reader)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        return _fd_identity(fd)
    except OSError:
        return None
    finally:
        os.close(fd)


def _identity_or_inode(path: str) -> dict | None:
    """A record file's whole identity, or, where its bytes cannot be read, its
    inode alone (enough to tell where it is, not whether it changed)."""
    found = _file_identity(path)
    if found is not None:
        return found
    try:
        return {"ino": os.lstat(path).st_ino}
    except OSError:
        return None


def _gone(path: str) -> bool:
    """Whether nothing is at `path` (an error looking counts as something)."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _whole(identity) -> bool:
    return isinstance(identity, dict) and all(k in identity for k in ("ino", "mtime", "sha256"))


def _same_file(path: str, identity, reader: int | None = None) -> bool | None:
    """Whether the file at `path` is exactly that one, untouched since: True,
    False, or None where it cannot be told (an identity or a read missing)."""
    if not isinstance(identity, dict) or "ino" not in identity:
        return None
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_ino != identity["ino"]:
        return False
    if not _whole(identity):
        return None
    current = _file_identity(path, reader)
    if current is None:
        return None
    # Its access too: a record whose owner, mode or ACL was changed is not untouched.
    keys = ("ino", "mtime", "sha256", "access") if "access" in identity else ("ino", "mtime", "sha256")
    return all(current[k] == identity[k] for k in keys)


def _written_since(path: str, identity, reader: int | None = None) -> bool | None:
    """Whether the file at `path` was written, replaced or removed since it was
    `identity`: True; False if its bytes and inode are just as they were (its
    access or timestamp alone may have changed: a touch is not told from the
    same bytes written again, so no newer record); None where it cannot be told."""
    if not isinstance(identity, dict) or "ino" not in identity:
        return None
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    if st.st_ino != identity["ino"]:
        return True
    if not _whole(identity):
        return None
    current = _file_identity(path, reader)
    if current is None:
        return None
    return current["sha256"] != identity["sha256"]


def _complete_record(path: str, wait: float = 0.0) -> bool:
    """Whether the file at `path` is a complete record (a JSON object, read whole
    with nothing rewriting it meanwhile), the only kind that supersedes one set
    aside: another client mid-write leaves it empty or half-written. Read again
    for up to `wait` seconds while it is not."""
    deadline = time.monotonic() + wait
    while True:
        try:
            regular = stat.S_ISREG(os.lstat(path).st_mode)
        except OSError:
            regular = False
        found = _read_record_file(path) if regular else None
        if found is not None:
            try:
                if isinstance(json.loads(found[0].decode("utf-8")), dict):
                    return True
            except ValueError:
                pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _superseded_at(path: str, wait: float = 0.0) -> bool:
    """Whether what is at `path` supersedes a record set aside: a removal, or a
    complete record; looked at again for up to `wait` seconds while not."""
    deadline = time.monotonic() + wait
    while True:
        if _gone(path) or _complete_record(path):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _superseded_after(path: str, side: str, wait: float = 0.0) -> bool:
    """Whether what is at `path` supersedes the record set aside at `side`: a
    removal, or a complete record written after it. A client writing on into the
    one set aside (through a file it opened before it was moved) makes that one
    the newer: it stays, however complete the older record in place. Looked at
    again for up to `wait` seconds while not."""
    deadline = time.monotonic() + wait
    while True:
        if _gone(path) or (_complete_record(path) and _written_after(path, side)):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _settled_record(path: str, wait: float = 0.0) -> bool:
    """Whether a record set aside may go back where it was, undoing the plugin's
    own step: once it is complete, or once it is not being written (unchanged
    for over COMPLETE_WAIT: left broken, as by a client stopped midway, it goes
    back exactly as it was). One a client is still writing stays aside: never
    put over a complete record half-written. Looked at again for up to `wait`."""
    deadline = time.monotonic() + wait
    while True:
        if _complete_record(path):
            return True
        try:
            st = os.lstat(path)
        except OSError:
            return False
        if stat.S_ISREG(st.st_mode) and time.time_ns() - st.st_mtime_ns > COMPLETE_WAIT * 1e9:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _written_after(path: str, side: str) -> bool:
    """Whether the file at `path` was last written after `side` (a tie, which
    cannot be told apart, is not: the record set aside stays)."""
    try:
        return os.lstat(path).st_mtime_ns > os.lstat(side).st_mtime_ns
    except OSError:
        return False


def _access_only(newer, staged) -> bool:
    """Whether `newer` is the plugin's staged record with only its metadata
    changed (owner, group, mode, attributes, timestamp): no newer bytes."""
    return _whole(newer) and _whole(staged) and all(newer[k] == staged[k] for k in ("ino", "sha256"))


def _put_newer_back(side: str, path: str, displaced, newer, reader: int | None = None, staged=None) -> bool:
    """`side` holds `newer`, a record written while the plugin's was in place
    (into it, or put there by another client), newer than `displaced`, the record
    at the path before; it stays exactly as it was written, its owner, group,
    attributes and mode untouched. Swapped in for the displaced record; a record
    written at the path since is newer still and goes back in place; one removed
    since stays removed. True once `side` is known to hold only a record that is
    superseded; False keeps it aside, with its journal, to be put back at the
    next start. Nothing is moved on a record that cannot be told apart."""
    if not (_whole(displaced) and _whole(newer)) or _same_file(side, newer, reader) is not True:
        return False
    at_path = _same_file(path, displaced, reader)  # told apart before anything moves
    if at_path is None:
        return False
    if not at_path:
        # Removed since (it stays removed) or written since (newer still): the
        # newer record is superseded. Only its access changed: both stay.
        return _gone(path) or (_written_since(path, displaced, reader) is True
                               and _superseded_after(path, side))
    if not _complete_record(side):
        return False  # not yet whole (or unreadable): never put over a complete record
    _exchange(side, path)
    return _newer_put_in(side, path, displaced, newer, reader, staged)


def _newer_put_in(side: str, path: str, displaced: dict, newer: dict, reader: int | None = None,
                  staged=None) -> bool:
    """Just after the newer record was swapped in: `side` holds what the path
    held. The displaced record untouched is superseded; anything else was
    written at the path since, newer still, and goes back in place. What cannot
    be told is kept aside, and nothing moves. Where the newer record is the
    plugin's with only its access changed (`staged`), the displaced record
    holds the last bytes a client wrote: kept aside until the path is written."""
    same = _same_file(side, displaced, reader)
    if same is None:
        return False
    if same:
        # Identified only once moved aside: a write into it before then, through a
        # file a client opened before, is part of it, so the path is checked to be
        # the later write.
        return (not _access_only(newer, staged) or _written_since(path, newer, reader) is True) \
            and _superseded_after(path, side)
    if not _complete_record(side):
        # Not yet whole: aside until it is (never over a complete record), unless
        # the path is written again since, whole, or removed.
        return _gone(path) or (_written_since(path, newer, reader) is True and _complete_record(path)
                               and _written_after(path, side))
    _exchange(side, path)
    return _same_file(side, newer, reader) is True and _superseded_at(path)


def _newer_now(side: str, path: str, journal: str, entry: dict, displaced, newer: dict) -> dict:
    """`newer` as `side` holds it now: a client writing on through a file it
    opened before the record was moved aside leaves the journaled identity
    behind. The same inode, read again, is that client's later write (journaled
    first), while the path still holds the displaced record untouched (nothing
    else there to be newer or older than it), or written at after it (a whole
    record written there then supersedes it); anything else stays as journaled,
    aside until the path is written again."""
    if _same_file(side, newer) is not False:
        return newer
    try:
        st = os.lstat(side)
    except OSError:
        return newer
    if not stat.S_ISREG(st.st_mode) or st.st_ino != newer.get("ino"):
        return newer
    in_place = _same_file(path, displaced)
    if in_place is not True and not (in_place is False and _written_after(path, side)):
        return newer
    current = _file_identity(side)
    if current is None:
        return newer
    _write_journal(journal, dict(entry, displaced=displaced, newer=current))
    return current


def _keep_newer(side: str, path: str, journal: str, entry: dict, displaced, reader: int | None = None) -> bool:
    """`side` holds a record newer than `displaced`: its identity journaled
    first, then put back in place (_put_newer_back)."""
    newer = _file_identity(side, reader)
    _write_journal(journal, dict(entry, displaced=displaced, newer=newer))
    return _put_newer_back(side, path, displaced, newer, reader, entry)


def _xattrs(target) -> dict:
    """A file's extended attributes (POSIX ACLs, SELinux label, user.*): by path
    (never followed) or open file; none where the filesystem has none."""
    follow = {} if isinstance(target, int) else {"follow_symlinks": False}
    try:
        names = os.listxattr(target, **follow)
    except OSError as exc:
        if exc.errno in (errno.ENOTSUP, errno.EOPNOTSUPP):
            return {}
        raise
    return {name: os.getxattr(target, name, **follow) for name in names}


def _access_metadata(path: str) -> tuple | None:
    """Who may use a record file and how: owner, group, mode and every extended
    attribute (its access ACL among them). None if it cannot be read or is not
    a regular file."""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return None
        return (st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode), tuple(sorted(_xattrs(path).items())))
    except OSError:
        return None


def _copy_access_metadata(source: str, fd: int) -> None:
    """Give the staged record (open as `fd`) exactly the record's access: its
    owner and group, its extended attributes (an access ACL included, and none
    of the directory's default entries it does not have), then its mode.
    OSError if any of it cannot be carried over, or `source` is not a regular
    file (a symlink put there meanwhile)."""
    st = os.lstat(source)
    if not stat.S_ISREG(st.st_mode):
        raise OSError(errno.EINVAL, "the record is not a regular file")
    if (os.fstat(fd).st_uid, os.fstat(fd).st_gid) != (st.st_uid, st.st_gid):
        os.fchown(fd, st.st_uid, st.st_gid)
    wanted = _xattrs(source)
    for name in _xattrs(fd):
        if name not in wanted:
            os.removexattr(fd, name)
    for name, value in wanted.items():
        os.setxattr(fd, name, value)
    os.fchmod(fd, stat.S_IMODE(st.st_mode))
    if (os.fstat(fd).st_uid, os.fstat(fd).st_gid, stat.S_IMODE(os.fstat(fd).st_mode)) \
            != (st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) or _xattrs(fd) != wanted:
        raise OSError(errno.EPERM, "the record's access could not be carried over")


def _swap_in_record(path: str, data: bytes, may_replace) -> bool:
    """_swap_in_record_once, staged again (with the new record's access) while a
    record appears at the path between the look and the move; one step at a
    time (_record_step)."""
    def swap() -> bool:
        for _ in range(3):
            done = _swap_in_record_once(path, data, may_replace)
            if done is not None:
                return done
        return False  # written over and over meanwhile: left as it is
    return _record_step(path, swap)


def _record_step(path: str, step) -> bool:
    """Every record write and removal of the plugin runs one at a time, across
    its processes and threads and with recovery (one lock), and only once what
    an earlier step set aside for this path has been put back: a record still
    set aside, or one that cannot be looked for, leaves the record as it is
    (False), so no write of the plugin is ever taken for another client's."""
    lock = _lock_records(LOCK_WAIT)
    if lock is None:
        log.warning("left the connection record as it is: another record step is running")
        return False
    try:
        if lock >= 0:
            _recover_side_records_locked(path, own=True)
        if _set_aside_for(path):
            log.warning("left the connection record as it is: a record set aside earlier is still to be put back")
            return False
        return step()
    finally:
        if lock >= 0:
            os.close(lock)
            if _set_aside_for(path):
                _retry_set_aside(path)


RETRY_DELAYS = (1.0, 2.0, 5.0, 10.0, 30.0, 60.0)  # then every minute, while anything is still set aside
_RETRYING: set = set()
_RETRY_LOCK = threading.Lock()


def _started_after(pid: int, when_ns: int) -> bool:
    """Whether process `pid` started after `when_ns` (wall clock): then it cannot
    have made a file that was there by then (a pid reused, after a reboot say)."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            data = fh.read()
        ticks = int(data[data.rindex(b")") + 2:].split()[19])  # field 22: start, in ticks since boot
        with open("/proc/stat", "rb") as fh:
            btime = next(int(line.split()[1]) for line in fh if line.startswith(b"btime "))
        started = btime + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return False
    return started > when_ns / 1e9 + 2  # btime is whole seconds: never close enough to be told apart


def _owner_gone(directory: str, name: str, pid: int, token: str) -> bool:
    """Whether the plugin process that set this record aside has gone: no process
    has its pid, or the one that has it now started after the files were last
    changed (a pid reused). One that cannot be told is taken as running."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (OverflowError, ValueError):
        return False
    except OSError:
        pass  # running, as another user: still told by its start
    side = os.path.join(directory, f"{name}.{pid}.{token}{SIDE_SUFFIX}")
    changed = []
    for file in (side, _journal_path(side), _journal_path(side) + JOURNAL_NEW):
        try:
            changed.append(os.lstat(file).st_ctime_ns)
        except OSError:
            pass
    return bool(changed) and _started_after(pid, min(changed))


def _recoverable_set_aside(path: str) -> bool:
    """Whether anything set aside for `path` is this process's to put back: set
    aside by this process, or by one that has gone (a previous run stopped
    midway, a record a client was still writing kept aside at startup). One of
    a live plugin process is left to that process."""
    directory, name = os.path.split(path)
    return any(pid == os.getpid() or _owner_gone(directory, name, pid, token)
               for pid, token in _set_aside_groups(path) or ())


class _OncePerState(logging.Filter):
    """In one retry thread: a warning logged again on every try, unchanged (a
    record that cannot be put back yet), is logged only when it first appears."""

    def __init__(self):
        super().__init__()
        self.thread = threading.get_ident()
        self.seen: set = set()
        self.now: set = set()

    def filter(self, record):
        if threading.get_ident() != self.thread:
            return True
        message = record.getMessage()
        self.now.add(message)
        return message not in self.seen

    def next_try(self):
        self.seen, self.now = self.now, set()


def _retry_set_aside(path: str) -> None:
    """Anything set aside for `path` is put back by itself as soon as it can be,
    under the same lock as every step, not only at the next record step: a
    record a client is still writing, say, with another record in its place
    meanwhile, left by a step of this process or found at startup. A live plugin
    process's records are watched, not touched: should it go without putting
    them back, they are put back here. One thread per path, while anything is
    set aside."""
    with _RETRY_LOCK:
        if path in _RETRYING:
            return
        _RETRYING.add(path)

    def run():
        quiet = _OncePerState()
        log.addFilter(quiet)
        try:
            tries = 0
            while True:
                time.sleep(RETRY_DELAYS[min(tries, len(RETRY_DELAYS) - 1)])
                tries += 1
                try:
                    with _RETRY_LOCK:  # one found meanwhile by a step that saw this running is never missed
                        if _set_aside_groups(path) == set():
                            _RETRYING.discard(path)
                            return
                    if not _recoverable_set_aside(path):
                        continue  # a live plugin process's (or not listed now): watched
                    lock = _lock_records(LOCK_WAIT)
                    if lock is None:
                        continue
                    if lock < 0:  # nowhere to keep the lock: nothing is put back
                        with _RETRY_LOCK:
                            _RETRYING.discard(path)
                        return
                    try:
                        _recover_side_records_locked(path, own=True)
                    finally:
                        os.close(lock)
                        quiet.next_try()
                except OSError as exc:  # tried again later
                    log.warning("could not put back a set-aside record: %s", type(exc).__name__)
        except Exception:  # noqa: BLE001 - never takes the backend down; the next step tries again
            log.warning("stopped putting back a set-aside record")
            with _RETRY_LOCK:
                _RETRYING.discard(path)
        finally:
            log.removeFilter(quiet)
    threading.Thread(target=run, name="record-put-back", daemon=True).start()


def _lock_records(wait: float) -> int | None:
    """The lock every record step and recovery holds, waited for up to `wait`
    seconds: its descriptor; -1 where there is no runtime directory to keep it
    in (nothing set aside is then put back, only looked for); None if it is
    held all that time."""
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if not runtime or not os.path.isdir(runtime):
        return -1
    import fcntl
    lock = os.open(os.path.join(runtime, RECOVERY_LOCK), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(lock)
                return None
            time.sleep(0.02)
        except OSError:
            os.close(lock)
            raise


def _set_aside_groups(path: str) -> set | None:
    """(pid, token) of every record set aside for `path` (its side file or its
    journal); None if the directory cannot be listed."""
    directory, name = os.path.split(path)
    try:
        entries = os.listdir(directory)
    except OSError:
        return None
    groups = set()
    for entry in entries:
        if not entry.startswith(name + "."):
            continue
        for suffix in (SIDE_SUFFIX, JOURNAL_SUFFIX, JOURNAL_SUFFIX + JOURNAL_NEW):
            if entry.endswith(suffix):
                parts = entry[len(name) + 1:-len(suffix)].split(".")
                if len(parts) == 2 and parts[0].isdigit() and len(parts[0]) <= 9 and len(parts[1]) == 16:
                    groups.add((int(parts[0]), parts[1]))
    return groups


def _set_aside_for(path: str) -> bool:
    """Whether anything is set aside for `path` (or it cannot be told)."""
    groups = _set_aside_groups(path)
    return groups is None or bool(groups)


def _swap_in_record_once(path: str, data: bytes, may_replace) -> bool | None:
    """Put `data` at the record's path, complete, in one step: moved there only
    if no record is (renameat2 RENAME_NOREPLACE), or swapped in for the current
    one (RENAME_EXCHANGE) and then checked on the very file it replaced,
    `may_replace(bytes, mtime)`. The staged record carries the current one's
    owner, group, extended attributes (its ACL) and mode, or none is replaced,
    and the swap stands only while the record it replaced had exactly that
    access. One that is not the plugin's to replace is
    swapped straight back; a write another client made into the plugin's while it
    was in place, the newest, is the one left. Each step is journaled first
    (the staged record's identity, the decision, the displaced record's identity)
    so a process stopped midway is undone at the next start
    (_recover_side_records). A record set aside is never deleted unless it is
    known to be replaceable or superseded. True if `data` stays; None if a
    record appeared meanwhile, for it to be staged again."""
    try:
        current = os.lstat(path)
    except FileNotFoundError:
        current = None
    if current is not None and not stat.S_ISREG(current.st_mode):
        return False  # a symlink or a directory: left as it is
    side = _side_path(path)
    journal = _journal_path(side)
    staged = {"kind": "swap", "sha256": hashlib.sha256(data).hexdigest()}
    _write_journal(journal, staged)  # before the side file exists
    holds = "disposable"  # what `side` holds: the plugin's bytes so far
    reader = None
    try:
        # Over a record, created open to no one else (a default ACL masked off
        # too) until it carries that record's access; with no record, as
        # Proton's own write would create it.
        fd = os.open(side, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o666 if current is None else 0o600)
        with os.fdopen(fd, "wb") as fh:
            reader = os.open(side, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)  # before it takes the record's access
            if current is not None:
                try:  # as Proton's in-place write keeps it: owner, group, ACL, attributes, mode
                    _copy_access_metadata(path, fh.fileno())
                except OSError as exc:
                    log.warning("left the connection record as it is: %s", type(exc).__name__)
                    return False
            fh.write(data)
            fh.flush()
            written = os.fstat(fh.fileno())
        try:
            found = _fd_identity(reader)  # with the access it now carries
        except OSError:
            found = None
        if found is None or found["sha256"] != staged["sha256"] or found["ino"] != written.st_ino:
            log.warning("left the connection record as it is: its access cannot be read")
            return False
        staged.update(found)
        _write_journal(journal, staged)  # the staged record's identity, before it moves
        if current is None:
            try:
                if _put_back(side, path):
                    return True  # no record was there: the plugin's, complete, in one step
                return None  # written meanwhile: staged again, with that record's access
            except FileExistsError:
                return None
            except OSError as exc:
                log.warning("left the connection record as it is: %s", type(exc).__name__)
                return False
        holds = "swapping"  # until the swap is known to have happened or not: kept
        try:
            _exchange(side, path)
        except FileNotFoundError:
            holds = "disposable"
            return False  # removed meanwhile, by the client whose it was
        except OSError as exc:
            holds = "disposable"
            log.warning("left the connection record as it is: %s", type(exc).__name__)
            return False  # no swapping in one step here (the filesystem, the C library)
        holds = "replaced"
        before = _file_identity(side)  # what is decided on: bytes, time written, access
        old = _read_record_file(side)
        try:
            # Only over a record whose access (owner, group, ACL, attributes, mode)
            # the plugin's carries exactly; any other is left in place.
            replaced_access = _access_metadata(side)
            replaceable = old is not None and replaced_access is not None \
                and replaced_access == _access_metadata(path) \
                and bool(may_replace(old[0], old[1]))
        except Exception:  # noqa: BLE001 - whose it is cannot be told: it stays
            replaceable = False
        # The decision is bound to the file as it was read just ahead of it:
        # journaled with it, the file goes only while it is still exactly that.
        decided = before if replaceable else None
        if decided is None:
            replaceable = False  # it cannot be told what was decided on
        if replaceable:
            entry = dict(staged, committed=True, decided=decided)
            _write_journal(journal, entry)
            if _same_file(side, decided) is True:
                holds = "disposable"
                return True
            # Written there since (through a file a client opened before): whose
            # it is now is checked again, as at the next start.
            _recover_one(path, side, entry)
            if not os.path.lexists(side):
                holds = "disposable"
            return _same_file(path, staged) is True
        displaced = _identity_or_inode(side)
        _write_journal(journal, dict(staged, displaced=displaced))
        # What is at the path now: the plugin's record untouched goes; anything
        # else was written there (content or access) or removed while it was in
        # place, newer than the displaced record, and stays exactly as it is.
        in_place = _same_file(path, staged, reader)
        if in_place is None:
            return False  # cannot be told: left in place, the displaced record kept aside
        if not in_place:
            # Superseded only by a removal, or a write (its bytes, or a whole file);
            # a record whose access alone was changed keeps the displaced one aside.
            if _gone(path) or (_written_since(path, staged, reader) is True
                               and _same_file(side, displaced) is True and _complete_record(path)
                               and _written_after(path, side)):
                holds = "disposable"
            return False
        if not _settled_record(side, COMPLETE_WAIT + 0.1):
            # A client mid-write: never put over a complete record half-written.
            # It stays aside, with its journal, and goes back once it is whole.
            log.warning("kept a connection record aside until it is complete")
            return False
        try:
            _exchange(side, path)  # not the plugin's to replace: back it goes
        except FileNotFoundError:
            holds = "disposable"
            return False  # removed meanwhile, by the client whose it was: it stays removed
        holds = "plugin's, or newer"
        untouched = _same_file(side, staged, reader)
        if untouched is None:
            return False  # cannot be told: kept aside, for the next start
        if not untouched:  # written while in place: the newest
            try:
                if not _keep_newer(side, path, journal, staged, displaced, reader):
                    return False
            except OSError as exc:
                log.warning("could not put back a newer connection record: %s", type(exc).__name__)
                return False
        holds = "disposable"
        return False
    finally:
        if reader is not None:
            os.close(reader)
        if holds == "disposable":
            _done_with(side, journal)
        else:
            log.warning("kept a connection record aside, to be put back as soon as it can be")


def _take_out_record(path: str, may_remove) -> bool:
    """_take_out_record_once, one step at a time (_record_step)."""
    return _record_step(path, lambda: _take_out_record_once(path, may_remove))


def _take_out_record_once(path: str, may_remove) -> bool:
    """Remove the record only if `may_remove(bytes, mtime)` accepts the very file
    taken out (moved aside in one step, journaled first). One that is not the
    plugin's to remove goes back (renameat2 RENAME_NOREPLACE), unless another
    client has written a newer one meanwhile. On any failure, or a process
    stopped midway, it is put back at the next start. True if the record is gone."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return False  # a FIFO, a link, a directory: no record, left as it is
    except FileNotFoundError:
        return True  # nothing to remove
    side = _side_path(path)
    journal = _journal_path(side)
    _write_journal(journal, {"kind": "take"})
    try:
        os.rename(path, side)
    except FileNotFoundError:
        _unlink_quietly(journal)
        return True  # nothing to remove
    except OSError:
        _unlink_quietly(journal)
        raise
    holds = "taken"
    try:
        if not stat.S_ISREG(os.lstat(side).st_mode):
            try:
                if _put_back(side, path):
                    holds = "back"
            except FileExistsError:
                pass
            return False  # put there meanwhile, no record: back it goes (or stays aside)
        before = _file_identity(side)  # what is decided on: bytes, time written, access
        taken = _read_record_file(side)
        try:
            removable = taken is not None and bool(may_remove(taken[0], taken[1]))
        except Exception:  # noqa: BLE001
            removable = False
        decided = before if removable else None  # bound to it, as for a write
        if decided is None:
            removable = False  # it cannot be told what was decided on
        if removable:
            entry = {"kind": "take", "committed": True, "decided": decided}
            _write_journal(journal, entry)
            if _same_file(side, decided) is True:
                holds = "disposable"
                return True
            # Written there since (through a file a client opened before): whose
            # it is now is checked again, as at the next start.
            _recover_one(path, side, entry)
            if not os.path.lexists(side):
                holds = "disposable"
            return not os.path.lexists(path)
        try:
            if _put_back(side, path):
                holds = "back"
                return False
        except FileExistsError:
            pass
        # A newer record took the path: noted first, so a removal of it later
        # leaves the older one removed too.
        _write_journal(journal, {"kind": "take", "newer": True})
        if _superseded_after(path, side, COMPLETE_WAIT):
            holds = "disposable"  # whole and later, or removed since: the older one goes
        return False
    finally:
        if holds == "disposable":
            if os.path.isdir(side) and not os.path.islink(side):
                log.warning("left a set-aside directory in place of a record: %s", os.path.basename(side))
            else:
                _done_with(side, journal)
        elif holds == "back":
            if not os.path.lexists(side):
                _unlink_quietly(journal)
        else:
            log.warning("kept a connection record aside, to be put back as soon as it can be")


def _plugins_own_record(found: tuple) -> bool:
    record = _record_from_bytes(found[0], found[1])
    return _own_bytes(found[0], _read_marker().get("empty")) \
        or (record[0] == "valid" and bool(record[1]) and record[1] == _read_owned_id())


def _recover_one(path: str, side: str, entry: dict) -> None:
    """Undo what a plugin process stopped midway left, from its journal. As in
    the step itself, a record removed meanwhile stays removed, and a newer write
    is never replaced."""
    if not stat.S_ISREG(os.lstat(side).st_mode):
        return
    kind = entry.get("kind")
    journal = _journal_path(side)
    if entry.get("committed") is True:
        decided = entry.get("decided")
        # A journal from before decisions were bound to a file: whether it was
        # written after the decision cannot be told, so whose it is is checked again.
        same = _same_file(side, decided) if decided is not None else False
        if same is True:
            _unlink_quietly(side)  # decided: the plugin's to replace or remove, still just that
            return
        if same is None:
            log.warning("kept a connection record aside that cannot be told apart")
            return
        # Written there after the decision (through a file a client opened before
        # it was moved): whose it is now is checked again before it goes.
        found = _read_record_file(side)
        if found is None:
            log.warning("kept a connection record aside that cannot be read")
            return
        if _plugins_own_record(found):
            _unlink_quietly(side)
            return
        if kind == "take":
            entry = {"kind": "take"}  # undecided again: back it goes, unless superseded
        else:
            # Another client's record, written after the plugin's went in. Until it
            # is whole it stays aside (a record written at the path since, whole,
            # or a removal, supersedes it); then it is undecided again, as a
            # record the plugin's displaced: put back as any other.
            if not _complete_record(side):
                if _gone(path) or (_written_since(path, entry) is True and _complete_record(path)
                                   and _written_after(path, side)):
                    _unlink_quietly(side)
                else:
                    log.warning("kept a connection record aside, written after the plugin's went in")
                return
            entry = {k: v for k, v in entry.items() if k not in ("committed", "decided", "displaced", "newer")}
        _write_journal(journal, entry)
    if kind == "take":
        # Taken out, not yet decided: back it goes, unless it is the plugin's own
        # (its clean-up was removing it) or a record is there now (newer).
        found = _read_record_file(side)
        if found is not None and _plugins_own_record(found):
            _unlink_quietly(side)
            return
        if entry.get("newer") is not True:
            try:
                if _put_back(side, path):
                    return
            except FileExistsError:
                pass
            _write_journal(_journal_path(side), dict(entry, newer=True))
        # A newer record took the path: it supersedes this one once whole (and
        # written after it), or once removed (it stays removed).
        if _superseded_after(path, side):
            _unlink_quietly(side)
        else:
            log.warning("kept a connection record aside: the one in place is not a complete later record")
        return
    if kind != "swap" or not isinstance(entry.get("sha256"), str):
        return
    if "ino" not in entry:
        _unlink_quietly(side)  # stopped while staging: it holds the plugin's bytes
        return
    try:
        at_path = os.lstat(path)
    except FileNotFoundError:
        at_path = None
    if at_path is not None and not stat.S_ISREG(at_path.st_mode):
        return  # something else there: left as it is
    side_ino = os.lstat(side).st_ino
    displaced, newer = entry.get("displaced"), entry.get("newer")
    if not (isinstance(displaced, dict) and "ino" in displaced):
        if side_ino == entry["ino"]:
            # The plugin's own record, never moved or swapped back: dropped only
            # while untouched.
            if "displaced" not in entry or _same_file(side, entry) is True:
                _unlink_quietly(side)
            return
        # Swapped in, not yet decided: `side` holds the record it displaced.
        if at_path is None:
            _unlink_quietly(side)  # removed meanwhile: it stays removed
            return
        displaced = _identity_or_inode(side)
        entry = dict(entry, displaced=displaced)
        _write_journal(journal, entry)  # what it is, before it moves again
    if _whole(newer) and (side_ino == displaced["ino"]
                          or (at_path is not None and at_path.st_ino == newer["ino"])):
        # Stopped just after the newer record went in (whatever has been written
        # at the path since, newer still).
        if _newer_put_in(side, path, displaced, newer, staged=entry):
            _unlink_quietly(side)
        return
    if side_ino == displaced["ino"]:  # the displaced record is aside
        if not _whole(displaced) and _file_identity(side) is not None:
            displaced = _file_identity(side)  # readable now
            entry = dict(entry, displaced=displaced)
            _write_journal(journal, entry)
        if at_path is None:
            _unlink_quietly(side)  # removed meanwhile: it stays removed
            return
        in_place = _same_file(path, entry)
        if in_place is None:
            log.warning("left a connection record in place that cannot be told apart")
            return
        if not in_place:
            # Written at the path (content or access) since the plugin's record
            # went in: it stays as it is; the displaced record goes once the path
            # was written after it, not only its access changed. Untouched since it
            # was identified is not enough: it may have been identified only now,
            # a write through a file a client opened before included.
            aside = _same_file(side, displaced)
            if _written_since(path, entry) is True and _complete_record(path) \
                    and aside is not None and _written_after(path, side):
                _unlink_quietly(side)
            else:
                log.warning("kept a connection record aside: the one in place is not yet a complete newer record")
            return
        if not _settled_record(side):
            log.warning("kept a connection record aside until it is complete")
            return  # a client mid-write: back once it is whole (or left so)
        _exchange(side, path)  # swapped back in
    # `side` holds what the path held: the plugin's record untouched, or newer.
    if _whole(newer):
        newer = _newer_now(side, path, journal, entry, displaced, newer)
    untouched = _same_file(side, entry)
    if untouched is None:
        log.warning("kept a connection record aside that cannot be told apart")
    elif untouched or (_put_newer_back(side, path, displaced, newer, staged=entry) if _whole(newer)
                       else _keep_newer(side, path, journal, entry, displaced)):
        _unlink_quietly(side)


def _recover_side_records(path: str) -> None:
    """Records set aside by a plugin process that has gone (stopped midway):
    each undone from its journal, by one plugin process at a time. One still in
    use by a live process, or with no journal to tell what it is, is left."""
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if not runtime or not os.path.isdir(runtime):
        return
    import fcntl
    lock = os.open(os.path.join(runtime, RECOVERY_LOCK), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # another plugin process is at it: put back by the retry, as soon as it can be
        _recover_side_records_locked(path)
    finally:
        os.close(lock)
        # Anything still set aside (a record a client is still writing, kept aside
        # until it is whole; or the lock was held) goes back by itself, not only at
        # the next record step.
        if _set_aside_for(path):
            _retry_set_aside(path)


def _recover_side_records_locked(path: str, own: bool = False) -> None:
    """With the lock held. `own`: this process's records set aside too (no step
    of its own runs while it holds the lock)."""
    directory, name = os.path.split(path)
    groups = _set_aside_groups(path)
    if groups is None:
        return
    for pid, token in sorted(groups):
        if not (own and pid == os.getpid()) and not _owner_gone(directory, name, pid, token):
            continue  # a live plugin process's (this one's own, while its step runs)
        side = os.path.join(directory, f"{name}.{pid}.{token}{SIDE_SUFFIX}")
        journal = _journal_path(side)
        _unlink_quietly(journal + JOURNAL_NEW)  # a journal write that never finished
        try:
            fd = os.open(journal, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            with os.fdopen(fd, "r", encoding="utf-8") as fh:
                if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                    raise ValueError("not a file")
                entry = json.loads(fh.read(JOURNAL_MAX))  # access (ACLs, attributes) included
        except FileNotFoundError:
            entry = None
        except (OSError, ValueError):
            log.warning("left a set-aside connection record with an unreadable journal")
            continue
        if not os.path.lexists(side):
            _unlink_quietly(journal)
            continue
        if not isinstance(entry, dict):
            log.warning("left a set-aside connection record with no journal")
            continue
        try:
            _recover_one(path, side, entry)
        except OSError as exc:
            log.warning("could not put back a set-aside record: %s", type(exc).__name__)
            continue
        if not os.path.lexists(side):
            _unlink_quietly(journal)


def _write_owned_id(connection_id: str) -> None:
    """Note (best effort) that the plugin started this connection; "" forgets it."""
    path = _owned_marker_path()
    if not path:
        return
    if connection_id:
        _write_marker({"id": connection_id})
        return
    with _MARKER_LOCK:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("could not forget the plugin's connection: %s", type(exc).__name__)


def _write_marker(data: dict) -> None:
    """Replace the marker whole. Each write has a temporary file of its own, and
    writes from the event loop and Proton's worker threads take turns."""
    path = _owned_marker_path()
    if not path:
        return
    with _MARKER_LOCK:
        tmp = f"{path}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data))
            os.replace(tmp, path)
        except OSError as exc:
            log.warning("could not note the plugin's own connection: %s", type(exc).__name__)
            try:
                os.unlink(tmp)
            except OSError:
                pass


SESSION_MARKER = "proton-for-omarchy-session.json"


def _session_marker_path() -> str:
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    return os.path.join(runtime, SESSION_MARKER) if runtime and os.path.isdir(runtime) else ""


def _read_session_marker(server: str) -> tuple[int, bool]:
    """(start time in ms, may be saved to history) of the connection to `server`
    recorded this login session; (0, False) when there is none."""
    path = _session_marker_path()
    if not path or not server:
        return 0, False
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return 0, False  # a FIFO or device there must not hang the backend
            data = json.loads(fh.read(4096))
    except (OSError, ValueError):
        return 0, False
    if not isinstance(data, dict) or data.get("server") != _marker_name(server):
        return 0, False
    since = data.get("sinceMs")
    if type(since) is not int or not 0 < since <= _now_ms():
        return 0, False
    return since, data.get("record") is True


def _marker_name(server: str) -> str:
    """The marker identifies the server without naming it (it may say "not saved")."""
    return hashlib.sha256(server.encode()).hexdigest()[:16]


def _write_session_marker(server: str, since_ms: int, record: bool = False) -> bool:
    """False when the marker could neither be written nor removed, so it may still
    say an earlier `record` value."""
    path = _session_marker_path()
    if not path:
        return True  # no runtime folder: there is no marker to update
    try:
        if not server:
            os.unlink(path)
            return True
        tmp = f"{path}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"server": _marker_name(server), "sinceMs": since_ms, "record": bool(record)}))
        os.replace(tmp, path)
        return True
    except FileNotFoundError:
        return True  # nothing to remove
    except OSError:
        pass
    # Could not be rewritten: remove it instead (works on a full tmpfs). A connection
    # with no marker is never saved after a restart.
    for leftover in (f"{path}.{os.getpid()}.tmp", path):
        try:
            os.unlink(leftover)
        except FileNotFoundError:
            pass
        except OSError:
            return False
    return True


def _error_text(exc: BaseException) -> str:
    message = getattr(exc, "message", None) or str(exc) or exc.__class__.__name__
    return clean_text(scrub_text(str(message)), 240)


class _Fido2Interaction:
    """proton UserInteraction bridged to NDJSON events.

    prompt_up/request_pin/request_uv run on a worker thread (the fido2 lib's
    `get_assertion` is executed via asyncio.to_thread); request_key_selection
    runs on the loop thread.
    """

    def __init__(self, client: "ProtonClient", loop: asyncio.AbstractEventLoop):
        self.client = client
        self.loop = loop

    def _emit(self, kind: str) -> None:
        if threading.current_thread() is threading.main_thread():
            self.client.emit("fido2_prompt", {"kind": kind})
        else:
            self.loop.call_soon_threadsafe(self.client.emit, "fido2_prompt", {"kind": kind})

    def prompt_up(self) -> None:
        self._emit("touch")

    def request_key_selection(self) -> None:
        self._emit("select_key")

    def request_uv(self, *args, **kwargs) -> bool:
        self._emit("touch")
        return True

    def request_pin(self, *args, **kwargs):
        future = asyncio.run_coroutine_threadsafe(self.client._wait_for_pin(), self.loop)
        try:
            return future.result(timeout=FIDO2_TIMEOUT) or None
        except Exception:  # noqa: BLE001 - timeout/cancel both mean "no PIN"
            future.cancel()
            return None


def _split_config(st, mode: str):
    """Split tunneling rules for one mode. 5.x keeps them in a config_by_mode
    dict; 6.x has fixed `exclude` and `include` groups."""
    by_mode = getattr(st, "config_by_mode", None)
    if isinstance(by_mode, dict):
        return by_mode.get(mode)
    return getattr(st, mode, None) if mode in ("exclude", "include") else None


def _set_custom_dns(settings, custom_dns_cls, enabled: bool, entries) -> None:
    """6.x settings groups are read-only slots edited in place; 5.x replaced
    the whole CustomDNS object."""
    try:
        settings.custom_dns = custom_dns_cls(enabled=enabled, ip_list=list(entries))
    except (AttributeError, TypeError):
        settings.custom_dns.enabled = bool(enabled)
        settings.custom_dns.ip_list = tuple(entries)


class ProtonClient:
    def __init__(self, emit: Callable[[str, Any], None], profiles):
        self.emit = emit
        self.profiles = profiles
        self.api = None
        self.connector = None
        self.mods: dict[str, Any] = {}
        self.import_error = ""
        self.index = ServerIndex()
        self.meter = TrafficMeter()
        self.panel_open = False
        self.connected_since_ms = 0
        self.last_state: dict = {"connectionState": "disconnected"}
        self.last_target: dict | None = None
        self.pending_target: dict | None = None
        self.requires_reconnect: set[str] = set()
        self.twofa_pending = False
        self.refresher_enabled = False
        self.auto_refresh = True
        self._refresher_task = None
        self._traffic_task: asyncio.Task | None = None
        self._session: dict | None = None  # the connection being timed for history
        self._session_task: asyncio.Task | None = None
        # None until the panel says (set_history, sent as soon as the backend is
        # ready): nothing is recorded before the user's choice is known.
        self.history_enabled: bool | None = None
        self._enable_requested_ns = 0  # "history on" not yet written to the state file
        self._off_requested_ns = 0  # when "history off" was asked for (ns)
        self._enable_refused = False  # an "on" another backend's later "off" overruled
        self._record_next = False  # whether the connection now coming up may be saved to history
        self._connect_task: asyncio.Task | None = None
        self._connect_started = False
        self._fido2_task: asyncio.Task | None = None
        self._fido2_cancel: threading.Event | None = None
        self._pin_future: asyncio.Future | None = None
        self._state_waiters: list[list] = []  # [types, future, old_conn, seen_new_connecting]
        self._login_guard: _LoginTunnelGuard | None = None
        self._settings_cache: dict | None = None
        self.started_ms = _now_ms()

    # ------------------------------------------------------------------ setup

    @property
    def available(self) -> bool:
        return self.api is not None

    async def start(self) -> None:
        if not os.environ.get("XDG_RUNTIME_DIR"):
            self.import_error = "XDG_RUNTIME_DIR is not set"
            return
        try:
            from proton.vpn.connection import events, states  # noqa: PLC0415
            from proton.vpn.core.api import ProtonVPNAPI  # noqa: PLC0415
            from proton.vpn.core.vpnconnector import VPNConnector  # noqa: PLC0415
            from proton.vpn.core.session_holder import ClientTypeMetadata  # noqa: PLC0415
            from proton.vpn.core.settings import (  # noqa: PLC0415
                CustomDNSEntry, NetShield, SplitTunnelingConfig, SplitTunnelingMode)
            from proton.vpn.core.settings.custom_dns import CustomDNS  # noqa: PLC0415
            from proton.session import exceptions as session_exc  # noqa: PLC0415
            from proton.vpn.session import exceptions as vpn_session_exc  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001 - missing/broken dependency is reported, not fatal
            self.import_error = clean_text(scrub_text(f"Proton VPN libraries unavailable: {exc}"), 240)
            log.warning("%s", self.import_error)
            return
        self.mods = {
            "events": events, "states": states, "CustomDNSEntry": CustomDNSEntry, "CustomDNS": CustomDNS,
            "NetShield": NetShield, "SplitTunnelingConfig": SplitTunnelingConfig,
            "SplitTunnelingMode": SplitTunnelingMode, "session_exc": session_exc,
            "vpn_session_exc": vpn_session_exc, "VPNConnector": VPNConnector,
        }
        # Before Proton's keyring backend is created: its session must never be
        # stored in a form that breaks a keyring without a password (keyring_guard).
        keyring_guard.install()
        try:
            self.api = ProtonVPNAPI(ClientTypeMetadata(type="cli"))
            self.protections = _SharedProtections()
            self.protections.on_kept = lambda: self.emit("notice", {"code": "kept_for_other_client"})
            self.connector = await _start_connector(self.api, self.mods.get("VPNConnector"), self.protections)
            self.connector.register(self)
        except Exception as exc:  # noqa: BLE001 - keyring/D-Bus failures surface in the snapshot
            self.import_error = _error_text(exc)
            log.warning("Proton VPN init failed: %s", self.import_error)
            self.api = None
            self.connector = None
            return
        self._record_state(self.connector.current_state, initial=True)
        if self._logged_in():
            await self._after_login(initial=True)
            # Re-derive server details now that the index exists.
            self._record_state(self.connector.current_state, initial=True)

    async def shutdown(self) -> None:
        self.set_panel_open(False)
        if self._fido2_cancel:
            self._fido2_cancel.set()
        if self.connector:
            try:
                self.connector.unregister(self)
            except Exception:  # noqa: BLE001
                pass
        if self.api and self.refresher_enabled:
            try:
                await asyncio.wait_for(self.api.refresher.disable(), 2)
            except Exception:  # noqa: BLE001
                pass

    def _logged_in(self) -> bool:
        if not self.api:
            return False
        try:
            return bool(self.api.is_user_logged_in())
        except Exception as exc:  # noqa: BLE001 - locked keyring
            log.warning("keyring check failed: %s", _error_text(exc))
            return False

    def _tier(self) -> int:
        try:
            return int(self.api.user_tier)
        except Exception:  # noqa: BLE001 - account data not loaded yet
            return 0

    async def _after_login(self, initial: bool = False) -> None:
        refresher = self.api.refresher
        try:
            fetch = refresher.get_up_to_date_server_list()
            # At login the network may still be coming up; don't hold startup
            # (and connect-at-login) hostage to a slow fetch, use the cache.
            # Later (after sign-in) it runs under the bridge lock: bounded, so a stalled
            # network never holds up a disconnect.
            server_list = await asyncio.wait_for(fetch, SERVER_LIST_STARTUP_WAIT if initial else API_STEP_TIMEOUT)
            self._rebuild_index(server_list)
        except Exception as exc:  # noqa: BLE001 - offline start keeps whatever cache exists
            log.warning("server list refresh failed: %s", _error_text(exc))
            if self.api.server_list is not None:
                self._rebuild_index(self.api.server_list)
        refresher.set_server_list_updated_callback(self._on_servers_changed)
        refresher.set_server_loads_updated_callback(self._on_servers_changed)
        refresher.set_error_callback(self._on_refresher_error)
        await self._apply_refresher()
        try:
            await self._load_settings_cache()
        except Exception as exc:  # noqa: BLE001 - settings are reloaded on demand; never abort startup
            log.warning("settings load failed: %s", _error_text(exc))

    # The refresher keeps server loads, client config and the VPN certificate
    # fresh. With autoRefreshServers off it still runs while a connection is up
    # so certificates keep renewing; connect() refreshes them on demand anyway.
    def _refresher_wanted(self) -> bool:
        return self.auto_refresh or self.last_state.get("connectionState") in ("connecting", "connected")

    async def _apply_refresher(self) -> None:
        if not self.api or not self._logged_in():
            return
        want = self._refresher_wanted()
        if want == self.refresher_enabled:
            return
        try:
            if want:
                await self.api.refresher.enable()
            else:
                await self.api.refresher.disable()
            self.refresher_enabled = want
        except Exception as exc:  # noqa: BLE001
            log.warning("refresher %s failed: %s", "enable" if want else "disable", _error_text(exc))

    def _sync_refresher(self) -> None:
        if self._refresher_wanted() == self.refresher_enabled:
            return
        if self._refresher_task is not None and not self._refresher_task.done():
            return
        self._refresher_task = asyncio.get_running_loop().create_task(self._apply_refresher())

    async def set_auto_refresh(self, enabled: bool) -> dict:
        self.auto_refresh = bool(enabled)
        await self._apply_refresher()
        return {"autoRefresh": self.auto_refresh, "refresherEnabled": self.refresher_enabled}

    # ----------------------------------------------------------- server index

    def _rebuild_index(self, server_list) -> None:
        if server_list is None:
            return
        records = []
        for s in server_list.logicals:
            try:
                data = getattr(s, "_data", None) or {}
                bits = data.get("Features")
                if not isinstance(bits, int):
                    bits = 0
                    for f in s.features:
                        bits |= int(f)
                exit_ips = {}
                for phys in data.get("Servers") or []:
                    if isinstance(phys, dict) and phys.get("EntryIP"):
                        if phys.get("ExitIP"):  # never guess: an entry IP is not the egress address
                            exit_ips[str(phys["EntryIP"])] = str(phys["ExitIP"])
                records.append(Record(
                    name=s.name, exit_country=(s.exit_country or "").upper(),
                    entry_country=(s.entry_country or "").upper(), exit_name=s.exit_country_name,
                    entry_name=s.entry_country_name, city=s.city or "", load=int(s.load or 0),
                    score=float(s.score or 0), tier=int(s.tier), enabled=bool(s.enabled), features=bits,
                    smart_routing=bool(data.get("HostCountry")), exit_ips=exit_ips))
            except Exception:  # noqa: BLE001 - one malformed entry must not drop the list
                continue
        updated = _parse_modified(getattr(server_list, "last_modified_time", None))
        self.index.rebuild(records, updated or _now_ms())
        self._backfill_exit_ip()

    def _backfill_exit_ip(self) -> None:
        if self.last_state.get("connectionState") != "connected":
            return
        current = self.last_state.get("connectionDetails") or {}
        if current.get("vpnIp"):
            return
        conn = getattr(getattr(self, "connector", None), "current_connection", None)
        exit_ip = self._exit_ip(conn)
        if exit_ip:
            self.last_state = {**self.last_state, "connectionDetails": {**current, "vpnIp": exit_ip},
                               "server": self._server_info(conn)}
            self.emit("state", self.last_state)

    def _on_servers_changed(self) -> None:
        if self.api and self.api.server_list is not None:
            self._rebuild_index(self.api.server_list)
            self.emit("servers_updated", self.servers_summary())

    def _on_refresher_error(self, exc: Exception) -> None:
        log.warning("refresher error: %s", _error_text(exc))

    def servers_summary(self) -> dict:
        return {"countryCount": self.index.country_count, "serverCount": len(self.index.records),
                "updatedAtMs": self.index.updated_at_ms,
                "countries": self.index.countries(user_tier=self._tier())}

    async def _refresh_loads_quietly(self) -> None:
        """Fresh loads before picking a replacement server; best effort, bounded."""
        try:
            session = self.api._session_holder.session  # noqa: SLF001
            await asyncio.wait_for(session.update_server_loads(), 8)
            self._rebuild_index(self.api.server_list)
            self.emit("servers_updated", self.servers_summary())
        except Exception as exc:  # noqa: BLE001 - stale loads are still usable
            log.warning("could not refresh loads before switching: %s", _error_text(exc))

    async def refresh_servers(self, force: bool) -> dict:
        self._require_login()
        session = self.api._session_holder.session  # noqa: SLF001 - no public "force" refresh
        try:
            if force or self.api.server_list is None:
                await asyncio.wait_for(session.fetch_server_list(), API_STEP_TIMEOUT)
            else:
                await asyncio.wait_for(session.update_server_loads(), API_STEP_TIMEOUT)
        except asyncio.TimeoutError as exc:
            raise ProtocolError("timeout", "Proton's servers did not answer in time") from exc
        except Exception as exc:  # noqa: BLE001
            raise ProtocolError("refresh_failed", _error_text(exc)) from exc
        self._rebuild_index(self.api.server_list)
        summary = self.servers_summary()
        self.emit("servers_updated", summary)
        return {"countryCount": summary["countryCount"], "serverCount": summary["serverCount"],
                "updatedAtMs": summary["updatedAtMs"]}

    def query_servers(self, params: dict) -> dict:
        tier = self._tier()
        query = params["query"]
        feature, sort, limit = params["feature"], params["sort"], params["limit"]
        if query:
            return {"mode": "search", **self.index.search(query, feature, tier, limit)}
        country = params["countryCode"]
        if not country:
            return {"mode": "countries", "countries": self.index.countries(feature, sort, tier)}
        if params["entryCountry"] or (params["includeServers"] and params.get("secureCore")):
            return {"mode": "secure_core", "country": country, "countryName": self.index.country_name(country),
                    "entryCountry": params["entryCountry"],
                    "servers": self.index.secure_core_servers(country, params["entryCountry"], tier, limit)}
        if params["includeServers"]:
            return {"mode": "servers", "country": country, "countryName": self.index.country_name(country),
                    "city": params["city"],
                    "servers": self.index.city_servers(country, params["city"], feature, sort, tier, limit)}
        return {"mode": "country", **self.index.country_detail(country, feature, sort, tier)}

    # ------------------------------------------------------------ state feed

    def status_update(self, state) -> None:
        """VPNStateSubscriber callback (runs on the loop thread)."""
        try:
            self._record_state(state)
        except Exception:  # noqa: BLE001 - waiters below must still resolve
            log.exception("could not record VPN state")
        kind = int(state.type)
        guard = self._login_guard
        if guard is not None:
            guard.observe(kind)
            # Disconnected is reported after its tasks ran (the kill switch steps
            # included), so the guard can go now if the connect is over.
            if guard.settled and not guard.in_connect:
                self._release_login_guard()
        conn = getattr(state.context, "connection", None)
        for waiter in list(self._state_waiters):
            types, future, old_conn = waiter[0], waiter[1], waiter[2]
            if future.done():
                continue
            if old_conn is not None and conn is old_conn and kind != 4:
                continue
            if kind == 1:
                waiter[3] = True
            # A connect attempt that falls back to Disconnected (closed elsewhere,
            # or the tunnel went down) ends the wait instead of timing out.
            if kind in types or kind == 4 or (kind == 0 and waiter[3] and 2 in types):
                future.set_result(state)

    def _record_state(self, state, initial: bool = False) -> None:
        if state is None:
            return
        kind = STATE_NAMES.get(int(state.type), "disconnected")
        ctx = state.context
        conn = getattr(ctx, "connection", None)
        event = getattr(ctx, "event", None)
        ev_ctx = getattr(event, "context", None)
        details = getattr(ev_ctx, "connection_details", None)
        prev = self.last_state.get("connectionState")
        data: dict = {"connectionState": kind, "server": None, "connectionDetails": None,
                      "forwardedPort": None, "connectedSinceMs": 0, "iface": "",
                      "errorCode": "", "errorMessage": "",
                      "requiresReconnectFlags": sorted(self.requires_reconnect)}
        if conn is not None:
            data["server"] = self._server_info(conn)
        if kind == "connected":
            if prev != "connected" or not self.connected_since_ms:
                # After a backend or shell restart, keep the real start time of a
                # connection that was already up instead of restarting the clock.
                name_now = (data["server"] or {}).get("name", "")
                restoring = initial and not self.pending_target
                since, was_recordable = _read_session_marker(name_now) if restoring else (0, False)
                self.connected_since_ms = since or _now_ms()
                # A connection already up before this backend started keeps the history
                # opt-out it had; when that is unknown, it is never saved.
                if restoring:  # the marker says whether it may be saved; history must not be off
                    self._record_next = self.history_enabled is not False and was_recordable
                else:
                    self._record_next = self.history_enabled is True
                _write_session_marker(name_now, self.connected_since_ms, self._record_next)
                self.requires_reconnect.clear()
                data["requiresReconnectFlags"] = []
                iface = detect_interface()
                self.meter.reset(iface)
                if self.pending_target:
                    self._remember_recent(self.pending_target, data["server"])
                    self.last_target = self.pending_target
                    self.pending_target = None
            current = self._current_target(data["server"])
            data["target"] = current
            name = (data["server"] or {}).get("name", "")
            if self._session and self._session["server"] != name:
                self._finish_session()
                # A new server within this backend's own lifetime: a fresh connection.
                self._record_next = self.history_enabled is True
                _write_session_marker(name, self.connected_since_ms, self._record_next)
            if self._session is None and name:
                self._start_session(data["server"], current, self._record_next)
            data["connectedSinceMs"] = self.connected_since_ms
            data["iface"] = self.meter.iface or ""
            # details.device_ip is the user's own public IP, so it is never surfaced.
            exit_ip = self._exit_ip(conn)
            prev_details = self.last_state.get("connectionDetails") if prev == "connected" else None
            if details is not None or exit_ip or prev_details:
                prev_details = prev_details or {}
                agent_ip = clean_text(getattr(details, "server_ipv4", "") or "", 64) if details is not None else ""
                data["connectionDetails"] = {
                    # The local agent's server_ipv4 is the live egress address; the
                    # server list's ExitIP is the fallback until the agent reports.
                    "vpnIp": agent_ip or prev_details.get("vpnIp", "") or exit_ip,
                    "serverIpv4": agent_ip or prev_details.get("serverIpv4", ""),
                    "serverIpv6": (clean_text(getattr(details, "server_ipv6", "") or "", 64)
                                   if details is not None else "") or prev_details.get("serverIpv6", ""),
                }
            try:
                port = state.forwarded_port
                data["forwardedPort"] = int(port) if port else None
            except Exception:  # noqa: BLE001 - not every event carries a context
                data["forwardedPort"] = self.last_state.get("forwardedPort")
        else:
            if (self.connected_since_ms or initial) and kind in ("disconnected", "error"):
                _write_session_marker("", 0)
            self.connected_since_ms = 0
            if self._session:
                self._finish_session()
            if kind == "disconnected":
                self.meter.reset("")
            if kind in ("disconnected", "error") and self.requires_reconnect:
                self.requires_reconnect.clear()
                data["requiresReconnectFlags"] = []
        if kind == "error":
            code, message = ERROR_EVENTS.get(type(event).__name__ if event else "",
                                             ("error", "The VPN connection failed"))
            err = getattr(ev_ctx, "error", None)
            data["errorCode"] = code
            data["errorMessage"] = message if err is None else clean_text(f"{message} ({_error_text(err)})", 240)
        self.last_state = data
        if not initial:
            self.emit("state", data)
        self._sync_traffic()
        if not initial:
            self._sync_refresher()

    def _exit_ip(self, conn) -> str:
        if conn is None:
            return ""
        name = clean_text(getattr(conn, "server_name", "") or "", 64)
        entry = clean_text(getattr(conn, "server_ip", "") or "", 64)
        rec = self.index.by_name.get(name.upper()) if name else None
        if rec is None or not entry:
            return ""
        return clean_text(rec.exit_ips.get(entry, ""), 64)

    def _server_info(self, conn) -> dict:
        name = clean_text(getattr(conn, "server_name", "") or "", 64)
        rec = self.index.by_name.get(name.upper()) if name else None
        protocol = getattr(conn, "protocol", "") or ""
        label = getattr(conn, "ui_protocol", "") or self._protocol_label(protocol)
        info = {"name": name, "protocol": protocol, "protocolLabel": clean_text(label, 32),
                "country": "", "countryName": "", "entryCountry": "", "entryName": "", "city": "",
                "load": None, "features": [], "secureCore": False}
        if rec:
            info.update({"country": rec.exit_country, "countryName": rec.exit_name,
                         "entryCountry": rec.entry_country, "entryName": rec.entry_name, "city": rec.city,
                         "load": rec.load, "features": feature_tags(rec.features), "secureCore": rec.secure_core})
        return info

    async def _wait_state(self, types: set, timeout: float, old_conn=None):
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        waiter = [types, future, old_conn, False]
        self._state_waiters.append(waiter)
        try:
            return await asyncio.wait_for(future, timeout)
        finally:
            self._state_waiters.remove(waiter)

    # --------------------------------------------------------------- traffic

    def set_panel_open(self, open_: bool) -> None:
        self.panel_open = open_
        self._sync_traffic()

    def _sync_traffic(self) -> None:
        want = self.panel_open and self.last_state.get("connectionState") == "connected"
        running = self._traffic_task is not None and not self._traffic_task.done()
        if want and not running:
            self._traffic_task = asyncio.get_running_loop().create_task(self._traffic_loop())
        elif not want and running:
            self._traffic_task.cancel()
            self._traffic_task = None

    async def _traffic_loop(self) -> None:
        try:
            while True:
                if not self.meter.iface:
                    self.meter.reset(detect_interface())
                sample = self.meter.sample()
                if sample and self._session and sample["totalRxBytes"] >= self._session["rx"] \
                        and sample["totalTxBytes"] >= self._session["tx"]:
                    self._session["rx"], self._session["tx"] = sample["totalRxBytes"], sample["totalTxBytes"]
                if sample:
                    sample["uptimeSec"] = max(0, (_now_ms() - self.connected_since_ms) // 1000) \
                        if self.connected_since_ms else 0
                    self.emit("traffic", sample)
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            pass

    # --------------------------------------------------------------- history

    def _current_target(self, server: dict | None) -> dict | None:
        """What the current connection was asked for, so it can be saved as a profile.

        Falls back to the server itself when the connection was made elsewhere
        (Proton's own app) or the remembered target no longer matches it.
        """
        server = server or {}
        name = server.get("name", "")
        target = dict((self.last_target or {}).get("target") or {})
        target.pop("avoidCurrent", None)
        # The remembered target only describes this connection if it landed on this
        # very server; anything else was connected (or moved) outside the plugin.
        stale = (self.last_target or {}).get("server") != name
        if not target or stale:
            if not name:
                return None
            try:
                target = connect_target({"targetType": "server", "serverName": name})
            except ProtocolError:
                return None
        label, detail = self._target_label(target, server)
        return {"target": target, "label": label, "detail": detail}

    def _start_session(self, server: dict, current: dict | None, record: bool | None = None) -> None:
        self._session = {"server": server.get("name", ""), "country": server.get("country", ""),
                         "label": (current or {}).get("label") or server.get("name", ""),
                         "start": (self.connected_since_ms // 1000) or int(time.time()), "rx": 0, "tx": 0,
                         "startMs": self.connected_since_ms or _now_ms(),  # checked against the clear time
                         # Only a connection made entirely with history on is ever saved.
                         "record": (self.history_enabled is True) if record is None
                                   else (bool(record) and self.history_enabled is not False)}
        if self._session_task is None or self._session_task.done():
            try:
                self._session_task = asyncio.get_running_loop().create_task(self._session_loop())
            except RuntimeError:  # no loop (unit tests building state synchronously)
                self._session_task = None

    def _read_session_bytes(self) -> None:
        if not self._session:
            return
        iface = self._session.get("iface") or self.meter.iface or detect_interface()
        totals = read_totals(iface)
        # Counters only grow within one tunnel; smaller numbers mean a new tunnel
        # already took the interface name, so keep what this session measured.
        if totals and totals[0] >= self._session["rx"] and totals[1] >= self._session["tx"]:
            self._session["rx"], self._session["tx"] = totals
            self._session["iface"] = iface

    async def _session_loop(self) -> None:
        # Two small sysfs reads every 30 s while connected; the interface is gone
        # by the time the disconnect event arrives, so totals are kept as we go.
        try:
            while self._session:
                self._read_session_bytes()
                await asyncio.sleep(30)
        except asyncio.CancelledError:
            pass

    def _finish_session(self) -> None:
        self._read_session_bytes()  # the tunnel may still be up while disconnecting
        session, self._session = self._session, None
        if self._session_task is not None:
            self._session_task.cancel()
            self._session_task = None
        self.retry_history_clear()
        if not session or not session.get("record") or self.history_enabled is not True \
                or self.profiles.history_clear_pending:
            # History off at any point during this connection, or an earlier
            # deletion is not confirmed yet: nothing new is saved.
            return
        session.pop("record", None)
        session["end"] = int(time.time())
        try:
            self.profiles.add_history(session)
            self.emit("profiles", self.profiles.snapshot())
        except Exception as exc:  # noqa: BLE001
            log.warning("could not store history: %s", _error_text(exc))

    def history_recording(self) -> bool:
        """Whether anything about connections (history, recents) may be saved now."""
        return self.history_enabled is True and not self.profiles.history_clear_pending

    def forget_current_session(self) -> None:
        """The connection that is up now is never saved (history was cleared or turned
        off during it), not even after a backend restart picks it up again."""
        self._record_next = False
        if self._session:
            self._session["record"] = False
            if not _write_session_marker(self._session["server"], self.connected_since_ms, False):
                log.warning("could not update the session marker; history stays protected by the clear time")

    def clear_history(self) -> None:
        """"Clear history": everything up to now goes, including the live connection.
        Like turning history off, a failed deletion stays pending and is retried."""
        self._delete_history()

    def _delete_history(self, backups: bool = True) -> None:
        off_ns = self._off_requested_ns if self.history_enabled is False else 0
        noted = self.profiles.mark_history_clear_pending(off_ns)
        self.forget_current_session()
        try:
            self.profiles.clear_history(backups=backups, off_ns=off_ns)
        except ProtocolError as exc:
            message = ("Could not delete the connection history yet. It will be retried." if noted else
                       "Could not delete the connection history, nor note it for after a restart. "
                       "It is retried while the panel is running.")
            raise ProtocolError("history_clear_failed", message) from exc
        finally:
            self.emit("profiles", self.profiles.snapshot())

    def set_history_enabled(self, enabled: bool) -> None:
        # Logging stops first; deleting what is saved follows and is retried until
        # it succeeds (retry_history_clear), never silently dropped.
        startup = self.history_enabled is None  # the panel's first word after a (re)start
        self.history_enabled = enabled
        # When "on" was asked for: written to the shared state file once nothing is
        # pending, unless history was switched again after that (in any backend).
        stamp = self.profiles.history_stamp()
        self._enable_requested_ns = stamp if enabled else 0
        self._off_requested_ns = 0 if enabled else stamp
        self._enable_refused = False
        if enabled:
            # A deletion asked for earlier still has to happen (it is not cancelled by
            # turning history back on); until it does, nothing new is recorded.
            # It also records "on" in the shared state file once nothing is pending.
            self.retry_history_clear()
            self.emit("profiles", self.profiles.snapshot())
            if self._enable_refused:
                raise ProtocolError("history_save_failed",
                                    "Connection history was turned off again elsewhere, so it stays off.")
            if self._enable_requested_ns and not self.profiles.history_clear_pending:
                # The file still says off (or was never written): nothing is saved
                # until that succeeds (retried like a deletion), the safe side; say so.
                raise ProtocolError("history_save_failed",
                                    "Could not turn connection history on yet. Nothing is saved until it is.")
            return
        # Turned off now: delete everything, backups too. Already off (a restart):
        # re-applied without deleting backups, which cannot hold history then
        # unless a deletion was pending, in which case it runs in full.
        self._delete_history(backups=not startup or self.profiles.history_clear_pending)

    def retry_history_clear(self) -> None:
        """Finish a history deletion that failed earlier, then (history on) record in
        the shared state file that history is on; best effort, logged."""
        changed = False
        self.profiles.refresh_pending()  # another backend's failed deletion counts too
        if self.profiles.history_clear_pending:
            changed = True
            try:
                self.profiles.clear_history(
                    off_ns=self._off_requested_ns if self.history_enabled is False else 0)
            except ProtocolError as exc:
                log.warning("connection history still not deleted: %s", exc.message)
        if self._enable_requested_ns and not self.profiles.history_clear_pending:
            changed = True
            try:
                # False: switched off since, by another backend. That newer choice
                # stays in the file, and every locked write checks it.
                if not self.profiles.allow_history(self._enable_requested_ns):
                    self._enable_refused = True
                    log.warning("history stays off: it was turned off again elsewhere")
                self._enable_requested_ns = 0  # settled either way
            except ProtocolError as exc:
                log.warning("could not record that history is on: %s", exc.message)
        if changed:
            self.emit("profiles", self.profiles.snapshot())

    # --------------------------------------------------------------- latency

    async def measure_latency(self, names: list[str]) -> dict:
        """TCP connect time to each server's entry IP on port 443, in ms (None = no answer).

        Bounded: at most MAX_LATENCY servers, LATENCY_CONCURRENCY at a time, 1 s each.
        Only Proton's own server addresses from the server list are contacted.
        """
        self._require_login()
        sem = asyncio.Semaphore(LATENCY_CONCURRENCY)

        async def one(name: str) -> tuple[str, int | None]:
            rec = self.index.by_name.get(name.upper())
            entry = sorted(rec.exit_ips)[0] if rec and rec.exit_ips else ""
            try:
                ip = str(ipaddress.ip_address(entry))
            except ValueError:
                return name, None
            async with sem:
                started = time.monotonic()
                try:
                    _, writer = await asyncio.wait_for(asyncio.open_connection(ip, 443), LATENCY_TIMEOUT)
                except (OSError, asyncio.TimeoutError):
                    return name, None
                elapsed = round((time.monotonic() - started) * 1000)
                writer.close()
            return name, max(1, elapsed)

        results = await asyncio.gather(*(one(n) for n in names[:MAX_LATENCY]))
        return {"latency": dict(results)}

    # --------------------------------------------------------------- connect

    def _require_login(self) -> None:
        if not self.available:
            raise ProtocolError("unavailable", self.import_error or "Proton VPN is unavailable")
        if not self._logged_in():
            raise ProtocolError("not_logged_in", "Sign in to Proton VPN first")

    def _resolve(self, target: dict, exclude: str = "") -> tuple[Any, dict]:
        tier = self._tier()
        if target["targetType"] == "profile":
            entry = self.profiles.find(target["profileId"])
            if not entry:
                raise ProtocolError("not_found", "That profile no longer exists")
            target = dict(entry["target"])
        features = target.get("features") or []
        if tier < 1 and (features or target["targetType"] in ("secure_core", "feature")):
            raise ProtocolError("upgrade_required", "This connection needs a paid Proton VPN plan")
        rec = self.index.pick(target, tier, exclude)
        if rec is None:
            if target["targetType"] == "server":
                raise ProtocolError("not_found", "Server not found")
            raise ProtocolError("no_server", "No available server matches that choice")
        if rec.tier > tier:
            raise ProtocolError("upgrade_required", "This server needs a paid Proton VPN plan")
        if not rec.enabled:
            raise ProtocolError("maintenance", "This server is under maintenance")
        try:
            logical = self.api.server_list.get_by_name(rec.name)
        except Exception as exc:  # noqa: BLE001
            raise ProtocolError("not_found", "Server not found") from exc
        return logical, target

    def connect_in_progress(self) -> bool:
        task = self._connect_task
        return task is not None and not task.done()

    async def connect(self, target: dict, wait_for_network: bool = False) -> dict:
        self._connect_task = asyncio.current_task()
        try:
            return await self._connect(target, wait_for_network)
        finally:
            if self._connect_task is asyncio.current_task():
                self._connect_task = None

    async def _wait_for_network(self, name: str) -> None:
        """Block until the server's entry IP answers on 443, for up to NETWORK_WAIT.

        Right after login the wired or Wi-Fi link often has no address yet, and
        Proton then reports a Timeout without trying. Only the Proton server
        about to be used is contacted.
        """
        rec = self.index.by_name.get(name.upper())
        try:
            ip = str(ipaddress.ip_address(sorted(rec.exit_ips)[0])) if rec and rec.exit_ips else ""
        except ValueError:
            ip = ""
        if not ip:
            return
        deadline = time.monotonic() + NETWORK_WAIT
        while True:
            try:
                _, writer = await asyncio.wait_for(asyncio.open_connection(ip, 443), NETWORK_PROBE_TIMEOUT)
                writer.close()
                return
            except (OSError, asyncio.TimeoutError):
                pass
            if time.monotonic() >= deadline:
                raise ProtocolError("offline", "No network connection yet")
            await asyncio.sleep(NETWORK_PROBE_INTERVAL)

    async def _connect(self, target: dict, wait_for_network: bool = False) -> dict:
        self._connect_started = False
        self._require_login()
        target = dict(target)
        exclude = ""
        if target.pop("avoidCurrent", False):
            exclude = str((self.last_state.get("server") or {}).get("name") or "")
            await self._refresh_loads_quietly()
        if self.index.country_count == 0 and self.api.server_list is not None:
            self._rebuild_index(self.api.server_list)
        logical, resolved = self._resolve(target, exclude)
        if wait_for_network:
            # Connect at login: never replace a tunnel that is already up (the Proton
            # app's, say), whether it was there first or came up during the wait.
            self._require_no_tunnel()
            await self._wait_for_network(logical.name)
            self._require_no_tunnel()
        else:
            self._require_no_unknown_tunnel()
        refresher = self.api.refresher

        async def prepare():
            await refresher.update_certificate_if_necessary()
            config = await refresher.get_up_to_date_client_config()
            return config, await self.api.load_settings()

        try:
            client_config, settings = await asyncio.wait_for(prepare(), API_STEP_TIMEOUT)
            vpn_server = self.connector.get_vpn_server(logical, client_config)
        except asyncio.TimeoutError as exc:
            raise ProtocolError("timeout", "Proton's servers did not answer in time") from exc
        except Exception as exc:  # noqa: BLE001
            raise ProtocolError("connect_failed", _error_text(exc)) from exc
        # ... and once more after fetching the certificate, which can take a while.
        if wait_for_network:
            self._require_no_tunnel()
        else:
            self._require_no_unknown_tunnel()
        # The connector's own set-up (settings, kill switch, reachability, the
        # NetworkManager profile) still takes a moment, so the guard checks again at
        # the steps that would touch what another client set up, the activation
        # last. Connect at login looks for proton0 and for another running Proton
        # client; the panel, starting from no connection the connector knows, for a
        # tunnel that came up meanwhile (another Linux user's, say).
        self._release_login_guard()
        guard = None
        if wait_for_network:
            guard = _LoginTunnelGuard(self.mods.get("states"))
        elif not self.connector.is_connection_active:
            guard = _LoginTunnelGuard(self.mods.get("states"), tunnel_only=True)
        if guard is not None and wait_for_network:
            shared = getattr(self, "protections", None)
            if shared is not None:
                guard.unverified = lambda: shared._protections_owner() in ("client", "unknown")
        if guard is not None:
            guard.install(self.connector)
            self._login_guard = guard
        # Connecting from the panel while following another client's connection
        # replaces it: the user's own action, so its tear-down is not held back.
        # (Connect at login never replaces it: _require_no_tunnel.)
        protections = getattr(self, "protections", None)
        if protections is not None and not wait_for_network:
            protections.release_foreign(self.connector.current_connection)
        try:
            return await self._start_connection(logical, resolved, vpn_server, settings, guard)
        finally:
            if guard is not None:
                guard.in_connect = False
                if guard.done_with_connector() and self._login_guard is guard:
                    self._release_login_guard()
            # Otherwise the guard stays until the connector reports Disconnected
            # (status_update), or until the next connect.

    def _release_login_guard(self) -> None:
        guard, self._login_guard = self._login_guard, None
        if guard is not None:
            guard.restore()

    async def _start_connection(self, logical, resolved, vpn_server, settings, guard) -> dict:
        old_conn = self.connector.current_connection
        self.pending_target = {"target": resolved, "server": logical.name}
        waiter = asyncio.ensure_future(self._wait_state({2}, CONNECT_TIMEOUT, old_conn))
        try:
            await asyncio.sleep(0)
            self._connect_started = True
            await self.connector.connect(vpn_server, protocol=settings.protocol)
            state = await waiter
        except asyncio.TimeoutError as exc:
            self.pending_target = None
            await self._safe_disconnect()
            if guard is not None and await guard.stand_down():
                raise _stand_down_error(guard) from exc
            raise ProtocolError("timeout", "Connecting took too long and was cancelled") from exc
        except asyncio.CancelledError:
            self.pending_target = None
            if guard is not None and await guard.stand_down():
                # Stand down here, while the guard still keeps the other tunnel's
                # kill switch and records as they are.
                self._connect_started = False
                await self._safe_disconnect()
            raise
        except Exception as exc:  # noqa: BLE001
            self.pending_target = None
            await self._safe_disconnect()
            if guard is not None and await guard.stand_down():
                raise _stand_down_error(guard) from exc
            raise ProtocolError("connect_failed", _error_text(exc)) from exc
        finally:
            if not waiter.done():
                waiter.cancel()
        if guard is not None and await guard.stand_down():
            # Another client's tunnel came up during the set-up: activation was
            # refused, and the connector goes back to disconnected.
            self.pending_target = None
            await self._safe_disconnect()
            raise _stand_down_error(guard)
        if int(state.type) == 0:
            self.pending_target = None
            raise ProtocolError("connect_failed", "The connection closed before it finished")
        if int(state.type) == 4:
            self.pending_target = None
            data = self.last_state
            raise ProtocolError(data.get("errorCode") or "connect_failed",
                                data.get("errorMessage") or "The VPN connection failed")
        _write_owned_id(_connection_id(self.connector.current_connection))
        return {"server": logical.name}

    def _require_no_unknown_tunnel(self) -> None:
        """Connecting from the panel replaces the connection the connector knows
        (the plugin's own, or this user's other client's, by Proton's record), but
        never a tunnel on proton0 that nothing on record names: another Linux
        user's or root's, or one still being set up. Taking proton0 over would
        also take over that tunnel's host-wide kill switch."""
        if self.connector.is_connection_active:
            return
        names = _net_devices()
        if names is None:
            raise ProtocolError("tunnel_unknown",
                                "Can't tell whether another Proton VPN tunnel is up, so connecting could take it over")
        if TUNNEL_DEVICE in names:
            raise ProtocolError("already_connected",
                                "Another Proton VPN tunnel is up: disconnect it where it was started")

    def _require_no_tunnel(self) -> None:
        """Connect at login only into no tunnel at all: neither one this process's
        connector knows nor one another client (the official app) brought up on
        Proton's tunnel device, which a new connection would take over."""
        if self.connector.is_connection_active or _tunnel_device_up():
            raise ProtocolError("already_connected", "A VPN connection is already up")
        protections = getattr(self, "protections", None)
        if protections is not None and protections.is_foreign(self.connector.current_connection) \
                and int(getattr(self.connector.current_state, "type", 0)) != 0:
            # Another client's connection that has not ended (one that failed, say,
            # its kill switch still on): never replaced by an automatic connect.
            raise _stand_down_error()
        if protections is not None and protections.left_by_other_client():
            # Its connection dropped, its kill switch still on: replacing it is the
            # user's call, so they are told traffic stays blocked until they do.
            raise ProtocolError("other_client_blocking",
                                "Another Proton VPN client's kill switch is still on")
        if _other_client_running():
            # It may be connecting, with the shared kill switch on before its tunnel
            # appears; connecting to it is left to that client.
            raise _stand_down_error()

    def _remember_recent(self, pending: dict, server: dict | None) -> None:
        if not self.history_recording():
            return  # recents are connection history too: off means nothing is kept
        target = pending.get("target") or {}
        label, detail = self._target_label(target, server)
        try:
            self.profiles.add_recent(label, target, detail)
            self.emit("profiles", self.profiles.snapshot())
        except Exception as exc:  # noqa: BLE001
            log.warning("could not store recent: %s", _error_text(exc))

    def _target_label(self, target: dict, server: dict | None) -> tuple[str, str]:
        kind = target.get("targetType")
        feats = " ".join(f.upper() if f != "streaming" else "Streaming" for f in target.get("features") or [])
        if kind == "country":
            label = self.index.country_name(target["country"])
        elif kind == "city":
            label = f"{target['city']}, {self.index.country_name(target['country'])}"
        elif kind == "server":
            label = target["serverName"]
        elif kind == "secure_core":
            entry = target.get("entryCountry")
            label = (f"{self.index.country_name(entry)} → " if entry else "Secure Core → ") + \
                self.index.country_name(target["country"])
        elif kind == "feature":
            label = f"Fastest {feats}".strip()
        elif kind == "random":
            label = "Random server"
        else:
            label = "Fastest server"
        if feats and kind not in ("feature",):
            label = f"{label} · {feats}"
        detail = (server or {}).get("name", "")
        return clean_text(label, 96), clean_text(detail, 64)

    def abort_connect(self) -> None:
        """Cancel an in-flight connect task without touching the connector."""
        task = self._connect_task
        if task and not task.done():
            task.cancel()
        self.pending_target = None

    async def cancel_connect(self) -> dict:
        self.abort_connect()
        await self.settle_after_abort()
        return {"cancelled": True}

    async def settle_after_abort(self) -> None:
        # Only tear down what this connect started; a cancel during resolve or
        # the network wait must not drop the connection that is already up.
        started, self._connect_started = self._connect_started, False
        connecting = isinstance(self.connector.current_state, self.mods["states"].Connecting) \
            if self.connector and "states" in self.mods else False
        if started or connecting:
            await self._safe_disconnect()

    async def _safe_disconnect(self) -> None:
        try:
            await self.connector.disconnect()
        except Exception as exc:  # noqa: BLE001
            log.warning("disconnect cleanup failed: %s", _error_text(exc))

    async def disconnect(self) -> dict:
        if not self.available:
            raise ProtocolError("unavailable", self.import_error or "Proton VPN is unavailable")
        states = self.mods["states"]
        if isinstance(self.connector.current_state, states.Disconnected):
            return {"disconnected": True}
        protections = getattr(self, "protections", None)
        if protections is not None:
            protections.release_foreign(self.connector.current_connection)
        return await self._disconnect(states)

    async def _disconnect(self, states) -> dict:
        # A Disconnecting state with a queued reconnection (a server switch)
        # ignores the Down event and lands on Connected; disconnect that too.
        for _attempt in range(2):
            waiter = asyncio.ensure_future(self._wait_state({0, 2}, DISCONNECT_TIMEOUT))
            await asyncio.sleep(0)
            try:
                await self.connector.disconnect()
                state = await waiter
            except asyncio.TimeoutError as exc:
                raise ProtocolError("timeout", "Disconnecting took too long") from exc
            except Exception as exc:  # noqa: BLE001
                raise ProtocolError("disconnect_failed", _error_text(exc)) from exc
            finally:
                if not waiter.done():
                    waiter.cancel()
            switching = int(state.type) == 0 and \
                getattr(getattr(state, "context", None), "reconnection", None) is not None
            if int(state.type) != 2 and not switching:
                break
            # Connected again, or the old connection ended with a new one queued
            # (a server switch): that one comes up next, so disconnect it too.
        if int(state.type) == 2 or switching:
            raise ProtocolError("disconnect_failed", "The connection came back up; try again")
        if int(state.type) == 4:
            raise ProtocolError("disconnect_failed", self.last_state.get("errorMessage") or "Disconnecting failed")
        return {"disconnected": True}

    async def reconnect(self) -> dict:
        # The whole reconnect, its disconnect step included, counts as a connect in
        # progress, so a later disconnect or connect aborts it instead of waiting.
        self._connect_task = asyncio.current_task()
        try:
            return await self._reconnect()
        finally:
            if self._connect_task is asyncio.current_task():
                self._connect_task = None

    async def _reconnect(self) -> dict:
        target = (self.last_target or {}).get("target")
        if not target:
            server = (self.last_state.get("server") or {}).get("name")
            if not server:
                raise ProtocolError("nothing_to_reconnect", "There is no previous connection to restore")
            target = {"targetType": "server", "serverName": server, "features": []}
        if self.connector.is_connection_active:
            await self.disconnect()
        return await self.connect(dict(target))

    # -------------------------------------------------------------- settings

    def _forget_cached_settings(self) -> None:
        """Proton keeps the settings it read first in memory for the life of the
        process, but the file is shared with the official app and CLI: dropping
        that copy reads them afresh, so a save never writes back a value (the
        Kill Switch, say) another client changed meanwhile."""
        persistence = getattr(self.api, "_settings_persistence", None)
        if persistence is not None and hasattr(persistence, "_settings"):
            persistence._settings = None

    async def _load_settings_cache(self) -> dict:
        self._forget_cached_settings()
        settings = await self.api.load_settings()
        self._settings_cache = self._settings_dict(settings)
        self._note_kill_switch(self._settings_cache)
        return self._settings_cache

    def _note_kill_switch(self, settings: dict | None) -> None:
        """Tells the protection checks this user's Kill Switch setting: a
        permanent kill switch it accounts for is the user's own."""
        protections = getattr(self, "protections", None)
        if protections is not None:
            protections.kill_switch_setting = (settings or {}).get("killswitch")

    def _settings_dict(self, s) -> dict:
        st = s.features.split_tunneling

        def cfg(mode: str) -> dict:
            c = _split_config(st, mode)
            return {"apps": list(getattr(c, "app_paths", []) or []), "ips": list(getattr(c, "ip_ranges", []) or [])}

        mode = st.mode.value if hasattr(st.mode, "value") else str(st.mode)
        return {
            "protocol": s.protocol,
            "killswitch": int(s.killswitch),
            "netshield": int(s.features.netshield),
            "vpnAccelerator": bool(s.features.vpn_accelerator),
            "moderateNat": bool(s.features.moderate_nat),
            "portForwarding": bool(s.features.port_forwarding),
            "ipv6": bool(s.ipv6),
            "customDns": {"enabled": bool(s.custom_dns.enabled),
                          "ips": [{"ip": str(e.ip), "enabled": bool(e.enabled)} for e in s.custom_dns.ip_list]},
            "splitTunneling": {"enabled": bool(st.enabled), "mode": mode,
                               "exclude": cfg("exclude"), "include": cfg("include"), **cfg(mode)},
            "anonymousCrashReports": bool(s.anonymous_crash_reports),
            "telemetry": bool(getattr(s, "telemetry", False)),
        }

    def protocols(self) -> list[dict]:
        if not self.connector:
            return []
        out = []
        for group in ("generic", "protun"):
            try:
                for cls in self.connector.iter_available_protocols(group):
                    key = cls.get_key() if hasattr(cls, "get_key") else getattr(cls, "protocol", "")
                    if key and all(p["key"] != key for p in out):
                        out.append({"key": key, "label": clean_text(getattr(cls, "ui_protocol", key) or key, 32),
                                    "group": group})
            except Exception:  # noqa: BLE001 - a broken backend just isn't offered
                continue
        return out

    def _protocol_label(self, key: str) -> str:
        for p in self.protocols():
            if p["key"] == key:
                return p["label"]
        return {"wireguard": "WireGuard", "openvpn-udp": "OpenVPN (UDP)", "openvpn-tcp": "OpenVPN (TCP)",
                "protun-smart": "Smart", "protun-tls": "Stealth"}.get(key, key)

    async def set_setting(self, key: str, value: Any, force_disconnect: bool, resolve_conflict: bool) -> dict:
        self._require_login()
        tier = self._tier()
        if key in PAID_KEYS and tier < 1:
            raise ProtocolError("upgrade_required", "This setting needs a paid Proton VPN plan")
        self._forget_cached_settings()  # the file as the official app or CLI left it
        settings = await self.api.load_settings()
        protections = getattr(self, "protections", None)
        # Following another client's tunnel: a save never disconnects or replaces
        # it, so a change that needs that waits for the plugin's next connection.
        adopted = protections is not None and protections.is_foreign(self.connector.current_connection) \
            and bool(self.connector.is_connection_active)
        active = bool(self.connector.is_connection_active) and not adopted
        connected = bool(self.connector.is_connected) and not adopted
        def change(settings, active: bool) -> tuple[bool, set[str]]:
            """The change itself, on these settings: whether it needs the
            plugin's connection down first, and what needs a reconnect."""
            st = settings.features.split_tunneling
            needs_disconnect = False
            reconnect_keys: set[str] = {key} if key in RECONNECT_KEYS else set()

            if key == "recommended":
                # Proton's own shipped defaults for this plan. Saved DNS servers and
                # split tunneling rules are kept but switched off, so nothing is lost.
                d = self._default_settings(type(settings), tier)
                before = (settings.protocol, settings.ipv6, bool(settings.custom_dns.enabled))
                if d.protocol in [p["key"] for p in self.protocols()]:
                    settings.protocol = d.protocol
                if int(settings.killswitch) != int(d.killswitch) and active:
                    needs_disconnect = True
                settings.killswitch = d.killswitch
                settings.ipv6 = d.ipv6
                # Telemetry and crash reports are privacy choices: never re-enable them here.
                for attr in ("netshield", "moderate_nat", "vpn_accelerator", "port_forwarding"):
                    setattr(settings.features, attr, getattr(d.features, attr))
                _set_custom_dns(settings, self.mods["CustomDNS"], False, settings.custom_dns.ip_list)
                st.enabled = False
                after = (settings.protocol, settings.ipv6, False)
                reconnect_keys = {k for k, b, a in zip(("protocol", "ipv6", "custom_dns"), before, after) if b != a}
            elif key == "netshield":
                if type(value) is not int or value not in (0, 1, 2):
                    raise ProtocolError("bad_param", "NetShield must be 0, 1 or 2")
                settings.features.netshield = self.mods["NetShield"](value)
            elif key in BOOL_FEATURE_KEYS:
                setattr(settings.features, BOOL_FEATURE_KEYS[key], self._bool(value))
            elif key in ("ipv6", "anonymous_crash_reports", "telemetry"):
                setattr(settings, key, self._bool(value))
            elif key == "protocol":
                keys = [p["key"] for p in self.protocols()]
                if value not in keys:
                    raise ProtocolError("bad_param", "That protocol is not available on this system")
                settings.protocol = value
            elif key == "killswitch":
                if type(value) is not int or value not in (0, 1, 2):
                    raise ProtocolError("bad_param", "Kill switch must be 0, 1 or 2")
                if value > 0 and st.enabled:
                    if not resolve_conflict:
                        raise ProtocolError("conflict_split_tunneling",
                                            "Kill Switch cannot run with Split Tunneling")
                    st.enabled = False
                if int(settings.killswitch) != value and active:
                    needs_disconnect = True
                settings.killswitch = value
            elif key == "custom_dns":
                enabled, entries = self._custom_dns(value)
                _set_custom_dns(settings, self.mods["CustomDNS"], enabled, entries)
            elif key == "split_tunneling":
                enabled = self._apply_split_tunneling(st, value)
                if enabled and int(settings.killswitch) > 0:
                    if not resolve_conflict:
                        raise ProtocolError("conflict_kill_switch", "Split Tunneling cannot run with Kill Switch on")
                    settings.killswitch = 0
                    if active:
                        needs_disconnect = True
                if enabled and not self.connector.is_split_tunneling_available:
                    raise ProtocolError("daemon_missing",
                                        "Split Tunneling needs proton.VPN.service: "
                                        "sudo systemctl enable --now proton.VPN.service")
            else:
                raise ProtocolError("bad_param", "Unknown setting")
            return needs_disconnect, reconnect_keys

        needs_disconnect, reconnect_keys = change(settings, active)

        if needs_disconnect:
            if not force_disconnect:
                raise ProtocolError("requires_disconnect", "Disconnect to change the Kill Switch")
            await self.disconnect()
            active = connected = False
            # The disconnect can take a while: the change goes onto the file as the
            # official app or CLI left it by now, never over what they saved meanwhile.
            self._forget_cached_settings()
            settings = await self.api.load_settings()
            change(settings, active)

        if protections is not None:
            protections.take_held()  # only what this save leaves undone
            # Changing the Kill Switch here is the user's own call on a kill switch
            # another client left on (the way out with no server reachable), as
            # long as that client is not running: unrelated settings leave it.
            protections.taking_over = key == "killswitch"
        try:
            await self.api.save_settings(settings)
        except Exception as exc:  # noqa: BLE001
            raise ProtocolError("save_failed", _error_text(exc)) from exc
        finally:
            if protections is not None:
                protections.taking_over = False
        # Saved, but with another client active, not applied to the kill switch or
        # split tunneling it may be using: the panel says so, and it applies from
        # the plugin's next connection.
        held = (protections.take_held() if protections is not None else False) or adopted
        requires_reconnect = active and bool(reconnect_keys)
        if requires_reconnect:
            self.requires_reconnect.update(reconnect_keys)
            self.last_state["requiresReconnectFlags"] = sorted(self.requires_reconnect)
            self.emit("state", self.last_state)
        self._settings_cache = self._settings_dict(settings)
        self._note_kill_switch(self._settings_cache)
        self.emit("settings", self._settings_cache)
        return {"appliedLive": connected and not requires_reconnect and tier >= 1 and not held,
                "requiresReconnect": requires_reconnect, "disconnected": needs_disconnect,
                "heldForOtherClient": held}

    @staticmethod
    def _bool(value: Any) -> bool:
        if not isinstance(value, bool):
            raise ProtocolError("bad_param", "Value must be true or false")
        return value

    def _default_settings(self, cls, tier: int):
        """Proton's shipped defaults for this plan (5.x: Settings.default,
        6.x: empty sparse settings resolved through set_defaults)."""
        if hasattr(cls, "default"):
            return cls.default(tier)
        d = cls.from_dict({})
        try:
            from proton.vpn.core.protun_default import is_default_for_free_users
            protun = is_default_for_free_users(self.api._registry, self.api.feature_flags)
        except Exception:  # noqa: BLE001 - older library or no session yet
            protun = any(p["group"] == "protun" for p in self.protocols())
        d.set_defaults(tier, protun)
        return d

    def _custom_dns(self, value: Any):
        if not isinstance(value, dict):
            raise ProtocolError("bad_param", "custom_dns must be an object")
        ips = value.get("ips", [])
        if not isinstance(ips, list) or len(ips) > MAX_DNS:
            raise ProtocolError("bad_param", f"Up to {MAX_DNS} DNS servers are allowed")
        entries, seen = [], set()
        from protocol import ip_address  # noqa: PLC0415
        for item in ips:
            ip = ip_address(item.get("ip") if isinstance(item, dict) else item)
            if ip in seen:
                continue
            seen.add(ip)
            enabled = self._bool(item.get("enabled", True)) if isinstance(item, dict) else True
            entries.append(self.mods["CustomDNSEntry"].new_from_string(ip, enabled=enabled))
        enabled = self._bool(value.get("enabled", False))
        if enabled and not entries:
            raise ProtocolError("bad_param", "Add at least one DNS server first")
        return enabled, entries

    def _apply_split_tunneling(self, st, value: Any) -> bool:
        if not isinstance(value, dict):
            raise ProtocolError("bad_param", "split_tunneling must be an object")
        mode = value.get("mode", st.mode.value)
        if mode not in ("exclude", "include"):
            raise ProtocolError("bad_param", "Mode must be exclude or include")
        enabled = self._bool(value.get("enabled", st.enabled))
        current = _split_config(st, mode)
        apps = value.get("apps", list(getattr(current, "app_paths", []) or []))
        ips = value.get("ips", list(getattr(current, "ip_ranges", []) or []))
        stored = set()
        for other in ("exclude", "include"):
            stored.update(str(p) for p in (getattr(_split_config(st, other), "app_paths", []) or []))
        apps, nets = split_tunnel.validate_rules(apps, ips, stored)
        mode_enum = self.mods["SplitTunnelingMode"](mode)
        if hasattr(st, "config_by_mode"):  # proton-vpn-api-core 5.x
            st.config_by_mode[mode] = self.mods["SplitTunnelingConfig"](mode=mode_enum, app_paths=apps,
                                                                        ip_ranges=nets)
        else:  # 6.x: fixed exclude/include groups, edited in place
            current.app_paths = tuple(apps)
            current.ip_ranges = tuple(nets)
        st.mode = mode_enum
        st.enabled = enabled
        return enabled

    # ------------------------------------------------------------------ auth

    async def login(self, username: str, password: str) -> dict:
        if not self.available:
            raise ProtocolError("unavailable", self.import_error or "Proton VPN is unavailable")
        if self._logged_in():
            raise ProtocolError("already_logged_in", "Already signed in")
        try:
            result = await asyncio.wait_for(self.api.login(username, password), API_STEP_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            raise self._auth_error(exc) from exc
        finally:
            password = ""  # noqa: F841 - drop the reference promptly
        if not result.authenticated:
            raise ProtocolError("bad_credentials", "Incorrect username or password")
        if result.twofa_required:
            self.twofa_pending = True
            return {"status": "2fa_required", "supportsFido2": self._supports_fido2()}
        await self._finish_login()
        return {"status": "ok"}

    def _supports_fido2(self) -> bool:
        try:
            return bool(self.api.supports_fido2)
        except Exception:  # noqa: BLE001
            return False

    async def submit_totp(self, code: str) -> dict:
        if not self.twofa_pending:
            raise ProtocolError("no_2fa", "Sign in again to continue")
        session_exc = self.mods["session_exc"]
        try:
            result = await asyncio.wait_for(self.api.submit_2fa_code(code), API_STEP_TIMEOUT)
        except session_exc.ProtonAPIAuthenticationNeeded as exc:
            self.twofa_pending = False
            raise ProtocolError("session_expired", "Too many attempts; sign in again") from exc
        except Exception as exc:  # noqa: BLE001
            raise self._auth_error(exc) from exc
        finally:
            code = ""  # noqa: F841
        if not result.success:
            raise ProtocolError("bad_code", "That code is not valid")
        await self._finish_login()
        return {"status": "ok"}

    async def fido2_start(self) -> dict:
        if not self.twofa_pending:
            raise ProtocolError("no_2fa", "Sign in again to continue")
        if not self._supports_fido2():
            raise ProtocolError("fido2_unsupported", "Security keys are not available for this sign-in")
        if self._fido2_task and not self._fido2_task.done():
            return {"started": True}
        self._fido2_cancel = threading.Event()
        self._fido2_task = asyncio.get_running_loop().create_task(self._fido2_flow(self._fido2_cancel))
        return {"started": True}

    async def _fido2_flow(self, cancel: threading.Event) -> None:
        exc_mod = self.mods["vpn_session_exc"]
        session_exc = self.mods["session_exc"]
        interaction = _Fido2Interaction(self, asyncio.get_running_loop())
        deadline = time.monotonic() + FIDO2_TIMEOUT
        try:
            while True:
                try:
                    assertion = await self.api.generate_2fa_fido2_assertion(interaction, cancel_assertion=cancel)
                    break
                except exc_mod.SecurityKeyNotFoundError:
                    if cancel.is_set() or time.monotonic() > deadline:
                        raise
                    self.emit("fido2_prompt", {"kind": "insert"})
                    await asyncio.sleep(1.5)
            if cancel.is_set():
                raise asyncio.CancelledError
            try:
                result = await self.api.submit_2fa_fido2(assertion)
            except session_exc.ProtonAPIAuthenticationNeeded:
                self.twofa_pending = False
                self.emit("auth", {"status": "error", "code": "session_expired",
                                   "message": "The sign-in session expired; sign in again"})
                return
            if not result.success:
                self.emit("auth", {"status": "error", "code": "key_rejected",
                                   "message": "The security key was rejected"})
                return
            await self._finish_login()
            self.emit("auth", {"status": "ok"})
        except asyncio.CancelledError:
            cancel.set()
            self.emit("auth", {"status": "cancelled"})
        except Exception as exc:  # noqa: BLE001
            code = {"SecurityKeyNotFoundError": "key_not_found", "SecurityKeyTimeoutError": "key_timeout",
                    "SecurityKeyPINInvalidError": "pin_invalid", "SecurityKeyPINNotSetError": "pin_not_set",
                    "InvalidSecurityKeyError": "key_invalid"}.get(type(exc).__name__, "fido2_failed")
            if cancel.is_set():
                self.emit("auth", {"status": "cancelled"})
            else:
                self.emit("auth", {"status": "error", "code": code, "message": _error_text(exc)})
        finally:
            if self._pin_future and not self._pin_future.done():
                self._pin_future.cancel()
            self._pin_future = None

    async def _wait_for_pin(self) -> str:
        self._pin_future = asyncio.get_running_loop().create_future()
        self.emit("fido2_prompt", {"kind": "pin"})
        return await self._pin_future

    def fido2_pin(self, pin: str) -> dict:
        if not self._pin_future or self._pin_future.done():
            raise ProtocolError("no_pin_request", "The security key is not asking for a PIN")
        self._pin_future.set_result(pin)
        return {"accepted": True}

    def fido2_cancel(self) -> dict:
        if self._fido2_cancel:
            self._fido2_cancel.set()
        if self._pin_future and not self._pin_future.done():
            self._pin_future.set_result("")
        if self._fido2_task and not self._fido2_task.done():
            self._fido2_task.cancel()
        return {"cancelled": True}

    def _auth_error(self, exc: BaseException) -> ProtocolError:
        name = type(exc).__name__
        if name in ("ProtonAPINotReachable", "TimeoutError", "ProtonAPINotAvailable"):
            return ProtocolError("offline", "Cannot reach Proton; check your internet connection")
        if name in ("KeyringLocked",):
            return ProtocolError("keyring_locked", "Unlock your keyring (Secret Service) and try again")
        if name.startswith("Keyring") or "keyring" in str(exc).lower():
            return ProtocolError("keyring", "No usable Secret Service keyring; install and unlock one")
        if name == "ProtonAPIHumanVerificationNeeded":
            return ProtocolError("human_verification",
                                 "Proton requires human verification; sign in once with the Proton VPN app")
        if name == "RuntimeError" and "U2F" in str(exc):
            return ProtocolError("fido2_unsupported", "Security key support (python-fido2) is not installed")
        return ProtocolError("auth_failed", _error_text(exc))

    async def _finish_login(self) -> None:
        self.twofa_pending = False
        await self._after_login()
        self.emit("snapshot", await self.snapshot())

    def _owns_current_connection(self) -> bool:
        """Whether the tunnel that is up was started by this plugin (this login
        session). Proton's connector also picks up a tunnel the official app
        started, from the connection record they share."""
        connection = self.connector.current_connection if self.connector else None
        protections = getattr(self, "protections", None)
        if protections is not None and protections.is_foreign(connection):
            return False  # followed, never brought up here
        current = _connection_id(connection)
        return bool(current) and current == _read_owned_id()

    def _own_connection_failed(self) -> bool:
        """The plugin's own connection is in Error (it may have lost its id)."""
        state = getattr(self.connector, "current_state", None)
        if state is None or int(getattr(state, "type", -1)) != 4:
            return False
        connection = getattr(getattr(state, "context", None), "connection", None)
        protections = getattr(self, "protections", None)
        return connection is not None and not (protections is not None and protections.is_foreign(connection))

    async def logout(self) -> dict:
        self._require_login()
        # Only the plugin's own tunnel goes down with its sign-out; one the Proton
        # app started stays up (and can still be disconnected from the panel).
        if self.connector.is_connection_active and self._owns_current_connection():
            await self.disconnect()
        elif self._own_connection_failed():
            # Its tunnel dropped, its kill switch still on: Proton's clean-up
            # turns it off, unless another client may own it by now.
            await self.disconnect()
        kept = _logout_this_session_only(self.api)
        try:
            await asyncio.wait_for(self.api.logout(), API_STEP_TIMEOUT)
        except asyncio.TimeoutError as exc:
            raise ProtocolError("logout_failed", "Signing out timed out; check your connection") from exc
        except Exception as exc:  # noqa: BLE001
            raise ProtocolError("logout_failed", _error_text(exc)) from exc
        finally:
            kept()
        _write_owned_id("")
        self.refresher_enabled = False
        self.index.rebuild([], 0)
        self._settings_cache = None
        self.last_target = None
        self.emit("snapshot", await self.snapshot())
        return {"loggedOut": True}

    async def refresh_account(self) -> dict:
        self._require_login()
        try:
            await asyncio.wait_for(self.api.refresh_vpn_info(), API_STEP_TIMEOUT)
        except asyncio.TimeoutError as exc:
            raise ProtocolError("refresh_failed", "Proton did not answer in time") from exc
        except Exception as exc:  # noqa: BLE001
            raise ProtocolError("refresh_failed", _error_text(exc)) from exc
        snap = await self.snapshot()
        self.emit("snapshot", snap)
        return snap["auth"]

    # -------------------------------------------------------------- snapshot

    def _account(self) -> dict:
        logged_in = self._logged_in()
        out = {"loggedIn": logged_in, "twofaPending": self.twofa_pending, "accountName": "", "planName": "",
               "planTitle": "", "tier": 0, "maxConnections": 0, "delinquent": False,
               "supportsFido2": self._supports_fido2() if self.twofa_pending else False}
        if not logged_in:
            return out
        try:
            out["accountName"] = clean_text(self.api.account_name or "", 128)
        except Exception:  # noqa: BLE001
            pass
        acct = None
        try:
            acct = self.api.account_data
        except Exception:  # noqa: BLE001
            pass
        if acct is not None:
            for key, attr, conv in (("planName", "plan_name", str), ("planTitle", "plan_title", str),
                                    ("tier", "max_tier", int), ("maxConnections", "max_connections", int),
                                    ("delinquent", "delinquent", bool)):
                try:
                    value = getattr(acct, attr)
                    out[key] = clean_text(value, 64) if conv is str else conv(value)
                except Exception:  # noqa: BLE001
                    continue
        return out

    async def snapshot(self) -> dict:
        self.retry_history_clear()  # each panel open retries a deletion that failed
        auth = self._account()
        settings = None
        if self.available and auth["loggedIn"]:
            try:
                settings = await self._load_settings_cache()
            except Exception as exc:  # noqa: BLE001
                log.warning("settings load failed: %s", _error_text(exc))
                settings = self._settings_cache
        split_ok = False
        if self.connector is not None:
            try:
                split_ok = bool(self.connector.is_split_tunneling_available)
            except Exception:  # noqa: BLE001
                pass
        return {
            "bridge": {"pid": os.getpid(), "startedMs": self.started_ms, "version": plugin_version()},
            "deps": {"protonApi": self.available, "error": self.import_error,
                     "splitTunnelDaemon": split_ok},
            "auth": auth,
            "state": self.last_state,
            "settings": settings,
            "capabilities": {"protocols": self.protocols(), "splitTunneling": split_ok,
                             "fido2": auth["supportsFido2"]},
            "profiles": self.profiles.snapshot(),
            "servers": self.servers_summary() if auth["loggedIn"] else
            {"countryCount": 0, "serverCount": 0, "updatedAtMs": 0, "countries": []},
        }

    async def diagnostics(self) -> dict:
        checks = []

        def add(key: str, ok: bool, detail: str = "", hint: str = "") -> None:
            checks.append({"key": key, "ok": bool(ok), "detail": clean_text(detail, 160),
                           "hint": clean_text(hint, 160)})

        runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        add("runtimeDir", bool(runtime) and os.path.isdir(runtime), "set" if runtime else "unset")
        add("protonApi", self.available, self.import_error or "Loaded",
            "" if self.available else "Install proton-vpn-cli or python-proton-vpn-api-core")
        if self.available:
            try:
                nm = bool(self.api.validate_connection_availability())
            except Exception as exc:  # noqa: BLE001
                nm, err = False, _error_text(exc)
            else:
                err = "Ready" if nm else "No usable VPN backend"
            add("networkManager", nm, err, "" if nm else "Make sure NetworkManager is running")
            split_ok = False
            try:
                split_ok = bool(self.connector.is_split_tunneling_available)
            except Exception:  # noqa: BLE001
                pass
            add("splitTunnelDaemon", split_ok, "Active" if split_ok else "Inactive",
                "" if split_ok else "sudo systemctl enable --now proton.VPN.service")
            try:
                self.api.is_user_logged_in()
                add("keyring", True, "Secret Service OK")
            except Exception as exc:  # noqa: BLE001
                add("keyring", False, _error_text(exc), "Install and unlock a Secret Service keyring")
            protos = self.protocols()
            add("protocols", bool(protos), ", ".join(p["label"] for p in protos) or "None")
        add("bridge", True, f"PID {os.getpid()}, up {(_now_ms() - self.started_ms) // 1000}s")
        return {"checks": checks}
