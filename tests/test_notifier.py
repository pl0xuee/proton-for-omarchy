import asyncio
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

import protocol  # noqa: E402
from notifier import Notifier  # noqa: E402
from protocol import ProtocolError  # noqa: E402

try:
    import dbus_fast  # noqa: F401
    HAVE_DBUS_FAST = True
except Exception:  # noqa: BLE001
    HAVE_DBUS_FAST = False


class FakeBus:
    def __init__(self, reply_type=None):
        self.connected = True
        self.sent = []
        self.reply_type = reply_type

    async def connect(self):
        return self

    async def call(self, message):
        from dbus_fast import MessageType
        self.sent.append(message)
        return mock.Mock(message_type=self.reply_type or MessageType.METHOD_RETURN)

    def disconnect(self):
        self.connected = False


@unittest.skipUnless(HAVE_DBUS_FAST, "dbus_fast not installed")
class NotifierTests(unittest.TestCase):
    def send(self, bus, **kwargs):
        with mock.patch("dbus_fast.aio.MessageBus", return_value=bus):
            return asyncio.run(Notifier().send(**kwargs))

    def test_sent_over_dbus_with_transient_hint_and_escaped_body(self):
        bus = FakeBus()
        self.assertEqual(self.send(bus, title="Proton VPN connected", body="SE#1 · <b>A&B</b>"),
                         {"shown": True})
        msg = bus.sent[0]
        self.assertEqual((msg.interface, msg.member), ("org.freedesktop.Notifications", "Notify"))
        self.assertEqual(msg.body[4], "SE#1 · &lt;b&gt;A&amp;B&lt;/b&gt;")
        self.assertTrue(msg.body[6]["transient"].value)

    def test_transient_even_with_history_on(self):
        # The shell's own notification history would keep the server name after the
        # plugin's connection history is cleared.
        bus = FakeBus()
        self.send(bus, title="t", body="b", urgent=True)
        hints = bus.sent[0].body[6]
        self.assertTrue(hints["transient"].value)
        self.assertEqual(hints["urgency"].value, 2)

    def test_failure_is_reported(self):
        from dbus_fast import MessageType
        with self.assertRaises(ProtocolError):
            self.send(FakeBus(MessageType.ERROR), title="t", body="b")


class NotifyCommandTests(unittest.TestCase):
    def test_notify_is_an_allowed_command(self):
        msg = protocol.parse_line('{"id":"1","cmd":"notify","params":{"title":"t","body":"b"}}')
        self.assertEqual(msg["cmd"], "notify")

    def test_no_notification_text_in_process_arguments(self):
        root = os.path.join(os.path.dirname(__file__), "..")
        with open(os.path.join(root, "Service.qml"), encoding="utf-8") as fh:
            self.assertNotIn("notify-send", fh.read())


if __name__ == "__main__":
    unittest.main()
