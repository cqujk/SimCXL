#!/usr/bin/env python3
"""Build static gem5-ROI and native-validation memory benchmark variants."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
UPSTREAM_URL = "https://www.cs.virginia.edu/stream/FTP/Code/stream.c"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build(output, cc="gcc"):
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    common = [cc, "-O2", "-static", "-std=c11", "-Wall", "-Wextra", "-Werror",
              "-fno-tree-vectorize", "-ffp-contract=off", "-mno-avx", "-Wl,-z,noexecstack"]
    source = HERE / "THLink_mem_bench.c"
    builds = []
    for native in (False, True):
        target = output / ("THLink_mem_bench_native" if native else "THLink_mem_bench")
        command = [*common, "-o", str(target), str(source)]
        if not native:
            command += ["-DUSE_M5OPS", "-I" + str(ROOT / "include"),
                        str(ROOT / "util/m5/src/abi/x86/m5op.S")]
        command += ["-lm"]
        subprocess.run(command, cwd=ROOT, check=True)
        builds.append({"binary": str(target), "native": native,
                       "sha256": digest(target), "command": command})
    inputs = [source, ROOT / "include/gem5/m5ops.h",
              ROOT / "include/gem5/asm/generic/m5ops.h",
              ROOT / "util/m5/src/abi/x86/m5op.S"]
    files = {str(path.relative_to(ROOT)): digest(path) for path in inputs}
    upstream = HERE / "upstream/stream.c"
    if upstream.exists():
        files[str(upstream.relative_to(ROOT))] = digest(upstream)
    manifest = {"benchmark": "STREAM-derived scalar / lmbench-inspired pointer ring",
                "standard_stream_compliant": False,
                "lmbench_original_binary": False,
                "sources": files, "stream_reference_url": UPSTREAM_URL,
                "compiler": subprocess.check_output([cc, "--version"], text=True).splitlines()[0],
                "upstream_reference_downloaded": upstream.exists(),
                "builds": builds}
    (output / "build-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "output/benchmarks/bin")
    parser.add_argument("--cc", default="gcc")
    args = parser.parse_args()
    print(json.dumps(build(args.output, args.cc), indent=2))


if __name__ == "__main__":
    main()
