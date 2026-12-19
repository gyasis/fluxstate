#!/usr/bin/env bash
# Prove a copy of reconstruct.ts is the canonical one.
#   check_reconstruct_hash.sh <copy>            exit 0 if sha256(copy) matches reconstruct.sha256
#   check_reconstruct_hash.sh --write           rewrite reconstruct.sha256 from the canonical file
#   check_reconstruct_hash.sh                   check the canonical file itself
# The hash file holds one line: "<sha256>  reconstruct.ts".
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")/../src/lib" && pwd)"
canon="$here/reconstruct.ts"
want_file="$here/reconstruct.sha256"
if [ "${1:-}" = "--write" ]; then
  (cd "$here" && sha256sum reconstruct.ts > reconstruct.sha256)
  cat "$want_file"; exit 0
fi
target="${1:-$canon}"
want="$(cut -d' ' -f1 "$want_file")"
got="$(sha256sum "$target" | cut -d' ' -f1)"
if [ "$want" = "$got" ]; then echo "OK  $target matches reconstruct.sha256"; exit 0; fi
echo "MISMATCH  $target ($got) != canonical ($want)" >&2; exit 1
