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
process only, and gives the plugin its own namespace: Proton's entries are
kept under the service ``proton-for-omarchy`` as ``PREFIX + base64(json)``,
which holds no backslash or line break. Entries under the shared ``Proton``
service, which unmodified Proton clients read and write, are never changed:

- When the plugin has no entry of its own, a readable shared one is copied in
  (once), and the shared one is left exactly as it is.
- Signing out (Proton deleting an entry) leaves a tombstone in the plugin's
  namespace, so the shared session is not copied back in afterwards.
- The one exception: an entry under ``Proton`` already in the plugin's base64
  form was written by plugin version 1.1.11. No unmodified client can read it,
  so it is moved into the plugin's namespace.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging

log = logging.getLogger("proton-for-omarchy")

PREFIX = "proton-for-omarchy:b64:"
TOMBSTONE = "proton-for-omarchy:signed-out"
SHARED = "Proton"               # Proton's own service, shared with its apps
OWN = "proton-for-omarchy"      # the plugin's namespace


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


def _shared_json(stored: str) -> str | None:
    """The JSON text of a shared entry, repaired like Proton repairs it."""
    for text in (stored, stored.replace("\n", "\\n")):
        try:
            json.loads(text)
            return text
        except ValueError:
            continue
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
        if isinstance(own, str):
            if own == TOMBSTONE:
                return None
            text = decode(own)
            if text is not None:
                return text
        shared = self._inner.get_password(SHARED, username)
        if not isinstance(shared, str):
            return shared
        text = decode(shared)
        written_by_1_1_11 = text is not None
        if text is None:
            text = _shared_json(shared)
        if text is None:
            return None  # unreadable: left alone for whichever client wrote it
        try:
            self._inner.set_password(OWN, username, encode(text))
            if written_by_1_1_11:
                self._inner.delete_password(SHARED, username)
        except Exception as exc:  # noqa: BLE001 - reading must still work
            log.warning("could not copy a Proton keyring entry: %s", type(exc).__name__)
        return text

    def set_password(self, service, username, password):
        if service == SHARED and isinstance(password, str):
            return self._inner.set_password(OWN, username, encode(password))
        return self._inner.set_password(service, username, password)

    def delete_password(self, service, username):
        if service != SHARED:
            return self._inner.delete_password(service, username)
        # A tombstone, not a deletion: the shared session must not be copied
        # back in after signing out of the plugin.
        return self._inner.set_password(OWN, username, TOMBSTONE)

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
