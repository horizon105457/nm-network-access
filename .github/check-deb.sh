#!/usr/bin/env bash
# Run from the source root against the same artifact on each native runner.
set -euo pipefail

version=$(dpkg-parsechangelog -S Version)
deb="dist/nm-network-access_${version}_all.deb"
(cd dist && sha256sum --check SHA256SUMS)
test "$(dpkg-deb -f "$deb" Package)" = nm-network-access
test "$(dpkg-deb -f "$deb" Version)" = "$version"
test "$(dpkg-deb -f "$deb" Architecture)" = all

# Exercise the extracted program without starting services on the runner.
root=$(mktemp -d)
dpkg-deb -R "$deb" "$root/package"
for service in nm-network-config nm-network-access; do
    test -f "$root/package/usr/lib/systemd/system/$service.service"
    grep -F 'deb-systemd-invoke' "$root/package/DEBIAN/postinst" | grep -Fq "$service.service"
done
test -x "$root/package/usr/sbin/nm-network-access"
cp "$root/package/usr/sbin/nm-network-access" "$root/network_access.py"
cp "$root/package/usr/lib/nm-network-access/defaults.yaml" "$root/defaults.yaml"
cp -r tests "$root/tests"
cd "$root"
/usr/bin/python3 -B -m unittest discover -s tests -v
