#!/usr/bin/env bash
# No guest kernel/disk or sudo; three small unit fixtures are cached once.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
gem5="$PWD/build/X86/gem5.opt"
if [[ ! -x "$gem5" ]]; then
    echo "Missing $gem5; run bash scripts/build_wsl.sh first." >&2
    exit 1
fi
out="$PWD/output/validation"
mkdir -p "$out"
python3 scripts/prepare_pyunit_resources.py 2>&1 | tee "$out/fixtures.log"

"$gem5" -d "$out/hello" configs/learning_gem5/part1/simple.py \
    2>&1 | tee "$out/hello.log"
grep -q "Hello world!" "$out/hello.log"
grep -q "exiting with last active thread context" "$out/hello.log"

"$gem5" -d "$out/THLink-asic" tests/THLink_tests/type3_smoke.py \
    2>&1 | tee "$out/THLink-asic.log"
grep -q "PASS" "$out/THLink-asic.log"

"$gem5" -d "$out/THLink-fpga" tests/THLink_tests/type3_smoke.py --is-asic False \
    2>&1 | tee "$out/THLink-fpga.log"
grep -q "PASS" "$out/THLink-fpga.log"

(
    cd tests
    "$gem5" -d "$out/pyunit" run_pyunit.py
) 2>&1 | tee "$out/pyunit.log"

echo "PASS: Hello, THLink ASIC/FPGA, and the complete Python unit suite."
