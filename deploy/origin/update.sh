#!/usr/bin/env bash
# Builds and restarts an Origin MCP server when a newer release tag covers it,
# and keeps Origin config files synced from origin/main.
# The Origin runs the same commit as the Cloudflare container: the newest `v*`
# or `<slug>/v*` tag, which is what publish-pypi.yml releases. Usage:
#   update.sh [slug ...]       (default: all eight)
set -euo pipefail
ROOT=${MCP_ORIGIN_ROOT:-/opt/mcp-origin}
REPO=$ROOT/repo
STAMP_DIR=$ROOT/.applied-config
ORIGIN_ENV_FILE=${MCP_ORIGIN_ENV_FILE:-/etc/mcp-origin/origin.env}
HEALTH_URL=${MCP_ORIGIN_HEALTH_URL:-http://127.0.0.1:8790/health}
LABEL=org.1102tools.release-sha
slugs=(usaspending ecfr gsa-perdiem bls-oews acquisition-gov federal-register gsa-calc regulations-gov)
if (($#)); then
  slugs=()
  for arg in "$@"; do
    [[ $arg == "sam-history" ]] || slugs+=("$arg")
  done
fi

file_hash() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    shasum -a 256 "$1" | awk '{print $1}'
  fi
}

git -C "$REPO" fetch -q --tags --force origin
new_main=$(git -C "$REPO" rev-parse origin/main 2>/dev/null || true)

# The checkout is a blob-less partial clone, and the copy syncs (copy-src.sh)
# read origin/main from it under ProtectSystem=strict, so they cannot fetch a
# blob it lacks; git archive wants blobs outside the paths it is given, too.
# Fetch every blob main lacks now, in one request.
if [[ -n $new_main ]]; then
  missing=$(git -C "$REPO" ls-tree -r --format='%(objecttype) %(objectname)' "$new_main" \
    | awk '$1 == "blob" {print $2}' \
    | GIT_NO_LAZY_FETCH=1 git -C "$REPO" cat-file --batch-check | awk '$2 == "missing" {print $1}')
  if [[ -n $missing ]]; then
    printf '%s\n' "$missing" | git -C "$REPO" -c fetch.negotiationAlgorithm=noop fetch -q --no-tags \
      --no-write-fetch-head --recurse-submodules=no --filter=blob:none --stdin origin
    echo "main: fetched $(printf '%s\n' "$missing" | wc -l) blobs for the copy syncs"
  fi
fi

# Always compare origin/main config files against disk AND against the
# applied-config stamp so a mid-run compose failure self-heals on the next run.
config_changed=0
gateway_changed=0
regs_key_changed=0
# The .env files before compose.yaml, which requires them.
config_files=(gateway.conf.template usaspending.env federal-register.env compose.yaml regulations_key.py)
if [[ -n $new_main ]]; then
  for f in "${config_files[@]}"; do
    if git -C "$REPO" cat-file -e "$new_main:deploy/origin/$f" 2>/dev/null; then
      tmp=$(mktemp "$ROOT/.$f.XXXXXX")
      git -C "$REPO" show "$new_main:deploy/origin/$f" > "$tmp"
      if ! cmp -s "$tmp" "$ROOT/$f" 2>/dev/null; then
        chmod 0644 "$tmp"
        mv -f "$tmp" "$ROOT/$f"
        echo "config: synced $f from $new_main"
      else
        rm -f "$tmp"
      fi
    fi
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
for slug in "${slugs[@]}"; do
  tag=$(git -C "$REPO" for-each-ref --sort=-creatordate --count=1 \
    --format='%(refname:short)' 'refs/tags/v*' "refs/tags/$slug/")
  sha=$(git -C "$REPO" rev-parse "$tag^{commit}")
  live_sha=$(docker image inspect -f "{{index .Config.Labels \"$LABEL\"}}" "mcp-origin/$slug:live" 2>/dev/null || true)
  cid=$(docker compose -f "$ROOT/compose.yaml" ps -q "$slug" 2>/dev/null || true)
  running_sha=""
  running_state=""
  if [[ -n $cid ]]; then
    running_sha=$(docker inspect -f "{{index .Config.Labels \"$LABEL\"}}" "$cid" 2>/dev/null || true)
    running_state=$(docker inspect -f "{{.State.Status}}" "$cid" 2>/dev/null || true)
  fi
  [[ $live_sha == "$sha" && $running_sha == "$sha" && $running_state == "running" ]] && continue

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

# Build sam-history image from origin/main whenever deploy/origin/sam-history/** changes,
# and sync the local history sync scripts into $ROOT/sync.
if [[ -n $new_main ]]; then
  mkdir -p "$ROOT/sync"
  for pair in \
    "scripts/sync_sam_history_local.py:sync_sam_history_local.py" \
    "scripts/load_sam_opportunities.py:load_sam_opportunities.py" \
    "deploy/sam-gov/history-schema.sql:history-schema.sql" \
    "deploy/origin/copy-src.sh:copy-src.sh" \
    "deploy/origin/ecfr-copy-sync.sh:ecfr-copy-sync.sh" \
    "deploy/origin/copy-sync.sh:copy-sync.sh" \
    "deploy/origin/copy-health.py:copy-health.py"; do
    repo_path=${pair%%:*}
    dest_name=${pair#*:}
    if git -C "$REPO" cat-file -e "$new_main:$repo_path" 2>/dev/null; then
      tmp=$(mktemp "$ROOT/sync/.$dest_name.XXXXXX")
      git -C "$REPO" show "$new_main:$repo_path" > "$tmp"
      if ! cmp -s "$tmp" "$ROOT/sync/$dest_name" 2>/dev/null; then
        chmod 0644 "$tmp"
        mv -f "$tmp" "$ROOT/sync/$dest_name"
        echo "sync: updated $dest_name from $new_main"
      else
        rm -f "$tmp"
      fi
    fi
  done
fi

want_sam_history=0
if (($# == 0)); then
  want_sam_history=1
else
  for arg in "$@"; do
    [[ $arg == "sam-history" ]] && want_sam_history=1
  done
fi
sam_history_tree=""
if ((want_sam_history)) && [[ -n $new_main ]]; then
  sam_history_tree=$(git -C "$REPO" rev-parse "$new_main:deploy/origin/sam-history" 2>/dev/null || true)
fi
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
    sh_built=$(docker image inspect -f "{{index .Config.Labels \"$LABEL\"}}" "mcp-origin/sam-history:$sam_history_tree" 2>/dev/null || true)
    if [[ $sh_built != "$sam_history_tree" ]]; then
      echo "sam-history: building $sam_history_tree"
      sh_src=$ROOT/src/sam-history
      rm -rf "$sh_src" && mkdir -p "$sh_src"
      git -C "$REPO" archive "$new_main" deploy/origin/sam-history | tar -x --strip-components=3 -C "$sh_src"
      docker build -q --build-arg RELEASE_SHA="$sam_history_tree" --label "$LABEL=$sam_history_tree" \
        -f "$sh_src/Dockerfile" -t "mcp-origin/sam-history:$sam_history_tree" "$sh_src" >/dev/null
    fi
    docker tag "mcp-origin/sam-history:$sam_history_tree" "mcp-origin/sam-history:live"
    deploy_list+=("sam-history:$sam_history_tree")
  fi
fi
((${#deploy_list[@]} || config_changed)) || exit 0

# Recreates only the services whose image or compose definition changed.
docker compose -f "$ROOT/compose.yaml" up -d --quiet-pull
if ((gateway_changed)); then
  docker compose -f "$ROOT/compose.yaml" up -d --force-recreate --no-deps gateway
fi
if ((regs_key_changed)); then
  docker compose -f "$ROOT/compose.yaml" up -d --force-recreate --no-deps regulations-gov
fi

if ((config_changed)); then
  mkdir -p "$STAMP_DIR"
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

if ((${#deploy_list[@]})); then
  for entry in "${deploy_list[@]}"; do
    slug=${entry%%:*} sha=${entry#*:} health=
    for _ in $(seq 30); do
      health=$(curl -fs -m 5 -H "Host: $slug-origin.1102tools.com" \
        -H "X-Origin-Auth: $ORIGIN_SECRET" "$HEALTH_URL" || true)
      [[ $health == *"$sha"* ]] && break
      sleep 2
    done
    [[ $health == *"$sha"* ]] || { echo "$slug: not healthy on $sha" >&2; exit 1; }
    echo "$slug: live on $sha"
    old_tags=$(docker image ls --format '{{.Tag}}' "mcp-origin/$slug" | grep -vxE "live|$sha" || true)
    if [[ -n $old_tags ]]; then
      printf '%s\n' "$old_tags" | sed "s|^|mcp-origin/$slug:|" | xargs docker image rm -f >/dev/null
    fi
  done
fi

# Reclaim dangling build layers so disk usage never accumulates.
docker image prune -f >/dev/null
