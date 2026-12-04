# nm-network-access

Build one architecture-independent Debian package with `dpkg-buildpackage -us -uc -b`
on Debian/Ubuntu with the declared build dependencies. Install the resulting deb.
Use `sudo nm-network-access import` to provision ordinary Wi-Fi and Ethernet
connections, and `sudo systemctl enable --now nm-network-access.service` to
enable local hotspot recovery. Inspect service activity with journalctl.
Use `sudo nm-network-access reset` to leave the recovery AP.

The shipped development configuration joins a user-created Robot-Dev hotspot
(passphrase robot-hotspot-dev). After five minutes without usable client Wi-Fi,
the recovery service can open Robot-Recovery (passphrase robot-recovery-dev,
address 192.168.72.1/24). These credentials are public. Services use the
system NetworkManager D-Bus API and require a managed AP-capable Wi-Fi device.

The package reads /usr/lib/nm-network-access/defaults.yaml followed by
/etc/nm-network-access/conf.d/*.yaml in filename order. Install private fragments
as root with mode 0600. An image can install 50-image.yaml and administrators
can add 90-local.yaml. For example:

```yaml
ap:
  fallback_after_seconds: 120
  ssid: Lab-Robot-Recovery
connections:
  developer-hotspot:
    autoconnect_priority: -30
  lab-ethernet:
    type: ethernet
    ipv4: {method: auto}
```

Validate with `nm-network-access check`. Mapping keys merge except auth groups,
which are replaced. A change of IPv4 method resets inherited IPv4 settings.
Use enabled: false to skip a profile. Removing a declaration leaves installed
profiles intact. Ordinary import skips any existing name unless overwrite is true.
Overwrite requires exactly one compatible profile and preserves its UUID.
Import does not force a reconnect. Recovery synchronizes its dedicated AP at
activation time and keeps an established AP until explicit reset.
On systems with multiple managed Wi-Fi devices configure ap.interface.

A live first install attempts ordinary import when NetworkManager is available.
For offline images call import from an image-supplied oneshot unit ordered after
NetworkManager and before first-boot-complete.target, with ConditionFirstBoot=yes.
Ensure the image satisfies systemd first-boot machine-id semantics.
