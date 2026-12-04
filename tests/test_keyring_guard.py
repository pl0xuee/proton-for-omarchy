import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

import keyring_guard  # noqa: E402
from keyring_guard import PREFIX, SafeBackend  # noqa: E402

SESSION = {"cert": "-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEA\n-----END PUBLIC KEY-----",
           "q": 'a "quoted" \\ back', "u": "åäö"}


class PasswordlessKeyring:
    """Stands in for a gnome-keyring collection without a password: a `\\n`
    escape in a stored secret comes back as a real line break."""

    def __init__(self):
        self.items = {}

    def set_password(self, service, username, password):
        self.items[(service, username)] = password

    def get_password(self, service, username):
        value = self.items.get((service, username))
        return None if value is None else value.replace("\\n", "\n")

    def delete_password(self, service, username):
        del self.items[(service, username)]


class KeyringGuardTests(unittest.TestCase):
    def setUp(self):
        self.inner = PasswordlessKeyring()
        self.safe = SafeBackend(self.inner)

    def test_proton_entries_are_stored_without_backslashes_or_line_breaks(self):
        text = json.dumps(SESSION)
        self.safe.set_password("Proton", "session", text)
        stored = self.inner.items[("Proton", "session")]
        self.assertTrue(stored.startswith(PREFIX))
        self.assertNotIn("\\", stored)
        self.assertNotIn("\n", stored)
        self.assertEqual(self.safe.get_password("Proton", "session"), text)

    def test_old_entry_is_repaired_and_rewritten_safely(self):
        self.inner.set_password("Proton", "session", json.dumps(SESSION))  # as before the guard
        self.assertEqual(json.loads(self.safe.get_password("Proton", "session")), SESSION)
        self.assertTrue(self.inner.items[("Proton", "session")].startswith(PREFIX))

    def test_unreadable_old_entry_is_left_to_proton(self):
        self.inner.set_password("Proton", "session", "")  # gnome-keyring already lost it
        self.assertEqual(self.safe.get_password("Proton", "session"), "")
        self.assertEqual(self.inner.items[("Proton", "session")], "")

    def test_other_services_pass_through(self):
        self.safe.set_password("other-app", "x", "a\\nb")
        self.assertEqual(self.inner.items[("other-app", "x")], "a\\nb")
        self.assertIsNone(self.safe.get_password("Proton", "missing"))

    def test_install_wraps_both_references_proton_reads_and_writes_through(self):
        try:
            from proton.keyring_linux.core import KeyringBackendLinux
        except Exception:  # noqa: BLE001
            self.skipTest("Proton keyring library not installed")
        self.assertTrue(keyring_guard.install())
        self.assertTrue(keyring_guard.install())  # idempotent
        inner = self.inner

        class SecretServiceLike(KeyringBackendLinux):  # the shape of Proton's Secret Service backend
            def __init__(self):
                self._backend = inner
                super().__init__(self._backend)

            def _get_item(self, key):
                return json.loads(self._backend.get_password(self.KEYRING_SERVICE, key))

        backend = SecretServiceLike()
        self.assertIsInstance(backend._backend, SafeBackend)
        backend._set_item("session", SESSION)
        self.assertTrue(inner.items[("Proton", "session")].startswith(PREFIX))
        self.assertEqual(backend._get_item("session"), SESSION)


if __name__ == "__main__":
    unittest.main()
