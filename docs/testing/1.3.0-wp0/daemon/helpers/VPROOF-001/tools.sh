#!/bin/bash
set -euo pipefail
# On WSL Ubuntu 26.04, extract the missing filesystem tools privately.
out=${1:-"$HOME/nca130-fixture"}
mkdir -p "$out/tools"
cd "$out/tools"
apt-get download xfsprogs libinih1 acl
for file in ./*.deb; do dpkg-deb -x "$file" .; done
LD_LIBRARY_PATH=$PWD/usr/lib/x86_64-linux-gnu ./usr/sbin/mkfs.xfs -V
