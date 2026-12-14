#!/usr/bin/env bash
# Build the x86 Linux guest against the existing THLinkSIM Kconfig baseline.
# External sources and images retain their names. Override LINUX_SOURCE,
# KERNEL_BASELINE, KERNEL_BUILD and DCD_ARTIFACT for an existing artifact tree;
# LINUX_UAPI_HEADER and EXTERNAL_OBJECTS_CONFIG are optional explicit overrides.
set -euo pipefail
repo=$(cd -- "$(dirname -- "$0")/.." && pwd)
project=$(cd -- "$repo/.." && pwd)
source_tree=${LINUX_SOURCE:-"$project/linux-6.12"}
baseline=${KERNEL_BASELINE:-"$project/artifacts/THLink-linux-v1"}
build=${KERNEL_BUILD:-"$baseline/build"}
out=${DCD_ARTIFACT:-"$project/artifacts/THLink-dcd"}
if [[ -x "$baseline/host-tools/usr/bin/bison" ]]; then
    export PATH="$baseline/host-tools/usr/bin:$PATH"
    export BISON_PKGDATADIR="$baseline/host-tools/usr/share/bison"
fi
mkdir -p "$build" "$out/boot" "$out/include/linux"
uapi_args=(--linux-source "$source_tree")
if [[ -n "${LINUX_UAPI_HEADER:-}" ]]; then
    uapi_args+=(--linux-uapi-header "$LINUX_UAPI_HEADER")
fi
objects_symbol=${EXTERNAL_OBJECTS_CONFIG:-$(python3 "$repo/scripts/export_THLink_uapi.py" \
    "${uapi_args[@]}" --print-config-symbol)}
if [[ ! -e "$build/.config" ]]; then
    install -m644 "$baseline/boot/config" "$build/.config"
    make -C "$source_tree" O="$build" olddefconfig
fi
if ! grep -Fxq "$objects_symbol=y" "$build/.config"; then
    echo "Enable $objects_symbol=y in the external guest kernel configuration." >&2
    exit 1
fi
make -C "$source_tree" O="$build" -j"${JOBS:-4}" vmlinux
install -m644 "$build/vmlinux" "$build/System.map" "$out/boot/"
install -m644 "$build/.config" "$out/boot/config"
python3 "$repo/scripts/export_THLink_uapi.py" "${uapi_args[@]}" \
    --output "$out/include/linux/THLinksim.h"
(
    cd "$out"
    sha256sum boot/vmlinux boot/config boot/System.map include/linux/THLinksim.h > SHA256SUMS
)
echo "DCD guest kernel: $out/boot/vmlinux"
