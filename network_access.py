#!/usr/bin/python3
"""Synchronize site profiles and provide a temporary maintenance AP."""
import argparse
import copy
import ipaddress
import logging
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
import uuid

import dbus
from gi.repository import GLib
import yaml

NM = 'org.freedesktop.NetworkManager'
ROOT = '/org/freedesktop/NetworkManager'
WIFI = '802-11-wireless'
ETHERNET = '802-3-ethernet'
SECURITY = WIFI + '-security'
DEFAULT = Path('/usr/lib/nm-network-access/defaults.yaml')
IDENTITY = Path('/var/lib/nm-network-access/recovery.yaml')
PROFILES = Path('/etc/NetworkManager/system-connections')
FRAGMENTS = Path('/etc/nm-network-access/conf.d')


class Loader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep)
        if len(result) != len(node.value):
            raise ValueError('duplicate YAML key')
        return result


def merge(base, override):
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict) and key != 'auth':
            if key == 'ipv4':
                if 'method' in value and value['method'] != base[key].get('method'):
                    base[key] = {}
                elif 'addresses' in value:
                    base[key].pop('address', None)
                elif 'address' in value:
                    base[key].pop('addresses', None)
            merge(base[key], value)
        else:
            base[key] = copy.deepcopy(value)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def fields(value, names):
    require(isinstance(value, dict) and set(value) <= set(names.split()), 'unexpected configuration fields')


def prepare(name, entry, ap=False):
    fields(entry, 'enabled interface ssid auth ipv4 ' + (
        'name' if ap else 'type autoconnect autoconnect_priority'))
    require(isinstance(name, str) and name.strip() and '\n' not in name, 'invalid connection name')
    for key in ('enabled', 'autoconnect'):
        require(type(entry.get(key, False)) is bool, 'invalid ' + key)
    if not entry.get('enabled', True):
        return
    kind = 'wifi' if ap else entry.get('type')
    require(kind in ('wifi', 'ethernet'), 'invalid type')
    priority = entry.get('autoconnect_priority', 0)
    require(type(priority) is int and -999 <= priority <= 999, 'invalid priority')
    if 'interface' in entry:
        require(isinstance(entry['interface'], str) and 0 < len(entry['interface'].encode()) <= 15,
                'invalid interface')
    if kind == 'wifi':
        ssid = entry.get('ssid')
        require(isinstance(ssid, str) and 0 < len(ssid.encode()) <= 32, 'invalid SSID')
        auth = entry.get('auth', {})
        fields(auth, 'mode psk')
        mode = auth.get('mode')
        require(mode in ('open', 'wpa-psk'), 'invalid authentication')
        require(not ap or mode == 'wpa-psk', 'AP requires WPA-PSK')
        if mode == 'wpa-psk':
            psk = auth.get('psk')
            require(isinstance(psk, str) and 8 <= len(psk.encode()) <= 63, 'invalid passphrase')
        else:
            require('psk' not in auth, 'unexpected passphrase')
    else:
        require('ssid' not in entry and 'auth' not in entry, 'unexpected wireless setting')
    ipv4 = entry.get('ipv4', {'method': 'auto'})
    fields(ipv4, 'method address addresses gateway dns')
    method = ipv4.get('method')
    require(method in (('shared',) if ap else ('auto', 'manual')), 'invalid IPv4 method')
    if method != 'auto':
        addresses = ipv4.get('addresses', [ipv4.get('address')])
        require(isinstance(addresses, list) and addresses and not ('address' in ipv4 and 'addresses' in ipv4), 'invalid address list')
        for address in addresses:
            ipaddress.IPv4Interface(address)
    else:
        require(not {'address', 'addresses', 'gateway'}.intersection(ipv4), 'unexpected static address')
    require(not ap or not {'dns', 'gateway'}.intersection(ipv4), 'unexpected shared settings')
    if 'gateway' in ipv4:
        ipaddress.IPv4Address(ipv4['gateway'])
    require(isinstance(ipv4.get('dns', []), list), 'expected DNS list')
    for item in ipv4.get('dns', []):
        ipaddress.IPv4Address(item)


def identity(path):
    # Keep the device identity across upgrades, independent of fallback policy.
    if not path.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        name = 'NM-Access-' + secrets.token_hex(5)
        ap = {'name': name, 'ssid': name,
              'auth': {'mode': 'wpa-psk', 'psk': secrets.token_urlsafe(24)}}
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent) as tmp:
            yaml.safe_dump({'ap': ap}, tmp)
            tmp.flush()
            try:
                os.link(tmp.name, path)
            except FileExistsError:
                pass
    saved = yaml.safe_load(path.read_text())['ap']
    return {key: saved[key] for key in ('name', 'ssid', 'auth')}


