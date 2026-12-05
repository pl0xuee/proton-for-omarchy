"""Keep Proton's session from breaking a keyring that has no password.

Proton stores its session in the Secret Service as JSON, under the service
``Proton``, and that JSON holds multi-line PEM keys written with ``\\n``
escapes. A gnome-keyring collection without a password (Omarchy's default
``Default_keyring``) is saved as a plain text key file, and gnome-keyring turns
those escapes into real line breaks. The next time the daemon saves the file
(for any app), the line breaks make it unparseable, and after the daemon
restarts every app loses its secrets. Proton's own reader works around the
read side only.

The guard wraps the keyring object Proton's Linux backend uses, inside this
process only, and gives the plugin its own namespace and its own session:
Proton's entries are kept under the service ``proton-for-omarchy`` as
``PREFIX + base64(json)``, which holds no backslash or line break. Entries
under the shared ``Proton`` service, which unmodified Proton clients read and
write, are never read for a session and never changed:

- The plugin signs in on its own, so it gets its own Proton session and token
  chain. Refreshing or ending it never signs the Proton app out, and the other
  way round. (Two clients holding one session would each rotate its refresh
  token, and whichever refreshed second would be signed out.)
- Signing out deletes only the plugin's own entries.
- Two leftovers of earlier plugin versions are dealt with: an entry under
  ``Proton`` already in the plugin's base64 form was written by 1.1.11 and no
  unmodified client can read it, so it is copied into the plugin's namespace.
  The shared entry itself is never deleted: another client may write its own
  session there at any moment, and no keyring deletes only the value that was
  read. Proton's own reader drops it as unreadable. A note of what was copied
  (its digest) keeps it from being copied again once the plugin signs out;
  a copy of the Proton app's session that 1.1.12 took (same session ``UID`` as
  the shared entry) is dropped from the plugin's namespace, leaving the app's
  session alone, and the plugin asks to sign in again.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging

log = logging.getLogger("proton-for-omarchy")

PREFIX = "proton-for-omarchy:b64:"
TOMBSTONE = "proton-for-omarchy:signed-out"
SHARED = "Proton"               # Proton's own service, shared with its apps
OWN = "proton-for-omarchy"      # the plugin's namespace
COPIED = "proton-for-omarchy:copied"  # digests of 1.1.11 entries already copied


def encode(text: str) -> str:
    return PREFIX + base64.b64encode(text.encode("utf-8")).decode("ascii")


def decode(stored: str) -> str | None:
    """The JSON text of a base64 entry, or None when it is not one."""
    if not stored.startswith(PREFIX):
        return None
    try:
        return base64.b64decode(stored[len(PREFIX):], validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None


def _digest(stored: str) -> str:
    return hashlib.sha256(stored.encode("utf-8")).hexdigest()


def _session_uid(text: str | None) -> str | None:
    """The Proton session UID in an entry's JSON (repaired like Proton repairs a
    mangled one), or None when it holds no session."""
    if not isinstance(text, str):
        return None
    for candidate in (text, text.replace("\n", "\\n")):
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        uid = data.get("UID") if isinstance(data, dict) else None
        return uid if isinstance(uid, str) and uid else None
    return None


class SafeBackend:
    """A python-keyring backend proxy that keeps Proton's entries for this plugin
    in the plugin's own namespace, in a form a passwordless keyring keeps intact."""

    def __init__(self, inner):
        self._inner = inner

    def get_password(self, service, username):
        if service != SHARED:
            return self._inner.get_password(service, username)
        own = self._inner.get_password(OWN, username)
        if own == TOMBSTONE:
            # 1.1.12 marked a sign-out this way: it stays a sign-out. A 1.1.11 entry
            # still in the shared slot is noted as copied first, never taken after.
            shared = self._inner.get_password(SHARED, username)
            if isinstance(shared, str) and decode(shared) is not None:
                try:
                    self._inner.set_password(COPIED, username, _digest(shared))
                except Exception as exc:  # noqa: BLE001 - the marker stays: still signed out
                    log.warning("could not note a keyring entry: %s", type(exc).__name__)
                    return None
            self._forget(username)
            return None
        text = decode(own) if isinstance(own, str) else None
        if text is not None:
            uid = _session_uid(text)
            if uid is None or uid != _session_uid(self._inner.get_password(SHARED, username)):
                return text
            # The Proton app's own session, copied in by 1.1.12: two clients on one
            # session sign each other out. The app keeps it; the plugin signs in anew.
            self._forget(username)
            return None
        shared = self._inner.get_password(SHARED, username)
        text = decode(shared) if isinstance(shared, str) else None
        if text is None:
            return None  # another client's entry: never read, never changed
        # Written under the shared service by 1.1.11, in a form only the plugin can
        # read: it is the plugin's own, so it is copied into the plugin's namespace.
        # It is never deleted there: another client may write its own session to
        # that slot at any moment, after this read, and a delete would take that
        # one. Proton's own reader drops it as unreadable. Once copied, it is never
        # taken again: a sign-out since stays a sign-out.
        # The note goes first: a copy is never made that could be made again.
        digest = _digest(shared)
        try:
            if self._inner.get_password(COPIED, username) == digest:
                return None
            self._inner.set_password(COPIED, username, digest)
        except Exception as exc:  # noqa: BLE001 - not known to be noted: not taken
            log.warning("could not note a keyring entry: %s", type(exc).__name__)
            return None
        try:
            self._inner.set_password(OWN, username, encode(text))
        except Exception as exc:  # noqa: BLE001 - reading must still work
            log.warning("could not copy a keyring entry: %s", type(exc).__name__)
        return text

    def set_password(self, service, username, password):
        if service == SHARED and isinstance(password, str):
            return self._inner.set_password(OWN, username, encode(password))
        return self._inner.set_password(service, username, password)

    def delete_password(self, service, username):
        # Signing out removes the plugin's own entries only.
        if service != SHARED:
            return self._inner.delete_password(service, username)
        result = self._inner.delete_password(OWN, username)
        self._drop_copied_note(username)
        return result

    def _drop_copied_note(self, username):
        """The note of a copied 1.1.11 entry, kept only while that entry is still
        in the shared slot (it would be copied again otherwise)."""
        try:
            note = self._inner.get_password(COPIED, username)
            if note is None:
                return
            shared = self._inner.get_password(SHARED, username)
            if not isinstance(shared, str) or _digest(shared) != note:
                self._inner.delete_password(COPIED, username)
        except Exception as exc:  # noqa: BLE001 - signing out still went through
            log.warning("could not remove a keyring entry: %s", type(exc).__name__)

    def _forget(self, username):
        try:
            self._inner.delete_password(OWN, username)
        except Exception as exc:  # noqa: BLE001 - already gone, or the keyring refused
            log.warning("could not remove a keyring entry: %s", type(exc).__name__)

    def __getattr__(self, name):
        return getattr(self._inner, name)


_installed = False


def install() -> bool:
    """Wrap every Proton Linux keyring backend created from now on.

    Returns False when Proton's keyring module is not importable; the plugin
    then runs exactly as before.
    """
    global _installed
    if _installed:
        return True
    try:
        from proton.keyring_linux.core import KeyringBackendLinux  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001 - optional dependency
        log.warning("keyring guard not installed: %s", type(exc).__name__)
        return False
    original = KeyringBackendLinux.__init__

    def __init__(self, keyring_backend, *args, **kwargs):
        if not isinstance(keyring_backend, SafeBackend):
            safe = SafeBackend(keyring_backend)
            # The Secret Service backend also reads through its own reference.
            if getattr(self, "_backend", None) is keyring_backend:
                self._backend = safe
            keyring_backend = safe
        original(self, keyring_backend, *args, **kwargs)

    KeyringBackendLinux.__init__ = __init__
    _installed = True
    return True
