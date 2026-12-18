#!/usr/bin/env bash
# Refreshes one origin-server copy with its repo loader (`--local`), the same
# code the D1 loads used: GSA Per Diem and BLS OEWS from the files bundled in
# their packages (a no-op until the weekly data refresh lands on main),
# Acquisition.gov from the live site, 3 seconds between requests. The loader
# and its package come from origin/main of the checkout update.sh fetches
# every 5 minutes. Usage: copy-sync.sh gsa-perdiem|bls-oews|acquisition-gov
set -euo pipefail
slug=${1:?usage: copy-sync.sh <slug>}
case "$slug" in
  gsa-perdiem|bls-oews|acquisition-gov) ;;
  *) echo "unknown copy $slug" >&2; exit 2 ;;
esac
ROOT=${MCP_ORIGIN_ROOT:-/opt/mcp-origin}
REPO=$ROOT/repo
DATA=/var/lib/$slug-copy
DB=$DATA/db/$slug.sqlite
loader=scripts/load_${slug//-/_}.py
[[ -f $DB ]] || { echo "no copy at $DB; seed it first" >&2; exit 1; }

src=$DATA/src
rm -rf "$src.new" && mkdir -p "$src.new"
git -C "$REPO" archive origin/main "$loader" "deploy/$slug/schema.sql" "servers/$slug-mcp" | tar -x -C "$src.new"
rm -rf "$src" && mv "$src.new" "$src"

export UV_PROJECT_ENVIRONMENT=$DATA/venv
uv run -q --frozen --python 3.12 --project "$src/servers/$slug-mcp" \
  python "$src/$loader" --local "$DB" > "$DATA/last-refresh.json"
echo "refresh: $(cat "$DATA/last-refresh.json")"
