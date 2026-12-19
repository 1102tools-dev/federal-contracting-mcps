#!/usr/bin/env bash
# Builds and restarts an Origin MCP server when a newer release tag covers it,
# and keeps the Origin's own files synced from origin/main. Runs every 5
# minutes (mcp-origin-update.timer). Usage:
#   update.sh [slug ...]       (default: all eight, sam-history and the copies)
#
# - Servers: the same commit as the Cloudflare container, the newest `v*` or
#   `<slug>/v*` tag (what publish-pypi.yml releases). Once a server is healthy
#   on it, $ROOT/release/<slug> records that commit; the copy syncs stage their
#   loader from it (copy-src.sh), so loaders and schemas match the running server.
# - sam-history and usaspending-copy: built from the tree of deploy/origin/<dir>
#   on main, labelled with that tree hash. The copy keeps one :prev image; if it
#   does not get healthy it goes back to it (and that tree is not tried again).
#   Nothing about the USAspending copy changes while its sync runs.
#   (federal-register-copy is not managed here: that server is being retired.)
# - Config (compose, gateway, env defaults), the sync scripts in $ROOT/sync,
#   the USAspending copy's host scripts in $ROOT/usaspending-copy and
#   the systemd units (install-units.sh: changed units only, daemon-reload,
#   never stops a running sync) come from main.
# - Itself: a changed update.sh on main runs once as a trial and replaces this
#   file only if that run finishes; one that fails its trial 3 times is not
#   tried again until main changes it (see below).
#
# Exit 0 = all done; 3 = finished, but something needs a look (units not
# installed, a copy rolled back); anything else = stopped part-way.
set -euo pipefail
ROOT=${MCP_ORIGIN_ROOT:-/opt/mcp-origin}
REPO=$ROOT/repo
STAMP_DIR=$ROOT/.applied-config
RELEASE_DIR=$ROOT/release
ORIGIN_ENV_FILE=${MCP_ORIGIN_ENV_FILE:-/etc/mcp-origin/origin.env}
HEALTH_URL=${MCP_ORIGIN_HEALTH_URL:-http://127.0.0.1:8790/health}
COPY_DATA=${MCP_ORIGIN_COPY_DATA:-/var/lib}
LABEL=org.1102tools.release-sha
# The copies update.sh builds and keeps running (compose profile "copy").
copies=(usaspending-copy)
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")
INSTALLED=$(cd "$ROOT" && pwd)/update.sh
all_slugs=(usaspending ecfr gsa-perdiem bls-oews acquisition-gov federal-register gsa-calc regulations-gov)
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
soft_fail=0
mkdir -p "$STAMP_DIR"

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

git -C "$REPO" fetch -q --tags --force origin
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
      fails=$(( $(cat "$STAMP_DIR/update.sh.fails" 2>/dev/null || echo 0) + 1 ))
      echo "$fails" > "$STAMP_DIR/update.sh.fails"
      echo "update.sh: main's update.sh failed its trial run (exit $rc, $fails of 3)" >&2
      if ((fails >= 3)); then
        echo "$new_hash" > "$STAMP_DIR/update.sh.rejected"
        rm -f "$next" "$STAMP_DIR/update.sh.fails"
        echo "update.sh: keeping this version until main changes update.sh again" >&2
      fi
    fi
    exit "$rc"
  fi
fi

release_tag() {
  git -C "$REPO" for-each-ref --sort=-creatordate --count=1 \
    --format='%(refname:short)' 'refs/tags/v*' "refs/tags/$1/"
}

# The checkout is a blob-less partial clone, and the copy syncs (copy-src.sh)
# read main and the release commits from it under ProtectSystem=strict, so
# they cannot fetch a blob it lacks; git archive wants blobs outside the paths
# it is given, too. Fetch every blob those commits lack now, in one request
# (each commit is checked once; fetched blobs stay).
mkdir -p "$STAMP_DIR/blobs"
need_commits=()
for c in "$new_main" $(for s in "${all_slugs[@]}"; do
    t=$(release_tag "$s")
    if [[ -n $t ]]; then git -C "$REPO" rev-parse "$t^{commit}"; fi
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

unit_active() {  # running, including a oneshot still in its ExecStart ("activating")
  case $(systemctl show -P ActiveState "$1" 2>/dev/null || true) in
    active|activating|deactivating|reloading) return 0 ;;
    *) return 1 ;;
  esac
}

# Always compare origin/main config files against disk AND against the
# applied-config stamp so a mid-run compose failure self-heals on the next run.
config_changed=0
gateway_changed=0
regs_key_changed=0
# The .env files before compose.yaml, which requires them.
config_files=(gateway.conf.template usaspending.env federal-register.env compose.yaml regulations_key.py)
if [[ -n $new_main ]]; then
  for f in "${config_files[@]}"; do
    sync_file "deploy/origin/$f" "$ROOT/$f" || true
    if [[ -f "$ROOT/$f" ]]; then
      current_hash=$(file_hash "$ROOT/$f")
      applied_hash=$(cat "$STAMP_DIR/$f.sha256" 2>/dev/null || true)
      if [[ $current_hash != "$applied_hash" ]]; then
        config_changed=1
        [[ $f == "gateway.conf.template" ]] && gateway_changed=1
        [[ $f == "regulations_key.py" ]] && regs_key_changed=1
      fi
    fi
  done
