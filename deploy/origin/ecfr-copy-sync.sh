#!/usr/bin/env bash
# Keeps the origin server's eCFR copy fresh with scripts/load_ecfr.py, as the
# GitHub workflow does for D1: `refresh` hourly, `verify` daily (the timer
# passes the command). The loader and its parsing package come from the commit
# the ecfr container runs (see copy-src.sh). Usage:
#   ecfr-copy-sync.sh refresh|verify|audit [loader options]
#
# Every command writes the same ecfr.sqlite and stages the same $DATA/src and
# $DATA/venv, so they take turns on $DATA/.sync.lock, held from staging to the
# end: the hourly refresh skips (exit 0) while another command holds it;
# verify and audit wait for it.
set -euo pipefail
ROOT=${MCP_ORIGIN_ROOT:-/opt/mcp-origin}
REPO=$ROOT/repo
DATA=${ECFR_COPY_DIR:-/var/lib/ecfr-copy}
DB=$DATA/db/ecfr.sqlite
command=${1:-refresh}
shift || true
case "$command" in refresh|verify|audit) ;; *) echo "unknown command $command" >&2; exit 2 ;; esac
[[ -f $DB ]] || { echo "no copy at $DB; seed it first" >&2; exit 1; }

exec 9>>"$DATA/.sync.lock"
if [[ $command == refresh ]]; then
  flock -n 9 || { echo "refresh: skipped, another eCFR copy command (verify?) is running"; exit 0; }
else
  flock 9
fi

# shellcheck source=deploy/origin/copy-src.sh
. "$(dirname "$0")/copy-src.sh"
src=$DATA/src
COPY_SRC_REF=$(copy_src_ref "$ROOT" ecfr) stage_copy_src "$REPO" "$src" scripts/load_ecfr.py deploy/ecfr/schema.sql servers/ecfr-mcp

export UV_PROJECT_ENVIRONMENT=$DATA/venv
uv run -q --frozen --python 3.12 --project "$src/servers/ecfr-mcp" \
  python "$src/scripts/load_ecfr.py" "$command" --local "$DB" --json "$DATA/last-$command.json" "$@" >/dev/null
# Written only after a successful run; the origin copy check alarms when it ages.
touch "$DATA/last-ok-$command"
echo "$command: $(cat "$DATA/last-$command.json")"
