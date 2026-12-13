#!/usr/bin/env bash
# Build the x86 Linux guest against the existing CXLSIM Kconfig baseline.
set -euo pipefail
project=$(cd -- "$(dirname -- "$0")/../.." && pwd)
source_tree=${LINUX_SOURCE:-"$project/linux-6.12"}
baseline="$project/artifacts/cxl-linux-v1"
build=${KERNEL_BUILD:-"$baseline/build"}
out=${DCD_ARTIFACT:-"$project/artifacts/cxl-dcd"}
if [[ -x "$baseline/host-tools/usr/bin/bison" ]]; then
    export PATH="$baseline/host-tools/usr/bin:$PATH"
    export BISON_PKGDATADIR="$baseline/host-tools/usr/share/bison"
fi
mkdir -p "$build" "$out/boot" "$out/include/linux"
if [[ ! -e "$build/.config" ]]; then
    install -m644 "$baseline/boot/config" "$build/.config"
    make -C "$source_tree" O="$build" olddefconfig
fi
if ! grep -qx CONFIG_CXLSIM_OBJECTS=y "$build/.config"; then
    echo 'Enable CONFIG_CXLSIM_OBJECTS=y in the guest kernel configuration.' >&2
    exit 1
fi
make -C "$source_tree" O="$build" -j"${JOBS:-4}" vmlinux
install -m644 "$build/vmlinux" "$build/System.map" "$out/boot/"
install -m644 "$build/.config" "$out/boot/config"
install -m644 "$source_tree/include/uapi/linux/cxlsim.h" "$out/include/linux/"
(
    cd "$out"
    sha256sum boot/vmlinux boot/config boot/System.map include/linux/cxlsim.h > SHA256SUMS
)
echo "DCD guest kernel: $out/boot/vmlinux"
