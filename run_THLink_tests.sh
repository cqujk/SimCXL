#!/usr/bin/env bash
# Run the six big-node acceptance cases using the current server checkout.
set -Eeuo pipefail

usage() {
    cat <<'EOF'
Usage: /path/to/SimTHLink/run_THLink_tests.sh [--check | --help]

No arguments: check inputs, build the simulator and current guest, then run all
six cases with ATOMIC boot -> TIMING, one core, and 1 GiB host/device memory.
--check: verify tools, resources and optional manifest; do not build or simulate.

Environment overrides:
  THLINK_INPUT_DIR     Default: ../THLink-inputs beside the checkout
                       Must contain vmlinux and THLink-acceptance.img
  THLINK_JOBS          Simulator build jobs (default: 4)
  THLINK_BOOT_TIMEOUT  Linux boot timeout in seconds (default: 2400)
  THLINK_TEST_TIMEOUT  Test timeout in seconds (default: 1200)

Each run keeps its guest snapshot, build logs and simulation reports under
output/validation/THLink-server-*. Only all six passing cases return zero.
EOF
}

die() { printf 'ERROR: %s\n' "$*" >&2; exit 2; }

check_only=0
case "${1:-}" in
    '') [[ $# -eq 0 ]] || die "Unexpected arguments; use --help" ;;
    --check) [[ $# -eq 1 ]] || die "Unexpected arguments; use --help"; check_only=1 ;;
    --help|-h) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
esac

repo_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
input_dir="${THLINK_INPUT_DIR:-$repo_dir/../THLink-inputs}"
jobs="${THLINK_JOBS:-4}"
boot_timeout="${THLINK_BOOT_TIMEOUT:-2400}"
test_timeout="${THLINK_TEST_TIMEOUT:-1200}"
[[ "$jobs" =~ ^[1-9][0-9]*$ ]] || die "THLINK_JOBS must be a positive integer"
for value in "$boot_timeout" "$test_timeout"; do
    [[ "$value" =~ ^[1-9][0-9]*$ ]] || die "Timeouts must be positive integer seconds"
done
for tool in python3 scons make g++ strip flock tee mktemp date git; do
    command -v "$tool" >/dev/null || die "Required command is missing: $tool"
done
[[ -d "$input_dir" ]] || die "Input directory does not exist: $input_dir"
input_dir="$(cd -- "$input_dir" && pwd -P)"
kernel="$input_dir/vmlinux"
disk="$input_dir/THLink-acceptance.img"
for resource in "$kernel" "$disk"; do
    [[ -f "$resource" && -r "$resource" && -s "$resource" ]] || die "Input is missing, empty or unreadable: $resource"
done
cd -- "$repo_dir"
python3 - "$input_dir" <<'PY'
import hashlib
import json
import platform
import sys
from pathlib import Path

if sys.version_info < (3, 8):
    raise SystemExit("Python 3.8 or newer is required")
if platform.machine() != "x86_64":
    raise SystemExit("This entry point requires an x86-64 Linux build host")
inputs = Path(sys.argv[1])
manifest_path = inputs / "manifest.json"
manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
for kind, name in (("kernel", "vmlinux"), ("disk", "THLink-acceptance.img")):
    path = inputs / name
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    expected = manifest.get(kind, {}).get("sha256")
    if expected is not None and digest != expected:
        raise SystemExit("Input SHA-256 differs from manifest: " + str(path))
    print("Verified {}: {}".format(name, digest), flush=True)
PY
if (( check_only )); then
    printf 'Preflight passed. Default run: %s/run_THLink_tests.sh\n' "$repo_dir"
    exit 0
fi

output_base="$repo_dir/output/validation"
mkdir -p -- "$output_base"
exec 9>"$output_base/.THLink-server-tests.lock"
flock -n 9 || die "Another one-click THLink test is running in this checkout"
stamp="$(TZ=Asia/Shanghai date +%Y%m%d-%H%M%S)"
run_dir="$(mktemp -d "$output_base/THLink-server-$stamp-XXXXXX")"
stage="simulator build"
on_exit() {
    status=$?
    if (( status != 0 )); then
        printf '\nTHLink test stopped during %s (exit %s).\nLogs: %s\n' "$stage" "$status" "$run_dir" >&2
    fi
}
trap on_exit EXIT
printf 'Run directory: %s\n' "$run_dir"
printf 'Building current checkout; ATOMIC Linux boot can take about 20 minutes.\n'

config="build/THLink/gem5.build/config"
if [[ ! -f "$config" ]]; then
    scons defconfig build/THLink build_opts/X86 2>&1 | tee "$run_dir/configure.log"
fi
if ! python3 - "$config" <<'PY'
import sys
from pathlib import Path
lines = Path(sys.argv[1]).read_text().splitlines()
sys.exit(0 if "RUBY_PROTOCOL_THLink_MESI_TWO_LEVEL=y" in lines else 1)
PY
then
    scons setconfig build/THLink RUBY_PROTOCOL_THLink_MESI_TWO_LEVEL=y 2>&1 | tee -a "$run_dir/configure.log"
fi
scons build/THLink/gem5.opt -j"$jobs" 2>&1 | tee "$run_dir/build.log"
[[ -x build/THLink/gem5.opt ]] || die "Simulator build did not produce an executable"

stage="guest build"
make -B -C tests/THLink_tests acceptance CXX=g++ LDFLAGS=-static 2>&1 | tee "$run_dir/guest-build.log"
guest="$run_dir/THLink_acceptance"
strip --strip-all -o "$guest" tests/THLink_tests/THLink_acceptance
python3 - "$run_dir" "$kernel" "$disk" "$guest" <<'PY'
import datetime
import hashlib
import json
import subprocess
import sys
from pathlib import Path

run_dir, kernel, disk, guest = map(Path, sys.argv[1:])
def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()
metadata = {
    "started": datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).isoformat(),
    "source_commit": git("rev-parse", "HEAD"),
    "tracked_changes": git("status", "--porcelain", "--untracked-files=no"),
    "compiler": subprocess.check_output(["g++", "--version"], text=True).splitlines()[0],
    "guest_origin": "Current checkout; forced static build, stripped into this run directory",
    "resources": {name: {"path": str(path), "bytes": path.stat().st_size,
                         "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                  for name, path in (("kernel", kernel), ("disk", disk), ("guest", guest))},
}
(run_dir / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
PY

stage="six-case full-system acceptance"
python3 -u scripts/run_THLink_acceptance.py \
    --kernel "$kernel" --disk-image "$disk" --guest-binary "$guest" \
    --outdir "$run_dir/simulation" --case all \
    --boot-cpu ATOMIC --test-cpu TIMING --cores 1 --clock 2.4GHz \
    --host-memory 1GiB --device-memory 1GiB \
    --kernel-arg init=/init --kernel-arg rootfstype=ext4 \
    --kernel-arg quiet --kernel-arg loglevel=3 \
    --boot-timeout "$boot_timeout" --test-timeout "$test_timeout" \
    2>&1 | tee "$run_dir/runner.log"

stage="result verification"
python3 - "$run_dir" <<'PY'
import json
import sys
from pathlib import Path

run_dir = Path(sys.argv[1])
report_path = run_dir / "simulation/result.json"
result = json.loads(report_path.read_text())
guest = result.get("guest_result", {})
expected_cases = {"load-store", "atomics", "dma-read", "dma-write", "coherence-host", "coherence-device"}
expected_atomics = {op + width for op in ("ADD", "AND", "OR", "XOR", "CSWAP") for width in ("32", "64")}
metadata = json.loads((run_dir / "metadata.json").read_text())
if not (result.get("passed") is True and result.get("returncode") == 0
        and guest.get("passed") is True and result.get("case") == "all"
        and set(guest.get("cases_passed", [])) == expected_cases
        and len(guest.get("cases_passed", [])) == 6
        and set(guest.get("atomic_variants_passed", [])) == expected_atomics
        and len(guest.get("atomic_variants_passed", [])) == 10
        and result.get("guest_sha256") == metadata["resources"]["guest"]["sha256"]):
    raise SystemExit("FAIL: incomplete or mismatched six-case result: " + str(report_path))
print("\nPASS: THLink 6/6 cases, 10/10 atomic variants")
print("Results: " + str(report_path))
print("Guest console: " + str(run_dir / "simulation/board.pc.com_1.device"))
PY
