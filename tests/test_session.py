import asyncio
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from profiles import ProfileStore  # noqa: E402
from proton_client import ProtonClient  # noqa: E402
from protocol import ProtocolError  # noqa: E402


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._runtime = os.environ.get("XDG_RUNTIME_DIR")
        os.environ["XDG_RUNTIME_DIR"] = self.tmp.name  # markers stay in the test folder
        self.events = []
        self.store = ProfileStore(os.path.join(self.tmp.name, "state.json"))
        self.client = ProtonClient(lambda t, d: self.events.append((t, d)), self.store)
        self.client.set_history_enabled(True)  # the panel sends its choice once the backend is ready

    def tearDown(self):
        if self._runtime is None:
            os.environ.pop("XDG_RUNTIME_DIR", None)
        else:
            os.environ["XDG_RUNTIME_DIR"] = self._runtime
        self.tmp.cleanup()

    def test_current_target_falls_back_to_server(self):
        server = {"name": "CH#12", "country": "CH"}
        self.assertEqual(self.client._current_target(server)["target"]["serverName"], "CH#12")
        self.client.last_target = {"target": {"targetType": "country", "country": "CH", "features": []},
                                   "server": "CH#12"}
        self.assertEqual(self.client._current_target(server)["target"]["targetType"], "country")
        # Connected elsewhere (another server): the remembered target is stale.
        self.assertEqual(self.client._current_target({"name": "SE#3", "country": "SE"})["target"],
                         {"targetType": "server", "serverName": "SE#3", "features": []})
        self.client.last_target = {"target": {"targetType": "fastest", "features": [], "avoidCurrent": True},
                                   "server": "CH#12"}
        self.assertNotIn("avoidCurrent", self.client._current_target(server)["target"])

    def test_session_recorded_unless_disabled(self):
        self.client._start_session({"name": "CH#12", "country": "CH"}, {"label": "Zurich"})
        self.client._finish_session()
        self.assertEqual(self.store.history[0]["server"], "CH#12")
        self.assertEqual(self.store.history[0]["label"], "Zurich")
        self.client.set_history_enabled(False)
        self.assertEqual(self.store.history, [])
        self.client._start_session({"name": "CH#13", "country": "CH"}, None)
        self.client._finish_session()
        self.assertEqual(self.store.history, [])

    def test_history_off_clears_entries_another_bridge_saved(self):
        other = ProfileStore(self.store.path)  # this store's memory has no history
        other.add_history({"server": "DE#2", "start": 1700001000, "end": 1700001100})
        self.assertEqual(self.store.history, [])
        self.client.set_history_enabled(False)
        self.assertEqual(ProfileStore(self.store.path).history, [])

    def test_failed_history_deletion_is_reported_and_retried(self):
        from unittest import mock
        self.client._start_session({"name": "CH#12", "country": "CH"}, None)
        self.client._finish_session()
        with mock.patch.object(ProfileStore, "_acquire_lock", side_effect=OSError("locked")):
            with self.assertRaises(ProtocolError) as ctx:
                self.client.set_history_enabled(False)
            self.assertEqual(ctx.exception.code, "history_clear_failed")
            self.assertFalse(self.client.history_enabled)  # logging stays off
            self.assertTrue(self.store.snapshot()["historyClearPending"])
            self.client.retry_history_clear()  # still failing: stays pending, no crash
            self.assertTrue(self.store.history_clear_pending)
        self.assertEqual(len(ProfileStore(self.store.path).history), 1)
        asyncio.run(self.client.snapshot())  # opening the panel retries
        self.assertFalse(self.store.history_clear_pending)
        self.assertEqual(ProfileStore(self.store.path).history, [])
        self.assertFalse(self.events[-1][1]["historyClearPending"] if self.events[-1][0] == "profiles" else False)

    def test_unreadable_file_keeps_history_deletion_pending(self):
        import json
        from unittest import mock
        self.client._start_session({"name": "CH#12", "country": "CH"}, None)
        self.client._finish_session()
        with open(self.store.path) as fh:
            saved = fh.read()
        real_open = open
        with mock.patch("builtins.open", side_effect=PermissionError("denied")):
            with self.assertRaises(ProtocolError) as ctx:
                self.client.set_history_enabled(False)
            self.assertEqual(ctx.exception.code, "history_clear_failed")
            self.assertTrue(self.store.history_clear_pending)  # empty-because-unreadable is not "deleted"
            asyncio.run(self.client.snapshot())  # a retry while still unreadable
            self.assertTrue(self.store.history_clear_pending)
        with real_open(self.store.path) as fh:
            self.assertEqual(fh.read(), saved)
        asyncio.run(self.client.snapshot())  # readable again: the retry deletes it
        self.assertFalse(self.store.history_clear_pending)
        with real_open(self.store.path) as fh:
            self.assertEqual(json.load(fh)["history"], [])

    def test_clearing_history_removes_entries_hidden_from_memory_and_backups(self):
        import json
        with open(self.store.path, "w") as fh:
            json.dump({"favorites": [], "history": [{"server": "", "start": 5, "end": 1, "label": "dropped by the sanitizer"}]}, fh)
        with open(self.store.path + ".corrupt", "w") as fh:
            fh.write('{"history": [{"server": "CH#1"')  # an old damaged copy
        self.client.set_history_enabled(False)
        with open(self.store.path) as fh:
            self.assertEqual(json.load(fh)["history"], [])
        self.assertFalse(os.path.exists(self.store.path + ".corrupt"))
        self.assertFalse(self.store.history_clear_pending)

    def test_connection_with_history_off_is_never_saved(self):
        # Off when it started, on when it ended.
        self.client.set_history_enabled(False)
        self.client._start_session({"name": "CH#1", "country": "CH"}, None)
        self.client.set_history_enabled(True)
        self.client._finish_session()
        self.assertEqual(self.store.history, [])
        # On when it started, turned off (and back on) while it was up.
        self.client._start_session({"name": "CH#2", "country": "CH"}, None)
        self.client.set_history_enabled(False)
        self.client.set_history_enabled(True)
        self.client._finish_session()
        self.assertEqual(ProfileStore(self.store.path).history, [])
        self.client._start_session({"name": "CH#3", "country": "CH"}, None)
        self.client._finish_session()
        self.assertEqual([h["server"] for h in self.store.history], ["CH#3"])
        self.assertNotIn("record", self.store.history[0])

    def test_turning_history_back_on_keeps_a_failed_deletion_pending(self):
        from unittest import mock
        self.client._start_session({"name": "CH#1", "country": "CH"}, None)
        self.client._finish_session()
        with mock.patch.object(ProfileStore, "_acquire_lock", side_effect=OSError("locked")):
            with self.assertRaises(ProtocolError):
                self.client.set_history_enabled(False)
            self.client.set_history_enabled(True)
            self.assertTrue(self.store.history_clear_pending)  # not silently dropped
            self.client._start_session({"name": "CH#2", "country": "CH"}, None)
            self.client._finish_session()  # not recorded while the deletion is outstanding
        import time as _time
        self.client.connected_since_ms = _time.time_ns() // 1_000_000 - 1000  # up for a second
        self.client._start_session({"name": "CH#3", "country": "CH"}, None)
        self.client._finish_session()  # retries the deletion first: CH#3 began before it
        self.assertFalse(self.store.history_clear_pending)
        self.assertEqual(ProfileStore(self.store.path).history, [])
        _time.sleep(0.002)
        self.client.connected_since_ms = 0  # begins now
        self.client._start_session({"name": "CH#4", "country": "CH"}, None)
        self.client._finish_session()  # begun after the deletion finished: recorded
        self.assertEqual([h["server"] for h in ProfileStore(self.store.path).history], ["CH#4"])

    def _feed(self, client, kind, initial=False):
        from types import SimpleNamespace as NS
        conn = NS(server_name="CH#1", server_ip="", protocol="wireguard", ui_protocol="WireGuard")
        state = NS(type=kind, context=NS(connection=conn if kind == 2 else None, event=None))

        async def feed():  # state events arrive on the backend's event loop
            client._record_state(state, initial=initial)
        asyncio.run(feed())

    def test_restart_keeps_the_history_opt_out_of_a_live_connection(self):
        import proton_client
        old = os.environ.get("XDG_RUNTIME_DIR")
        os.environ["XDG_RUNTIME_DIR"] = self.tmp.name
        try:
            # Connected with history off; the user turns it back on later.
            self.client.set_history_enabled(False)
            self._feed(self.client, 2)
            # The backend restarts (history on by default) and finds the tunnel up.
            restarted = ProtonClient(lambda t, d: None, ProfileStore(self.store.path))
            self._feed(restarted, 2, initial=True)
            restarted.set_history_enabled(True)  # the panel's setting arrives
            self._feed(restarted, 0)  # disconnect
            self.assertEqual(ProfileStore(self.store.path).history, [])
            # Opted out while connected (history on at the start), then a restart.
            self.client.set_history_enabled(True)
            self._feed(self.client, 0)
            self._feed(self.client, 2)
            self.client.set_history_enabled(False)
            self.client.set_history_enabled(True)
            restarted = ProtonClient(lambda t, d: None, ProfileStore(self.store.path))
            self._feed(restarted, 2, initial=True)
            restarted.set_history_enabled(True)
            self._feed(restarted, 0)
            self.assertEqual(ProfileStore(self.store.path).history, [])
            # Unknown provenance (no marker): never saved. A new connection with history on is.
            self.assertFalse(os.path.exists(os.path.join(self.tmp.name, proton_client.SESSION_MARKER)))
            restarted = ProtonClient(lambda t, d: None, ProfileStore(self.store.path))
            self._feed(restarted, 2, initial=True)
            restarted.set_history_enabled(True)
            self._feed(restarted, 0)
            self.assertEqual(ProfileStore(self.store.path).history, [])
            self._feed(restarted, 2)
            self._feed(restarted, 0)
            self.assertEqual([h["server"] for h in ProfileStore(self.store.path).history], ["CH#1"])
        finally:
            if old is None:
                os.environ.pop("XDG_RUNTIME_DIR", None)
            else:
                os.environ["XDG_RUNTIME_DIR"] = old

    def test_pending_deletion_survives_a_restart(self):
        from unittest import mock
        self.client._start_session({"name": "CH#12", "country": "CH"}, None)
        self.client._finish_session()
        with mock.patch.object(ProfileStore, "_acquire_lock", side_effect=OSError("locked")):
            with self.assertRaises(ProtocolError):
                self.client.set_history_enabled(False)
            self.client.set_history_enabled(True)  # re-enabled, then the backend restarts
            restarted = ProtonClient(lambda t, d: None, ProfileStore(self.store.path))
            restarted.set_history_enabled(True)
            self.assertTrue(restarted.profiles.snapshot()["historyClearPending"])  # warning still shown
            restarted._start_session({"name": "CH#13", "country": "CH"}, None)
            restarted._finish_session()  # nothing new recorded while it is outstanding
        asyncio.run(restarted.snapshot())  # the next panel open retries and succeeds
        self.assertFalse(restarted.profiles.history_clear_pending)
        self.assertFalse(os.path.exists(self.store.pending_path))
        self.assertEqual(ProfileStore(self.store.path).history, [])
        self.assertFalse(ProfileStore(self.store.path).history_clear_pending)

    def test_nothing_recorded_before_the_panel_gives_the_history_choice(self):
        fresh = ProtonClient(lambda t, d: None, self.store)  # backend just started
        target = {"targetType": "country", "country": "SE", "features": []}
        fresh._remember_recent({"target": target}, {"name": "SE#1", "country": "SE"})
        fresh._start_session({"name": "SE#1", "country": "SE"}, None)
        fresh._finish_session()
        stored = ProfileStore(self.store.path)
        self.assertEqual((stored.history, stored.recents), ([], []))

    def test_recents_are_history_too(self):
        target = {"targetType": "country", "country": "SE", "features": []}
        self.client._remember_recent({"target": target}, {"name": "SE#1", "country": "SE"})
        self.assertEqual(len(ProfileStore(self.store.path).recents), 1)
        self.client.set_history_enabled(False)  # turning history off clears recents too
        self.assertEqual(ProfileStore(self.store.path).recents, [])
        self.client._remember_recent({"target": target}, {"name": "SE#1", "country": "SE"})
        self.assertEqual(ProfileStore(self.store.path).recents, [])  # and none are kept while off
        self.client.set_history_enabled(True)
        self.client._remember_recent({"target": target}, {"name": "SE#1", "country": "SE"})
        self.client.clear_history()  # "Clear history" clears them as well
        self.assertEqual(ProfileStore(self.store.path).recents, [])

    def test_clear_history_drops_the_connection_that_is_up(self):
        self.client._start_session({"name": "CH#1", "country": "CH"}, None)
        self.client.clear_history()  # its start lies before the clear
        self.client._finish_session()
        self.assertEqual(ProfileStore(self.store.path).history, [])
        self.client._start_session({"name": "CH#2", "country": "CH"}, None)
        self.client._finish_session()
        self.assertEqual([h["server"] for h in ProfileStore(self.store.path).history], ["CH#2"])

    def test_failed_marker_rewrite_removes_it_so_a_cleared_connection_stays_unsaved(self):
        from unittest import mock
        import proton_client
        self._feed(self.client, 2)  # connected, history on: marker says it may be saved
        real_replace = os.replace
        def failing(src, dst, *a, **k):
            if dst.endswith(proton_client.SESSION_MARKER):
                raise OSError(28, "No space left on device")
            return real_replace(src, dst, *a, **k)
        with mock.patch("os.replace", side_effect=failing):
            self.client.clear_history()
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, proton_client.SESSION_MARKER)))
        restarted = ProtonClient(lambda t, d: None, ProfileStore(self.store.path))
        self._feed(restarted, 2, initial=True)
        restarted.set_history_enabled(True)
        self._feed(restarted, 0)
        self.assertEqual(ProfileStore(self.store.path).history, [])

    def test_pending_deletion_survives_an_unwritable_config_folder(self):
        from unittest import mock
        folder = os.path.join(self.tmp.name, "config")  # apart from the runtime folder
        os.makedirs(folder)
        self.store = ProfileStore(os.path.join(folder, "state.json"))
        self.client = ProtonClient(lambda t, d: None, self.store)
        self.client.set_history_enabled(True)
        self.client._start_session({"name": "SE#1", "country": "SE"}, None)
        self.client._finish_session()
        with mock.patch.object(ProfileStore, "_acquire_lock", side_effect=OSError("locked")):
            os.chmod(folder, 0o500)
            try:
                with self.assertRaises(ProtocolError) as ctx:
                    self.client.set_history_enabled(False)
            finally:
                os.chmod(folder, 0o700)
            self.assertIn("will be retried", ctx.exception.message)  # noted in the runtime folder
            self.client.set_history_enabled(True)
            restarted = ProtonClient(lambda t, d: None, ProfileStore(self.store.path))
            restarted.set_history_enabled(True)
            self.assertTrue(restarted.profiles.history_clear_pending)
        asyncio.run(restarted.snapshot())
        self.assertFalse(restarted.profiles.history_clear_pending)
        self.assertEqual(ProfileStore(self.store.path).history, [])

    def test_second_backend_respects_another_ones_deletion(self):
        import time as _time
        from unittest import mock
        other = ProtonClient(lambda t, d: None, ProfileStore(self.store.path))
        other.set_history_enabled(True)
        other._start_session({"name": "NL#2", "country": "NL"}, None)
        other._session["start"] = int(_time.time()) - 60  # began a minute ago
        other._session["startMs"] = other._session["start"] * 1000
        with mock.patch.object(ProfileStore, "_acquire_lock", side_effect=OSError("locked")):
            with self.assertRaises(ProtocolError):
                self.client.set_history_enabled(False)  # deletion pending (marker on disk)
        other._finish_session()  # the other backend must not write meanwhile
        self.assertEqual(ProfileStore(self.store.path).history, [])
        self.client.set_history_enabled(True)  # this one finishes the deletion
        self.assertFalse(self.store.history_clear_pending)
        other._start_session({"name": "CH#1", "country": "CH"}, None)
        other._session["start"] = int(_time.time()) - 60
        other._session["startMs"] = other._session["start"] * 1000
        self.client.clear_history()  # "Clear history" in this backend
        other.profiles.history_clear_pending = False
        other._finish_session()  # began before the clear: never saved, by any backend
        self.assertEqual(ProfileStore(self.store.path).history, [])

    def test_overlapping_backend_saves_nothing_after_another_turned_history_off(self):
        other = ProtonClient(lambda t, d: None, ProfileStore(self.store.path))
        other.set_history_enabled(True)  # an older backend still believes history is on
        other._start_session({"name": "NL#2", "country": "NL"}, None)
        self.client.set_history_enabled(False)  # this one turns it off; deletion completes
        self.assertFalse(self.store.history_clear_pending)
        other._remember_recent({"target": {"targetType": "server", "serverName": "NL#2", "features": []}},
                               {"name": "NL#2", "country": "NL"})
        other._finish_session()
        saved = ProfileStore(self.store.path)
        self.assertEqual((saved.recents, saved.history), ([], []))
        self.client.set_history_enabled(True)  # turned back on: any backend may save again
        other._remember_recent({"target": {"targetType": "server", "serverName": "NL#3", "features": []}},
                               {"name": "NL#3", "country": "NL"})
        self.assertEqual(ProfileStore(self.store.path).recents[0]["target"]["serverName"], "NL#3")

    def test_history_choices_keep_their_order_when_the_clock_was_ahead(self):
        import time as _time
        from unittest import mock
        real = _time.time_ns()
        other = ProtonClient(lambda t, d: None, ProfileStore(self.store.path))
        with mock.patch("time.time_ns", return_value=real + 3600 * 10**9):
            other.set_history_enabled(True)  # saved while the clock was an hour ahead
        self.client.set_history_enabled(False)  # later, with the clock corrected
        self.assertIs(ProfileStore(self.store.path).history_allowed, False)
        other._remember_recent({"target": {"targetType": "server", "serverName": "NL#2", "features": []}},
                               {"name": "NL#2", "country": "NL"})
        self.assertEqual(ProfileStore(self.store.path).recents, [])
        with mock.patch("time.time_ns", return_value=real + 7200 * 10**9):
            other.set_history_enabled(False)  # "off" while the clock was ahead again
        self.client.set_history_enabled(True)  # a later "on" still counts
        self.assertIs(ProfileStore(self.store.path).history_allowed, True)

    def test_an_on_overruled_by_a_later_off_elsewhere_is_reported(self):
        from unittest import mock
        real = ProfileStore.allow_history
        def overruled(store, requested_ns):
            ProfileStore(self.store.path).clear_history(off_ns=requested_ns + 1)  # another backend, just after
            return real(store, requested_ns)
        self.client.set_history_enabled(False)
        with mock.patch.object(ProfileStore, "allow_history", overruled):
            with self.assertRaises(ProtocolError) as caught:
                self.client.set_history_enabled(True)
        self.assertEqual(caught.exception.code, "history_save_failed")
        self.assertIs(ProfileStore(self.store.path).history_allowed, False)

    def test_connection_begun_in_the_same_second_before_a_clear_is_not_saved(self):
        import time as _time
        from unittest import mock
        other = ProtonClient(lambda t, d: None, ProfileStore(self.store.path))
        other.set_history_enabled(True)
        now_ms = _time.time_ns() // 1_000_000
        other.connected_since_ms = now_ms - 1  # began a millisecond before the clear
        other._start_session({"name": "NL#2", "country": "NL"}, None)
        with mock.patch("time.time_ns", return_value=now_ms * 1_000_000):
            self.client.clear_history()
        other.profiles.history_clear_pending = False
        other._finish_session()
        self.assertEqual(ProfileStore(self.store.path).history, [])

    def test_a_fifo_at_a_marker_path_does_not_hang_the_backend(self):
        import proton_client
        for name in (proton_client.SESSION_MARKER, os.path.basename(self.store.pending_path)):
            folder = self.tmp.name if name == proton_client.SESSION_MARKER else os.path.dirname(self.store.pending_path)
            os.mkfifo(os.path.join(folder, name))
        self.assertEqual(proton_client._read_session_marker("CH#1"), (0, False))
        self.assertEqual(self.store._read_pending_off(), 0)

    def test_no_runtime_folder_is_not_reported_as_a_failed_marker_update(self):
        import proton_client
        os.environ.pop("XDG_RUNTIME_DIR")
        self.assertTrue(proton_client._write_session_marker("CH#1", 1, False))
        self.assertTrue(proton_client._write_session_marker("", 0))

    def test_history_off_noted_while_another_backend_finishes_a_deletion_is_kept(self):
        import time as _time
        from unittest import mock
        off = _time.time_ns() + 10**9  # turned off after the "on" in setUp
        clearing = ProfileStore(self.store.path)
        clearing.mark_history_clear_pending()  # a plain "Clear history", no "off"
        real_save = ProfileStore.save
        def save_then_other_backend_turns_history_off(store, *a, **k):
            real_save(store, *a, **k)
            if store is clearing:  # meanwhile, this backend turns history off ...
                self.store.mark_history_clear_pending(off_ns=off)
        with mock.patch.object(ProfileStore, "save", save_then_other_backend_turns_history_off):
            clearing.clear_history()
        with mock.patch.object(ProfileStore, "_acquire_lock", side_effect=OSError("locked")):
            with self.assertRaises(ProtocolError):
                self.store.clear_history(off_ns=off)  # ... and its own deletion fails
        restarted = ProfileStore(self.store.path)  # after a restart, the "off" is still noted
        self.assertTrue(restarted.history_clear_pending)
        restarted.clear_history()
        self.assertIs(ProfileStore(self.store.path).history_allowed, False)

    def test_a_marker_is_never_visible_before_its_off_is_written(self):
        from unittest import mock
        reader = ProfileStore(self.store.path)
        seen = []
        real_open = os.open
        def watching_open(path, flags, *a, **k):
            fd = real_open(path, flags, *a, **k)
            if flags & os.O_WRONLY and str(path).startswith(self.store.pending_path):
                seen.append((os.path.lexists(self.store.pending_path), reader._read_pending_off()))
            return fd
        with mock.patch("os.open", watching_open):
            self.store.mark_history_clear_pending(off_ns=10**18)
        self.assertTrue(seen)
        self.assertNotIn((True, 0), seen)  # a marker there, but without its "off" yet
        self.assertEqual(reader._read_pending_off(), 10**18)

    def test_delayed_history_on_loses_to_a_later_off_in_another_backend(self):
        from unittest import mock
        self.client.set_history_enabled(False)
        other = ProtonClient(lambda t, d: None, ProfileStore(self.store.path))
        with mock.patch.object(ProfileStore, "_acquire_lock", side_effect=OSError("locked")):
            with self.assertRaises(ProtocolError):
                other.set_history_enabled(True)  # "on" asked for, but not written yet
        self.client.set_history_enabled(True)
        self.client.set_history_enabled(False)  # turned off later, in this backend
        other.retry_history_clear()  # the stale "on" is retried: the later "off" wins
        self.assertIs(ProfileStore(self.store.path).history_allowed, False)
        other._remember_recent({"target": {"targetType": "server", "serverName": "NL#2", "features": []}},
                               {"name": "NL#2", "country": "NL"})
        self.assertEqual(ProfileStore(self.store.path).recents, [])

    def test_failed_turn_off_is_finished_as_off_by_another_backend(self):
        from unittest import mock
        other = ProtonClient(lambda t, d: None, ProfileStore(self.store.path))
        other.set_history_enabled(True)
        with mock.patch.object(ProfileStore, "_acquire_lock", side_effect=OSError("locked")):
            with self.assertRaises(ProtocolError):
                self.client.set_history_enabled(False)  # deletion pending, marker says "off"
        other.retry_history_clear()  # the other backend (history on) finishes the deletion
        saved = ProfileStore(self.store.path)
        self.assertFalse(saved.history_clear_pending)
        self.assertIs(saved.history_allowed, False)  # recorded as off, not left on
        other._remember_recent({"target": {"targetType": "server", "serverName": "NL#2", "features": []}},
                               {"name": "NL#2", "country": "NL"})
        self.assertEqual(ProfileStore(self.store.path).recents, [])

    def test_turning_history_on_after_a_failed_off_wins(self):
        from unittest import mock
        with mock.patch.object(ProfileStore, "_acquire_lock", side_effect=OSError("locked")):
            with self.assertRaises(ProtocolError):
                self.client.set_history_enabled(False)
        self.client.set_history_enabled(True)  # turned back on later: deletion runs, then "on"
        saved = ProfileStore(self.store.path)
        self.assertFalse(saved.history_clear_pending)
        self.assertIs(saved.history_allowed, True)

    def test_history_off_at_startup_keeps_backups_unless_a_deletion_is_pending(self):
        backup = self.store.path + ".corrupt"
        with open(backup, "w") as fh:
            fh.write("{damaged favorites")
        restarted = ProtonClient(lambda t, d: None, ProfileStore(self.store.path))
        restarted.set_history_enabled(False)  # the panel re-applies "off" after a restart
        self.assertTrue(os.path.exists(backup))
        restarted.set_history_enabled(True)
        restarted.set_history_enabled(False)  # the user turns it off: backups go
        self.assertFalse(os.path.exists(backup))

    def test_session_marker_round_trip(self):
        import proton_client
        old = os.environ.get("XDG_RUNTIME_DIR")
        os.environ["XDG_RUNTIME_DIR"] = self.tmp.name
        try:
            proton_client._write_session_marker("CH#12", 1_700_000_000_000, True)
            path = os.path.join(self.tmp.name, proton_client.SESSION_MARKER)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            self.assertEqual(proton_client._read_session_marker("CH#12"), (1_700_000_000_000, True))
            self.assertEqual(proton_client._read_session_marker("SE#1"), (0, False))  # another server
            proton_client._write_session_marker("CH#12", 1_700_000_000_000, False)
            self.assertEqual(proton_client._read_session_marker("CH#12"), (1_700_000_000_000, False))
            with open(path, "w") as fh:
                fh.write('{"server": "CH#12", "sinceMs": 1700000000000}')  # older release: names the server
            self.assertEqual(proton_client._read_session_marker("CH#12"), (0, False))  # unknown: never saved
            proton_client._write_session_marker("CH#12", 1_700_000_000_000, False)
            with open(path) as fh:
                self.assertNotIn("CH#12", fh.read())  # the server is not named on disk
            with open(path, "w") as fh:
                fh.write("[1, 2]")
            self.assertEqual(proton_client._read_session_marker("CH#12"), (0, False))
            proton_client._write_session_marker("", 0)
            self.assertFalse(os.path.exists(path))
        finally:
            if old is None:
                os.environ.pop("XDG_RUNTIME_DIR", None)
            else:
                os.environ["XDG_RUNTIME_DIR"] = old

    def test_smaller_counters_never_replace_session_totals(self):
        import proton_client
        self.client._session = {"server": "CH#1", "rx": 5_000, "tx": 900, "iface": "proton0"}
        original = proton_client.read_totals
        proton_client.read_totals = lambda iface: (12, 3)  # a fresh tunnel took the name
        try:
            self.client._read_session_bytes()
        finally:
            proton_client.read_totals = original
        self.assertEqual((self.client._session["rx"], self.client._session["tx"]), (5_000, 900))

    def test_latency_requires_login(self):
        with self.assertRaises(ProtocolError):
            asyncio.run(self.client.measure_latency(["CH#1"]))

    def test_cancel_before_connect_keeps_live_connection(self):
        class Connecting:
            pass

        class Connected:
            pass

        class Connector:
            current_state = Connected()
            disconnects = 0

            async def disconnect(self):
                Connector.disconnects += 1

        class States:
            pass
        States.Connecting = Connecting
        self.client.connector = Connector()
        self.client.mods = {"states": States}
        asyncio.run(self.client.settle_after_abort())  # cancelled during resolve / network wait
        self.assertEqual(Connector.disconnects, 0)
        self.client._connect_started = True
        asyncio.run(self.client.settle_after_abort())  # cancelled after connector.connect began
        self.assertEqual(Connector.disconnects, 1)
        self.assertFalse(self.client._connect_started)
        Connector.current_state = Connecting()
        asyncio.run(self.client.settle_after_abort())
        self.assertEqual(Connector.disconnects, 2)

    def test_interface_skips_kill_switch_dummies(self):
        from telemetry import detect_interface
        for name in ("pvpnksintrf0", "ipv6leakintrf0", "proton0"):
            os.makedirs(os.path.join(self.tmp.name, "net", name))
        self.assertEqual(detect_interface("", os.path.join(self.tmp.name, "net")), "proton0")
        os.rmdir(os.path.join(self.tmp.name, "net", "proton0"))
        self.assertEqual(detect_interface("", os.path.join(self.tmp.name, "net")), "")

    def test_wait_for_network(self):
        import proton_client
        from server_index import Record
        rec = Record("CH#1", "CH", "CH", "Switzerland", "Switzerland", "Zurich", 10, 1.0, 2, True, 0,
                     exit_ips={"192.0.2.1": "192.0.2.2"})
        self.client.index.by_name = {"CH#1": rec}
        probed = []

        async def refused(ip, port):
            probed.append((ip, port))
            raise OSError("network unreachable")

        class Writer:
            def close(self):
                pass

        async def accepted(ip, port):
            probed.append((ip, port))
            if len(probed) < 3:
                raise OSError("network unreachable")
            return None, Writer()

        old = (proton_client.NETWORK_WAIT, proton_client.NETWORK_PROBE_INTERVAL, asyncio.open_connection)
        proton_client.NETWORK_WAIT, proton_client.NETWORK_PROBE_INTERVAL = 0.05, 0.01
        try:
            asyncio.open_connection = accepted  # network comes up on the third try
            asyncio.run(self.client._wait_for_network("ch#1"))
            self.assertEqual(probed[0], ("192.0.2.1", 443))  # only the Proton entry IP
            self.assertEqual(len(probed), 3)
            asyncio.open_connection = refused
            with self.assertRaises(ProtocolError) as ctx:
                asyncio.run(self.client._wait_for_network("CH#1"))
            self.assertEqual(ctx.exception.code, "offline")
            asyncio.run(self.client._wait_for_network("XX#9"))  # unknown server: nothing to wait on
        finally:
            proton_client.NETWORK_WAIT, proton_client.NETWORK_PROBE_INTERVAL, asyncio.open_connection = old


if __name__ == "__main__":
    unittest.main()
