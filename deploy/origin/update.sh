#!/usr/bin/env bash
# Builds and restarts an Origin MCP server when a newer release tag covers it,
# and keeps Origin config files synced from origin/main.
# The Origin runs the same commit as the Cloudflare container: the newest `v*`
# or `<slug>/v*` tag, which is what publish-pypi.yml releases. Usage:
#   update.sh [slug ...]       (default: all five)
set -euo pipefail
ROOT=/opt/mcp-origin
REPO=$ROOT/repo
LABEL=org.1102tools.release-sha
slugs=(usaspending ecfr federal-register gsa-calc regulations-gov)
(($#)) && slugs=("$@")

prev_main=$(git -C "$REPO" rev-parse origin/main 2>/dev/null || true)
git -C "$REPO" fetch -q --tags --force origin
new_main=$(git -C "$REPO" rev-parse origin/main 2>/dev/null || true)

# Sync Origin config files when origin/main updates them.
config_changed=0
gateway_changed=0
regs_key_changed=0
if [[ -n $new_main && $new_main != "$prev_main" ]]; then
  for f in gateway.conf.template compose.yaml regulations_key.py; do
    if [[ -n $prev_main ]] && git -C "$REPO" diff --quiet "$prev_main" "$new_main" -- "deploy/origin/$f" 2>/dev/null; then
      continue
    fi
    if git -C "$REPO" cat-file -e "$new_main:deploy/origin/$f" 2>/dev/null; then
      tmp=$(mktemp "$ROOT/.$f.XXXXXX")
      git -C "$REPO" show "$new_main:deploy/origin/$f" > "$tmp"
      if ! cmp -s "$tmp" "$ROOT/$f" 2>/dev/null; then
        chmod 0644 "$tmp"
        mv -f "$tmp" "$ROOT/$f"
        echo "config: synced $f from $new_main"
        config_changed=1
        [[ $f == "gateway.conf.template" ]] && gateway_changed=1
        [[ $f == "regulations_key.py" ]] && regs_key_changed=1
      else
        rm -f "$tmp"
      fi
    fi
  done
fi

built=()
for slug in "${slugs[@]}"; do
  tag=$(git -C "$REPO" for-each-ref --sort=-creatordate --count=1 \
    --format='%(refname:short)' 'refs/tags/v*' "refs/tags/$slug/")
  sha=$(git -C "$REPO" rev-parse "$tag^{commit}")
  live=$(docker image inspect -f "{{index .Config.Labels \"$LABEL\"}}" "mcp-origin/$slug:live" 2>/dev/null || true)
  [[ $live == "$sha" ]] && continue

  echo "$slug: building $tag ($sha)"
  src=$ROOT/src/$slug
  rm -rf "$src" && mkdir -p "$src"
  git -C "$REPO" archive "$sha" | tar -x -C "$src"
  docker build -q --build-arg RELEASE_SHA="$sha" --label "$LABEL=$sha" \
    -f "$src/deploy/$slug/Dockerfile" -t "mcp-origin/$slug:$sha" -t "mcp-origin/$slug:live" "$src" >/dev/null
  built+=("$slug:$sha")
done
((${#built[@]} || config_changed)) || exit 0

# Recreates only the services whose image or compose definition changed.
docker compose -f "$ROOT/compose.yaml" up -d --quiet-pull
if ((gateway_changed)); then
  docker compose -f "$ROOT/compose.yaml" up -d --force-recreate --no-deps gateway
fi
if ((regs_key_changed)); then
  docker compose -f "$ROOT/compose.yaml" up -d --force-recreate --no-deps regulations-gov
fi

ORIGIN_SECRET=""
if [[ -r /etc/mcp-origin/origin.env ]]; then
  ORIGIN_SECRET=$(grep -m1 '^ORIGIN_SECRET=' /etc/mcp-origin/origin.env | cut -d= -f2- || true)
fi

for entry in "${built[@]}"; do
  slug=${entry%%:*} sha=${entry#*:} health=
  for _ in $(seq 30); do
    health=$(curl -s -m 5 -H "Host: $slug-origin.1102tools.com" \
      -H "X-Origin-Auth: $ORIGIN_SECRET" http://127.0.0.1:8790/health || true)
    [[ $health == *"$sha"* ]] && break
    sleep 2
  done
  [[ $health == *"$sha"* ]] || { echo "$slug: not healthy on $sha" >&2; exit 1; }
  echo "$slug: live on $sha"
  docker image ls --format '{{.Tag}}' "mcp-origin/$slug" | grep -vxE "live|$sha" \
    | sed "s|^|mcp-origin/$slug:|" | xargs -r docker image rm -f >/dev/null
done

# Reclaim dangling build layers so disk usage never accumulates.
docker image prune -f >/dev/null
