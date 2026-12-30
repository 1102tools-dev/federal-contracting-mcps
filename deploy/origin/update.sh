#!/usr/bin/env bash
# Builds and restarts an Origin MCP server when its Worker runs a newer commit
# of main (hosted-fast-deploy.yml) or a newer release tag covers it,
# and keeps the Origin's own files synced from origin/main. Runs every minute
# (mcp-origin-update.timer). Usage:
#   update.sh [slug ...]       (default: all three, sam-history, the copies and,
#                               once created here, grants-gov)
#
# - Servers: the same commit as the Cloudflare container, the newest `v*` or
#   `<slug>/v*` tag (what publish-pypi.yml releases). The Origin follows the
#   Worker: the image is built as soon as the tag appears, but the server
#   switches to it only once the service's public /health (the endpoint in
#   deploy/services.json) reports worker_release_sha = the tag's commit. Until
#   then the Worker runs the old release and the Origin keeps serving it
#   (deploy/shared/edge.ts accepts only its own release and the one before).
#   Merges to main deploy the Worker with no tag (hosted-fast-deploy.yml): when
#   the Worker's /health reports a commit of main newer than the newest tag,
#   the server builds and switches to that commit instead (it is already what
#   the Worker runs, so it switches as soon as it is built). The :prev
#   rollback and the health check below are the same either way.
#   A Worker that never deploys means the Origin never switches; after
#   MCP_ORIGIN_WORKER_WAIT_MINUTES (default 60) the run says so (exit 3).
#   Emergency override (switch without the Worker), from a shell:
#     MCP_ORIGIN_FORCE_SWITCH=<slug>[,<slug>...|all] /opt/mcp-origin/update.sh <slug>
#   Once switched, a server stays "unverified" ($ROOT/.applied-config/
#   unverified/<slug>) until its health check shows the commit: later runs
#   check it again and never accept it before. The image it replaced stays
#   tagged mcp-origin/<slug>:prev for a rollback. To roll back by hand, hold
#   the slug so this script leaves it alone, then start :prev:
#     touch $ROOT/hold/<slug>
#     docker tag mcp-origin/<slug>:prev mcp-origin/<slug>:live
#     docker compose -f $ROOT/compose.yaml up -d <slug>
#   (rm $ROOT/hold/<slug> to resume). Once a server is healthy on its release,
#   $ROOT/release/<slug> records that commit; the copy syncs stage their
#   loader from it (copy-src.sh), so loaders and schemas match the running server.
# - sam-entities: once created on the host (compose profile "entities"), rebuilt from
#   the tree of deploy/origin/sam-entities on main and restarted when that changes.
# - grants-gov: once created on the host (compose profile "grants-gov"), follows its
#   Worker like the servers above, but never a release tag (it has no package).
# - sam-history and usaspending-copy: built from the tree of deploy/origin/<dir>
#   on main, labelled with that tree hash. The copy keeps one :prev image; if it
#   does not get healthy it goes back to it (and that tree is not tried again).
#   Nothing about the USAspending copy changes (image, container or host
#   scripts) while any job that uses it runs: the sync, the compare, the
#   subawards and File C builds, the ref-* snapshots (usaspending_copy_busy).
#   The hosted GSA Per Diem, BLS OEWS, Federal Register, Regulations.gov and
#   GSA CALC+ servers (and the Federal Register copy) are retired: their
#   Workers answer without an Origin, so nothing here builds or starts them.
# - Config (compose, gateway, env defaults), the sync scripts in $ROOT/sync,
#   the USAspending copy's host scripts in $ROOT/usaspending-copy and
#   the apt packages in host-packages.txt (install-host-packages.sh: missing ones only),
#   the systemd units (install-units.sh: changed units only, daemon-reload,
#   never stops a running sync) come from main.
# - Only signed commits count as "main" here. A merge on GitHub changes nothing
#   on this host until the owner's key signs it (scripts/approve_origin.sh
#   pushes a signed tag object to refs/approvals/main). Fetches land in
#   refs/incoming/main; accept_main moves refs/remotes/origin/main, the only
#   ref everything below (and copy-src.sh) reads, and only to a commit that
#   a key in $SIGNERS signed and that descends from the one it has. Release
#   tags count only on commits of that signed history. The key itself is never
#   on this host or on GitHub.
# - Itself: a changed update.sh on main runs once as a trial and replaces this
#   file only if that run finishes; one that fails its trial 3 times (while
#   this version does the same work fine) is not tried again until main
#   changes it (see below).
#
# Exit 0 = all done; 3 = finished, but something needs a look (units not
# installed, a copy rolled back, a Worker that has not deployed a release);
# the unit counts 3 as success (SuccessExitStatus=3). Anything else = a server
# not healthy on its release, or stopped part-way.
#
# Stamps (for monitors such as copy-health.py):
#   $ROOT/.applied-config/last-ok-run  rewritten by every run that finishes
#       (exit 0 or 3): "<UTC time> exit=<0|3> main=<commit>". Its mtime going
#       stale (the timer fires every minute) means the updater is stuck or failing.
#   $ROOT/.applied-config/attention    what needs a look, one line each, while
#       runs exit 3; removed by a run that exits 0.
set -euo pipefail
ROOT=${MCP_ORIGIN_ROOT:-/opt/mcp-origin}
REPO=$ROOT/repo
STAMP_DIR=$ROOT/.applied-config
RELEASE_DIR=$ROOT/release
ORIGIN_ENV_FILE=${MCP_ORIGIN_ENV_FILE:-/etc/mcp-origin/origin.env}
HEALTH_URL=${MCP_ORIGIN_HEALTH_URL:-http://127.0.0.1:8790/health}
COPY_DATA=${MCP_ORIGIN_COPY_DATA:-/var/lib}
# Public keys allowed to approve main (ssh allowed_signers format; root-owned).
# Missing = nothing new is accepted. "none" turns the check off (tests only).
SIGNERS=${MCP_ORIGIN_SIGNERS:-/etc/mcp-origin/allowed_signers}
UNSIGNED_WAIT_MINUTES=${MCP_ORIGIN_UNSIGNED_WAIT_MINUTES:-60}
LABEL=org.1102tools.release-sha
# The copies update.sh builds and keeps running (compose profile "copy").
copies=(usaspending-copy)
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")
INSTALLED=$(cd "$ROOT" && pwd)/update.sh
all_slugs=(usaspending ecfr acquisition-gov)
slugs=("${all_slugs[@]}")
want_extra=1
if (($#)); then
  slugs=()
  want_extra=0
  for arg in "$@"; do
    case $arg in
      sam-history|usaspending-copy) want_extra=1 ;;
      *) slugs+=("$arg") ;;
    esac
  done
fi
WORKER_WAIT_MINUTES=${MCP_ORIGIN_WORKER_WAIT_MINUTES:-60}
FORCE_SWITCH=${MCP_ORIGIN_FORCE_SWITCH:-}
# A stalled transfer fails instead of hanging the run (the unit's
# TimeoutStartSec is the last resort): below 1 KB/s for 60 s aborts.
export GIT_HTTP_LOW_SPEED_LIMIT=${GIT_HTTP_LOW_SPEED_LIMIT:-1000}
export GIT_HTTP_LOW_SPEED_TIME=${GIT_HTTP_LOW_SPEED_TIME:-60}
attention=()
needs_look() { attention+=("$*"); }
mkdir -p "$STAMP_DIR" "$STAMP_DIR/unverified" "$STAMP_DIR/worker-wait"

file_hash() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    shasum -a 256 "$1" | awk '{print $1}'
  fi
}

