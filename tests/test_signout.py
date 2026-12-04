"""Signing out of the plugin ends only the plugin's own session."""
import asyncio
import inspect
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from profiles import ProfileStore  # noqa: E402
from proton_client import ProtonClient  # noqa: E402


class FakePersistence:
    """Proton's SettingsPersistence: delete() removes the shared settings file."""

    def __init__(self, path):
        self.path = path
        self._settings = object()

    def delete(self):
        os.unlink(self.path)
        self._settings = None


class FakeApi:
    def __init__(self, persistence):
        self._settings_persistence = persistence
        self.logged_in = True

    def is_user_logged_in(self):
        return self.logged_in

    async def logout(self):  # like ProtonVPNAPI.logout
        self.logged_in = False
        await asyncio.get_running_loop().run_in_executor(None, self._settings_persistence.delete)


class FakeConnector:
    is_connection_active = False


class SignOutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = os.path.join(self.tmp.name, "settings.json")
        with open(self.settings, "w") as fh:
            fh.write('{"killswitch": 1}')
        self.client = ProtonClient(lambda t, d: None, ProfileStore(os.path.join(self.tmp.name, "state.json")))
        self.persistence = FakePersistence(self.settings)
        self.client.api = FakeApi(self.persistence)
        self.client.connector = FakeConnector()

    def tearDown(self):
        self.tmp.cleanup()

    def test_signing_out_keeps_the_proton_apps_settings_file(self):
        asyncio.run(self.client.logout())
        self.assertTrue(os.path.exists(self.settings))
        self.assertIsNone(self.persistence._settings)  # the cached copy is dropped
        self.persistence.delete()  # Proton's own behaviour is back afterwards
        self.assertFalse(os.path.exists(self.settings))

    def test_the_library_still_has_the_hook_used(self):
        try:
            from proton.vpn.core.api import ProtonVPNAPI
            from proton.vpn.core.settings import SettingsPersistence
        except Exception:  # noqa: BLE001
            self.skipTest("Proton VPN library not installed")
        self.assertIn("_settings_persistence.delete", inspect.getsource(ProtonVPNAPI.logout))
        self.assertIn("self._settings = None", inspect.getsource(SettingsPersistence.delete))


if __name__ == "__main__":
    unittest.main()
