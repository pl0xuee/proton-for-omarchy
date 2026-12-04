"""Keep Proton's session from breaking a keyring that has no password.

Proton stores its session in the Secret Service as JSON, and that JSON holds
multi-line PEM keys written with ``\\n`` escapes. A gnome-keyring collection
without a password (Omarchy's default ``Default_keyring``) is saved as a plain
text key file, and gnome-keyring turns those escapes into real line breaks.
The next time the daemon saves the file (for any app), the line breaks make it
unparseable, and after the daemon restarts every app loses its secrets.
Proton's own reader works around the read side only.

The guard wraps the keyring object Proton's Linux backend uses, inside this
process only. Proton entries are written as ``PREFIX + base64(json)``, which
holds no backslash or line break, and read back to the exact JSON. An entry in
the old JSON form is repaired the way Proton repairs it and rewritten in the
safe form, so a damaging entry does not stay in the keyring. Other services
and other apps' entries are passed through untouched.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging

log = logging.getLogger("proton-for-omarchy")

PREFIX = "proton-for-omarchy:b64:"
SERVICE = "Proton"


def encode(text: str) -> str:
    return PREFIX + base64.b64encode(text.encode("utf-8")).decode("ascii")


def decode(stored: str) -> str | None:
    """The JSON text of a guarded entry, or None when it is not one."""
    if not stored.startswith(PREFIX):
        return None
    try:
        return base64.b64decode(stored[len(PREFIX):], validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None


def _legacy_json(stored: str) -> str | None:
    """The JSON text of an old-form entry, repaired like Proton repairs it."""
    for text in (stored, stored.replace("\n", "\\n")):
        try:
            json.loads(text)
            return text
        except ValueError:
            continue
    return None


class SafeBackend:
    """A python-keyring backend proxy that stores Proton entries safely."""

    def __init__(self, inner):
        self._inner = inner

    def get_password(self, service, username):
        stored = self._inner.get_password(service, username)
        if service != SERVICE or not isinstance(stored, str):
            return stored
        text = decode(stored)
        if text is not None:
            return text
        text = _legacy_json(stored)
        if text is None:
            return stored  # Proton deletes an entry it cannot read
        try:
            self._inner.set_password(service, username, encode(text))
            log.info("rewrote a Proton keyring entry in the safe form")
        except Exception as exc:  # noqa: BLE001 - reading must still work
            log.warning("could not rewrite a Proton keyring entry: %s", type(exc).__name__)
        return text

    def set_password(self, service, username, password):
        if service == SERVICE and isinstance(password, str):
            password = encode(password)
        return self._inner.set_password(service, username, password)

    def delete_password(self, service, username):
        return self._inner.delete_password(service, username)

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