# One run at a time (a manual run and the timer).
if [[ -z ${MCP_ORIGIN_UPDATE_LOCKED:-} ]]; then
  exec 8>>"$ROOT/.update.lock"
  if command -v flock >/dev/null 2>&1; then
    flock -n 8 || { echo "update.sh: another run is in progress"; exit 0; }
  fi
  export MCP_ORIGIN_UPDATE_LOCKED=1
fi

# --prune-tags: a deleted or re-pointed tag is never released from a stale copy.
fetch_main() { git -C "$REPO" fetch -q --prune --prune-tags --tags --force origin; }
# Never into refs/remotes/origin: a plain "git fetch" must not move it either.
want_refspecs=$'+refs/heads/main:refs/incoming/main\n+refs/approvals/*:refs/approvals/*'
if [[ $(git -C "$REPO" config --get-all remote.origin.fetch || true) != "$want_refspecs" ]]; then
  git -C "$REPO" config --replace-all remote.origin.fetch '+refs/heads/main:refs/incoming/main'
  git -C "$REPO" config --add remote.origin.fetch '+refs/approvals/*:refs/approvals/*'
fi
fetch_main || { sleep 5; fetch_main; }

# BEGIN accept_main
# approved_commit: the commit named by refs/approvals/main, if a key in $SIGNERS
# signed it as "origin-main". Prints nothing otherwise.
approved_commit() {
  local out
  [[ $(git -C "$REPO" cat-file -t refs/approvals/main 2>/dev/null) == tag ]] || return 0
  out=$(git -C "$REPO" cat-file tag refs/approvals/main | sed -n 3p)
  [[ $out == 'tag origin-main' ]] || return 0
  # gpg.program/x509: only ssh keys listed in $SIGNERS can count.
  out=$(git -C "$REPO" -c gpg.format=ssh -c gpg.ssh.allowedSignersFile="$SIGNERS" -c gpg.ssh.program=ssh-keygen \
    -c gpg.program=false -c gpg.x509.program=false verify-tag refs/approvals/main 2>&1) || return 0
  grep -q '^Good "git" signature for origin-approver with ' <<< "$out" || return 0
  git -C "$REPO" rev-parse 'refs/approvals/main^{commit}' 2>/dev/null || true
}

accept_main() {
  local incoming current approved first_at now since=$STAMP_DIR/unsigned-since
  incoming=$(git -C "$REPO" rev-parse -q --verify refs/incoming/main || true)
  current=$(git -C "$REPO" rev-parse -q --verify refs/remotes/origin/main || true)
  if [[ $SIGNERS == none ]]; then
    [[ -z $incoming ]] || git -C "$REPO" update-ref refs/remotes/origin/main "$incoming"
    return 0
  fi
  approved=""
  [[ ! -s $SIGNERS ]] || approved=$(approved_commit)
  # Forward only: an old approval put back cannot take this host backwards.
  if [[ -n $approved && $approved != "$current" ]] \
    && { [[ -z $current ]] || git -C "$REPO" merge-base --is-ancestor "$current" "$approved"; }; then
    git -C "$REPO" update-ref refs/remotes/origin/main "$approved"
    echo "main: accepted signed commit ${approved:0:7} (was ${current:0:7})"
    current=$approved
  fi
  if [[ ! -s $SIGNERS ]]; then
    needs_look "main: no approval key at $SIGNERS; nothing new is installed"
  fi
  # Badge-only commits (test-count-badges.yml) are nothing to install.
  if [[ -z $incoming || $incoming == "$current" ]] \
    || { [[ -n $current ]] && git -C "$REPO" diff-tree -r --quiet "$current" "$incoming" -- . ':(exclude)badges'; }; then
    rm -f "$since"
    return 0
  fi
  now=$(date +%s)
  first_at=$(cat "$since" 2>/dev/null || true)
  [[ $first_at =~ ^[0-9]+$ ]] || { first_at=$now; echo "$now" > "$since"; }
  if (((now - first_at) / 60 >= UNSIGNED_WAIT_MINUTES)); then
    needs_look "main: GitHub has changes that are not signed; not installed (if they are yours, run scripts/approve_origin.sh)"
  else
    echo "main: ${incoming:0:7} is not signed yet; staying on ${current:0:7}"
  fi
}
# END accept_main
accept_main
new_main=$(git -C "$REPO" rev-parse origin/main 2>/dev/null || true)