def config(default=DEFAULT, fragments=FRAGMENTS, state=IDENTITY, action='check'):
    result = yaml.load(default.read_text(), Loader=Loader)
    for path in sorted(fragments.glob('*.yaml')):
        with path.open() as stream:
            info = os.fstat(stream.fileno())
            require(info.st_uid == os.geteuid() and not info.st_mode & 0o077,
                    'site configuration must be private to root')
            data = yaml.load(stream, Loader=Loader)
        fields(data, 'ap fallback connections')
        merge(result, data)
    # A bad station must not prevent the independent maintenance service.
    if action != 'watch':
        require(isinstance(result['connections'], dict), 'expected named connections')
        if action == 'import':
            return result
        for name, entry in result['connections'].items():
            prepare(name, entry)
    fallback = result['fallback']
    fields(fallback, 'enabled interval threshold')
    require(type(fallback['enabled']) is bool, 'invalid fallback switch')
    for key in ('interval', 'threshold'):
        require(type(fallback[key]) is int and fallback[key] > 0, 'invalid ' + key)
    ap = identity(state)
    require(isinstance(result['ap'], dict), 'expected AP settings')
    merge(ap, result['ap'])
    prepare(ap['name'], ap, True)
    result['ap'] = ap
    return result


def keyfile(name, entry, uid):
    # GLib escapes whitespace and special characters. Keep PSKs out of argv.
    key = GLib.KeyFile()
    put = key.set_string
    put('connection', 'id', name)
    put('connection', 'uuid', uid)
    put('connection', 'type', entry['type'])
    key.set_boolean('connection', 'autoconnect', entry.get('autoconnect', True))
    key.set_integer('connection', 'autoconnect-priority', entry.get('autoconnect_priority', 0))
    if 'interface' in entry:
        put('connection', 'interface-name', entry['interface'])
    if entry['type'] == 'wifi':
        put('wifi', 'mode', 'infrastructure')
        put('wifi', 'ssid', entry['ssid'])
        if entry['auth']['mode'] == 'wpa-psk':
            put('wifi-security', 'key-mgmt', 'wpa-psk')
            put('wifi-security', 'psk', entry['auth']['psk'])
    ip = entry.get('ipv4', {'method': 'auto'})
    put('ipv4', 'method', ip['method'])
    if ip['method'] == 'manual':
        for i, address in enumerate(ip.get('addresses', [ip.get('address')]), 1):
            put('ipv4', 'address%d' % i, address)
    if 'gateway' in ip:
        put('ipv4', 'gateway', ip['gateway'])
    if ip.get('dns'):
        key.set_string_list('ipv4', 'dns', ip['dns'])
    put('ipv6', 'method', 'auto')
    return key.to_data()[0]


