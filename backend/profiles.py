"""Favorites, recents and custom connection profiles.

Stored in one small private JSON file written atomically (mkstemp in the same
directory -> 0600 -> fsync -> os.replace) so a crash or power loss can never
leave a half-written file, and other users can never read location history.
Every change takes an flock on a sidecar `.lock` file and re-reads the file
first, so two bridges (for example during a shell reload) never drop each
other's changes.
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
import time
from typing import Any

from protocol import ProtocolError, clean_text, connect_target

MAX_FAVORITES = 50
MAX_RECENTS = 5
MAX_HISTORY = 30
MAX_STATE_BYTES = 1 << 20
LOCK_TIMEOUT = 5.0  # seconds to wait for another bridge's change to finish
MAX_BACKUPS = 5  # .corrupt, .corrupt.1 ... .corrupt.4
_VERSION_RE = re.compile(r"^\d{1,4}\.\d{1,4}\.\d{1,4}$")
_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
# Temp copies are named after the state file ("<state file>.tmp-XXXX"), so the
# README's `rm -f ~/.config/omarchy/proton-for-omarchy-state.json*` removes any a
# crash left behind. Older versions used ".proton-for-omarchy-XXXX.tmp": still swept.
_TEMP_INFIX = ".tmp-"
_LEGACY_TEMP_PREFIX, _LEGACY_TEMP_SUFFIX = ".proton-for-omarchy-", ".tmp"


def _safe_ts(value: Any) -> int:
    """A sane unix timestamp or 0; tolerates NaN/Infinity from a tampered file."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if value != value or not 0 <= value < 2 ** 40:
        return 0
    return int(value)


