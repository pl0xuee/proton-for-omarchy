"""Desktop notifications over D-Bus, from inside the bridge.

Sent straight to ``org.freedesktop.Notifications`` on the session bus, so the
text (a server name and location, for example) never appears in a process's
arguments, where other local users could read it. ``dbus_fast`` is already a
dependency of Proton's own VPN library.
"""
from __future__ import annotations

import asyncio
import html

from protocol import ProtocolError

APP_NAME = "Proton for Omarchy"
ICON = "network-vpn"
TIMEOUT = 5


class Notifier:
    def __init__(self) -> None:
        self._bus = None

    async def _connect(self):
        from dbus_fast.aio import MessageBus  # noqa: PLC0415 - optional until used
        if self._bus is None or not self._bus.connected:
            self._bus = await asyncio.wait_for(MessageBus().connect(), TIMEOUT)
        return self._bus

    async def send(self, title: str, body: str, urgent: bool = False) -> dict:
        try:
            from dbus_fast import Message, MessageType, Variant  # noqa: PLC0415
            bus = await self._connect()
            # Always transient: the shell keeps other notifications in its own history
            # file, where a server name would outlast clearing the connection history.
            hints = {"urgency": Variant("y", 2 if urgent else 1), "transient": Variant("b", True)}
            reply = await asyncio.wait_for(bus.call(Message(
                destination="org.freedesktop.Notifications",
                path="/org/freedesktop/Notifications",
                interface="org.freedesktop.Notifications",
                member="Notify",
                signature="susssasa{sv}i",
                # Bodies may be read as markup: escape it.
                body=[APP_NAME, 0, ICON, title, html.escape(body, quote=False), [], hints, -1],
            )), TIMEOUT)
        except Exception as exc:  # noqa: BLE001 - no bus, no server, timeout
            self.close()
            raise ProtocolError("notify_failed", "Could not show the notification") from exc
        if reply is None or reply.message_type == MessageType.ERROR:
            raise ProtocolError("notify_failed", "Could not show the notification")
        return {"shown": True}

    def close(self) -> None:
        bus, self._bus = self._bus, None
        if bus is not None:
            try:
                bus.disconnect()
            except Exception:  # noqa: BLE001
                pass
