#!/usr/bin/env bash
# One-time (idempotent) rollout of the sync/updater audit fixes on the origin
# server, after the PR is merged to main. Run on the origin server as the
# account that owns /opt/mcp-origin (it uses sudo for /etc):
#
#   ssh origin-host
#   git -C /opt/mcp-origin/repo fetch -q origin
#   git -C /opt/mcp-origin/repo show origin/main:deploy/origin/apply-audit-fixes.sh > /tmp/apply-audit-fixes.sh
#   bash /tmp/apply-audit-fixes.sh            # or: bash /tmp/apply-audit-fixes.sh --check (verify only)
#
# What it does (every step checks first, so a second run changes nothing):
#  1. creates /var/lib/acquisition-gov-copy/pacing (shared Acquisition.gov pacer)
#  2. installs main's update.sh and install-units.sh, then runs update.sh once:
#     host scripts, systemd units (rendered for this host), compose (sam-history
#     24g/26g/16g reservation), and the USAspending copy image built from main with
#     its label (the copy restarts once, health-checked, rolled back on failure;
#     it waits while its sync runs)
#  3. installs the tunnel config (no restart: ingress is remote-managed)
#  4. retires sam-archive-memprot once compose's memory settings are live
#     (files moved to /var/backups/mcp-origin-audit, not deleted)
#  5. prints the verification checklist results
# shellcheck disable=SC2015  # "test && ok || bad": ok and bad only echo
set -euo pipefail
ROOT=${MCP_ORIGIN_ROOT:-/opt/mcp-origin}
REPO=$ROOT/repo
BACKUP=/var/backups/mcp-origin-audit
copies=(usaspending-copy)
check_only=0
[[ ${1:-} == --check ]] && check_only=1

me=$(id -un)
owner=$(stat -c %U "$ROOT")
[[ $me == "$owner" ]] || { echo "run this as $owner (the owner of $ROOT), not $me" >&2; exit 1; }
sudo -n true || { echo "needs passwordless sudo" >&2; exit 1; }

git -C "$REPO" fetch -q --tags --force origin
main=$(git -C "$REPO" rev-parse origin/main)
git -C "$REPO" cat-file -e "$main:deploy/origin/install-units.sh" \
  || { echo "origin/main ($main) does not have the audit fixes yet; merge the PR first" >&2; exit 1; }

if ((check_only == 0)); then
  echo "== 1. shared pacing folder for Acquisition.gov"
  install -d -m 0755 /var/lib/acquisition-gov-copy/pacing

  echo "== 2. update.sh, install-units.sh, then one update.sh run"
  for pair in "update.sh:$ROOT/update.sh" "install-units.sh:$ROOT/sync/install-units.sh"; do
    tmp=$(mktemp "$ROOT/.apply.XXXXXX")
    git -C "$REPO" show "$main:deploy/origin/${pair%%:*}" > "$tmp"
    if cmp -s "$tmp" "${pair#*:}"; then
      rm -f "$tmp"
    else
      [[ ${pair%%:*} == update.sh && -f $ROOT/update.sh ]] && cp -p "$ROOT/update.sh" "$ROOT/update.sh.prev"
      chmod 0755 "$tmp"
      mv -f "$tmp" "${pair#*:}"
      echo "installed ${pair#*:}"
    fi
  done
  # The timer may be running it right now: wait for that run, then run it under the same lock.
  rc=0
  flock "$ROOT/.update.lock" env MCP_ORIGIN_UPDATE_LOCKED=1 "$ROOT/update.sh" || rc=$?
  echo "update.sh exit $rc (0 = done, 3 = done but see the messages above)"
  ((rc == 0 || rc == 3)) || { echo "update.sh failed; fix that first (journal above), then rerun this script" >&2; exit 1; }

  echo "== 3. tunnel config"
  tmp=$(mktemp)
  git -C "$REPO" show "$main:deploy/origin/cloudflared-config.yml" > "$tmp"
  if sudo cmp -s "$tmp" /etc/cloudflared-mcp/config.yml; then
    echo "already installed"
  else
    sudo install -d -m 0755 "$BACKUP"
    sudo cp -p /etc/cloudflared-mcp/config.yml "$BACKUP/cloudflared-config.yml.$(date -u +%Y%m%dT%H%M%SZ)"
    sudo install -m 0644 -o root -g root "$tmp" /etc/cloudflared-mcp/config.yml
    echo "installed /etc/cloudflared-mcp/config.yml (used at cloudflared-mcp's next start; ingress stays remote-managed)"
  fi
  rm -f "$tmp"

  echo "== 4. retire sam-archive-memprot"
  reservation=$(docker inspect -f '{{.HostConfig.MemoryReservation}}' mcp-origin-sam-history-1 2>/dev/null || echo 0)
  if [[ $reservation == 17179869184 ]]; then
    if [[ -e /etc/systemd/system/sam-archive-memprot.timer || -e /usr/local/bin/sam-archive-memprot ]]; then
      sudo systemctl disable --now sam-archive-memprot.timer 2>/dev/null || true
      sudo install -d -m 0755 "$BACKUP"
      for f in /etc/systemd/system/sam-archive-memprot.service /etc/systemd/system/sam-archive-memprot.timer \
               /usr/local/bin/sam-archive-memprot; do
        if [[ -e $f ]]; then sudo mv "$f" "$BACKUP/"; fi
      done
      sudo systemctl daemon-reload
      sudo systemctl reset-failed sam-archive-memprot.service 2>/dev/null || true
      echo "sam-archive-memprot retired (files in $BACKUP)"
    else
      echo "already retired"
    fi
  else
    echo "sam-history does not run with mem_reservation 16g yet ($reservation); memprot left in place" >&2
  fi
