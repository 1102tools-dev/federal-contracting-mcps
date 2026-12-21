#!/usr/bin/env bash
# Keeps the origin server's eCFR copy fresh with scripts/load_ecfr.py, as the
# GitHub workflow does for D1: `refresh` hourly, `verify` daily (the timer
# passes the command). The loader and its parsing package come from the commit
# the ecfr container runs (see copy-src.sh). Usage:
#   ecfr-copy-sync.sh refresh|verify|audit|lists [loader options]
#
# After each successful refresh, `lists` updates the saved lists the server
# answers find_recent_changes and get_corrections from ($DATA/db/ecfr-lists.json,
# the container's /data/ecfr-lists.json): only what moved or is 20 hours old is
# fetched, so each list is re-read at least daily. A failed lists run is logged
# and leaves the refresh's result alone; the server sends both tools to eCFR
# live once a saved list is 26 hours old, and copy-health.py alarms when
# last-ok-lists is that old.
#
# Every command writes the same ecfr.sqlite and stages the same $DATA/src and
# $DATA/venv, so they take turns on $DATA/.sync.lock, held from staging to the
# end: the hourly refresh skips (exit 0, no last-ok-refresh stamp) while
# another command holds it; verify and audit wait for it. A skip is normal
# while verify runs (minutes) or audit (hours); copy-health.py alarms when
# last-ok-refresh is ECFR_REFRESH_MAX_AGE_HOURS old, so a refresh that keeps
# skipping or failing is not quiet.
#
# A loader run that fails (for refresh: a title that failed while the others
# were refreshed; for verify: a title whose whole-title XML did not download or
# parse) exits 1 and writes no last-ok stamp, so the unit fails and
# copy-health.py mails it. After refresh the saved lists are still updated.
set -euo pipefail
ROOT=${MCP_ORIGIN_ROOT:-/opt/mcp-origin}
REPO=$ROOT/repo
DATA=${ECFR_COPY_DIR:-/var/lib/ecfr-copy}
DB=$DATA/db/ecfr.sqlite
command=${1:-refresh}
shift || true
LISTS=$DATA/db/ecfr-lists.json
case "$command" in refresh|verify|audit|lists) ;; *) echo "unknown command $command" >&2; exit 2 ;; esac
[[ -f $DB ]] || { echo "no copy at $DB; seed it first" >&2; exit 1; }

exec 9>>"$DATA/.sync.lock"
if [[ $command == refresh ]]; then
  flock -n 9 || { echo "refresh: skipped, another eCFR copy command (verify or audit) holds $DATA/.sync.lock; no last-ok-refresh stamp this hour"; exit 0; }
else
  flock 9
fi

# shellcheck source=deploy/origin/copy-src.sh
. "$(dirname "$0")/copy-src.sh"
src=$DATA/src
COPY_SRC_REF=$(copy_src_ref "$ROOT" ecfr) stage_copy_src "$REPO" "$src" scripts/load_ecfr.py deploy/ecfr/schema.sql servers/ecfr-mcp

export UV_PROJECT_ENVIRONMENT=$DATA/venv
loader() {
  uv run -q --frozen --python 3.12 --project "$src/servers/ecfr-mcp" python "$src/scripts/load_ecfr.py" "$@" >/dev/null
}
save_lists() {
  # Checked by hand: under `||` below, set -e does not stop a failed loader.
  loader lists --out "$LISTS" --json "$DATA/last-lists.json" "$@" || return
  touch "$DATA/last-ok-lists"
  echo "lists: $(cat "$DATA/last-lists.json")"
}
if [[ $command == lists ]]; then
  save_lists "$@"
  exit 0
fi
rc=0
loader "$command" --local "$DB" --json "$DATA/last-$command.json" "$@" || rc=$?
if ((rc == 0)); then
  # Written only after a successful run; the origin copy check alarms when it ages.
  touch "$DATA/last-ok-$command"
  echo "$command: $(cat "$DATA/last-$command.json")"
else
  echo "$command: FAILED (exit $rc): $(cat "$DATA/last-$command.json" 2>/dev/null || echo 'no stats')" >&2
fi
if [[ $command == refresh ]]; then
  save_lists || echo "lists: failed (exit $?); find_recent_changes and get_corrections go to eCFR live once the saved lists are 26 hours old"
fi
exit "$rc"
