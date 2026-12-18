#!/bin/bash
# Install a pinned cosign release, checked against its published SHA-256 before it is made
# executable. start.sh uses it to refuse any image this repo's release workflow didn't sign.
set -euo pipefail

VERSION=v3.1.6
SHA256=318a99ade4156a0c4113aa983b46c0a0830fa7896a096c63121ee47b610a94c6
TARGET=/usr/local/bin/cosign

if [[ -x "$TARGET" ]] && echo "$SHA256  $TARGET" | sha256sum -c --status -; then
  exit 0
fi

tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
curl -fsSL --retry 5 -o "$tmp" "https://github.com/sigstore/cosign/releases/download/${VERSION}/cosign-linux-amd64"
echo "$SHA256  $tmp" | sha256sum -c --quiet -
install -m 755 -o root -g root "$tmp" "$TARGET"