# Self-update, before anything else. main's version first runs once as a trial
# (from .update.sh.next, doing this run's work); only if that run finishes
# (exit 0 or 3) does it replace this file, keeping the old one as update.sh.prev.
# A version whose trial fails 3 times, or that does not parse, is not tried
# again until main changes it; this version then keeps doing the work.
if [[ -n $new_main && $SELF == "$INSTALLED" && -z ${MCP_ORIGIN_UPDATE_TRIAL:-} ]] \
  && git -C "$REPO" cat-file -e "$new_main:deploy/origin/update.sh" 2>/dev/null; then
  next=$ROOT/.update.sh.next
  git -C "$REPO" show "$new_main:deploy/origin/update.sh" > "$next.tmp"
  new_hash=$(file_hash "$next.tmp")
  if cmp -s "$next.tmp" "$SELF" || [[ $new_hash == "$(cat "$STAMP_DIR/update.sh.rejected" 2>/dev/null || true)" ]]; then
    rm -f "$next.tmp"
  elif ! bash -n "$next.tmp" 2>/dev/null; then
    echo "update.sh: main's update.sh ($new_main) does not parse; keeping this one" >&2
    echo "$new_hash" > "$STAMP_DIR/update.sh.rejected"
    rm -f "$next.tmp"
  else
    chmod 0755 "$next.tmp"
    mv -f "$next.tmp" "$next"
    echo "update.sh: trying main's update.sh ($new_main)"
    rc=0
    MCP_ORIGIN_UPDATE_TRIAL=1 bash "$next" "$@" || rc=$?
    if ((rc == 0 || rc == 3)); then
      cp -p "$SELF" "$ROOT/update.sh.prev"
      mv -f "$next" "$SELF"
      rm -f "$STAMP_DIR/update.sh.fails"
      echo "update.sh: updated itself from $new_main (previous version: update.sh.prev)"
    else
      # main's script, or something else (a server not healthy on its release,
      # GitHub, Docker)? This version does the same work; only if it finishes
      # does the failure count against main's.
      echo "update.sh: main's update.sh failed its trial run (exit $rc); running this version" >&2
      base_rc=0
      MCP_ORIGIN_UPDATE_TRIAL=1 bash "$SELF" "$@" || base_rc=$?
      if ((base_rc == 0 || base_rc == 3)); then
        fails=$(( $(cat "$STAMP_DIR/update.sh.fails" 2>/dev/null || echo 0) + 1 ))
        echo "$fails" > "$STAMP_DIR/update.sh.fails"
        echo "update.sh: this version finished, so the failure counts against main's ($fails of 3)" >&2
        if ((fails >= 3)); then
          echo "$new_hash" > "$STAMP_DIR/update.sh.rejected"
          rm -f "$next" "$STAMP_DIR/update.sh.fails"
          echo "update.sh: keeping this version until main changes update.sh again" >&2
        fi
      else
        echo "update.sh: this version fails too (exit $base_rc); not counted against main's" >&2
        rc=$base_rc
      fi
    fi
    exit "$rc"
  fi
  if [[ -f $STAMP_DIR/update.sh.rejected && $(cat "$STAMP_DIR/update.sh.rejected") == "$new_hash" ]]; then
    needs_look "main's update.sh ($new_main) failed its trial runs; this host runs its older update.sh"
  fi
fi

release_tag() {
  git -C "$REPO" for-each-ref --sort=-creatordate --count=1 ${new_main:+--merged="$new_main"} \
    --format='%(refname:short)' 'refs/tags/v*' "refs/tags/$1/"
}

# The public /health URL of a service's Worker, from deploy/services.json on main.
worker_health_url() {
  git -C "$REPO" show "$new_main:deploy/services.json" 2>/dev/null | python3 -c '
import json, sys
endpoint = json.load(sys.stdin).get(sys.argv[1], {}).get("endpoint", "")
if endpoint.endswith("/mcp"):
    print(endpoint[:-len("/mcp")] + "/health")
' "$1" 2>/dev/null || true
}

# The release the service's Worker runs (its /health worker_release_sha), or "".
worker_release() {
  local url
  url=$(worker_health_url "$1")
  [[ -n $url ]] || return 0
  curl -fsS -m 10 -H 'Cache-Control: no-cache' "$url" 2>/dev/null \
    | grep -o '"worker_release_sha" *: *"[0-9a-f]\{40\}"' | grep -o '[0-9a-f]\{40\}' | head -1 || true
}

# release_target SLUG: "LABEL SHA" of the commit this server should run. That
# is the Worker's own release (its /health worker_release_sha) when it is a
# commit of main newer than the newest release tag: hosted-fast-deploy.yml
# deploys the Worker from every merge to main, with no tag. Otherwise it is the
# newest `v*` or `<slug>/v*` tag, as before (built early, switched once the
# Worker runs it). Prints nothing if there is neither.
release_target() {
  local tag="" sha="" seen
  # grants-gov is hosted only: `v*` tags release packages and never its Worker.
  [[ $1 == grants-gov ]] || tag=$(release_tag "$1")
  if [[ -n $tag ]]; then sha=$(git -C "$REPO" rev-parse "$tag^{commit}"); fi
  seen=$(worker_release "$1")
  if [[ -n $seen && $seen != "$sha" && -n $new_main ]] \
    && git -C "$REPO" merge-base --is-ancestor "$seen" "$new_main" 2>/dev/null \
    && { [[ -z $sha ]] || git -C "$REPO" merge-base --is-ancestor "$sha" "$seen" 2>/dev/null; }; then
    echo "main@${seen:0:7} $seen"
  elif [[ -n $tag ]]; then
    echo "$tag $sha"
  fi
}

