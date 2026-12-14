#!/usr/bin/env bash
# Boot local guest files; all disk writes stay in gem5's COW overlay.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
mode="${1:-asic}"
if (( $# )); then shift; fi
case "$mode" in
    asic) is_asic=True ;;
    fpga) is_asic=False ;;
    *) echo "Usage: bash scripts/test_fs_wsl.sh [asic|fpga] [gem5-config options]" >&2; exit 2 ;;
esac
out="${OUTDIR:-$PWD/output/validation/fs-THLink-$mode-$(date +%Y%m%d-%H%M%S)-$$}"
mkdir -p "$(dirname "$out")"
if ! mkdir "$out"; then
    echo "Choose a new OUTDIR; existing contents are preserved: $out" >&2
    exit 2
fi
echo "Full-system test output: $out"
timeout --signal=INT --kill-after=15s "${TIMEOUT_SECONDS:-600}s" \
    build/X86/gem5.opt -d "$out" tests/THLink_tests/type3_fs_smoke.py \
    --is-asic "$is_asic" --THLink-size "${THLink_SIZE:-1GiB}" "$@" \
    2>&1 | tee "$out/host.log"
python3 - "$out" <<'PY'
import json
import sys
from pathlib import Path

out = Path(sys.argv[1])
result = json.loads((out / 'fs-result.json').read_text())
assert result['exits'] == 2
assert result['cause'] == 'm5_exit instruction encountered'
assert result['guest_pass_marker']
assert result['guest_THLink_driver_loaded']
assert result['guest_THLink_node_present']
assert result['final_index'] == result['expected_final_index'] == 36864
assert result['controller_requests'] > 0 and result['controller_responses'] > 0
print(f"PASS: full-system THLink test; report: {out / 'fs-result.json'}")
PY
