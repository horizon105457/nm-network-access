#!/usr/bin/env bash
set -euo pipefail

# Only the Ubuntu archive is needed. Hosted images also enable vendor feeds.
sources=/etc/apt/sources.list.d/ubuntu.sources
if [[ ! -s "$sources" ]]; then
    sources=/etc/apt/sources.list
fi
apt=(sudo apt-get -o "Dir::Etc::sourcelist=$sources" -o "Dir::Etc::sourceparts=-")
"${apt[@]}" update
"${apt[@]}" install -y --no-install-recommends python3-dbus python3-gi python3-yaml "$@"
