"""Favorites, recents and custom connection profiles.

Stored in one small private JSON file written atomically (mkstemp in the same
directory -> 0600 -> fsync -> os.replace) so a crash or power loss can never
leave a half-written file, and other users can never read location history.
Every change takes an flock on a sidecar `.lock` file and re-reads the file
first, so two bridges (for example during a shell reload) never drop each
other's changes.
"""

from __future__ import annotations

import fcntl
import functools
import hashlib
import json
import os
import re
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


def _mutation(fn):
    """Run a change under the file lock, starting from what is on disk now.

    A change only runs on state that was actually read: without the lock, or when
    the file exists but could not be read (or is from a newer release, or is a
    rejected file that could not be moved aside), it fails and nothing is changed.
    The empty lists that stand in for such a file are never treated as the saved
    state, neither to write from nor as proof that something is already gone."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            fd = self._acquire_lock()
        except OSError as exc:
            raise ProtocolError("save_failed", "Could not save favorites") from exc
        try:
            self.load()
            if self.unreadable:
                raise ProtocolError("state_unreadable", "Could not read the saved favorites, so nothing was changed")
            return fn(self, *args, **kwargs)
        finally:
            os.close(fd)  # releases the lock
    return wrapper


class ProfileStore:
    @classmethod
    def unavailable(cls, path: str) -> "ProfileStore":
        """An empty store that never writes, for when the store cannot be built."""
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
        # or write failure): shown in the panel and retried until it does.
        self.history_clear_pending = False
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
                    raise OSError("state file changed while opening it")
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
            raw = {}
        except OSError:
            # Unreadable right now (permissions, I/O): leave the file alone and
            # refuse to write over it until a later read succeeds.
            self.unreadable = True
            raw = {}
        self.favorites = self._sanitize_list(raw.get("favorites"), MAX_FAVORITES)
        self.recents = self._sanitize_list(raw.get("recents"), MAX_RECENTS)
        dismissed = raw.get("dismissedUpdate")
        self.dismissed_update = dismissed if isinstance(dismissed, str) and _VERSION_RE.match(dismissed) else ""
        self.history = self._sanitize_history(raw.get("history"))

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
                              "history": self.history},
                             indent=1, ensure_ascii=False)
        fd, tmp = tempfile.mkstemp(prefix=".proton-for-omarchy-", suffix=".tmp", dir=directory)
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

    # --- operations --------------------------------------------------------

    def snapshot(self) -> dict:
        return {"favorites": list(self.favorites), "recents": list(self.recents),
                "history": list(self.history), "historyClearPending": self.history_clear_pending}

    def is_favorite(self, key: str) -> bool:
        return any(f["key"] == key for f in self.favorites)

    @_mutation
    def toggle_favorite(self, label: str, target_params: dict, detail: str = "") -> bool:
        target = connect_target(target_params)
        target.pop("avoidCurrent", None)  # a one-off switch hint, never part of a saved target
        if target["targetType"] == "profile":
            raise ProtocolError("bad_param", "Cannot pin a profile reference")
        key = target_key(target)
        for i, fav in enumerate(self.favorites):
            if fav["key"] == key:
                self._commit(self.favorites[:i] + self.favorites[i + 1:])
                return False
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
        target = connect_target(profile.get("target") or {})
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
        if not _VERSION_RE.match(version):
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
        previous = self.history
        self.history = [entry] + self.history[:MAX_HISTORY - 1]
        try:
            self.save()
        except ProtocolError:
            self.history = previous

    @_mutation
    def clear_history(self) -> None:
        # Runs on a fresh, confirmed read (see _mutation), so entries another bridge
        # saved are cleared too. Done without writing only when there is no state
        # file at all; otherwise the file is rewritten without history, which also
        # removes raw entries the sanitizer had dropped from memory.
        # Backups of rejected files can hold old history too; they go first.
        self._remove_backups()
        if not self.on_disk:
            self.history = []
            self.history_clear_pending = False
            return
        previous = self.history
        self.history = []
        try:
            self.save()
        except ProtocolError:
            self.history = previous
            raise
        self.history_clear_pending = False

    def find(self, profile_id: str) -> dict | None:
        for item in self.favorites + self.recents:
            if item["id"] == profile_id:
                return item
        return None

    @_mutation
    def add_recent(self, label: str, target: dict, detail: str = "") -> None:
        if target.get("targetType") in ("profile", "fastest", "random"):
            return
        key = target_key(target)
        self.recents = [r for r in self.recents if r["key"] != key]
        self.recents.insert(0, {"id": key_to_id(key), "key": key, "label": clean_text(label or key, 80),
                                "detail": clean_text(detail, 120), "target": target, "ts": int(time.time())})
        del self.recents[MAX_RECENTS:]
        try:
            self.save()
        except ProtocolError:
            pass
