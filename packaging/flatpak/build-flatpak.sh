#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Builds dist/Twigpad-<version>-x86_64.flatpak: a single-file Flatpak bundle to
# share outside Flathub. Installing it needs the KDE 5.15-25.08 runtime, which
# Flatpak fetches from Flathub by itself (the bundle names the Flathub repo).
#
#   packaging/flatpak/build-flatpak.sh [OUTPUT_DIR]
#
# Needs flatpak and either flatpak-builder or the org.flatpak.Builder app
# (flatpak install --user flathub org.flatpak.Builder). The SDK, runtime and
# PyQt base app are installed from Flathub for the user when missing.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MANIFEST="$ROOT/packaging/flatpak/com.warlordsoftwares.twigpad.yml"
OUT="${1:-$ROOT/dist}"
WORK="$ROOT/build/flatpak"
APP_ID="com.warlordsoftwares.twigpad"
BRANCH="stable"
FLATHUB_REPO="https://dl.flathub.org/repo/flathub.flatpakrepo"

die() { echo "build-flatpak: $*" >&2; exit 1; }
step() { echo "==> $*"; }

[ "$(uname -m)" = "x86_64" ] || die "only x86_64 bundles are built (this machine is $(uname -m))"
command -v flatpak >/dev/null 2>&1 || die "'flatpak' is missing. Install it with: sudo apt install flatpak"
if command -v flatpak-builder >/dev/null 2>&1; then
    BUILDER=(flatpak-builder)
elif flatpak info org.flatpak.Builder >/dev/null 2>&1; then
    BUILDER=(flatpak run org.flatpak.Builder)
else
    die "flatpak-builder is missing. Install it with: flatpak install --user flathub org.flatpak.Builder"
fi
flatpak remotes --columns=name | grep -qx flathub \
    || die "the flathub remote is missing. Add it with: flatpak remote-add --user --if-not-exists flathub $FLATHUB_REPO"

VERSION="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$ROOT/src/twigpad/__init__.py")"
[ -n "$VERSION" ] || die "could not read __version__ from src/twigpad/__init__.py"
NAME="Twigpad-${VERSION}-x86_64.flatpak"

mkdir -p "$OUT" "$WORK"
# OSTree refuses to write a repository when under 3% of the disk is free; this
# repository is a temporary one, so let it fill up to the last 500 MB.
if [ ! -d "$WORK/repo/objects" ]; then
    rm -rf "$WORK/repo"
    flatpak run --command=ostree org.flatpak.Builder init --mode=archive-z2 --repo="$WORK/repo" 2>/dev/null \
        || ostree init --mode=archive-z2 --repo="$WORK/repo"
fi
flatpak run --command=ostree org.flatpak.Builder config --repo="$WORK/repo" set core.min-free-space-size 500MB 2>/dev/null \
    || ostree config --repo="$WORK/repo" set core.min-free-space-size 500MB
step "Building $APP_ID $VERSION"
"${BUILDER[@]}" --user --install-deps-from=flathub --force-clean --disable-rofiles-fuse \
    --state-dir="$WORK/state" --repo="$WORK/repo" --default-branch="$BRANCH" \
    "$WORK/build" "$MANIFEST"
rm -rf "$WORK/build"              # the repo keeps the result; free the disk space

step "Packing $NAME"
rm -f "$OUT/$NAME"
flatpak build-bundle --runtime-repo="$FLATHUB_REPO" "$WORK/repo" "$OUT/$NAME" "$APP_ID" "$BRANCH"
[ -f "$OUT/$NAME" ] || die "flatpak build-bundle did not write $OUT/$NAME"
echo "Built $OUT/$NAME"
