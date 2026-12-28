#!/usr/bin/env bash
# Signs a commit of main so the origin server installs it. The origin server
# ignores everything on GitHub that this key has not signed
# (deploy/origin/update.sh, accept_main).
#
#   scripts/approve_origin.sh              list what is waiting, sign nothing
#   scripts/approve_origin.sh COMMIT       sign COMMIT and everything before it
#
# Read the list first: signing COMMIT approves every commit under it. The key
# and its passphrase stay with the maintainer, never on GitHub or a server.
set -euo pipefail
KEY=${ORIGIN_APPROVAL_KEY:-$HOME/.ssh/origin-approval}
PASS_ITEM=${ORIGIN_APPROVAL_ITEM:-origin-approval-key}
URL=https://github.com/1102tools-dev/federal-contracting-mcps.git
cd "$(dirname "${BASH_SOURCE[0]}")/.."
git fetch -q "$URL" +refs/heads/main:refs/approve/main
git fetch -q "$URL" '+refs/approvals/main:refs/approve/last' 2>/dev/null || git update-ref -d refs/approve/last
main=$(git rev-parse refs/approve/main)
# The approval on GitHub counts only if this key made it, as on the origin server.
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
echo "origin-approver namespaces=\"git\" $(cut -d' ' -f1,2 "$KEY.pub")" > "$tmp/signers"
last=""
if git rev-parse -q --verify refs/approve/last >/dev/null; then
  if [[ $(git cat-file -t refs/approve/last) == tag && $(git cat-file tag refs/approve/last | sed -n 3p) == 'tag origin-main' ]] \
    && git -c gpg.format=ssh -c gpg.ssh.allowedSignersFile="$tmp/signers" -c gpg.program=false -c gpg.x509.program=false \
      verify-tag refs/approve/last >/dev/null 2>&1; then
    last=$(git rev-parse 'refs/approve/last^{commit}')
  else
    echo "WARNING: the approval on GitHub was not made with this key. The origin server ignores it; find out who put it there." >&2
  fi
fi
target=$(git rev-parse --verify "${1:-$main}^{commit}")
git merge-base --is-ancestor "$target" "$main" || { echo "$target is not on GitHub's main" >&2; exit 1; }
if [[ -n $last ]] && git merge-base --is-ancestor "$target" "$last"; then
  echo "already signed: ${last:0:7} covers ${target:0:7}"
  exit 0
fi
echo "Not signed yet, up to ${target:0:7}:"
if [[ -n $last ]]; then
  git --no-pager log --format='  %h  %an  %s' "$last..$target"
  git --no-pager diff --stat "$last" "$target" -- . ':(exclude)badges'
else
  git --no-pager log -5 --format='  %h  %an  %s' "$target"
fi
(($#)) || { echo "To sign: scripts/approve_origin.sh ${target:0:9}"; exit 0; }

# ssh-keygen asks this helper for the passphrase; it is never printed or stored.
printf '#!/bin/sh\nexec security find-generic-password -s "%s" -w\n' "$PASS_ITEM" > "$tmp/ask"
chmod 700 "$tmp/ask"
export SSH_ASKPASS=$tmp/ask SSH_ASKPASS_REQUIRE=force
who=$(git config user.name) mail=$(git config user.email)
unsigned=$(printf 'object %s\ntype commit\ntag origin-main\ntagger %s <%s> %s +0000\n\nApproved for the origin server\n' \
  "$target" "$who" "$mail" "$(date +%s)"; printf x)
printf '%s' "${unsigned%x}" > "$tmp/tag"
SSH_AUTH_SOCK='' ssh-keygen -q -Y sign -n git -f "$KEY" "$tmp/tag" 2> "$tmp/err" || { cat "$tmp/err" >&2; exit 1; }
cat "$tmp/tag.sig" >> "$tmp/tag"
object=$(git hash-object -t tag -w "$tmp/tag")
git push -q -f "$URL" "$object:refs/approvals/main"
echo "signed ${target:0:7}; the origin server installs it within about two minutes"
