#!/usr/bin/env bash
# Build in WSL's Linux filesystem; keep parallelism bounded by available RAM.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
mkdir -p output/validation
# ZIP archives copied through Windows can lose Unix executable mode bits.
chmod +x build_tools/*.py ext/Kconfiglib/*.py util/cpt_upgrader.py
chmod +x ext/libelf/native-elf-format
jobs="${JOBS:-3}"
if [[ ! "$jobs" =~ ^[1-9][0-9]*$ ]]; then
    echo "JOBS must be a positive integer" >&2
    exit 2
fi
scons build/X86/gem5.opt --linker=lld -j"$jobs" "$@" 2>&1 \
    | tee output/validation/build.log
if [[ ! -x build/X86/gem5.opt ]]; then
    echo "SCons finished without producing build/X86/gem5.opt" >&2
    exit 1
fi
build/X86/gem5.opt --help > output/validation/gem5-help.txt
