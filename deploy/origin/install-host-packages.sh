#!/usr/bin/env bash
# Installs the apt packages listed in host-packages.txt that the origin server
# lacks. update.sh runs it whenever main changes. Idempotent: when every
# package is installed it only reads dpkg's database and never asks for root
# (each sudo call writes journal lines). A failed install exits non-zero, which
# update.sh reports as needing a look.
# Usage: install-host-packages.sh [LIST]   (default: host-packages.txt beside this script)
set -euo pipefail
LIST=${1:-$(cd "$(dirname "$0")" && pwd)/host-packages.txt}
[[ -r $LIST ]] || { echo "host packages: no list at $LIST" >&2; exit 1; }
command -v dpkg-query >/dev/null 2>&1 || { echo "host packages: dpkg-query not found; not a Debian/Ubuntu host" >&2; exit 1; }

missing=()
while read -r line; do
  pkg=${line%%#*}
  pkg=${pkg//[[:space:]]/}
  [[ -n $pkg ]] || continue
  status=$(dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null || true)
  [[ $status == "install ok installed" ]] || missing+=("$pkg")
done < "$LIST"
((${#missing[@]})) || exit 0

as_root=()
if ((EUID != 0)); then
  sudo -n true 2>/dev/null || { echo "host packages: missing ${missing[*]}; needs root (sudo -n failed)" >&2; exit 1; }
  as_root=(sudo -n)
fi
echo "host packages: installing ${missing[*]}"
"${as_root[@]}" env DEBIAN_FRONTEND=noninteractive apt-get update -q
"${as_root[@]}" env DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends "${missing[@]}"
