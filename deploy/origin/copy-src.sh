#!/usr/bin/env bash
# Sourced by copy-sync.sh and ecfr-copy-sync.sh. Stages a sync's loader and
# package from origin/main of the origin server's repo checkout into $src.
#
# The checkout is a blob-less partial clone, and the sync units run with
# ProtectSystem=strict and write access only to their own data directory. A
# blob the checkout lacks would make git fetch it into the checkout, which
# fails there ("Read-only file system"). update.sh fetches every blob main
# lacks right after it fetches main, so git here must never fetch:
# GIT_NO_LAZY_FETCH makes a missing blob a plain error.
# If that happens (a sync started in the seconds between update.sh's fetch
# and its blob fetch), the sync says so and runs the code it staged last time.

# stage_copy_src REPO SRC PATH...
stage_copy_src() {
  local repo=$1 src=$2 tarball
  shift 2
  tarball=$src.tar
  rm -rf "$src.new" "$tarball" && mkdir -p "$src.new"
  if GIT_NO_LAZY_FETCH=1 git -C "$repo" archive -o "$tarball" origin/main "$@"; then
    tar -x -C "$src.new" -f "$tarball"
    rm -f "$tarball"
    rm -rf "$src" && mv "$src.new" "$src"
  elif [[ -d $src ]]; then
    rm -rf "$src.new" "$tarball"
    echo "warning: origin/main's files are not all in the checkout yet (update.sh fetches them" \
      "every 5 minutes); running the code staged last time" >&2
  else
    rm -rf "$src.new" "$tarball"
    echo "origin/main's files are not in the checkout and nothing is staged; run update.sh" >&2
    return 1
  fi
}
