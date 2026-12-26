#!/bin/sh
# Builds the AppImage inside Debian 11 (glibc 2.31). A PyInstaller bundle
# only runs where glibc is the same or newer than on the build machine:
# built straight on a current desktop it half-works on older distros
# ("GLIBC_2.xx not found" from some bundled modules) - same caveat as
# packaging/linux-deb/build-in-docker.sh. This one runs on Debian 11+,
# Ubuntu 20.04+, Fedora 41, Arch and newer.
set -eu
cd "$(dirname "$0")/../.."
# -e: a failed step must fail the build, not end in a "successful" chown.
# Python fetches appimagetool: bullseye's curl update is gone from the mirrors.
# libhackrf0/libairspy0 are bundled (AGENTS.md gotcha 55); FALCONSDR_REQUIRE_NATIVE_LIBS=1: a missing one fails the build.
docker run --rm -e FALCONSDR_REQUIRE_NATIVE_LIBS=1 -v "$PWD":/src -w /src python:3.12-slim-bullseye sh -ec "
    # Debian 11 left the mirrors for archive.debian.org (deb.debian.org answered 404 for its security pool, 2026-11).
    printf 'deb http://archive.debian.org/debian bullseye main\\ndeb http://archive.debian.org/debian-security bullseye-security main\\n' > /etc/apt/sources.list
    apt-get -o Acquire::Check-Valid-Until=false update -qq && apt-get install -y -qq binutils file libhackrf0 libairspy0 gcc curl ca-certificates >/dev/null
    curl --proto =https --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal >/dev/null
    . \$HOME/.cargo/env
    python3 -c 'import urllib.request, sys; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' \
      https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-\$(uname -m).AppImage \
      /usr/local/bin/appimagetool
    chmod +x /usr/local/bin/appimagetool
    export APPIMAGE_EXTRACT_AND_RUN=1
    packaging/appimage/build.sh
    chown -R $(id -u):$(id -g) tetra-rs/target ham-rs/target packaging/appimage"