fi

echo "== 5. verification"
fail=0
ok() { echo "ok   $*"; }
bad() { echo "FAIL $*"; fail=1; }

[[ $(cmp -s <(git -C "$REPO" show "$main:deploy/origin/update.sh") "$ROOT/update.sh" && echo y) == y ]] \
  && ok "update.sh is main's" || bad "update.sh differs from main's"
units_dir=$(mktemp -d)
while read -r path; do
  rel=${path#deploy/origin/}
  mkdir -p "$units_dir/$(dirname "$rel")"
  git -C "$REPO" show "$main:$path" > "$units_dir/$rel"
done < <(git -C "$REPO" ls-tree -r --name-only "$main" deploy/origin \
  | grep -E '^deploy/origin/([^/]+\.(service|timer)|[^/]+\.d/[^/]+\.conf)$')
out=$(bash "$ROOT/sync/install-units.sh" --dry-run "$units_dir" 2>&1 || true)
rm -rf "$units_dir"
[[ -z $out ]] && ok "every unit installed matches main" || bad "units differ from main: $(echo "$out" | grep -c '^would install') file(s)"
for t in acquisition-gov-raw-sync ecfr-copy-refresh ecfr-copy-verify \
         copy-refresh-acquisition-gov usaspending-copy-sync \
         sam-history-sync origin-copy-check mcp-origin-update; do
  systemctl is-enabled --quiet "$t.timer" && ok "$t.timer enabled" || bad "$t.timer not enabled"
done
grep -q 'flock -n 9' "$ROOT/sync/ecfr-copy-sync.sh" && ok "eCFR sync lock" || bad "ecfr-copy-sync.sh is old"
grep -q 'acquisition-gov-raw' "$ROOT/sync/copy-sync.sh" && ok "copy-sync.sh knows acquisition-gov-raw and re-parses" || bad "copy-sync.sh is old"
grep -q 'Sun \*-\*-\* 06:30:00 UTC' <<< "$(systemctl cat acquisition-gov-raw-sync.timer)" && ok "raw sync Sun 06:30 UTC" || bad "raw sync timer is old"
[[ -d /var/lib/acquisition-gov-copy/pacing ]] && ok "acquisition-gov pacing folder" || bad "no /var/lib/acquisition-gov-copy/pacing"
[[ $(systemctl show docker -P WantsMountsFor) == *"/mnt/fast"* ]] && ok "docker wants /mnt/fast" || bad "docker drop-in not loaded"
for s in usaspending ecfr acquisition-gov; do
  [[ -s $ROOT/release/$s ]] && ok "release stamp $s $(cut -c1-12 "$ROOT/release/$s")" || bad "no release stamp for $s"
done
for name in "${copies[@]}"; do
  tree=$(git -C "$REPO" rev-parse "$main:deploy/origin/$name")
  label=$(docker image inspect -f '{{index .Config.Labels "org.1102tools.release-sha"}}' "mcp-origin/$name:live" 2>/dev/null || true)
  health=$(docker inspect -f '{{.State.Health.Status}}' "mcp-origin-$name-1" 2>/dev/null || echo missing)
  if [[ $label == "$tree" ]]; then ok "$name:live built from main ($health)"; else bad "$name:live label '$label' != $tree ($health; deferred while usaspending-copy-sync runs?)"; fi
  tags=$(docker image ls --format '{{.Tag}}' "mcp-origin/$name" | sort | tr '\n' ' ')
  echo "     $name tags: $tags"
done
mem=$(docker inspect -f '{{.HostConfig.Memory}} {{.HostConfig.MemorySwap}} {{.HostConfig.MemoryReservation}}' mcp-origin-sam-history-1)
[[ $mem == "25769803776 27917287424 17179869184" ]] && ok "sam-history memory $mem" || bad "sam-history memory $mem"
cg=/sys/fs/cgroup/system.slice/docker-$(docker inspect -f '{{.Id}}' mcp-origin-sam-history-1).scope/memory.low
[[ $(cat "$cg" 2>/dev/null) == 17179869184 ]] && ok "sam-history memory.low 16G (from mem_reservation)" || bad "memory.low is $(cat "$cg" 2>/dev/null)"
[[ -n $(systemctl list-unit-files sam-archive-memprot.timer --no-legend 2>/dev/null) ]] && bad "sam-archive-memprot still installed" || ok "sam-archive-memprot retired"
sudo cmp -s <(git -C "$REPO" show "$main:deploy/origin/cloudflared-config.yml") /etc/cloudflared-mcp/config.yml \
  && ok "tunnel config matches main" || bad "tunnel config differs from main"
health=$(python3 -I "$ROOT/sync/copy-health.py" --dry-run 2>&1 || true)
[[ $health == "origin copies: all ok" ]] && ok "copy-health: all ok" || bad "copy-health: $(echo "$health" | tr '\n' ';')"
echo
((fail == 0)) && echo "all checks passed" || echo "some checks failed (see FAIL lines)"
exit "$fail"