def sync(name, entry, profiles, directory=PROFILES):
    matches = profiles.get(name, [])
    require(len(matches) <= 1, 'ambiguous profile')
    if matches:
        uid, kind, filename = matches[0]
        require(kind == (WIFI if entry['type'] == 'wifi' else ETHERNET), 'incompatible type')
    else:
        uid, filename = str(uuid.uuid4()), ''
    target = Path(filename)
    if target.parent != directory:
        target = directory / ('nm-network-access-' + uid + '.nmconnection')
    content = keyfile(name, entry, uid)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Keep the old file available until NetworkManager accepts its replacement.
    with tempfile.TemporaryDirectory(dir=directory, prefix='.nm-access-') as staging:
        new, old = Path(staging) / 'new', Path(staging) / 'old'
        new.touch(mode=0o600)
        new.write_text(content)
        if target.exists():
            os.link(target, old)
        os.replace(new, target)
        try:
            subprocess.run(['nmcli', 'connection', 'load', str(target)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.CalledProcessError):
            if old.exists():
                os.replace(old, target)
            else:
                os.replace(target, new)
            raise


def apply(connections):
    if not connections:
        return 0
    profiles = Manager().profiles()
    failed = False
    for index, (name, entry) in enumerate(connections.items(), 1):
        try:
            prepare(name, entry)
            if entry.get('enabled', True):
                sync(name, entry, profiles)
        except (ValueError, TypeError, OSError, subprocess.CalledProcessError):
            logging.error('Cannot synchronize connection #%d', index)
            failed = True
    return int(failed)


def ap_settings(ap):
    spec = ap['ipv4']
    addresses = [ipaddress.IPv4Interface(addr) for addr in spec.get('addresses', [spec.get('address')])]
    records = [dbus.Dictionary({'address': str(a.ip), 'prefix': dbus.UInt32(a.network.prefixlen)},
                               signature='sv') for a in addresses]
    settings = {
        'connection': {'id': ap['name'], 'type': WIFI, 'autoconnect': dbus.Boolean(False)},
        WIFI: {'ssid': dbus.ByteArray(ap['ssid'].encode()), 'mode': 'ap'},
        SECURITY: {'key-mgmt': 'wpa-psk', 'psk': ap['auth']['psk']},
        'ipv4': {'method': 'shared', 'never-default': dbus.Boolean(True),
                 'address-data': dbus.Array(records, signature='a{sv}')},
        'ipv6': {'method': 'disabled'},
    }
    if 'interface' in ap:
        settings['connection']['interface-name'] = ap['interface']
    return dbus.Dictionary({k: dbus.Dictionary(v, signature='sv') for k, v in settings.items()},
                           signature='sa{sv}')


DEVICE = NM + '.Device'
WIRELESS = DEVICE + '.Wireless'


class Manager:
    def __init__(self):
        self.bus = dbus.SystemBus()
        require(self.bus.name_has_owner(NM), 'NetworkManager unavailable')
        self.manager = self.api(ROOT, NM)

    def api(self, path, interface):
        return dbus.Interface(self.bus.get_object(NM, path), interface)

    def prop(self, path, interface, key):
        return self.api(path, 'org.freedesktop.DBus.Properties').Get(interface, key)

    def profiles(self):
        settings = self.api(ROOT + '/Settings', NM + '.Settings')
        result = {}
        for path in settings.ListConnections():
            interface = NM + '.Settings.Connection'
            c = self.api(path, interface).GetSettings()['connection']
            filename = self.prop(path, interface, 'Filename')
            result.setdefault(c['id'], []).append((c['uuid'], c['type'], filename))
        return result

    def wireless(self, interface):
        devices = [d for d in self.manager.GetDevices()
                   if self.prop(d, DEVICE, 'DeviceType') == 2 and self.prop(d, DEVICE, 'Managed')
                   and (not interface or self.prop(d, DEVICE, 'Interface') == interface)]
        return devices[0] if len(devices) == 1 else None

    def observe(self, device):
        if device is None:
            return 'unavailable'
        state = self.prop(device, DEVICE, 'State')
        # NM_DEVICE_STATE_UNAVAILABLE or earlier. No attempts without a usable radio.
        if state <= 20 or not self.prop(device, WIRELESS, 'WirelessCapabilities') & 64:
            return 'unavailable'
        if state == 100:
            return 'connected'  # Preserve a station or a running AP.
        for other in self.manager.GetDevices():
            if other == device or self.prop(other, DEVICE, 'State') != 100:
                continue
            kind = self.prop(other, DEVICE, 'DeviceType')
            if kind == 1 or (kind == 2 and self.prop(other, WIRELESS, 'Mode') == 2):
                return 'connected'
        return 'idle' if state == 30 else 'busy'

    def activate(self, device, ap):
        options = dbus.Dictionary({'persist': 'volatile'}, signature='sv')
        self.manager.AddAndActivateConnection2(ap_settings(ap), device, '/', options)

    def reset(self, device):
        require(device is not None, 'no selected wireless device')
        try:
            if self.prop(device, DEVICE, 'ActiveConnection') != '/':
                self.api(device, DEVICE).Disconnect()
        finally:
            self.api(device, 'org.freedesktop.DBus.Properties').Set(
                DEVICE, 'Autoconnect', dbus.Boolean(True))


class Watch:
    def __init__(self, cfg):
        self.ap = cfg['ap']
        self.limit = cfg['fallback']['threshold']
        self.count = 0

    def tick(self, reset=False):
        try:
            nm = Manager()
            device = nm.wireless(self.ap.get('interface'))
            if reset:
                self.count = 0
                nm.reset(device)
                return
            state = nm.observe(device)
        except (dbus.DBusException, ValueError):
            self.count = 0
            logging.warning('NetworkManager or Wi-Fi unavailable')
            return
        if state in ('unavailable', 'connected'):
            self.count = 0
            return
        self.count = min(self.count + 1, self.limit)
        if self.count == self.limit and state == 'idle':
            try:
                nm.activate(device, self.ap)
            except dbus.DBusException:
                logging.warning('AP activation failed, retrying next cycle')


def watch(cfg):
    if not cfg['fallback']['enabled'] or not cfg['ap']['enabled']:
        return
    monitor = Watch(cfg)
    # Block before waiting so reset is not lost between checks.
    signals = {signal.SIGUSR1}
    signal.pthread_sigmask(signal.SIG_BLOCK, signals)
    while True:
        request = signal.sigtimedwait(signals, cfg['fallback']['interval'])
        monitor.tick(reset=request is not None)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['check', 'import', 'watch', 'reset'])
    action = parser.parse_args().action
    if action == 'reset':
        return subprocess.call(['systemctl', 'kill', '--kill-who=main',
                                '--signal=SIGUSR1', 'nm-network-access.service'])
    cfg = config(action=action)
    if action == 'import':
        return apply(cfg['connections'])
    if action == 'watch':
        watch(cfg)


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    try:
        sys.exit(main())
    except (ValueError, KeyError, TypeError, OSError, yaml.YAMLError, dbus.DBusException) as exc:
        logging.error('Network access failed (%s)', type(exc).__name__)
        sys.exit(1)
