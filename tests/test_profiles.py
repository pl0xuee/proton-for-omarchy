import json
import os
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from profiles import MAX_FAVORITES, MAX_HISTORY, MAX_RECENTS, ProfileStore  # noqa: E402
from protocol import ProtocolError  # noqa: E402


class ProfileStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "sub", "state.json")
        self._runtime = os.environ.get("XDG_RUNTIME_DIR")
        os.environ["XDG_RUNTIME_DIR"] = self.tmp.name  # markers stay in the test folder

    def tearDown(self):
        if self._runtime is None:
            os.environ.pop("XDG_RUNTIME_DIR", None)
        else:
            os.environ["XDG_RUNTIME_DIR"] = self._runtime
        self.tmp.cleanup()

    def test_toggle_and_persist_private(self):
        store = ProfileStore(self.path)
        self.assertTrue(store.toggle_favorite("Switzerland", {"targetType": "country", "country": "CH"}))
        mode = stat.S_IMODE(os.stat(self.path).st_mode)
        self.assertEqual(mode, 0o600)
        again = ProfileStore(self.path)
        self.assertEqual(len(again.favorites), 1)
        self.assertEqual(again.favorites[0]["key"], "country:CH")
        self.assertFalse(again.toggle_favorite("Switzerland", {"targetType": "country", "country": "CH"}))
        self.assertEqual(ProfileStore(self.path).favorites, [])

    def test_no_temp_files_left(self):
        store = ProfileStore(self.path)
        store.toggle_favorite("x", {"targetType": "server", "serverName": "CH#1"})
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.path))), ["state.json", "state.json.lock"])

    def test_temp_copies_are_named_after_the_state_file_and_swept(self):
        # A crashed save leaves a full copy (history included): the README's
        # `rm -f …state.json*` must match it, and clearing history removes it.
        import fnmatch
        from unittest import mock
        store = ProfileStore(self.path)
        made = []
        real = os.replace
        with mock.patch("os.replace", side_effect=lambda a, b: (made.append(os.path.basename(a)), real(a, b))):
            store.toggle_favorite("x", {"targetType": "server", "serverName": "CH#1"})
        self.assertTrue(made and all(fnmatch.fnmatch(n, "state.json*") for n in made), made)
        directory = os.path.dirname(self.path)
        for name in ("state.json.tmp-crashed", ".proton-for-omarchy-old.tmp"):  # current, older versions
            with open(os.path.join(directory, name), "w") as fh:
                fh.write('{"history": []}')
        store.clear_history()
        left = sorted(os.listdir(directory))
        self.assertNotIn("state.json.tmp-crashed", left)
        self.assertNotIn(".proton-for-omarchy-old.tmp", left)

    def test_corrupt_file_recovers(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as fh:
            fh.write("{not json")
        store = ProfileStore(self.path)
        self.assertEqual(store.favorites, [])
        self.assertTrue(os.path.exists(self.path + ".corrupt"))

    def test_unreadable_file_is_kept(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as fh:
            json.dump({"favorites": []}, fh)
        from unittest import mock
        with mock.patch("builtins.open", side_effect=PermissionError("denied")):
            store = ProfileStore(self.path)
        self.assertEqual(store.favorites, [])
        self.assertTrue(os.path.exists(self.path))
        self.assertFalse(os.path.exists(self.path + ".corrupt"))

    def test_unreadable_file_never_overwritten(self):
        os.makedirs(os.path.dirname(self.path))
        saved = {"favorites": [{"label": "CH", "target": {"targetType": "country", "country": "CH"}}],
                 "history": [{"server": "CH#1", "start": 1700000000, "end": 1700000100}]}
        with open(self.path, "w") as fh:
            json.dump(saved, fh)
        from unittest import mock
        real_open = open
        with mock.patch("builtins.open", side_effect=PermissionError("denied")):
            store = ProfileStore(self.path)
        self.assertTrue(store.unreadable)
        # Still unreadable: automatic writes are skipped, user writes fail, the file is untouched.
        with mock.patch("builtins.open", side_effect=PermissionError("denied")):
            with self.assertRaises(ProtocolError):  # refused; the bridge logs and skips it
                store.add_history({"server": "DE#2", "start": 1700001000, "end": 1700001100})
            with self.assertRaises(ProtocolError):  # refused; the bridge logs and skips it
                store.add_recent("Germany", {"targetType": "country", "country": "DE"})
            with self.assertRaises(ProtocolError):
                store.toggle_favorite("Germany", {"targetType": "country", "country": "DE"})
        with real_open(self.path) as fh:
            self.assertEqual(json.load(fh), saved)
        # Readable again: the next change starts from what was on disk.
        store.toggle_favorite("Germany", {"targetType": "country", "country": "DE"})
        again = ProfileStore(self.path)
        self.assertEqual([f["key"] for f in again.favorites], ["country:CH", "country:DE"])
        self.assertEqual(len(again.history), 1)

    def test_rejected_file_kept_when_backup_fails(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as fh:
            fh.write("{not json")
        from unittest import mock
        with mock.patch("os.rename", side_effect=PermissionError("denied")):
            store = ProfileStore(self.path)
            self.assertTrue(store.unreadable)
            with self.assertRaises(ProtocolError):  # refused; the bridge logs and skips it
                store.add_history({"server": "DE#2", "start": 1700001000, "end": 1700001100})
            with self.assertRaises(ProtocolError):
                store.toggle_favorite("Germany", {"targetType": "country", "country": "DE"})
        with open(self.path) as fh:
            self.assertEqual(fh.read(), "{not json")
        # Once the backup works, the next change sets it aside and saves.
        store.toggle_favorite("Germany", {"targetType": "country", "country": "DE"})
        with open(self.path + ".corrupt") as fh:
            self.assertEqual(fh.read(), "{not json")
        self.assertEqual(len(ProfileStore(self.path).favorites), 1)

    def test_backups_never_replaced_and_wrong_shape_rejected(self):
        os.makedirs(os.path.dirname(self.path))
        for content in ("{not json", "[1, 2]"):
            with open(self.path, "w") as fh:
                fh.write(content)
            ProfileStore(self.path)
        with open(self.path + ".corrupt") as fh:
            self.assertEqual(fh.read(), "{not json")
        with open(self.path + ".corrupt.1") as fh:
            self.assertEqual(fh.read(), "[1, 2]")

    def test_two_stores_keep_each_others_changes(self):
        a, b = ProfileStore(self.path), ProfileStore(self.path)  # e.g. old and new bridge
        a.toggle_favorite("Switzerland", {"targetType": "country", "country": "CH"})
        b.add_history({"server": "DE#2", "start": 1700001000, "end": 1700001100})
        again = ProfileStore(self.path)
        self.assertEqual([f["key"] for f in again.favorites], ["country:CH"])
        self.assertEqual(len(again.history), 1)

    def test_newer_version_never_rewritten(self):
        os.makedirs(os.path.dirname(self.path))
        newer = {"version": 99, "favorites": [{"label": "CH", "target": {"targetType": "country", "country": "CH"}}],
                 "somethingNew": [1, 2, 3]}
        with open(self.path, "w") as fh:
            json.dump(newer, fh)
        store = ProfileStore(self.path)
        self.assertEqual(len(store.favorites), 1)  # still shown
        with self.assertRaises(ProtocolError):  # refused; the bridge logs and skips it
            store.add_history({"server": "DE#2", "start": 1700001000, "end": 1700001100})
        with self.assertRaises(ProtocolError):
            store.toggle_favorite("Germany", {"targetType": "country", "country": "DE"})
        with open(self.path) as fh:
            self.assertEqual(json.load(fh), newer)

    def _write_raw(self, text):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w") as fh:
            fh.write(text)

    def test_startup_without_lock_never_moves_or_writes(self):
        import fcntl
        from unittest import mock
        self._write_raw("{not json")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        holder = os.open(self.path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(holder, fcntl.LOCK_EX)  # another bridge is mid-change
        try:
            with mock.patch("profiles.LOCK_TIMEOUT", 0.2):
                store = ProfileStore(self.path)
                self.assertTrue(store.unreadable)
                self.assertFalse(os.path.exists(self.path + ".corrupt"))
                with self.assertRaises(ProtocolError):  # the bridge logs and skips it
                    store.add_history({"server": "DE#2", "start": 1700001000, "end": 1700001100})
                with self.assertRaises(ProtocolError):
                    store.toggle_favorite("Germany", {"targetType": "country", "country": "DE"})
        finally:
            os.close(holder)
        with open(self.path) as fh:
            self.assertEqual(fh.read(), "{not json")

    def test_file_replaced_before_quarantine_is_kept(self):
        from unittest import mock
        self._write_raw("{not json")
        valid = {"favorites": [{"label": "CH", "target": {"targetType": "country", "country": "CH"}}]}
        original = ProfileStore._set_aside

        def other_bridge_writes_first(store, seen):
            # An older bridge (no lock) replaces the file between our read and the move.
            tmp = self.path + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(valid, fh)
            os.replace(tmp, self.path)
            return original(store, seen)

        with mock.patch.object(ProfileStore, "_set_aside", other_bridge_writes_first):
            store = ProfileStore(self.path)
        self.assertFalse(store.unreadable)
        self.assertEqual([f["key"] for f in store.favorites], ["country:CH"])
        self.assertFalse(os.path.exists(self.path + ".corrupt"))
        with open(self.path) as fh:
            self.assertEqual(json.load(fh), valid)

    def test_no_mutation_when_lock_cannot_be_taken(self):
        store = ProfileStore(self.path)
        store.toggle_favorite("Switzerland", {"targetType": "country", "country": "CH"})
        with open(self.path) as fh:
            before = fh.read()
        os.unlink(self.path + ".lock")
        os.mkdir(self.path + ".lock")  # lock impossible
        with self.assertRaises(ProtocolError):
            store.toggle_favorite("Germany", {"targetType": "country", "country": "DE"})
        with self.assertRaises(ProtocolError):
            store.add_history({"server": "DE#2", "start": 1700001000, "end": 1700001100})
        with open(self.path) as fh:
            self.assertEqual(fh.read(), before)

    def test_unreadable_file_refuses_changes_instead_of_reporting_not_found(self):
        from unittest import mock
        store = ProfileStore(self.path)
        entry = store.save_profile({"name": "Home", "target": {"targetType": "country", "country": "CH"}})
        with mock.patch("builtins.open", side_effect=PermissionError("denied")):
            with self.assertRaises(ProtocolError) as ctx:
                store.delete_profile(entry["id"])  # not a silent "not found"
            self.assertEqual(ctx.exception.code, "state_unreadable")
        self.assertEqual(len(ProfileStore(self.path).favorites), 1)

    def test_history_left_on_disk_is_never_shown_while_off_or_pending(self):
        # History another backend turned off (or whose deletion has not finished)
        # may still be in the file: it is neither listed nor used as "last server".
        entry = {"label": "CH", "key": "country:CH", "target": {"targetType": "country", "country": "CH"}}
        os.makedirs(os.path.dirname(self.path))
        for enabled in (False, True):
            with self.subTest(historyEnabled=enabled):
                with open(self.path, "w") as fh:
                    json.dump({"recents": [entry], "historyEnabled": enabled,
                               "history": [{"server": "CH#1", "start": 1700000000, "end": 1700000100}]}, fh)
                store = ProfileStore(self.path)
                if enabled:
                    self.assertEqual(len(store.snapshot()["recents"]), 1)
                    store.mark_history_clear_pending()
                snap = store.snapshot()
                self.assertEqual((snap["recents"], snap["history"]), ([], []))

    def test_unavailable_store_is_safe(self):
        store = ProfileStore.unavailable(self.path)
        self.assertEqual(store.snapshot()["historyClearPending"], False)
        self.assertEqual(store.snapshot()["favorites"], [])

    def test_failed_read_keeps_last_state_and_pin_is_not_inverted(self):
        from unittest import mock
        store = ProfileStore(self.path)
        target = {"targetType": "country", "country": "NL"}
        store.toggle_favorite("NL", target)
        with mock.patch("builtins.open", side_effect=PermissionError("denied")):
            with self.assertRaises(ProtocolError):
                store.add_recent("x", {"targetType": "country", "country": "SE"})
        self.assertEqual(len(store.favorites), 1)  # still shown, not wiped by the failed read
        self.assertTrue(store.toggle_favorite("NL", target, pinned=True))  # stale "pin" click: stays pinned
        self.assertEqual(len(ProfileStore(self.path).favorites), 1)
        self.assertFalse(store.toggle_favorite("NL", target, pinned=False))
        self.assertFalse(store.toggle_favorite("NL", target, pinned=False))  # repeating it is harmless
        self.assertEqual(ProfileStore(self.path).favorites, [])

    def test_clear_history_works_when_every_backup_slot_is_taken(self):
        store = ProfileStore(self.path)
        store.add_history({"server": "CH#1", "start": 1700000000, "end": 1700000100})
        for n in range(5):
            with open(self.path + (".corrupt" if n == 0 else f".corrupt.{n}"), "w") as fh:
                fh.write('{"history": [{"server": "OLD"')
        with open(self.path, "w") as fh:
            fh.write('{"history": [{"server": "OLD", "start": 1')  # damaged, still holds history
        store.clear_history()
        names = sorted(os.listdir(os.path.dirname(self.path)))
        self.assertNotIn("state.json.corrupt.1", names)
        self.assertEqual(ProfileStore(self.path).history, [])
        for name in names:  # what remains holds no history
            with open(os.path.join(os.path.dirname(self.path), name)) as fh:
                self.assertNotIn("OLD", fh.read())

    def test_clear_history_removes_leftover_temp_files(self):
        store = ProfileStore(self.path)
        store.add_history({"server": "CH#1", "start": 1700000000, "end": 1700000100})
        folder = os.path.dirname(self.path)
        old = os.path.join(folder, ".proton-for-omarchy-abc.tmp")
        fresh = os.path.join(folder, ".proton-for-omarchy-def.tmp")
        other = os.path.join(folder, "notes.tmp")
        for f in (old, fresh, other):
            with open(f, "w") as fh:
                fh.write("{}")
        os.utime(old, (1, 1))
        store.clear_history()
        self.assertFalse(os.path.exists(old))
        self.assertFalse(os.path.exists(fresh))  # every save holds the lock the clear runs under
        self.assertTrue(os.path.exists(other))

    def test_history_not_duplicated_by_two_bridges(self):
        a, b = ProfileStore(self.path), ProfileStore(self.path)
        session = {"server": "CH#1", "start": 1700000000, "end": 1700000100}
        a.add_history(dict(session))
        b.add_history(dict(session, end=1700000101))
        self.assertEqual(len(ProfileStore(self.path).history), 1)

    def test_failed_recent_save_leaves_memory_matching_disk(self):
        from unittest import mock
        store = ProfileStore(self.path)
        with mock.patch.object(ProfileStore, "_write", side_effect=OSError("disk full")):
            with self.assertRaises(ProtocolError):
                store.add_recent("SE", {"targetType": "country", "country": "SE", "features": []})
        self.assertEqual(store.recents, [])

    def test_version_and_target_validation(self):
        store = ProfileStore(self.path)
        with self.assertRaises(ProtocolError):
            store.dismiss_update("1.2.3\n")
        with self.assertRaises(ProtocolError) as ctx:
            store.save_profile({"name": "x", "target": [1]})
        self.assertEqual(ctx.exception.code, "bad_param")

    def test_invalid_entries_dropped(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as fh:
            json.dump({"favorites": [
                {"label": "ok", "target": {"targetType": "country", "country": "SE"}},
                {"label": "bad", "target": {"targetType": "server", "serverName": "a;b"}},
                "junk",
                {"label": "dup", "target": {"targetType": "country", "country": "se"}},
            ]}, fh)
        store = ProfileStore(self.path)
        self.assertEqual([f["key"] for f in store.favorites], ["country:SE"])

    def test_favorite_limit(self):
        store = ProfileStore(self.path)
        for i in range(MAX_FAVORITES):
            store.favorites.append({"id": str(i), "key": f"server:X#{i}", "label": "x", "detail": "",
                                    "target": {"targetType": "server", "serverName": f"X#{i}", "features": []}, "ts": 0})
        store.save()  # every change starts from the file, so the full list must be on disk
        with self.assertRaises(ProtocolError):
            store.toggle_favorite("new", {"targetType": "country", "country": "CH"})

    def test_recents_bounded_and_deduped(self):
        store = ProfileStore(self.path)
        for cc in ["CH", "SE", "NL", "US", "DE", "IS", "CH"]:
            store.add_recent(cc, {"targetType": "country", "country": cc, "features": []})
        self.assertEqual(len(store.recents), MAX_RECENTS)
        self.assertEqual(store.recents[0]["key"], "country:CH")
        self.assertEqual(len({r["key"] for r in store.recents}), MAX_RECENTS)

    def test_save_and_delete_profile(self):
        store = ProfileStore(self.path)
        entry = store.save_profile({"name": "P2P Zurich", "target": {"targetType": "city", "country": "CH",
                                                                   "city": "Zurich", "features": ["p2p"]}})
        self.assertEqual(store.find(entry["id"])["label"], "P2P Zurich")
        self.assertTrue(store.delete_profile(entry["id"]))
        self.assertIsNone(store.find(entry["id"]))
        with self.assertRaises(ProtocolError):
            store.save_profile({"name": "", "target": {"targetType": "fastest"}})

    def test_rename_onto_existing_target_drops_duplicate(self):
        store = ProfileStore(self.path)
        a = store.save_profile({"name": "Work", "target": {"targetType": "country", "country": "CH"}})
        store.save_profile({"name": "Home", "target": {"targetType": "country", "country": "SE"}})
        # Edit "Work" so it points at SE: the old SE entry must not survive as a duplicate.
        store.save_profile({"id": a["id"], "name": "Work", "target": {"targetType": "country", "country": "SE"}})
        self.assertEqual([f["label"] for f in store.favorites], ["Work"])
        store.save_profile({"id": store.favorites[0]["id"], "name": "Renamed",
                            "target": {"targetType": "country", "country": "SE"}})
        self.assertEqual([f["label"] for f in ProfileStore(self.path).favorites], ["Renamed"])

    def test_history_bounded_validated_and_cleared(self):
        store = ProfileStore(self.path)
        for i in range(MAX_HISTORY + 5):
            store.add_history({"server": f"CH#{i}", "label": "Zurich", "country": "CH",
                               "start": 1_700_000_000 + i, "end": 1_700_000_100 + i, "rx": 10, "tx": 5})
        store.add_history({"server": "", "start": 1, "end": 2})          # no server
        store.add_history({"server": "X#1", "start": 10, "end": 5})      # ends before start
        again = ProfileStore(self.path)
        self.assertEqual(len(again.history), MAX_HISTORY)
        self.assertEqual(again.history[0]["server"], f"CH#{MAX_HISTORY + 4}")
        again.clear_history()
        self.assertEqual(ProfileStore(self.path).history, [])

    def test_tampered_history_dropped(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as fh:
            json.dump({"history": [{"server": "CH#1", "start": "x", "end": 3}, 5,
                                   {"server": "CH#2", "country": "../", "start": 1, "end": 2,
                                    "rx": float("inf"), "tx": -4}]}, fh)
        store = ProfileStore(self.path)
        store.add_history({"server": "CH#3", "start": 1, "end": 2, "rx": 3 * 2 ** 40, "tx": 1})
        self.assertEqual(ProfileStore(self.path).history[0]["rx"], 3 * 2 ** 40)  # > 1 TB is kept
        hist = ProfileStore(self.path).history[1:]
        self.assertEqual(len(hist), 1)
        self.assertEqual((hist[0]["country"], hist[0]["rx"], hist[0]["tx"]), ("", 0, 0))


if __name__ == "__main__":
    unittest.main()
