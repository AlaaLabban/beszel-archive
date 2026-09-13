#!/usr/bin/env bash
# Rebuild the beszel-archive image from a clean upstream checkout + the patch.
# Usage: ./build.sh [upstream tag]   (default: the tag below)
set -euo pipefail
TAG="${1:-v0.19.0}"
HERE="$(cd "$(dirname "$0")" && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

git clone -q --depth 1 --branch "$TAG" https://github.com/henrygd/beszel.git "$WORK/src"
git -C "$WORK/src" apply --check "$HERE/beszel-archive.patch"
git -C "$WORK/src" apply "$HERE/beszel-archive.patch"
cp "$HERE/Dockerfile" "$WORK/src/Dockerfile"
docker build -t "beszel-archive:${TAG#v}" -t beszel-archive:local "$WORK/src"
echo "built beszel-archive:${TAG#v} (also tagged :local)"
