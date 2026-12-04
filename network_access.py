#!/usr/bin/python3
"""Provision NetworkManager profiles through its native settings API."""
import argparse
import copy
import fcntl
import ipaddress
import logging
import os
from pathlib import Path
import sys
import time
import uuid

import dbus
import yaml

NM = 'org.freedesktop.NetworkManager'
ROOT = '/org/freedesktop/NetworkManager'
WIFI = '802-11-wireless'
ETHERNET = '802-3-ethernet'
SECURITY = WIFI + '-security'
DEFAULT = Path('/usr/lib/nm-network-access/defaults.yaml')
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
            if key == 'ipv4' and 'method' in value and value['method'] != base[key].get('method'):
                base[key] = {}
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
        'name fallback_after_seconds' if ap else 'type autoconnect autoconnect_priority overwrite'))
    require(isinstance(name, str) and name.strip() and '\n' not in name, 'invalid connection name')
    for key in ('enabled', 'autoconnect', 'overwrite'):
        require(type(entry.get(key, False)) is bool, 'invalid ' + key)
    if not entry.get('enabled', True):
        return
    kind = 'wifi' if ap else entry.get('type')
    require(kind in ('wifi', 'ethernet'), 'invalid type')
    priority = entry.get('autoconnect_priority', 0)
    require(type(priority) is int and -999 <= priority <= 999, 'invalid priority')
    if ap:
        threshold = entry.get('fallback_after_seconds', 300)
        require(type(threshold) is int and threshold > 0, 'invalid fallback timeout')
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
    if 'gateway' in ipv4:
        ipaddress.IPv4Address(ipv4['gateway'])
    for item in ipv4.get('dns', []):
        ipaddress.IPv4Address(item)


def config(default=DEFAULT, fragments=FRAGMENTS):
    result = {}
    for path in (default, *sorted(fragments.glob('*.yaml'))):
        with path.open() as stream:
            data = yaml.load(stream, Loader=Loader)
        fields(data, 'ap connections')
        merge(result, data)
    ap = result['ap']
    prepare(ap['name'], ap, True)
    require(ap['name'] not in result['connections'], 'AP name collides with ordinary profile')
    for name, entry in result['connections'].items():
        prepare(name, entry)
    return result


class Manager:
    def __init__(self):
        self.bus = dbus.SystemBus()
        self.manager = self.api(ROOT, NM)
        self.settings = self.api(ROOT + '/Settings', NM + '.Settings')

    def api(self, path, interface):
        return dbus.Interface(self.bus.get_object(NM, path), interface)

    def prop(self, path, interface, key):
        return self.api(path, 'org.freedesktop.DBus.Properties').Get(interface, key)

    def sync(self, name, entry, ap=False):
        matches = []
        for path in self.settings.ListConnections():
            api = self.api(path, NM + '.Settings.Connection')
            data = api.GetSettings()
            if data['connection']['id'] == name:
                matches.append((path, api, data))
        if matches and not (ap or entry.get('overwrite', False)):
            logging.info('%s already exists; skipped', name)
            return
        require(len(matches) <= 1, 'ambiguous connection: ' + name)
        kind = WIFI if ap or entry['type'] == 'wifi' else ETHERNET
        mode = 'ap' if ap else 'infrastructure'
        if matches:
            path, api, data = matches[0]
            require(data['connection']['type'] == kind and
                    (kind != WIFI or data[kind].get('mode', 'infrastructure') == mode),
                    'incompatible connection: ' + name)
            # GetSettings omits secrets. Preserve settings including unrelated secrets.
            for setting in list(data):
                try:
                    secrets = api.GetSecrets(setting)
                except dbus.DBusException as error:
                    if error.get_dbus_name().endswith('.NoSecrets'):
                        continue
                    raise
                data[setting].update(secrets.get(setting, {}))
        else:
            data = {'connection': {'id': name, 'type': kind, 'uuid': str(uuid.uuid4())}, kind: {}}
        conn = data['connection']
        if ap or 'autoconnect' in entry or not matches:
            conn['autoconnect'] = dbus.Boolean(not ap and entry.get('autoconnect', True))
        if 'interface' in entry:
            conn['interface-name'] = entry['interface']
        elif ap:
            conn.pop('interface-name', None)
        if 'autoconnect_priority' in entry:
            conn['autoconnect-priority'] = dbus.Int32(entry['autoconnect_priority'])
        if kind == WIFI:
            data[kind].update({'ssid': dbus.ByteArray(entry['ssid'].encode()), 'mode': mode})
            auth = entry['auth']
            if auth['mode'] == 'open':
                data.pop(SECURITY, None)
            else:
                data[SECURITY] = {'key-mgmt': 'wpa-psk', 'psk': auth['psk']}
        if 'ipv4' in entry or not matches:
            spec = entry.get('ipv4', {'method': 'auto'})
            ip = data.setdefault('ipv4', {})
            ip['method'] = spec['method']
            for key in ('addresses', 'address-data', 'gateway'):
                ip.pop(key, None)
            if spec['method'] != 'auto':
                records = []
                for text in spec.get('addresses', [spec.get('address')]):
                    address = ipaddress.IPv4Interface(text)
                    records.append(dbus.Dictionary({'address': str(address.ip),
                                                    'prefix': dbus.UInt32(address.network.prefixlen)}, signature='sv'))
                ip['address-data'] = dbus.Array(records, signature='a{sv}')
            if 'gateway' in spec:
                ip['gateway'] = spec['gateway']
            if 'dns' in spec:
                ip.pop('dns', None)
                import socket
                ip['dns'] = dbus.Array([dbus.UInt32(socket.htonl(int(ipaddress.IPv4Address(v)))) for v in spec['dns']], signature='u')
        if ap:
            data['ipv4']['never-default'] = dbus.Boolean(True)
            data['ipv6'] = {'method': 'disabled'}
        typed = dbus.Dictionary({s: dbus.Dictionary(v, signature='sv') for s, v in data.items()}, signature='sa{sv}')
        if matches:
            api.Update(typed)
        else:
            path = self.settings.AddConnection(typed)
        return path

    def wireless(self, interface):
        devices = [d for d in self.manager.GetDevices()
                   if self.prop(d, NM + '.Device', 'DeviceType') == 2
                   and self.prop(d, NM + '.Device', 'Managed')
                   and (not interface or self.prop(d, NM + '.Device', 'Interface') == interface)]
        require(len(devices) == 1, 'expected one managed Wi-Fi interface')
        return devices[0]

    def observe(self, device, name):
        state = self.prop(device, NM + '.Device', 'State')
        if state != 100:
            return 'busy' if 40 <= state <= 90 or state == 110 else 'down'
        mode = self.prop(device, NM + '.Device.Wireless', 'Mode')
        active = self.prop(device, NM + '.Device', 'ActiveConnection')
        if mode == 3 and self.prop(active, NM + '.Connection.Active', 'Id') == name:
            return 'ap'
        ip = self.prop(device, NM + '.Device', 'Ip4Config')
        if mode == 2 and ip != '/':
            for record in self.prop(ip, NM + '.IP4Config', 'AddressData'):
                address = ipaddress.ip_address(record['address'])
                if not (address.is_link_local or address.is_loopback or address.is_unspecified):
                    return 'sta'
        return 'down'


