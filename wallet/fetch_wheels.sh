#!/usr/bin/env bash
# Download the libraries wallet.py needs (cryptography + cffi + pycparser),
# so students can install them from the ClassCoin server with no internet.
#
# Run this ONCE on the ClassCoin server while it still has internet:
#   bash /opt/classcoin/wallet/fetch_wheels.sh
# The server then offers them at http://SERVER:8080/wheels/
# and `py wallet.py install` uses them.
set -euo pipefail

OUT="${1:-/opt/classcoin/downloads/wheels}"
PIP="/opt/classcoin/venv/bin/pip"
# cffi has one build per Python version. Add new versions here when they come out.
PYTHONS="3.10 3.11 3.12 3.13 3.14 3.15"
FREE_THREADED="3.14 3.15"              # the "t" builds, like python3.14t
PLATFORMS="win_amd64"                  # Windows 11 lab PCs. Add more if needed.

mkdir -p "$OUT"
for platform in $PLATFORMS; do
  for version in $PYTHONS; do
    echo "==> $platform, Python $version"
    "$PIP" download --quiet --only-binary=:all: --implementation cp \
      --platform "$platform" --python-version "$version" \
      cryptography -d "$OUT" || echo "    (none for Python $version, skipped)"
  done
  for version in $FREE_THREADED; do
    abi="cp${version/./}t"
    echo "==> $platform, Python ${version}t (free-threaded)"
    "$PIP" download --quiet --only-binary=:all: --implementation cp \
      --platform "$platform" --python-version "$version" --abi "$abi" \
      cffi -d "$OUT" || echo "    (none for Python ${version}t, skipped)"
  done
done
echo "Wheels in $OUT:"
ls -1 "$OUT"
