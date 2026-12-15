"""Offline component tests. Never use the host bus or live connections."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
import uuid

import dbus
import yaml
from gi.repository import GLib

import network_access as mod


class Access(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.site = self.root / 'conf.d'
        self.site.mkdir()
        self.state = self.root / 'state/recovery.yaml'
        self.defaults = Path(mod.__file__).parent / 'defaults.yaml'

    def config(self):
        return mod.config(self.defaults, self.site, self.state)

    def override(self, value, name='90-site.yaml'):
        path = self.site / name
        path.touch(mode=0o600)
        path.write_text(yaml.safe_dump(value))

    def test_private_device_defaults_and_upgrade(self):
        cfg = self.config()
        self.assertEqual(cfg['connections'], {})
        self.assertEqual(cfg['fallback'], dict(enabled=True, interval=30, threshold=10))
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.config(), cfg)
        self.assertNotEqual(mod.identity(self.root / 'other')['auth'], cfg['ap']['auth'])
        old = dict(cfg['ap'], fallback_after_seconds=12)
        self.state.write_text(yaml.safe_dump({'ap': old}))
        self.assertEqual(self.config(), cfg)

    def test_merge_and_validate(self):
        self.override({'connections': {'lan': {'type': 'ethernet'}},
                       'fallback': {'threshold': 5}}, '10-base.yaml')
        self.override({'connections': {'lan': {'autoconnect_priority': 9}},
                       'fallback': {'threshold': 2}})
        cfg = self.config()
        self.assertEqual(cfg['connections']['lan']['type'], 'ethernet')
        self.assertEqual(cfg['fallback'], dict(enabled=True, interval=30, threshold=2))
        for bad in ({'fallback': {'interval': False}}, {'fallback': {'threshold': 0}},
                    {'ap': {'auth': {'mode': 'open'}}}, {'connections': {'wifi': {'type': 'wifi'}}}):
            self.override(bad)
            with self.assertRaises(ValueError):
                self.config()

    def test_sync_creates_and_updates_same_uuid(self):
        entry = dict(type='wifi', ssid='lab space', auth=dict(mode='wpa-psk', psk='x'*20))
        folder = self.root / 'nm'
        with patch.object(mod.subprocess, 'run') as run:
            mod.sync('test', entry, {}, folder)
            path, = folder.glob('*.nmconnection')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            key = GLib.KeyFile()
            key.load_from_file(str(path), GLib.KeyFileFlags.NONE)
            uid = key.get_string('connection', 'uuid')
            self.assertEqual(str(uuid.UUID(uid)), uid)
            self.assertTrue(key.get_string('wifi-security', 'psk') == entry['auth']['psk'])
            self.assertEqual(run.call_args.args[0], ['nmcli', 'connection', 'load', str(path)])
            entry.update(ssid='new', autoconnect_priority=50, auth={'mode': 'open'})
            mod.sync('test', entry, {'test': [(uid, mod.WIFI, str(path))]}, folder)
            key.load_from_file(str(path), GLib.KeyFileFlags.NONE)
            self.assertEqual(key.get_string('connection', 'uuid'), uid)
            self.assertEqual(key.get_integer('connection', 'autoconnect-priority'), 50)
            self.assertEqual(key.get_string('wifi', 'ssid'), 'new')
            self.assertFalse(key.has_group('wifi-security'))
            self.assertEqual(run.call_count, 2)

    def test_failed_load_preserves_previous_keyfile(self):
        uid = str(uuid.uuid4())
        folder = self.root / 'nm'
        path = folder / ('nm-network-access-' + uid + '.nmconnection')
        entry = {'type': 'ethernet', 'autoconnect_priority': 50}
        profile = {'wired': [(uid, mod.ETHERNET, str(path))]}
        with patch.object(mod.subprocess, 'run') as run:
            run.side_effect = subprocess.CalledProcessError(1, ['nmcli'])
            with self.assertRaises(subprocess.CalledProcessError):
                mod.sync('wired', entry, profile, folder)
            self.assertEqual(list(folder.iterdir()), [])
            path.write_text('previous')
            run.side_effect = OSError()
            with self.assertRaises(OSError):
                mod.sync('wired', entry, profile, folder)
            self.assertEqual(path.read_text(), 'previous')
            self.assertEqual(list(folder.iterdir()), [path])

    def test_static_ethernet_and_nonmatching_profiles(self):
        entry = {'type': 'ethernet', 'interface': 'eth0', 'autoconnect': False,
                 'ipv4': {'method': 'manual', 'address': '192.0.2.2/24',
                          'gateway': '192.0.2.1', 'dns': ['192.0.2.53']}}
        mod.prepare('lan', entry)
        uid = str(uuid.uuid4())
        data = mod.keyfile('lan', entry, uid)
        self.assertIn('address1=192.0.2.2/24', data)
        self.assertIn('autoconnect=false', data)
        self.assertIn('dns=192.0.2.53;', data)
        with patch.object(mod.subprocess, 'run') as run:
            for matches in ([(uid, mod.WIFI, '')], [(uid, mod.ETHERNET, '')] * 2):
                with self.assertRaises(ValueError):
                    mod.sync('lan', entry, {'lan': matches}, self.root)
            run.assert_not_called()

    def test_multiple_profiles_preserve_other_connections(self):
        with patch.object(mod, 'Manager') as manager, patch.object(mod, 'sync') as sync:
            manager.return_value.profiles.return_value = {'user': []}
            sync.side_effect = [OSError(), None]
            with self.assertLogs(level='ERROR'):
                self.assertEqual(mod.apply({'one': {'type': 'ethernet'}, 'two': {'type': 'ethernet'},
                                            'skip': {'enabled': False}}), 1)
            self.assertEqual([call.args[0] for call in sync.call_args_list], ['one', 'two'])
            self.assertEqual(manager.return_value.profiles.return_value, {'user': []})

    def test_invalid_station_leaves_recovery_and_other_entries_available(self):
        self.override({'connections': {'bad': {'type': 'wifi'}, 'lan': {'type': 'ethernet'}}})
        with self.assertRaises(ValueError):
            self.config()
        args = (self.defaults, self.site, self.state)
        self.assertTrue(mod.config(*args, action='watch')['ap']['enabled'])
        with patch.object(mod, 'Manager'), patch.object(mod, 'sync') as sync:
            with self.assertLogs(level='ERROR'):
                self.assertEqual(mod.apply(mod.config(*args, action='import')['connections']), 1)
            self.assertEqual(sync.call_args.args[0], 'lan')

    def test_no_nm_does_not_start_it(self):
        with patch.object(mod.dbus, 'SystemBus') as bus:
            bus.return_value.name_has_owner.return_value = False
            monitor = mod.Watch(self.config())
            monitor.count = 9
            monitor.tick()
            self.assertEqual(monitor.count, 0)
            bus.return_value.get_object.assert_not_called()

    def test_device_states(self):
        nm = mod.Manager.__new__(mod.Manager)
        nm.manager = Mock()
        nm.manager.GetDevices.return_value = ['wifi', 'other']
        props = {'wifi': dict(DeviceType=2, State=30, WirelessCapabilities=64, Managed=True),
                 'other': dict(DeviceType=1, State=100, Mode=2)}
        nm.prop = lambda dev, iface, key: props[dev][key]
        self.assertEqual(nm.observe(None), 'unavailable')
        self.assertEqual(nm.wireless(None), 'wifi')
        for kind, state in [(1, 'connected'), (2, 'connected'), (32, 'idle'), (13, 'idle')]:
            props['other']['DeviceType'] = kind
            self.assertEqual(nm.observe('wifi'), state)
        for value, state in [(10, 'unavailable'), (20, 'unavailable'), (30, 'idle'),
                             (50, 'busy'), (100, 'connected'), (110, 'busy')]:
            props['wifi']['State'] = value
            self.assertEqual(nm.observe('wifi'), state)
        props['wifi']['Managed'] = False
        self.assertIsNone(nm.wireless(None))

    def test_boot_loss_outage_and_manual_reset(self):
        monitor = mod.Watch(self.config())
        with patch.object(mod, 'Manager') as manager:
            nm = manager.return_value
            nm.observe.return_value = 'idle'
            for reason in ('connected', 'unavailable', 'bus', 'reset', 'activation'):
                for _ in range(9):
                    monitor.tick()
                self.assertEqual(monitor.count, 9)
                nm.activate.assert_not_called()
                if reason == 'bus':
                    with patch.object(mod, 'Manager', side_effect=dbus.DBusException()):
                        monitor.tick()
                elif reason == 'reset':
                    monitor.tick(reset=True)
                    nm.reset.assert_called_once()
                elif reason == 'activation':
                    monitor.tick()
                    nm.activate.assert_called_once()
                    break
                else:
                    nm.observe.return_value = reason
                    monitor.tick()
                    nm.observe.return_value = 'idle'
                self.assertEqual(monitor.count, 0)

    def test_busy_at_threshold_and_retry(self):
        cfg = self.config()
        cfg['fallback']['threshold'] = 1
        monitor = mod.Watch(cfg)
        with patch.object(mod, 'Manager') as manager:
            nm = manager.return_value
            nm.observe.side_effect = ['busy', 'idle', 'idle', 'connected']
            nm.activate.side_effect = [dbus.DBusException(), None]
            monitor.tick()
            nm.activate.assert_not_called()
            monitor.tick()
            monitor.tick()
            self.assertEqual(nm.activate.call_count, 2)
            self.assertEqual(monitor.count, 1)
            monitor.tick()
            self.assertEqual(monitor.count, 0)

    def test_reset_wakes_before_tick(self):
        with patch.object(mod, 'signal') as sig, patch.object(mod, 'Watch') as watch:
            sig.sigtimedwait.side_effect = [object(), None, StopIteration]
            with self.assertRaises(StopIteration):
                mod.watch(self.config())
            self.assertEqual(sig.sigtimedwait.call_args.args[1], 30)
            self.assertEqual([call.kwargs['reset'] for call in watch.return_value.tick.call_args_list],
                             [True, False])

    def test_reset_disconnect_and_restore(self):
        nm = mod.Manager.__new__(mod.Manager)
        api = Mock()
        nm.api = Mock(return_value=api)
        for active in ('/ap', '/station', '/'):
            api.reset_mock()
            nm.prop = Mock(return_value=active)
            nm.reset('/wifi')
            self.assertEqual(api.Disconnect.call_count, int(active != '/'))
            api.Set.assert_called_once_with(mod.DEVICE, 'Autoconnect', True)
        api.Disconnect.side_effect = dbus.DBusException()
        nm.prop.return_value = '/station'
        with self.assertRaises(dbus.DBusException):
            nm.reset('/wifi')
        self.assertEqual(api.Set.call_count, 2)

    def test_volatile_ap(self):
        nm = mod.Manager.__new__(mod.Manager)
        nm.manager = Mock()
        nm.activate('/device', self.config()['ap'])
        settings, device, _, options = nm.manager.AddAndActivateConnection2.call_args.args
        self.assertEqual(device, '/device')
        self.assertEqual(options['persist'], 'volatile')
        self.assertFalse(settings['connection']['autoconnect'])
        self.assertEqual(settings[mod.SECURITY]['key-mgmt'], 'wpa-psk')
        self.assertEqual(settings['ipv4']['method'], 'shared')
