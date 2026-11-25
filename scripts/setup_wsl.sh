#!/usr/bin/env bash
# Install build dependencies on Ubuntu (run once, then build as a normal user).
set -euo pipefail
if (( EUID == 0 )); then
    apt=(apt-get)
else
    apt=(sudo apt-get)
fi
"${apt[@]}" update
"${apt[@]}" install -y --no-install-recommends \
    build-essential git m4 scons zlib1g-dev libprotobuf-dev \
    protobuf-compiler libprotoc-dev libgoogle-perftools-dev python3-dev \
    python-is-python3 libboost-all-dev pkg-config libpng-dev python3-venv \
    libhdf5-dev libcapstone-dev libelf-dev lld numactl
echo "Dependencies installed. Next: bash scripts/build_wsl.sh"
