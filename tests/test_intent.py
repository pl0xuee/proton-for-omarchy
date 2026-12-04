"""A disconnect (or any newer intent) must invalidate older connect work in the bridge."""
import asyncio
import io
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

import bridge  # noqa: E402


class FakeClient:
    def __init__(self):
        self._connect_task = None
        self.connects = 0
        self.settled = 0

    def connect_in_progress(self):
        return self._connect_task is not None and not self._connect_task.done()

    def abort_connect(self):
        if self.connect_in_progress():
            self._connect_task.cancel()

    async def settle_after_abort(self):
        self.settled += 1

    async def connect(self, target, wait_for_network=False):
        self.connects += 1
        self._connect_task = asyncio.current_task()
        await asyncio.sleep(60)  # stands in for waiting on the network
        return {"server": "CH#1"}

    async def disconnect(self):
        return {"disconnected": True}


def make_bridge():
    b = bridge.Bridge.__new__(bridge.Bridge)
    b.out = io.StringIO()
    b.lock = asyncio.Lock()
    b.client = FakeClient()
    b.intent = 0
    b.ready = asyncio.Event()
    b.ready.set()
    return b


def replies(b):
    return {m["id"]: m for m in (json.loads(line) for line in b.out.getvalue().splitlines())}


def request(req_id, cmd, params=None):
    return json.dumps({"id": req_id, "cmd": cmd, "params": params or {}}).encode()


class IntentTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_aborts_connect_waiting_for_network(self):
        b = make_bridge()
        connect = asyncio.create_task(b.handle(request("1", "connect", {"targetType": "fastest", "waitForNetwork": True})))
        await asyncio.sleep(0.01)
        self.assertTrue(b.client.connect_in_progress())
        await asyncio.wait_for(b.handle(request("2", "disconnect")), 1)
        await asyncio.wait_for(connect, 1)
        out = replies(b)
        self.assertEqual(out["1"]["error"]["code"], "cancelled")
        self.assertTrue(out["2"]["ok"])
        self.assertEqual(b.client.settled, 1)  # cleanup ran before the disconnect was acknowledged

    async def test_queued_connect_dropped_after_disconnect(self):
        b = make_bridge()
        await b.lock.acquire()  # something else (e.g. a settings change) holds the lock
        connect = asyncio.create_task(b.handle(request("1", "connect", {"targetType": "fastest"})))
        await asyncio.sleep(0.01)
        disconnect = asyncio.create_task(b.handle(request("2", "disconnect")))
        await asyncio.sleep(0.01)
        b.lock.release()
        await asyncio.wait_for(asyncio.gather(connect, disconnect), 1)
        out = replies(b)
        self.assertEqual(out["1"]["error"]["code"], "cancelled")
        self.assertTrue(out["2"]["ok"])
        self.assertEqual(b.client.connects, 0)  # the replaced connect never started


    async def test_cancel_drops_queued_connect(self):
        b = make_bridge()
        b.client.cancel_connect = lambda: asyncio.sleep(0, {"cancelled": True})
        await b.lock.acquire()  # e.g. a server refresh holds the lock
        connect = asyncio.create_task(b.handle(request("1", "connect", {"targetType": "fastest"})))
        await asyncio.sleep(0.01)
        await asyncio.wait_for(b.handle(request("2", "cancel_connect")), 1)
        b.lock.release()
        await asyncio.wait_for(connect, 1)
        self.assertEqual(replies(b)["1"]["error"]["code"], "cancelled")
        self.assertEqual(b.client.connects, 0)


if __name__ == "__main__":
    unittest.main()
