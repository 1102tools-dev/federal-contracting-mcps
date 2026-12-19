#!/usr/bin/env bash
# Sourced by copy-sync.sh and ecfr-copy-sync.sh. Stages a sync's loader and
# package from the origin server's repo checkout into $src.
#
# Which commit: the one the matching server container runs. update.sh writes
# $ROOT/release/<slug> (the release commit it built and saw healthy), so a
# loader or schema change merged to main but not yet released is never written
# into a copy the older server reads. Without that stamp (before update.sh has
# written one) it stages origin/main, as before. copy_src_ref prints the commit;
# stage_copy_src stages COPY_SRC_REF (default origin/main) and records it in
# $src/SOURCE_COMMIT.
#
# The checkout is a blob-less partial clone, and the sync units run with
# ProtectSystem=strict and write access only to their own data directory. A
# blob the checkout lacks would make git fetch it into the checkout, which
# fails there ("Read-only file system"). update.sh fetches every blob main and
# the release commits lack right after it fetches, so git here must never
# fetch: GIT_NO_LAZY_FETCH makes a missing blob a plain error.
# If that happens (a sync started in the seconds between update.sh's fetch
# and its blob fetch), the sync says so and runs the code it staged last time.

# copy_src_ref ROOT SLUG
copy_src_ref() {
  local root=$1 slug=$2 sha=""
  [[ -r $root/release/$slug ]] && sha=$(tr -d '[:space:]' < "$root/release/$slug")
  if [[ $sha =~ ^[0-9a-f]{40}$ ]] && GIT_NO_LAZY_FETCH=1 git -C "$root/repo" cat-file -e "$sha^{commit}" 2>/dev/null; then
    echo "$sha"
    return
  fi
  [[ -n $sha ]] && echo "warning: $root/release/$slug names no commit in the checkout; staging origin/main" >&2
  echo origin/main
}

# stage_copy_src REPO SRC PATH...
stage_copy_src() {
  local repo=$1 src=$2 tarball ref=${COPY_SRC_REF:-origin/main} commit
  shift 2
  tarball=$src.tar
  rm -rf "$src.new" "$tarball" && mkdir -p "$src.new"
  if commit=$(GIT_NO_LAZY_FETCH=1 git -C "$repo" rev-parse --verify -q "$ref^{commit}") \
    && GIT_NO_LAZY_FETCH=1 git -C "$repo" archive -o "$tarball" "$commit" "$@"; then
    tar -x -C "$src.new" -f "$tarball"
    rm -f "$tarball"
    echo "$commit" > "$src.new/SOURCE_COMMIT"
    rm -rf "$src" && mv "$src.new" "$src"
  elif [[ -d $src ]]; then
    rm -rf "$src.new" "$tarball"
    echo "warning: $ref's files are not all in the checkout yet (update.sh fetches them" \
      "every 5 minutes); running the code staged last time ($(cat "$src/SOURCE_COMMIT" 2>/dev/null || echo unknown))" >&2
  else
    rm -rf "$src.new" "$tarball"
    echo "$ref's files are not in the checkout and nothing is staged; run update.sh" >&2
    return 1
  fi
}