# The checkout is a blob-less partial clone, and the copy syncs (copy-src.sh)
# read main and the release commits from it under ProtectSystem=strict, so
# they cannot fetch a blob it lacks; git archive wants blobs outside the paths
# it is given, too. Fetch every blob those commits lack now, in one request
# (each commit is checked once; fetched blobs stay).
mkdir -p "$STAMP_DIR/blobs"
need_commits=()
for c in "$new_main" $(for s in "${all_slugs[@]}"; do
    release_target "$s" | awk '{print $2}'
  done | sort -u); do
  if [[ -n $c && ! -e $STAMP_DIR/blobs/$c ]]; then need_commits+=("$c"); fi
done
if ((${#need_commits[@]})); then
  missing=$(for c in "${need_commits[@]}"; do
      git -C "$REPO" ls-tree -r --format='%(objecttype) %(objectname)' "$c"
    done | awk '$1 == "blob" {print $2}' | sort -u \
    | GIT_NO_LAZY_FETCH=1 git -C "$REPO" cat-file --batch-check | awk '$2 == "missing" {print $1}')
  if [[ -n $missing ]]; then
    printf '%s\n' "$missing" | git -C "$REPO" -c fetch.negotiationAlgorithm=noop fetch -q --no-tags \
      --no-write-fetch-head --recurse-submodules=no --filter=blob:none --stdin origin
    echo "main: fetched $(printf '%s\n' "$missing" | wc -l | tr -d ' ') blobs for the copy syncs"
  fi
  for c in "${need_commits[@]}"; do : > "$STAMP_DIR/blobs/$c"; done
fi

# sync_file REPO_PATH DEST: put main's file at DEST if it differs (atomic
# rename, so a script already running keeps its old copy). Returns 0 if changed.
sync_file() {
  local repo_path=$1 dest=$2 tmp
  git -C "$REPO" cat-file -e "$new_main:$repo_path" 2>/dev/null || return 1
  mkdir -p "$(dirname "$dest")"
  tmp=$(mktemp "$(dirname "$dest")/.$(basename "$dest").XXXXXX")
  git -C "$REPO" show "$new_main:$repo_path" > "$tmp"
  if cmp -s "$tmp" "$dest" 2>/dev/null; then
    rm -f "$tmp"
    return 1
  fi
  chmod 0644 "$tmp"
  mv -f "$tmp" "$dest"
  echo "synced $repo_path -> $dest ($new_main)"
}

# BEGIN usaspending_copy_busy
# The jobs that ask the USAspending copy or run its host scripts: restarting the
# copy under the compare turned its questions into errors (2026-12-20: 11), and
# the subawards, File C and ref-* jobs read the same folder. Prints the first
# one running; false when none is.
usaspending_copy_busy() {
  local unit
  while read -r unit _; do
    [[ -n $unit ]] || continue
    echo "$unit"
    return 0
  done < <(systemctl list-units --no-legend --plain --no-pager \
    --state=active,activating,deactivating,reloading \
    'usaspending-copy-*.service' 'usaspending-ref-*.service' 2>/dev/null || true)
  return 1
}
# END usaspending_copy_busy

# Always compare origin/main config files against disk AND against the
# applied-config stamp so a mid-run compose failure self-heals on the next run.
config_changed=0
gateway_changed=0
# The .env files before compose.yaml, which requires them.
config_files=(gateway.conf.template usaspending.env compose.yaml)
if [[ -n $new_main ]]; then
  for f in "${config_files[@]}"; do
    sync_file "deploy/origin/$f" "$ROOT/$f" || true
    if [[ -f "$ROOT/$f" ]]; then
      current_hash=$(file_hash "$ROOT/$f")
      applied_hash=$(cat "$STAMP_DIR/$f.sha256" 2>/dev/null || true)
      if [[ $current_hash != "$applied_hash" ]]; then
        config_changed=1
        [[ $f == "gateway.conf.template" ]] && gateway_changed=1
      fi
    fi
  done
fi

force_switch() {
  [[ -n $FORCE_SWITCH ]] || return 1
  [[ $FORCE_SWITCH == all || ",$FORCE_SWITCH," == *",$1,"* ]]
}

# worker_ready SLUG SHA TAG LIVE: true once the Worker runs SHA (or on
# MCP_ORIGIN_FORCE_SWITCH). Otherwise says what it waits for; past
# WORKER_WAIT_MINUTES since the tag was first seen, that needs a look.
worker_ready() {
  local slug=$1 sha=$2 tag=$3 live=$4 seen wait_file first_sha first_at now waited
  wait_file=$STAMP_DIR/worker-wait/$slug
  if force_switch "$slug"; then
    echo "$slug: switching to $tag ($sha) without waiting for the Worker (MCP_ORIGIN_FORCE_SWITCH)"
    rm -f "$wait_file"
    return 0
  fi
  seen=$(worker_release "$slug")
  if [[ $seen == "$sha" ]]; then
    echo "$slug: the Worker runs $tag ($sha); switching from ${live:0:7}"
    rm -f "$wait_file"
    return 0
  fi
  now=$(date +%s)
  { read -r first_sha first_at < "$wait_file"; } 2>/dev/null || true
  if [[ ${first_sha:-} != "$sha" || ! ${first_at:-} =~ ^[0-9]+$ ]]; then
    first_at=$now
    echo "$sha $first_at" > "$wait_file"
  fi
  waited=$(( (now - first_at) / 60 ))
  if ((waited >= WORKER_WAIT_MINUTES)); then
    echo "$slug: $tag ($sha) is built, but the Worker still runs ${seen:-an unknown release} after $waited minutes;" \
      "staying on ${live:0:7}. Deploy the Worker, or switch anyway with MCP_ORIGIN_FORCE_SWITCH=$slug" >&2
    needs_look "$slug: the Worker has not deployed $tag ($sha) after $waited minutes; the Origin stays on $live"
  else
    echo "$slug: $tag ($sha) is built; waiting for its Worker (now on ${seen:-unknown}), $waited of $WORKER_WAIT_MINUTES min"
  fi
  return 1
}

# Grants.gov's server is outside the default compose profile: a run of everything includes it only
# once it has been created on this host (docker compose --profile grants-gov up -d --no-deps grants-gov).
gg_cid=$(docker compose -f "$ROOT/compose.yaml" --profile grants-gov ps -a -q grants-gov 2>/dev/null || true)
if [[ -n $gg_cid ]] && ((! $#)); then slugs+=(grants-gov); fi

deploy_list=()
verify_list=()
release_ok=()
for slug in ${slugs[@]+"${slugs[@]}"}; do
  if [[ -e $ROOT/hold/$slug ]]; then
    echo "$slug: held ($ROOT/hold/$slug exists); not changed"
    continue
  fi
  tag="" sha=""
  read -r tag sha < <(release_target "$slug") || true
  if [[ -z $sha ]]; then
    echo "$slug: no release tag and no Worker release on main; not changed"
    continue
  fi
  live_sha=$(docker image inspect -f "{{index .Config.Labels \"$LABEL\"}}" "mcp-origin/$slug:live" 2>/dev/null || true)
  profile=()
  [[ $slug != grants-gov ]] || profile=(--profile grants-gov)
  cid=$(docker compose -f "$ROOT/compose.yaml" ${profile[@]+"${profile[@]}"} ps -q "$slug" 2>/dev/null || true)
  running_sha=""
  running_state=""
  if [[ -n $cid ]]; then
    running_sha=$(docker inspect -f "{{index .Config.Labels \"$LABEL\"}}" "$cid" 2>/dev/null || true)
    running_state=$(docker inspect -f "{{.State.Status}}" "$cid" 2>/dev/null || true)
  fi
  if [[ $live_sha == "$sha" && $running_sha == "$sha" && $running_state == "running" ]]; then
    rm -f "$STAMP_DIR/worker-wait/$slug"
    # Switched before but its health check failed: check again, never accept unchecked.
    if [[ $(cat "$STAMP_DIR/unverified/$slug" 2>/dev/null || true) == "$sha" ]]; then
      verify_list+=("$slug:$sha")
    else
      release_ok+=("$slug:$sha")
    fi
    continue
  fi

  # Built as soon as the tag appears, so the switch is quick once the Worker deploys.
  built_sha=$(docker image inspect -f "{{index .Config.Labels \"$LABEL\"}}" "mcp-origin/$slug:$sha" 2>/dev/null || true)
  if [[ $built_sha != "$sha" ]]; then
    echo "$slug: building $tag ($sha)"
    src=$ROOT/src/$slug
    rm -rf "$src" && mkdir -p "$src"
    git -C "$REPO" archive "$sha" | tar -x -C "$src"
    docker build -q --build-arg RELEASE_SHA="$sha" --label "$LABEL=$sha" \
      -f "$src/deploy/$slug/Dockerfile" -t "mcp-origin/$slug:$sha" "$src" >/dev/null
  fi
  # The Origin follows the Worker: a server on another release switches only
  # once the Worker runs this one. (No :live yet = a new host: nothing to break.)
  if [[ -n $live_sha && $live_sha != "$sha" ]] && ! worker_ready "$slug" "$sha" "$tag" "$live_sha"; then
    # Not switching; bring the release it has back up if its container is not running it.
    if [[ $running_sha != "$live_sha" || $running_state != "running" ]]; then
      echo "$slug: not running its current release ${live_sha:0:7}; starting it"
      echo "$live_sha" > "$STAMP_DIR/unverified/$slug"
      deploy_list+=("$slug:$live_sha")
    fi
    continue
  fi
  if [[ -n $live_sha && $live_sha != "$sha" ]]; then
    docker tag "mcp-origin/$slug:live" "mcp-origin/$slug:prev"
  fi
  docker tag "mcp-origin/$slug:$sha" "mcp-origin/$slug:live"
  echo "$sha" > "$STAMP_DIR/unverified/$slug"
  deploy_list+=("$slug:$sha")
done

# Scripts the host runs, from main.
if [[ -n $new_main ]]; then
  for pair in \
    "scripts/sync_sam_history_local.py:sync_sam_history_local.py" \
    "scripts/load_sam_opportunities.py:load_sam_opportunities.py" \
    "deploy/sam-gov/history-schema.sql:history-schema.sql" \
    "deploy/origin/copy-src.sh:copy-src.sh" \
    "deploy/origin/ecfr-copy-sync.sh:ecfr-copy-sync.sh" \
    "deploy/origin/copy-sync.sh:copy-sync.sh" \
    "deploy/origin/alert_email.py:alert_email.py" \
    "deploy/origin/copy-health.py:copy-health.py" \
    "deploy/origin/ram-pin.py:ram-pin.py" \
    "deploy/origin/sam-notices-copy.py:sam-notices-copy.py" \
    "deploy/origin/sam-copy-match.py:sam-copy-match.py" \
    "deploy/origin/attachment_reader.py:attachment_reader.py" \
    "deploy/origin/sam_attachments_index.py:sam_attachments_index.py" \
    "deploy/origin/sam-attachments/sync.py:sam-attachments-sync.py" \
    "deploy/origin/sam-entities/sync.py:sam-entities-sync.py" \
    "scripts/load_sam_public.py:load_sam_public.py" \
    "scripts/sam_entity_extract.py:sam_entity_extract.py" \
    "scripts/sam_exclusion_extract.py:sam_exclusion_extract.py" \
    "scripts/sam_entity_api.py:sam_entity_api.py" \
    "scripts/sync_sam_name_index.py:sync_sam_name_index.py" \
    "scripts/load_grants_gov.py:load_grants_gov.py" \
    "deploy/origin/grants-gov-attachments/sync.py:grants-gov-attachments-sync.py" \
    "deploy/origin/install-units.sh:install-units.sh" \
    "deploy/origin/install-host-packages.sh:install-host-packages.sh" \
    "deploy/origin/host-packages.txt:host-packages.txt"; do
    sync_file "${pair%%:*}" "$ROOT/sync/${pair#*:}" || true
  done
  # The copies' host scripts (loaders, sync, builders). Python reads a file at
  # start and the rename leaves a running one its old file, but the USAspending
  # sync runs builders from this folder later on, so wait while it runs.
  for dir in "${copies[@]}"; do
    [[ -d $ROOT/$dir ]] || continue
    if [[ $dir == usaspending-copy ]] && busy=$(usaspending_copy_busy); then
      echo "$dir: $busy running; its scripts later"
      continue
    fi
    while read -r name; do
      [[ $name == README.md ]] && continue
      sync_file "deploy/origin/$dir/$name" "$ROOT/$dir/$name" || true
    done < <(git -C "$REPO" ls-tree --format='%(objecttype) %(path)' "$new_main:deploy/origin/$dir" 2>/dev/null \
      | awk '$1 == "blob" {print $2}')
  done
fi

# systemd units and drop-ins, rendered for this host by install-units.sh.
if [[ -n $new_main && ${MCP_ORIGIN_UNITS:-1} == 1 && -f $ROOT/sync/install-units.sh ]]; then
  units_dir=$(mktemp -d)
  while read -r path; do
    rel=${path#deploy/origin/}
    mkdir -p "$units_dir/$(dirname "$rel")"
    git -C "$REPO" show "$new_main:$path" > "$units_dir/$rel"
  done < <(git -C "$REPO" ls-tree -r --name-only "$new_main" deploy/origin \
    | grep -E '^deploy/origin/([^/]+\.(service|timer)|[^/]+\.d/[^/]+\.conf)$' || true)
  if ! bash "$ROOT/sync/install-units.sh" "$units_dir"; then
    echo "units: not installed (see above)" >&2
    needs_look "units: install-units.sh failed; systemd units not installed"
  fi
  rm -rf "$units_dir"
fi

# apt packages the host jobs need (host-packages.txt), so a rebuilt host gets
# them back; only reads dpkg's database when nothing is missing.
if [[ -n $new_main && ${MCP_ORIGIN_HOST_PACKAGES:-1} == 1 && -f $ROOT/sync/install-host-packages.sh ]]; then
  if ! bash "$ROOT/sync/install-host-packages.sh" "$ROOT/sync/host-packages.txt"; then
    echo "host packages: not installed (see above)" >&2
    needs_look "host packages: install-host-packages.sh failed; see host-packages.txt"
  fi
fi

# build_tree_image NAME: builds mcp-origin/NAME:<tree of deploy/origin/NAME on main> if missing.
build_tree_image() {
  local name=$1 tree src
  tree=$(git -C "$REPO" rev-parse "$new_main:deploy/origin/$name")
  if [[ $(docker image inspect -f "{{index .Config.Labels \"$LABEL\"}}" "mcp-origin/$name:$tree" 2>/dev/null || true) != "$tree" ]]; then
    echo "$name: building $tree"
    src=$ROOT/src/$name
    rm -rf "$src" && mkdir -p "$src"
    git -C "$REPO" archive "$new_main" "deploy/origin/$name" | tar -x --strip-components=3 -C "$src"
    docker build -q --build-arg RELEASE_SHA="$tree" --label "$LABEL=$tree" \
      -f "$src/Dockerfile" -t "mcp-origin/$name:$tree" "$src" >/dev/null
  fi
}

copy_cid() {
  docker compose -f "$ROOT/compose.yaml" --profile copy ps -a -q "$1" 2>/dev/null || true
}

copy_deploy=()
copy_recreate=()
if ((want_extra)) && [[ -n $new_main ]]; then
  sam_history_tree=$(git -C "$REPO" rev-parse "$new_main:deploy/origin/sam-history" 2>/dev/null || true)
  if [[ -n $sam_history_tree ]]; then
    sh_live=$(docker image inspect -f "{{index .Config.Labels \"$LABEL\"}}" "mcp-origin/sam-history:live" 2>/dev/null || true)
    sh_cid=$(docker compose -f "$ROOT/compose.yaml" ps -q sam-history 2>/dev/null || true)
    sh_run_sha=""
    sh_run_state=""
    if [[ -n $sh_cid ]]; then
      sh_run_sha=$(docker inspect -f "{{index .Config.Labels \"$LABEL\"}}" "$sh_cid" 2>/dev/null || true)
      sh_run_state=$(docker inspect -f "{{.State.Status}}" "$sh_cid" 2>/dev/null || true)
    fi
    if [[ $sh_live != "$sam_history_tree" || $sh_run_sha != "$sam_history_tree" || $sh_run_state != "running" ]]; then
      build_tree_image sam-history
      docker tag "mcp-origin/sam-history:$sam_history_tree" "mcp-origin/sam-history:live"
      deploy_list+=("sam-history:$sam_history_tree")
    fi
  fi

  # The SAM.gov entity copy's query server (compose profile "entities"): kept on main's
  # deploy/origin/sam-entities tree once it has been created on this host
  # (docker compose --profile entities up -d sam-entities); a host without it is left alone.
  se_cid=$(docker compose -f "$ROOT/compose.yaml" --profile entities ps -a -q sam-entities 2>/dev/null || true)
  se_tree=$(git -C "$REPO" rev-parse "$new_main:deploy/origin/sam-entities" 2>/dev/null || true)
  if [[ -n $se_cid && -n $se_tree ]]; then
    se_run=$(docker inspect -f "{{index .Config.Labels \"$LABEL\"}}" "$se_cid" 2>/dev/null || true)
    if [[ $se_run != "$se_tree" ]]; then
      build_tree_image sam-entities
      # The image it ran stays tagged :prev; older ones go once the new one has started.
      se_live=$(docker image inspect -f "{{index .Config.Labels \"$LABEL\"}}" "mcp-origin/sam-entities:live" 2>/dev/null || true)
      if [[ -n $se_live && $se_live != "$se_tree" ]]; then
        docker tag "mcp-origin/sam-entities:live" "mcp-origin/sam-entities:prev"
      fi
      docker tag "mcp-origin/sam-entities:$se_tree" "mcp-origin/sam-entities:live"
      if docker compose -f "$ROOT/compose.yaml" --profile entities up -d --no-deps sam-entities; then
        old_tags=$(docker image ls --format '{{.Tag}}' "mcp-origin/sam-entities" | grep -vxE "live|prev|$se_tree" || true)
        if [[ -n $old_tags ]]; then
          printf '%s\n' "$old_tags" | sed "s|^|mcp-origin/sam-entities:|" | xargs docker image rm -f >/dev/null || true
        fi
      else
        needs_look "sam-entities: could not start $se_tree"
      fi
    fi
  fi

  # The copies run only with the compose "copy" profile; a copy never created
  # on this host is left alone.
  compose_hash=$(file_hash "$ROOT/compose.yaml" 2>/dev/null || true)
  for name in "${copies[@]}"; do
    cid=$(copy_cid "$name")
    [[ -n $cid ]] || continue
    tree=$(git -C "$REPO" rev-parse "$new_main:deploy/origin/$name" 2>/dev/null || true)
    [[ -n $tree ]] || continue
    live=$(docker image inspect -f "{{index .Config.Labels \"$LABEL\"}}" "mcp-origin/$name:live" 2>/dev/null || true)
    run_sha=$(docker inspect -f "{{index .Config.Labels \"$LABEL\"}}" "$cid" 2>/dev/null || true)
    applied=$(cat "$STAMP_DIR/$name.compose.sha256" 2>/dev/null || true)
    image_due=0
    [[ $live == "$tree" && $run_sha == "$tree" ]] || image_due=1
    if ((image_due)) && [[ $tree == "$(cat "$STAMP_DIR/$name.rejected" 2>/dev/null || true)" ]]; then
      echo "$name: $tree did not get healthy before; staying on the image it runs" >&2
      needs_look "$name: $tree did not get healthy before; staying on the image it runs"
      image_due=0
    fi
    ((image_due)) || [[ $applied != "$compose_hash" ]] || continue
    if [[ $name == usaspending-copy ]] && busy=$(usaspending_copy_busy); then
      echo "$name: $busy running (it uses the copy); changes later"
      continue
    fi
    if ((image_due)); then
      build_tree_image "$name"
      if [[ -n $live && $live != "$tree" ]]; then
        docker tag "mcp-origin/$name:live" "mcp-origin/$name:prev"
      fi
      docker tag "mcp-origin/$name:$tree" "mcp-origin/$name:live"
      copy_deploy+=("$name:$tree")
    else
      copy_recreate+=("$name")
    fi
  done
fi

# Recreates only the services whose image or compose definition changed.
if ((${#deploy_list[@]} || config_changed)); then
  docker compose -f "$ROOT/compose.yaml" up -d --quiet-pull
  if ((gateway_changed)); then
    docker compose -f "$ROOT/compose.yaml" up -d --force-recreate --no-deps gateway
  fi
  if [[ -n $gg_cid || " $* " == *" grants-gov "* ]]; then
    docker compose -f "$ROOT/compose.yaml" --profile grants-gov up -d --no-deps grants-gov || needs_look "grants-gov: could not be started"
  fi
fi

container_health() {  # healthy | starting | unhealthy | exited | ... | missing
  local cid
  cid=$(copy_cid "$1")
  [[ -n $cid ]] || { echo missing; return; }
  docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$cid" 2>/dev/null || echo missing
}

wait_healthy() {  # wait_healthy NAME: up to 5 minutes
  local health=""
  for _ in $(seq 60); do
    health=$(container_health "$1")
    [[ $health == healthy ]] && return 0
    sleep 5
  done
  echo "$1: not healthy ($health)" >&2
  return 1
}

if ((want_extra)); then
  # A copy whose container failed to start (its data folder missing, as when the
  # USB disk mounts late) comes back once its data is there. A copy someone
  # stopped on purpose (no start error) stays stopped.
  for name in "${copies[@]}"; do
    cid=$(copy_cid "$name")
    [[ -n $cid ]] || continue
    state=$(docker inspect -f '{{.State.Status}}|{{.State.Error}}' "$cid" 2>/dev/null || true)
    if [[ ${state%%|*} != running && -n ${state#*|} && -f $COPY_DATA/$name/manifest.json ]]; then
      echo "$name: had failed to start (${state#*|}); starting it again"
      docker compose -f "$ROOT/compose.yaml" --profile copy up -d --no-deps "$name" || needs_look "$name: could not be started again"
    fi
  done

  for name in ${copy_recreate[@]+"${copy_recreate[@]}"}; do
    docker compose -f "$ROOT/compose.yaml" --profile copy up -d --no-deps "$name"
    if wait_healthy "$name"; then
      echo "$compose_hash" > "$STAMP_DIR/$name.compose.sha256"
    else
      needs_look "$name: not healthy after its compose change"
    fi
  done

  for entry in ${copy_deploy[@]+"${copy_deploy[@]}"}; do
    name=${entry%%:*} tree=${entry#*:}
    docker compose -f "$ROOT/compose.yaml" --profile copy up -d --no-deps "$name"
    if wait_healthy "$name"; then
      echo "$name: live on $tree"
      echo "$compose_hash" > "$STAMP_DIR/$name.compose.sha256"
      old_tags=$(docker image ls --format '{{.Tag}}' "mcp-origin/$name" | grep -vxE "live|prev|$tree" || true)
      if [[ -n $old_tags ]]; then
        printf '%s\n' "$old_tags" | sed "s|^|mcp-origin/$name:|" | xargs docker image rm -f >/dev/null || true
      fi
    else
      echo "$name: rolling back to :prev; $tree is not tried again until main changes it" >&2
      echo "$tree" > "$STAMP_DIR/$name.rejected"
      needs_look "$name: $tree did not get healthy; rolled back to :prev"
      if docker image inspect "mcp-origin/$name:prev" >/dev/null 2>&1; then
        docker tag "mcp-origin/$name:prev" "mcp-origin/$name:live"
        docker compose -f "$ROOT/compose.yaml" --profile copy up -d --no-deps "$name" || true
      fi
    fi
  done
fi

if ((config_changed)); then
  for f in "${config_files[@]}"; do
    if [[ -f "$ROOT/$f" ]]; then
      file_hash "$ROOT/$f" > "$STAMP_DIR/$f.sha256"
    fi
  done
fi

ORIGIN_SECRET=""
if [[ -r $ORIGIN_ENV_FILE ]]; then
  ORIGIN_SECRET=$(grep -m1 '^ORIGIN_SECRET=' "$ORIGIN_ENV_FILE" | cut -d= -f2- || true)
fi

# Each server switched or restarted this run, and each one still unverified,
# must report its commit on /health. One that does not stays unverified (and
# out of $RELEASE_DIR); the others carry on.
unhealthy=0
for entry in ${deploy_list[@]+"${deploy_list[@]}"} ${verify_list[@]+"${verify_list[@]}"}; do
  slug=${entry%%:*} sha=${entry#*:} health=
  for _ in $(seq "${MCP_ORIGIN_HEALTH_TRIES:-30}"); do
    health=$(curl -fs -m 5 -H "Host: $slug-origin.1102tools.com" \
      -H "X-Origin-Auth: $ORIGIN_SECRET" "$HEALTH_URL" || true)
    [[ $health == *"$sha"* ]] && break
    sleep 2
  done
  if [[ $health != *"$sha"* ]]; then
    echo "$slug: not healthy on $sha; not accepted (checked again next run)." \
      "The image before it is mcp-origin/$slug:prev (rollback: see the top of update.sh)" >&2
    unhealthy=1
    continue
  fi
  echo "$slug: live on $sha"
  rm -f "$STAMP_DIR/unverified/$slug"
  [[ $slug == sam-history ]] || release_ok+=("$slug:$sha")
  # Keeps :prev (the release before, for a rollback), this release and one
  # built while waiting for its Worker.
  pending=$(awk '{print $1}' "$STAMP_DIR/worker-wait/$slug" 2>/dev/null || true)
  old_tags=$(docker image ls --format '{{.Tag}}' "mcp-origin/$slug" | grep -vxE "live|prev|$sha${pending:+|$pending}" || true)
  if [[ -n $old_tags ]]; then
    printf '%s\n' "$old_tags" | sed "s|^|mcp-origin/$slug:|" | xargs docker image rm -f >/dev/null || true
  fi
done

# The commit each healthy server runs, for the copy syncs' loaders (copy-src.sh).
mkdir -p "$RELEASE_DIR"
for entry in ${release_ok[@]+"${release_ok[@]}"}; do
  slug=${entry%%:*} sha=${entry#*:}
  if [[ $(cat "$RELEASE_DIR/$slug" 2>/dev/null || true) != "$sha" ]]; then
    echo "$sha" > "$RELEASE_DIR/.$slug.tmp"
    mv -f "$RELEASE_DIR/.$slug.tmp" "$RELEASE_DIR/$slug"
    echo "$slug: copy loaders now stage $sha"
  fi
done

# Reclaim dangling build layers so disk usage never accumulates.
if ((${#deploy_list[@]} || ${#copy_deploy[@]})); then
  docker image prune -f >/dev/null
fi
if ((unhealthy)); then
  exit 1
fi
# The run finished: stamp it (see the top), with what needs a look.
rc=0
if ((${#attention[@]})); then
  rc=3
  printf '%s\n' "${attention[@]}" > "$STAMP_DIR/.attention.tmp"
  mv -f "$STAMP_DIR/.attention.tmp" "$STAMP_DIR/attention"
else
  rm -f "$STAMP_DIR/attention"
fi
echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) exit=$rc main=${new_main:-unknown}" > "$STAMP_DIR/.last-ok-run.tmp"
mv -f "$STAMP_DIR/.last-ok-run.tmp" "$STAMP_DIR/last-ok-run"
exit "$rc"
