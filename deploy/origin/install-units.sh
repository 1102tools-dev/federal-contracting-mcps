#!/usr/bin/env bash
# Installs the origin server's systemd units from a folder of this repo's
# deploy/origin files (default: the folder this script is in) into
# /etc/systemd/system, and drop-ins from its <unit>.d/ subfolders.
#
# The repo's units say User=origin / Group=origin. This replaces them with the
# account that runs the origin server: the one named in /etc/mcp-origin/run-user,
# else the owner of $MCP_ORIGIN_ROOT (/opt/mcp-origin), so the same files work on
# any host. Only files whose rendered content differs are installed, after
# `systemd-analyze verify` accepts the whole rendered set (nothing is installed
# if it does not). Then one daemon-reload; new timers are enabled and started,
# changed timers restarted (that never stops a running sync). Changed services
# are not restarted: a oneshot sync picks up its new unit at its next start;
# long-running ones are listed as "restart needed".
# journald.conf.d/*.conf goes to /etc/systemd/journald.conf.d instead, and a
# change there restarts systemd-journald (that is when journald reads it).
# Idempotent; when nothing changed it exits without asking for root (it runs
# every minute from update.sh, and each sudo call writes journal lines).
# Usage: install-units.sh [--dry-run] [SRC_DIR]
set -euo pipefail
dry=0
if [[ ${1:-} == --dry-run ]]; then dry=1; shift; fi
SRC=${1:-$(cd "$(dirname "$0")" && pwd)}
ROOT=${MCP_ORIGIN_ROOT:-/opt/mcp-origin}
DEST=${SYSTEMD_UNIT_DIR:-/etc/systemd/system}
RUN_USER_FILE=${MCP_ORIGIN_RUN_USER_FILE:-/etc/mcp-origin/run-user}
JOURNALD_DEST=${JOURNALD_CONF_DIR:-/etc/systemd/journald.conf.d}

# dest_of REL: where a rendered file is installed.
dest_of() {
  case $1 in
    journald.conf.d/*) echo "$JOURNALD_DEST/${1#journald.conf.d/}" ;;
    *) echo "$DEST/$1" ;;
  esac
}

if [[ -r $RUN_USER_FILE ]]; then
  run_user=$(tr -d '[:space:]' < "$RUN_USER_FILE")
else
  run_user=$(stat -c %U "$ROOT")
fi
id "$run_user" >/dev/null 2>&1 || { echo "install-units: run user '$run_user' does not exist" >&2; exit 1; }
[[ $run_user != root ]] || { echo "install-units: refusing to run the syncs as root (owner of $ROOT)" >&2; exit 1; }
run_group=$(id -gn "$run_user")

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
shopt -s nullglob
changed=()
for f in "$SRC"/*.service "$SRC"/*.timer "$SRC"/*.d/*.conf; do
  rel=${f#"$SRC"/}
  mkdir -p "$work/$(dirname "$rel")"
  sed -e "s/^User=origin\$/User=$run_user/" -e "s/^Group=origin\$/Group=$run_group/" "$f" > "$work/$rel"
  cmp -s "$work/$rel" "$(dest_of "$rel")" 2>/dev/null || changed+=("$rel")
done
((${#changed[@]})) || exit 0

# Root only when something is to be installed: update.sh runs this every
# minute, and each sudo writes lines to the journal.
as_root=()
if ((EUID != 0)) && ((dry == 0)); then
  sudo -n true 2>/dev/null || { echo "install-units: needs root (sudo -n failed)" >&2; exit 1; }
  as_root=(sudo -n)
fi

# Verify the rendered units (drop-ins are checked through their unit at daemon-reload).
units=("$work"/*.service "$work"/*.timer)
if command -v systemd-analyze >/dev/null 2>&1 && ! out=$(systemd-analyze verify --man=no "${units[@]}" 2>&1); then
  echo "install-units: systemd-analyze verify rejected the units; nothing installed:" >&2
  echo "$out" >&2
  exit 1
fi

restart_needed=()
for rel in "${changed[@]}"; do
  name=$(basename "$rel")
  dest=$(dest_of "$rel")
  new=0
  [[ -e $dest ]] || new=1
  if ((dry)); then
    echo "would install $rel"
    diff -u "$dest" "$work/$rel" 2>/dev/null || true
    continue
  fi
  "${as_root[@]}" install -D -m 0644 "$work/$rel" "$dest"
  echo "installed $rel"
  case $rel in
    journald.conf.d/*) touch "$work/.journald" ;;
    *.d/*) restart_needed+=("${rel%%.d/*} (drop-in $name: next restart or boot)") ;;
    *.timer) [[ $new == 1 ]] && echo "$name" >> "$work/.enable" || echo "$name" >> "$work/.restart" ;;
    *@.service) ;;
    *.service)
      if [[ $(systemctl show -P Type "$name" 2>/dev/null) != oneshot ]] \
        || [[ $(systemctl show -P RemainAfterExit "$name" 2>/dev/null) == yes ]]; then
        systemctl is-active --quiet "$name" && restart_needed+=("$name")
      fi ;;
  esac
done
((dry)) && exit 0

"${as_root[@]}" systemctl daemon-reload
if [[ -e $work/.journald ]]; then
  "${as_root[@]}" systemctl restart systemd-journald
  echo "restarted systemd-journald"
fi
if [[ -s $work/.enable ]]; then
  mapfile -t timers < "$work/.enable"
  "${as_root[@]}" systemctl enable --now "${timers[@]}"
  echo "enabled ${timers[*]}"
fi
if [[ -s $work/.restart ]]; then
  while read -r t; do
    if systemctl is-enabled --quiet "$t"; then
      "${as_root[@]}" systemctl restart "$t"
      echo "restarted $t"
    fi
  done < "$work/.restart"
fi
for r in "${restart_needed[@]}"; do
  echo "restart needed (not done automatically): $r"
done
