#!/usr/bin/env bash
# Build the local gem5 23.1 adapter against a separate SimBricks checkout.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
simbricks_root="${SIMBRICKS_ROOT:-$(realpath ../simbricks)}"
jobs="${JOBS:-2}"
if [[ ! "$jobs" =~ ^[1-9][0-9]*$ ]]; then
    echo "JOBS must be a positive integer" >&2
    exit 2
fi
if [[ ! -f "$simbricks_root/lib/simbricks/base/if.h" ]]; then
    echo "Set SIMBRICKS_ROOT to a SimBricks source checkout" >&2
    exit 2
fi
make -C "$simbricks_root" -j"$jobs" lib/libsimbricks.a
export CPATH="$simbricks_root/lib${CPATH:+:$CPATH}"
export LIBRARY_PATH="$simbricks_root/lib${LIBRARY_PATH:+:$LIBRARY_PATH}"
export CCFLAGS_EXTRA="-I$simbricks_root/lib ${CCFLAGS_EXTRA:-}"
export LINKFLAGS_EXTRA="-L$simbricks_root/lib ${LINKFLAGS_EXTRA:-}"
mkdir -p output/validation/simbricks-port
scons build/X86/gem5.opt --linker=lld -j"$jobs" "$@" 2>&1 \
    | tee output/validation/simbricks-port/build.log
# Existing build directories can retain a sparse Kconfig file while new
# defaults are active. Check the resulting executable, which is authoritative.
build/X86/gem5.opt -c \
    'from m5.defines import buildEnv; from m5.objects import SimBricksEthernet, SimBricksMem, SimBricksPci, SimBricksEthernetTest, THLinkHostAdapter, THLinkSwitch, THLinkMemoryDevice, THLinkFabricFrontend, SimBricksTHLinkFabricTest, THLinkPbrHostAdapter, THLinkStaticPbrSwitch, THLinkPooledMemoryDevice; assert buildEnv["USE_SIMBRICKS"]; print("SIMBRICKS BUILD CHECK PASS")' \
    2>&1 | tee output/validation/simbricks-port/build-check.log
