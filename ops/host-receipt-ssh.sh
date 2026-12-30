#!/bin/bash
set -uo pipefail
trap 'exit 3' ERR
unset LANG COLORTERM NO_COLOR "${!LC_@}"
read -r -a words <<< "${SSH_ORIGINAL_COMMAND:-}"
sha='^[0-9a-f]{40}$'
if [[ ${SSH_ORIGINAL_COMMAND:-} == *$'\n'* ]] || [ ${#words[@]} -ne 6 ] || [ "${words[0]}" != host-receipt ] \
    || ! [[ ${words[1]} =~ ^[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*$ ]] \
    || ! [[ ${words[2]} =~ ^[1-9][0-9]*$ ]] || ! [[ ${words[3]} =~ $sha ]] || ! [[ ${words[4]} =~ $sha ]] \
    || ! [[ ${words[5]} =~ ^(manifest|receipt|signed-receipt)$ ]]; then
  echo "usage: host-receipt OWNER/REPO PR BASE HEAD manifest|receipt|signed-receipt" >&2
  exit 64
fi
repo=${words[1]} pr=${words[2]} base=${words[3]} head=${words[4]}
export PATH="$HOME/.local/bin:$HOME/bin:$PATH" GITHUB_REPOSITORY=$repo
checkout=${COLDVERIFY_HOST_CHECKOUTS:-${XDG_CACHE_HOME:-$HOME/.cache}/coldverify/host-receipt}/$repo
mkdir -p "$(dirname "$checkout")"
exec 9> "$checkout.lock"
flock 9
{
  [ -d "$checkout/.git" ] || gh repo clone "$repo" "$checkout" -- --quiet --no-checkout
  git -C "$checkout" fetch --quiet --no-tags origin "$base" "$head"
  git -C "$checkout" -c advice.detachedHead=false checkout --quiet --force --detach "$head"
  git -C "$checkout" clean -ffdxq
} >&2
cd "$checkout" || exit 3
if [ "${words[5]}" = manifest ]; then
  exec coldverify --host-receipt "$pr" "$base" "$head" --manifest < /dev/null
fi
if [ "${words[5]}" = signed-receipt ]; then
  exec coldverify --host-receipt "$pr" "$base" "$head" \
    --sign-key "${COLDVERIFY_RECEIPT_SIGN_KEY:?missing host receipt key}" \
    --signer "${COLDVERIFY_RECEIPT_SIGNER:?missing host receipt signer}"
fi
exec coldverify --host-receipt "$pr" "$base" "$head"
