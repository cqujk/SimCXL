#!/usr/bin/env python3
"""Fast data-integrity/CLI tests, never interpreted as THLink performance."""
import argparse
import json
from pathlib import Path
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args()
    binary = str(args.binary.resolve())
    cases = [
        ["--benchmark", "stream", "--bytes", str(3 * 4096), "--iterations", "3"],
        ["--benchmark", "chase", "--bytes", "16384", "--steps", "2051", "--pattern", "stride"],
        ["--benchmark", "chase", "--bytes", "16384", "--steps", "2051", "--pattern", "random", "--seed", "7"],
    ]
    for options in cases:
        result = subprocess.run([binary, "--allocate-local", *options],
                                text=True, capture_output=True, check=True)
        lines = [line.removeprefix("THLink_BENCH_RESULT ") for line in result.stdout.splitlines()
                 if line.startswith("THLink_BENCH_RESULT ")]
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["validation"] is True and record["elapsed_ns"] > 0
        if record["benchmark"] == "stream":
            assert [k["name"] for k in record["kernels"]] == ["Copy", "Scale", "Add", "Triad"]
            assert all(k["bandwidth_MBps"] > 0 and len(k["timings_ns"]) == 3 for k in record["kernels"])
        else:
            assert record["slots"] == 256 and record["checksum"] % 64 == 0
        print("NATIVE DATA CHECK PASS", " ".join(options))
    for options in (["--benchmark", "stream", "--bytes", "4096"],
                    ["--benchmark", "chase", "--bytes", "4096", "--stride", "63"],
                    ["--benchmark", "chase", "--bytes", "4096", "--steps", "0"]):
        result = subprocess.run([binary, "--allocate-local", *options], capture_output=True)
        assert result.returncode != 0
        print("NATIVE INVALID INPUT CHECK PASS", " ".join(options))


if __name__ == "__main__":
    main()