def watch():
    since = time.monotonic()
    while True:
        try:
            ap = config()['ap']
            if not ap.get('enabled', True):
                return
            nm = Manager()
            device = nm.wireless(ap.get('interface'))
            state = nm.observe(device, ap['name'])
            marker = Path('/run/nm-network-access/reset')
            if marker.is_file():
                since = max(since, float(marker.read_text()))
            if state in ('ap', 'sta'):
                since = time.monotonic()
            elif state == 'down' and time.monotonic() - since >= ap['fallback_after_seconds']:
                require(nm.prop(device, NM + '.Device.Wireless', 'WirelessCapabilities') & 64,
                        'device lacks AP capability')
                path = nm.sync(ap['name'], ap, True)
                if nm.observe(device, ap['name']) == 'down':
                    nm.manager.ActivateConnection(path, device, '/')
        except (ValueError, dbus.DBusException) as error:
            report(error)
        time.sleep(5)


def report(error):
    logging.error('%s', error.get_dbus_name() if isinstance(error, dbus.DBusException) else
                  'invalid YAML' if isinstance(error, yaml.YAMLError) else str(error))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['check', 'import', 'watch', 'reset'])
    args = parser.parse_args()
    cfg = config()
    if args.action == 'check':
        return
    if args.action == 'watch':
        return watch()
    nm = Manager()
    if args.action == 'reset':
        ap = cfg['ap']
        device = nm.wireless(ap.get('interface'))
        if nm.observe(device, ap['name']) == 'ap':
            marker = Path('/run/nm-network-access/reset')
            marker.parent.mkdir(mode=0o700, exist_ok=True)
            temp = marker.with_suffix('.new')
            temp.write_text(str(time.monotonic()))
            temp.replace(marker)
            nm.manager.DeactivateConnection(nm.prop(device, NM + '.Device', 'ActiveConnection'))
        return
    with open('/run/nm-network-access-import.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        failed = False
        for name, entry in cfg['connections'].items():
            if entry.get('enabled', True):
                try:
                    nm.sync(name, entry)
                except (ValueError, dbus.DBusException) as error:
                    logging.error('import failed for %s', name)
                    report(error)
                    failed = True
        sys.exit(int(failed))


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError, yaml.YAMLError, dbus.DBusException) as exc:
        report(exc)
        sys.exit(1)