fi

deploy_list=()
release_ok=()
for slug in ${slugs[@]+"${slugs[@]}"}; do
  tag=$(release_tag "$slug")
  sha=$(git -C "$REPO" rev-parse "$tag^{commit}")
  live_sha=$(docker image inspect -f "{{index .Config.Labels \"$LABEL\"}}" "mcp-origin/$slug:live" 2>/dev/null || true)
  cid=$(docker compose -f "$ROOT/compose.yaml" ps -q "$slug" 2>/dev/null || true)
  running_sha=""
  running_state=""
  if [[ -n $cid ]]; then
    running_sha=$(docker inspect -f "{{index .Config.Labels \"$LABEL\"}}" "$cid" 2>/dev/null || true)
    running_state=$(docker inspect -f "{{.State.Status}}" "$cid" 2>/dev/null || true)
  fi
  if [[ $live_sha == "$sha" && $running_sha == "$sha" && $running_state == "running" ]]; then
    release_ok+=("$slug:$sha")
    continue
  fi

  built_sha=$(docker image inspect -f "{{index .Config.Labels \"$LABEL\"}}" "mcp-origin/$slug:$sha" 2>/dev/null || true)
  if [[ $built_sha != "$sha" ]]; then
    echo "$slug: building $tag ($sha)"
    src=$ROOT/src/$slug
    rm -rf "$src" && mkdir -p "$src"
    git -C "$REPO" archive "$sha" | tar -x -C "$src"
    docker build -q --build-arg RELEASE_SHA="$sha" --label "$LABEL=$sha" \
      -f "$src/deploy/$slug/Dockerfile" -t "mcp-origin/$slug:$sha" "$src" >/dev/null
  fi
  docker tag "mcp-origin/$slug:$sha" "mcp-origin/$slug:live"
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
    "deploy/origin/copy-health.py:copy-health.py" \
    "deploy/origin/install-units.sh:install-units.sh"; do
    sync_file "${pair%%:*}" "$ROOT/sync/${pair#*:}" || true
  done
  # The copies' host scripts (loaders, sync, builders). Python reads a file at
  # start and the rename leaves a running one its old file, but the USAspending
  # sync runs builders from this folder later on, so wait while it runs.
  for dir in "${copies[@]}"; do
    [[ -d $ROOT/$dir ]] || continue
    if [[ $dir == usaspending-copy ]] && unit_active usaspending-copy-sync.service; then
      echo "$dir: sync running; its scripts later"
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
    soft_fail=1
  fi
  rm -rf "$units_dir"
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
      soft_fail=1
      image_due=0
    fi
    ((image_due)) || [[ $applied != "$compose_hash" ]] || continue
    if [[ $name == usaspending-copy ]] && unit_active usaspending-copy-sync.service; then
      echo "$name: sync running (it uses this image); changes later"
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
  if ((regs_key_changed)); then
    docker compose -f "$ROOT/compose.yaml" up -d --force-recreate --no-deps regulations-gov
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
      docker compose -f "$ROOT/compose.yaml" --profile copy up -d --no-deps "$name" || soft_fail=1
    fi
  done

  for name in ${copy_recreate[@]+"${copy_recreate[@]}"}; do
    docker compose -f "$ROOT/compose.yaml" --profile copy up -d --no-deps "$name"
    if wait_healthy "$name"; then
      echo "$compose_hash" > "$STAMP_DIR/$name.compose.sha256"
    else
      soft_fail=1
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
      soft_fail=1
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

for entry in ${deploy_list[@]+"${deploy_list[@]}"}; do
  slug=${entry%%:*} sha=${entry#*:} health=
  for _ in $(seq 30); do
    health=$(curl -fs -m 5 -H "Host: $slug-origin.1102tools.com" \
      -H "X-Origin-Auth: $ORIGIN_SECRET" "$HEALTH_URL" || true)
    [[ $health == *"$sha"* ]] && break
    sleep 2
  done
  [[ $health == *"$sha"* ]] || { echo "$slug: not healthy on $sha" >&2; exit 1; }
  echo "$slug: live on $sha"
  [[ $slug == sam-history ]] || release_ok+=("$slug:$sha")
  old_tags=$(docker image ls --format '{{.Tag}}' "mcp-origin/$slug" | grep -vxE "live|$sha" || true)
  if [[ -n $old_tags ]]; then
    printf '%s\n' "$old_tags" | sed "s|^|mcp-origin/$slug:|" | xargs docker image rm -f >/dev/null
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
if ((soft_fail)); then
  exit 3
fi
exit 0
