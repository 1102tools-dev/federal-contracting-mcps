#!/usr/bin/env bash
# Keeps the origin server's eCFR copy fresh with scripts/load_ecfr.py, as the
# GitHub workflow does for D1: `refresh` hourly, `verify` daily (the timer
# passes the command). The loader and its parsing package come from origin/main
# of the repo checkout that update.sh fetches every 5 minutes. Usage:
#   ecfr-copy-sync.sh refresh|verify|audit [loader options]
set -euo pipefail
ROOT=${MCP_ORIGIN_ROOT:-/opt/mcp-origin}
REPO=$ROOT/repo
DATA=${ECFR_COPY_DIR:-/var/lib/ecfr-copy}
DB=$DATA/db/ecfr.sqlite
command=${1:-refresh}
shift || true
case "$command" in refresh|verify|audit) ;; *) echo "unknown command $command" >&2; exit 2 ;; esac
[[ -f $DB ]] || { echo "no copy at $DB; seed it first" >&2; exit 1; }

# shellcheck source=deploy/origin/copy-src.sh
. "$(dirname "$0")/copy-src.sh"
src=$DATA/src
stage_copy_src "$REPO" "$src" scripts/load_ecfr.py deploy/ecfr/schema.sql servers/ecfr-mcp

export UV_PROJECT_ENVIRONMENT=$DATA/venv
uv run -q --frozen --python 3.12 --project "$src/servers/ecfr-mcp" \
  python "$src/scripts/load_ecfr.py" "$command" --local "$DB" --json "$DATA/last-$command.json" "$@" >/dev/null
# Written only after a successful run; the origin copy check alarms when it ages.
touch "$DATA/last-ok-$command"
echo "$command: $(cat "$DATA/last-$command.json")"
