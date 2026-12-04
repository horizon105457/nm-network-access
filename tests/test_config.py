from pathlib import Path
import tempfile
import unittest
from network_access import config


class Configuration(unittest.TestCase):
    def test_overlay(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / '50-image.yaml').write_text(
                'connections:\n  developer-hotspot:\n    auth: {mode: open}\n')
            settings = config(Path('defaults.yaml'), directory)
            self.assertEqual(settings['connections']['developer-hotspot']['auth'], {'mode': 'open'})
            self.assertTrue(settings['ap']['enabled'])

    def test_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / '90-local.yaml').write_text('ap: {}\nap: {}\n')
            with self.assertRaises(ValueError):
                config(Path('defaults.yaml'), directory)


class Profiles(unittest.TestCase):
    def manager(self, names):
        from unittest.mock import Mock
        from network_access import Manager, WIFI
        nm = Manager.__new__(Manager)
        nm.settings = Mock()
        nm.settings.ListConnections.return_value = list(range(len(names)))
        profiles = []
        for name in names:
            profile = Mock()
            profile.GetSettings.return_value = {'connection': {'id': name, 'uuid': 'old', 'type': WIFI},
                                                WIFI: {'mode': 'infrastructure'}}
            profile.GetSecrets.return_value = {}
            profiles.append(profile)
        nm.api = lambda path, iface: profiles[path]
        return nm, profiles

    def test_duplicate_skip_and_reject(self):
        entry = {'type': 'wifi', 'ssid': 'demo', 'auth': {'mode': 'open'}}
        nm, profiles = self.manager(['demo', 'demo'])
        nm.sync('demo', entry)
        with self.assertRaises(ValueError):
            nm.sync('demo', dict(entry, overwrite=True))
        nm.settings.AddConnection.assert_not_called()
        for profile in profiles:
            profile.Update.assert_not_called()

    def test_update_preserves_identity(self):
        nm, profiles = self.manager(['demo'])
        nm.sync('demo', {'type': 'wifi', 'ssid': 'new', 'auth': {'mode': 'open'}, 'overwrite': True})
        data = profiles[0].Update.call_args.args[0]
        self.assertEqual(data['connection']['uuid'], 'old')
        nm.settings.AddConnection.assert_not_called()

    def test_ap_does_not_overwrite_station(self):
        nm, profiles = self.manager(['fallback-ap'])
        with self.assertRaises(ValueError):
            nm.sync('fallback-ap', {}, ap=True)
        profiles[0].Update.assert_not_called()