def _safe_bytes(value: Any) -> int:
    """A sane byte count or 0 (up to 2**53, so it stays exact in JSON and QML)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return 0
    return int(value) if 0 <= value <= 2 ** 53 else 0


STATE_VERSION = 1


def default_state_path() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    path = os.path.join(base, "omarchy", "proton-for-omarchy-state.json")
    legacy = os.path.join(base, "omarchy", "protonarchy-state.json")  # name before 1.0 release
    try:
        if not os.path.lexists(path) and os.path.isfile(legacy) and not os.path.islink(legacy):
            os.replace(legacy, path)
    except OSError:
        pass
    return path


def target_key(target: dict) -> str:
    """Stable identity of a connection target, used to dedupe favorites/recents."""
    kind = target.get("targetType", "fastest")
    feats = sorted(target.get("features") or [])
    if feats and kind in ("country", "city", "server", "secure_core", "fastest", "random"):
        return target_key({**target, "features": []}) + "+" + ",".join(feats)
    if kind == "country":
        return "country:" + target.get("country", "")
    if kind == "city":
        return "city:" + target.get("country", "") + ":" + target.get("city", "")
    if kind == "server":
        return "server:" + target.get("serverName", "")
    if kind == "secure_core":
        return "sc:" + target.get("entryCountry", "") + ":" + target.get("country", "")
    if kind == "feature":
        return "feature:" + ",".join(sorted(target.get("features") or []))
    if kind == "profile":
        return "profile:" + target.get("profileId", "")
    return kind


def key_to_id(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _identity(info: os.stat_result) -> tuple:
    """Which file this is and which version of it: an atomic replace by another
    writer always changes the inode."""
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _mutation(fn=None, *, before_load=None):
    """Run a change under the file lock, starting from what is on disk now.

    A change only runs on state that was actually read: without the lock, or when
    the file exists but could not be read (or is from a newer release, or is a
    rejected file that could not be moved aside), it fails and nothing is changed.
    The empty lists that stand in for such a file are never treated as the saved
    state, neither to write from nor as proof that something is already gone.
    `before_load` runs under the lock ahead of the read."""
    def decorate(fn):
        @functools.wraps(fn)
        def wrapper(self, *args, **kwargs):
            try:
                fd = self._acquire_lock()
            except OSError as exc:
                raise ProtocolError("save_failed", "Could not save favorites") from exc
            try:
                if before_load is not None:
                    before_load(self, *args, **kwargs)
                self.load()
                if self.unreadable:
                    raise ProtocolError("state_unreadable", "Could not read the saved favorites, so nothing was changed")
                return fn(self, *args, **kwargs)
            finally:
                os.close(fd)  # releases the lock
        return wrapper
    return decorate(fn) if fn is not None else decorate


class _Replaced(OSError):
    """The state file was swapped for a new one while it was being opened."""


def _fsync_dir(directory: str) -> None:
    """Make renames and deletions in `directory` survive a power loss (best effort:
    some filesystems cannot sync a directory)."""
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class ProfileStore:
    @classmethod
    def unavailable(cls, path: str) -> "ProfileStore":
        """An empty store for when the store cannot be built. It refuses every change
        until a later locked read of the file succeeds (see _mutation)."""
        store = cls.__new__(cls)
        store._init_fields(path)
        store.unreadable = True
        return store

    def __init__(self, path: str | None = None):
        self._init_fields(path or default_state_path())
        # The first read can move a rejected file aside, so it takes the lock too.
        # Without the lock, read only: nothing is moved, and writes stay blocked
        # (every change needs the lock) until a later change gets it.
        try:
            fd = self._acquire_lock(create_dir=False)  # reading never creates the folder
        except OSError:
            self.load(set_aside=False)
            return
        try:
            self.load()
        finally:
            os.close(fd)

    def _init_fields(self, path: str) -> None:
        self.path = path
        self.favorites: list[dict] = []
        self.recents: list[dict] = []
        self.dismissed_update = ""
        self.history: list[dict] = []
        # History was turned off but deleting it has not succeeded yet (lock, read
        # or write failure): shown in the panel and retried until it does. Kept on
        # disk as a marker file next to the state, so a restart never forgets it.
        self.history_clear_pending = False
        self._seen_markers: dict[str, tuple] = {}  # the marker files last read, by identity
        self.pending_path = path + ".history-clear-pending"
        # Second copy of that marker, for when the config folder cannot be written
        # (read-only, full): the per-user runtime folder lasts the login session.
        runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        digest = hashlib.sha256(os.path.abspath(path).encode()).hexdigest()[:16]
        self.pending_fallback = (os.path.join(runtime, f"proton-for-omarchy-clear-pending-{digest}")
                                 if runtime and os.path.isabs(runtime) else "")
        # When history was last cleared (s). Saved in the file, so any backend that
        # still holds a connection begun before then never saves it afterwards.
        self.history_cleared_at = 0
        self.history_cleared_ms = 0  # the same, in ms (0: written by an older version)
        # Whether history may be kept, as last set by any backend (None: never set,
        # an older file). Saved in the file and checked on every locked write, so a
        # backend with a stale "on" can never save a connection after another one
        # turned history off and finished deleting it.
        self.history_allowed: bool | None = None
        self.history_changed_ns = 0  # when it was last set (ns); a later change wins
        # A pending deletion that came with turning history off: when that was (ns).
        self.pending_off_ns = 0
        # True while the state file exists but could not be read: writing then
        # would replace the user's saved favorites and history with empty lists.
        self.unreadable = False
        # Whether the last read found a state file in place. Raw history in it can
        # include entries the sanitizer dropped, so an empty list in memory alone
        # never proves the file holds no history.
        self.on_disk = False

    # --- persistence -------------------------------------------------------

    def _acquire_lock(self, create_dir: bool = True) -> int:
        """Exclusive flock on the sidecar `.lock` file, verified to still be the
        file at that path (not one another process removed or replaced). Raises
        OSError when it cannot be taken within LOCK_TIMEOUT."""
        lock_path = self.path + ".lock"
        if create_dir:
            os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        deadline = time.monotonic() + LOCK_TIMEOUT
        while True:
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o600)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise OSError("lock file is not a regular file")
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    held = False
                else:
                    held = True
                    try:
                        same = os.path.samestat(os.fstat(fd), os.lstat(lock_path))
                    except FileNotFoundError:
                        same = False
                    if same:
                        return fd
            except BaseException:
                os.close(fd)
                raise
            os.close(fd)
            if time.monotonic() >= deadline:
                raise OSError("state file is locked" if not held else "lock file keeps changing")
            time.sleep(0.05)

    def load(self, set_aside: bool = True, _attempt: int = 0) -> None:
        """Read the state file. Callers hold the lock whenever `set_aside` is True."""
        if os.path.lexists(self.pending_path) or (self.pending_fallback and os.path.lexists(self.pending_fallback)):
            self.history_clear_pending = True  # asked for before this process (or by another one)
            # Whether that deletion came with turning history off (and when): any
            # backend that finishes it records "off" too.
            self.pending_off_ns = max(self.pending_off_ns, self._read_pending_off())
        else:
            self.pending_off_ns = 0  # no marker: nothing pending carries an "off" any more
            self._seen_markers = {}
        self.unreadable = False
        self.on_disk = False
        seen = None
        try:
            info = os.stat(self.path)
            seen = _identity(info)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_STATE_BYTES:
                raise ValueError("not a small regular file")
            with open(self.path, "r", encoding="utf-8") as fh:
                if _identity(os.fstat(fh.fileno())) != seen:
                    raise _Replaced("state file changed while opening it")
                raw = json.load(fh)
            if not isinstance(raw, dict):
                raise ValueError("not a JSON object")
            version = raw.get("version")
            self.on_disk = True
            if isinstance(version, int) and not isinstance(version, bool) and version > STATE_VERSION:
                # Written by a newer release: show it, but never rewrite it in the
                # older format, which would drop whatever that release added.
                self.unreadable = True
        except FileNotFoundError:
            raw = {}
        except (ValueError, RecursionError):
            # Rejected (corrupt, wrong shape, not a regular file): move it aside for
            # the user and start clean. If it cannot be moved aside, it stays the
            # only copy, so block writes exactly as for an unreadable file.
            moved = self._set_aside(seen) if set_aside else None
            if moved is False and _attempt < 2:
                # Replaced since we read it (an older bridge without the lock wrote
                # a new version): read that version instead of moving it.
                return self.load(set_aside, _attempt + 1)
            self.unreadable = moved is not True
            if self.unreadable:
                return  # still the only copy: keep showing the last good read
            raw = {}
        except _Replaced:
            # Another writer replaced it mid-open (a harmless atomic save): read the new one.
            if _attempt < 2:
                return self.load(set_aside, _attempt + 1)
            self.unreadable = True
            return
        except OSError:
            # Unreadable right now (permissions, I/O): leave the file alone and
            # refuse to write over it until a later read succeeds. Memory keeps the
            # last good read, so the panel does not show the user's favorites as
            # gone (and a stale "not pinned" never leads to a wrong toggle).
            self.unreadable = True
            return
        self.favorites = self._sanitize_list(raw.get("favorites"), MAX_FAVORITES)
        self.recents = self._sanitize_list(raw.get("recents"), MAX_RECENTS)
        dismissed = raw.get("dismissedUpdate")
        self.dismissed_update = dismissed if isinstance(dismissed, str) and _VERSION_RE.fullmatch(dismissed) else ""
        self.history = self._sanitize_history(raw.get("history"))
        self.history_cleared_at = _safe_ts(raw.get("historyClearedAt"))
        cleared_ms = raw.get("historyClearedAtMs")
        self.history_cleared_ms = (cleared_ms if type(cleared_ms) is int and 0 <= cleared_ms < 2**53
                                   and cleared_ms // 1000 == self.history_cleared_at else 0)
        allowed = raw.get("historyEnabled")
        self.history_allowed = allowed if isinstance(allowed, bool) else None
        changed = raw.get("historyChangedNs")
        self.history_changed_ns = changed if isinstance(changed, int) and 0 <= changed < 2**63 else 0

    def _set_aside(self, seen: tuple | None) -> bool | None:
        """Move the rejected state file we read (`seen`) to a free `.corrupt` name,
        never replacing an earlier backup. True when moved; False when the file on
        disk is no longer the one we read, so it is left alone and read again;
        None when it could not be moved and stays in place."""
        try:
            if seen is None or _identity(os.stat(self.path)) != seen:
                return False
        except FileNotFoundError:
            return False
        except OSError:
            return None
        for n in range(MAX_BACKUPS):
            dest = self.path + (".corrupt" if n == 0 else f".corrupt.{n}")
            if os.path.lexists(dest):
                continue
            try:
                os.rename(self.path, dest)
                return True
            except OSError:
                return None
        return None  # every backup slot is taken: keep the file, block writes

    def _remove_backups(self) -> None:
        """Delete the `.corrupt` backups (files this store made from rejected state
        files). Directories are never removed: this store never wrote one, so it
        cannot hold history. Raises ProtocolError if a backup cannot be deleted."""
        for n in range(MAX_BACKUPS):
            dest = self.path + (".corrupt" if n == 0 else f".corrupt.{n}")
            try:
                if stat.S_ISDIR(os.lstat(dest).st_mode):
                    continue
                os.unlink(dest)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ProtocolError("save_failed", "Could not delete an old backup of the history") from exc
        _fsync_dir(os.path.dirname(self.path))

    def _remove_stale_temp_files(self) -> None:
        """Delete temp files a crashed save left behind (they hold a full copy of the
        state). Runs under the lock every save holds, so none is a save in progress."""
        directory = os.path.dirname(self.path)
        try:
            names = os.listdir(directory)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise ProtocolError("save_failed", "Could not delete an old copy of the history") from exc
        for name in names:
            ours = name.startswith(os.path.basename(self.path) + _TEMP_INFIX)
            legacy = name.startswith(_LEGACY_TEMP_PREFIX) and name.endswith(_LEGACY_TEMP_SUFFIX)
            if not (ours or legacy):
                continue
            path = os.path.join(directory, name)
            try:
                info = os.lstat(path)
                if stat.S_ISREG(info.st_mode):
                    os.unlink(path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ProtocolError("save_failed", "Could not delete an old copy of the history") from exc

    @staticmethod
    def _history_entry(item: Any) -> dict | None:
        if not isinstance(item, dict):
            return None
        start, end = _safe_ts(item.get("start")), _safe_ts(item.get("end"))
        server = clean_text(item.get("server") or "", 64)
        if not start or end < start or not server:
            return None
        country = str(item.get("country") or "")
        return {
            "server": server,
            "label": clean_text(item.get("label") or server, 96),
            "country": country if _COUNTRY_RE.match(country) else "",
            "start": start,
            "end": end,
            "rx": _safe_bytes(item.get("rx")),
            "tx": _safe_bytes(item.get("tx")),
        }

    def _sanitize_history(self, items: Any) -> list[dict]:
        if not isinstance(items, list):
            return []
        out = [e for e in (self._history_entry(i) for i in items[:MAX_HISTORY]) if e]
        return out[:MAX_HISTORY]

    def _sanitize_list(self, items: Any, limit: int) -> list[dict]:
        out: list[dict] = []
        if not isinstance(items, list):
            return out
        seen = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                target = connect_target(item.get("target") or {})
            except Exception:  # noqa: BLE001 - any malformed entry is dropped, never fatal
                continue
            target.pop("avoidCurrent", None)
            if target["targetType"] == "profile":
                continue
            key = target_key(target)
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "id": key_to_id(key),
                "key": key,
                "label": clean_text(item.get("label") or key, 80),
                "detail": clean_text(item.get("detail") or "", 120),
                "target": target,
                "ts": _safe_ts(item.get("ts")),
            })
            if len(out) >= limit:
                break
        return out

    def save(self) -> None:
        try:
            self._write()
        except OSError as exc:
            # Never surface the OSError text: it carries the home directory path.
            raise ProtocolError("save_failed", "Could not save favorites") from exc

    def _commit(self, favorites: list[dict]) -> None:
        """Persist first, then adopt, so a failed write leaves memory and disk in sync."""
        previous = self.favorites
        self.favorites = favorites
        try:
            self.save()
        except ProtocolError:
            self.favorites = previous
            raise

    def _write(self) -> None:
        if self.unreadable:
            raise OSError("state file could not be read; not overwriting it")
        directory = os.path.dirname(self.path)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        payload = json.dumps({"version": STATE_VERSION, "favorites": self.favorites,
                              "recents": self.recents, "dismissedUpdate": self.dismissed_update,
                              "history": self.history, "historyClearedAt": self.history_cleared_at,
                              "historyClearedAtMs": self.history_cleared_ms,
                              "historyEnabled": self.history_allowed,
                              "historyChangedNs": self.history_changed_ns},
                             indent=1, ensure_ascii=False)
        fd, tmp = tempfile.mkstemp(prefix=os.path.basename(self.path) + _TEMP_INFIX, dir=directory)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        _fsync_dir(directory)  # the rename itself must survive a power loss too

    # --- operations --------------------------------------------------------

    def snapshot(self) -> dict:
        # With history off, or a deletion still pending, nothing of it is shown or
        # used (connect at login's "last server" included), even if it is still on disk.
        hidden = self.history_clear_pending or self.history_allowed is False
        return {"favorites": list(self.favorites), "recents": [] if hidden else list(self.recents),
                "history": [] if hidden else list(self.history),
                "historyClearPending": self.history_clear_pending}

    def is_favorite(self, key: str) -> bool:
        return any(f["key"] == key for f in self.favorites)

    @_mutation
    def toggle_favorite(self, label: str, target_params: dict, detail: str = "",
                        pinned: bool | None = None) -> bool:
        """Pin or unpin. With `pinned`, the result is that state whatever is on disk
        (repeating it is harmless); without it, the saved state flips."""
        target = connect_target(target_params)
        target.pop("avoidCurrent", None)  # a one-off switch hint, never part of a saved target
        if target["targetType"] == "profile":
            raise ProtocolError("bad_param", "Cannot pin a profile reference")
        key = target_key(target)
        for i, fav in enumerate(self.favorites):
            if fav["key"] == key:
                if pinned is True:
                    return True  # already pinned (by another panel, or a stale view)
                self._commit(self.favorites[:i] + self.favorites[i + 1:])
                return False
        if pinned is False:
            return False  # already not pinned
        if len(self.favorites) >= MAX_FAVORITES:
            raise ProtocolError("limit", "Favorites are full (50)")
        self._commit(self.favorites + [{"id": key_to_id(key), "key": key, "label": clean_text(label or key, 80),
                                        "detail": clean_text(detail, 120), "target": target,
                                        "ts": int(time.time())}])
        return True

    @_mutation
    def save_profile(self, profile: dict, describe=None) -> dict:
        """Save a named profile. `describe(target)` gives the "what it connects to"
        line shown under the name, so it stays right after a rename."""
        if not isinstance(profile, dict):
            raise ProtocolError("bad_param", "profile must be an object")
        raw_target = profile.get("target") or {}
        if not isinstance(raw_target, dict):
            raise ProtocolError("bad_param", "target must be an object")
        target = connect_target(raw_target)
        target.pop("avoidCurrent", None)
        if target["targetType"] == "profile":
            raise ProtocolError("bad_param", "Cannot nest profiles")
        name = clean_text(profile.get("name") or "", 80)
        if not name:
            raise ProtocolError("missing_param", "Profile needs a name")
        key = target_key(target)
        detail = describe(target) if callable(describe) else profile.get("detail")
        entry = {"id": key_to_id(key), "key": key, "label": name,
                 "detail": clean_text(detail or "", 120), "target": target, "ts": int(time.time())}
        # Replace the profile being edited (by id) or the one already saved for this
        # target; if both exist and differ, the edit wins and the duplicate is dropped.
        pid = profile.get("id")
        at = next((i for i, f in enumerate(self.favorites) if pid and f["id"] == pid), None)
        if at is None:
            at = next((i for i, f in enumerate(self.favorites) if f["key"] == key), None)
        if at is not None:
            kept = [f for i, f in enumerate(self.favorites) if i == at or f["key"] != key]
            at = next(i for i, f in enumerate(kept) if f is self.favorites[at])
            self._commit(kept[:at] + [entry] + kept[at + 1:])
            return entry
        if len(self.favorites) >= MAX_FAVORITES:
            raise ProtocolError("limit", "Favorites are full (50)")
        self._commit(self.favorites + [entry])
        return entry

    @_mutation
    def delete_profile(self, profile_id: str) -> bool:
        kept = [f for f in self.favorites if f["id"] != profile_id]
        if len(kept) == len(self.favorites):
            return False
        self._commit(kept)
        return True

    @_mutation
    def dismiss_update(self, version: str) -> None:
        if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
            raise ProtocolError("bad_param", "Invalid version")
        previous = self.dismissed_update
        self.dismissed_update = version
        try:
            self.save()
        except ProtocolError:
            self.dismissed_update = previous
            raise

    @_mutation
    def add_history(self, session: dict) -> None:
        entry = self._history_entry(session)
        if entry is None:
            return
        if self.history_allowed is False or self.history_clear_pending or self._began_before_clear(session, entry):
            return  # history is off, a deletion is outstanding, or this began before the last clear
        if any(h["server"] == entry["server"] and h["start"] == entry["start"] for h in self.history):
            return  # another bridge (overlapping during a reload) already saved this session
        previous = self.history
        self.history = [entry] + self.history[:MAX_HISTORY - 1]
        try:
            self.save()
        except ProtocolError:
            self.history = previous
            raise

    def _began_before_clear(self, session: dict, entry: dict) -> bool:
        start_ms = session.get("startMs")
        if self.history_cleared_ms and type(start_ms) is int and start_ms > 0:
            return start_ms < self.history_cleared_ms
        # Whole seconds only (a clear by an older version): a connection that began in
        # the same second as the clear may have begun before it, so it is not saved.
        return entry["start"] <= self.history_cleared_at

    def refresh_pending(self) -> None:
        """Pick up a deletion another backend noted on disk (its marker files)."""
        if os.path.lexists(self.pending_path) or (self.pending_fallback and os.path.lexists(self.pending_fallback)):
            self.history_clear_pending = True
            self.pending_off_ns = max(self.pending_off_ns, self._read_pending_off())

    @staticmethod
    def _read_marker(path: str) -> tuple[tuple | None, int]:
        """(identity, "history off" time or 0) of the marker at `path`; identity is
        None when there is none. Never blocks: only a regular file is read."""
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        except FileNotFoundError:
            return None, 0
        except OSError:
            try:
                return _identity(os.lstat(path)), 0  # there, but not a file to read
            except OSError:
                return None, 0
        try:
            with os.fdopen(fd, "rb") as fh:
                info = os.fstat(fh.fileno())
                if not stat.S_ISREG(info.st_mode):
                    return _identity(info), 0  # a FIFO or device must not hang the backend
                words = fh.read(64).split()
        except OSError:
            return None, 0
        if len(words) == 2 and words[0] == b"off" and words[1].isdigit() and len(words[1]) < 20:
            return _identity(info), int(words[1])
        return _identity(info), 0

    def _read_pending_off(self) -> int:
        """The latest "history off" time noted in the pending markers (0: none).
        Also notes which marker files were read, so that finishing a deletion
        removes only those, never one written since."""
        latest, seen = 0, {}
        for path in (self.pending_path, self.pending_fallback):
            if path:
                identity, off_ns = self._read_marker(path)
                if identity is not None:
                    seen[path] = identity
                latest = max(latest, off_ns)
        self._seen_markers = seen
        return latest

    @staticmethod
    @contextlib.contextmanager
    def _marker_lock(directory: str):
        """Serialize marker changes in `directory` between backends: a lock on the
        folder itself, so it needs no extra file (the folder may be read-only)."""
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            deadline = time.monotonic() + LOCK_TIMEOUT
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise OSError("marker folder is locked") from None
                    time.sleep(0.02)
            yield
        finally:
            os.close(fd)  # releases the lock

    def _write_marker(self, path: str, off_ns: int) -> None:
        """Replace the marker at `path` in one step: another backend sees either the
        old marker or the complete new one, never an empty file still being
        written."""
        directory = os.path.dirname(path)
        with self._marker_lock(directory):
            # A later "off" already noted (in either marker) is kept.
            off_ns = max([off_ns] + [self._read_marker(p)[1] for p in (self.pending_path, self.pending_fallback) if p])
            tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                with os.fdopen(fd, "wb") as fh:
                    if off_ns:
                        fh.write(b"off %d\n" % off_ns)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            _fsync_dir(directory)
        self.pending_off_ns = max(self.pending_off_ns, off_ns)

    @staticmethod
    def _remove_marker_temp_files(path: str) -> None:
        """Temp files a crashed marker write left behind. Called with the marker
        lock held, so none is a write in progress."""
        directory, prefix = os.path.split(path)
        try:
            names = os.listdir(directory)
        except OSError:
            return
        for name in names:
            if name.startswith(prefix + ".") and name.endswith(".tmp"):
                try:
                    if stat.S_ISREG(os.lstat(os.path.join(directory, name)).st_mode):
                        os.unlink(os.path.join(directory, name))
                except OSError:
                    pass

    def mark_history_clear_pending(self, off_ns: int = 0) -> bool:
        """Record that saved history must be deleted, before trying to delete it, so
        the request outlives a failed attempt and a restart. `off_ns`: history was
        turned off then, which the marker keeps too, so whichever backend finishes
        the deletion also records "off" (unless history was turned on after that).
        Tries the config folder, then the runtime folder. False when neither could
        be written: then only this process remembers it, and the caller says so."""
        self.history_clear_pending = True
        off_ns = max(off_ns, self.pending_off_ns)
        self.pending_off_ns = off_ns
        try:
            os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
            self._write_marker(self.pending_path, off_ns)
            return True
        except OSError:
            pass
        if not self.pending_fallback:
            return False
        try:
            self._write_marker(self.pending_fallback, off_ns)
            return True
        except OSError:
            return False

    def _history_clear_done(self) -> None:
        """Drop the pending markers this deletion was run for (read under the state
        lock); only then is the deletion reported as done. A marker written since
        (another backend turned history off or cleared it meanwhile) stays, so that
        request is finished on the next try, with its "off"."""
        seen, newer = self._seen_markers, False
        for path in (self.pending_path, self.pending_fallback):
            if not path:
                continue
            try:
                with self._marker_lock(os.path.dirname(path)):
                    self._remove_marker_temp_files(path)
                    try:
                        current = _identity(os.lstat(path))
                    except FileNotFoundError:
                        continue
                    if seen.get(path) != current:
                        newer = True
                        continue
                    os.unlink(path)
                    _fsync_dir(os.path.dirname(path))
            except FileNotFoundError:
                continue  # its folder is gone, and the marker with it
            except OSError as exc:
                raise ProtocolError("save_failed", "Could not finish deleting the history") from exc
        if newer:
            self.refresh_pending()  # still pending, with whatever the newer marker says
            return
        self.history_clear_pending = False
        self.pending_off_ns = 0

    @_mutation(before_load=lambda store, backups=True, **_: store._remove_backups() if backups else None)
    def clear_history(self, backups: bool = True, off_ns: int = 0) -> None:
        """Delete saved history and recents. `backups=False` leaves `.corrupt` backups
        alone; only for re-applying "history is off" at startup, when they cannot
        hold history this backend was asked to delete (no deletion is pending).
        `off_ns` (history turned off then) also records, in the same write, that
        history is off, as does a pending deletion that came with turning it off,
        whichever backend asked for it; a later "on" (in the file) wins."""
        # Runs on a fresh, confirmed read (see _mutation), so entries another bridge
        # saved are cleared too. Done without writing only when there is no state
        # file at all; otherwise the file is rewritten without history, which also
        # removes raw entries the sanitizer had dropped from memory.
        # Backups of rejected files can hold old history too; they went first (before
        # the read, which may need a free backup slot to set a damaged file aside),
        # and so do temp files a crashed save left behind. The read itself may have
        # just moved a damaged state file aside, and that copy can hold history too.
        if backups:
            self._remove_backups()
        self._remove_stale_temp_files()
        # Recents (where and when you last connected) are connection history too.
        # Always written (even with no file yet): the clear time must be on disk.
        previous = (self.history, self.recents, self.history_cleared_at, self.history_cleared_ms,
                    self.history_allowed, self.history_changed_ns)
        self.history, self.recents = [], []
        self.history_cleared_ms = time.time_ns() // 1_000_000
        self.history_cleared_at = self.history_cleared_ms // 1000
        off_ns = max(off_ns, self.pending_off_ns)
        if off_ns and off_ns >= self.history_changed_ns:
            self.history_allowed = False
            self.history_changed_ns = off_ns
        try:
            self.save()
        except ProtocolError:
            (self.history, self.recents, self.history_cleared_at, self.history_cleared_ms,
             self.history_allowed, self.history_changed_ns) = previous
            raise
        self._history_clear_done()

    def history_stamp(self) -> int:
        """When a history on/off choice made now happened, for ordering it against
        choices made in other backends: the clock, but always after every choice
        already on disk, so a clock that was ahead earlier (or went back) can never
        put a newer choice behind an older one."""
        self.load(set_aside=False)  # best effort; memory keeps the last good read
        return max(time.time_ns(), self.history_changed_ns + 1, self.pending_off_ns + 1)

    @_mutation
    def allow_history(self, requested_ns: int) -> bool:
        """Record that history is on (any backend may save connections again), as
        asked at `requested_ns`. A change made after that (history turned off, in
        any backend) wins: then nothing is written and False is returned."""
        if self.history_changed_ns > requested_ns:
            return False
        if self.history_allowed is True:
            return True
        previous = self.history_allowed, self.history_changed_ns
        self.history_allowed, self.history_changed_ns = True, requested_ns
        try:
            self.save()
        except ProtocolError:
            self.history_allowed, self.history_changed_ns = previous
            raise
        return True

    def find(self, profile_id: str) -> dict | None:
        for item in self.favorites + self.recents:
            if item["id"] == profile_id:
                return item
        return None

    @_mutation
    def add_recent(self, label: str, target: dict, detail: str = "") -> None:
        if target.get("targetType") in ("profile", "fastest", "random"):
            return
        if self.history_allowed is False or self.history_clear_pending:
            return  # history is off or a deletion is outstanding (in any backend)
        key = target_key(target)
        previous = self.recents
        recents = [r for r in self.recents if r["key"] != key]
        recents.insert(0, {"id": key_to_id(key), "key": key, "label": clean_text(label or key, 80),
                           "detail": clean_text(detail, 120), "target": target, "ts": int(time.time())})
        self.recents = recents[:MAX_RECENTS]
        try:
            self.save()
        except ProtocolError:
            self.recents = previous  # memory matches the disk
            raise
