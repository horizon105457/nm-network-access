# nm-network-access

A Debian package for unattended NetworkManager hosts. Requires Python 3,
PyYAML, python3-dbus, python3-gi, NetworkManager and systemd. See
[debian/control](debian/control) for build and runtime dependencies.

## Build and install

Build from the repository root on Ubuntu with Debian packaging tools.
The package enables two systemd units and can start a temporary Wi-Fi
access point. Use a test machine or keep an independent console available.

```sh
sudo apt install build-essential debhelper python3-dbus python3-gi python3-yaml
dpkg-buildpackage -us -uc -b
sudo apt install ../nm-network-access_0.2.0_all.deb
```

The default configuration contains no site networks or shared passphrase.
For unattended image deployment, install the package and your private
override before the first boot. A live install can start both services
immediately. Inspect them with the following commands.

```sh
systemctl status nm-network-config.service nm-network-access.service
journalctl -u nm-network-config.service -u nm-network-access.service
```

## Configuration

The package supplies [defaults.yaml](defaults.yaml) under
`/usr/lib/nm-network-access/`. Put private overrides under
`/etc/nm-network-access/conf.d/` with owner root and mode 0600.
Files ending in .yaml merge in filename order. Mappings merge by key. Lists
and auth blocks replace earlier values. A typical 90-site.yaml looks like this.

```yaml
connections:
  office:
    type: wifi
    ssid: Example
    autoconnect: true
    autoconnect_priority: 100
    auth: {mode: wpa-psk, psk: "<replace-locally>"}
  wired:
    type: ethernet
    ipv4: {method: auto}
fallback:
  interval: 30
  threshold: 10
ap:
  ssid: Example-maintenance
  auth: {mode: wpa-psk, psk: "<unique-device-secret>"}
```

Replace the placeholders before use. Keep credentials outside the repository.
From a trusted local directory containing the private file, run

```sh
sudo install -Dm600 -o root -g root 90-site.yaml /etc/nm-network-access/conf.d/90-site.yaml
sudo nm-network-access check
sudo nm-network-access import
sudo systemctl restart nm-network-access.service
```

Choose unique profile names and reserve the maintenance SSID. Omit the AP
credentials to generate a per-device WPA identity at first use in
/var/lib/nm-network-access/recovery.yaml. Keep that state private. Use
ap.interface to select one of several managed Wi-Fi adapters. Disable
fallback.enabled to run only the profile synchronization.

## Operation

* nm-network-config.service runs on live install and every boot. Image
  installs without systemd defer this step to boot. The service replaces
  each declared same-type profile by name, keeping its UUID, then runs
  nmcli connection load on its private keyfile. Removing a declaration
  leaves the saved connection alone. NetworkManager owns selection and
  reconnects. An already active connection may require a reconnect.
* nm-network-access.service samples NetworkManager every 30 seconds.
  Activated Ethernet, Wi-Fi and an active maintenance AP clear the count.
  Unavailable NetworkManager or Wi-Fi clears it too. After ten unsuccessful
  samples, an idle radio can host a volatile AP. Pending NM operations
  finish first. There are no Internet probes or scans during AP operation.
* Run sudo nm-network-access check to validate, sudo nm-network-access import
  to reapply connections, and restart nm-network-access.service after changing
  fallback policy. sudo nm-network-access reset immediately requests a
  disconnect of the selected Wi-Fi station or AP, enables autoconnect and
  restarts the counter. This can end the session issuing the command.

## Upgrading and removing

Before upgrading from 0.1.x, replace `ap.fallback_after_seconds` with
`fallback.interval` and `fallback.threshold`. The defaults give ten checks
at 30-second intervals. Remove the per-connection `overwrite` flag.
A declared profile now replaces the settings of a unique matching name
and type on each boot. Remove declarations for user-managed profiles.
Review old development connections already saved in NetworkManager.

Use `sudo apt remove nm-network-access` to remove the services. Saved
connections, private site files and the generated device identity may
remain on the machine. Review those separately before reassignment.

## Development

Run /usr/bin/python3 -B -m unittest discover -s tests -v. Tests use synthetic
data without connecting to a live NetworkManager. The package uses the
standard Debian source layout. Never include site settings in source or tests.
Licensed under [MIT](LICENSE).

## Releases

Download the `_all.deb` and `SHA256SUMS` from
[GitHub Releases](https://github.com/horizon105457/nm-network-access/releases).
The same package supports amd64 and arm64. Run `sha256sum --check SHA256SUMS`
in the download directory before installing it.

[Debian package](.github/workflows/deb.yml) builds once and verifies the
same artifact on native Ubuntu 24.04 amd64 and arm64 runners. Each runner
checks the package metadata, both systemd hooks and the offline tests
against the extracted program. No services are started.

To publish, commit the new version in `debian/changelog` on main and push
a matching tag such as `v0.2.0`. Both architecture checks must pass before
the workflow creates the release. Main pushes and manual runs only build
and verify.

```sh
version=$(dpkg-parsechangelog -S Version)
git tag -a "v$version" -m "nm-network-access $version"
git push origin "refs/tags/v$version"
```
