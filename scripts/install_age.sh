#!/usr/bin/env bash
# Install one pinned age release, checked against its sha256, for the workflows that seal or decrypt a sealed set
# (.github/workflows/routing.yml, sealed-test.yml and golive-eval.yml). They used to install whatever `age` the
# Ubuntu archive had (#484); this is their one shared install step.
#
#   scripts/install_age.sh
#
# The tarball is FiloSottile/age's own release build for linux/amd64. Its sha256 below was taken from a download
# whose Sigsum proof (age-<version>-linux-amd64.tar.gz.proof, checked with sigsum-verify against the keys in
# age's SIGSUM.md, policy sigsum-generic-2025-1) verified. To bump: download the new tarball and its proof, verify
# the proof the same way, then change VERSION and SHA256 together (tests/test_install_age.py checks the pair is
# well formed and that each of those workflows calls this script).
set -euo pipefail

VERSION="v1.2.1"
SHA256="7df45a6cc87d4da11cc03a539a7470c15b1041ab2b396af088fe9990f7c79d50"

if [ "$(uname -s)" != "Linux" ] || [ "$(uname -m)" != "x86_64" ]; then
  echo "::error::scripts/install_age.sh pins the linux/amd64 build of age only; this runner is $(uname -s)/$(uname -m)." >&2
  exit 1
fi

dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
url="https://github.com/FiloSottile/age/releases/download/${VERSION}/age-${VERSION}-linux-amd64.tar.gz"
curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' --tlsv1.2 --retry 3 \
  --output "$dir/age.tar.gz" "$url"
if ! echo "${SHA256}  $dir/age.tar.gz" | sha256sum --check --strict --quiet; then
  echo "::error::The age ${VERSION} tarball does not have the pinned sha256 ${SHA256}; nothing was installed." >&2
  exit 1
fi
tar -xzf "$dir/age.tar.gz" -C "$dir" age/age
sudo install -m 0755 "$dir/age/age" /usr/local/bin/age
# The age on PATH must be this one, not another install earlier on PATH.
found=$(age --version)
if [ "$found" != "$VERSION" ]; then
  echo "::error::age on PATH reports ${found}, not the pinned ${VERSION}." >&2
  exit 1
fi
echo "$found"
