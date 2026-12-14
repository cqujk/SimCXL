"""Verify native SimTHLink Type-3 logic inside the four-process fabric device.

No CPUs or guest OS are required. Simple media calibrates the exact 15ns/60ns
native protocol pipeline; DDR media exercises the original DDR5 two-channel or
DDR4 single-channel path. The legacy THLink_fabric_runner.py still defaults to its
unmodified direct SimpleMemory backend and original timing expectations.
"""

import argparse
import json
import math
import os
from pathlib import Path
import sys

from THLink_fabric_runner import minimum_ring, run_case
from THLink_fabric_stop_runner import main as run_coordinated_stop


def namespace(args, **updates):
    values = vars(args).copy()
    values.update(device_backend="simTHLink", native_queue_size=None,
                  require_backend_retry=False, sync_interval="10ns", sync_interval_ps=10000)
    values.update(updates)
    return argparse.Namespace(**values)


def main():
    repo = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gem5", type=Path, default=repo / "build/X86/gem5.opt")
    parser.add_argument("--output", type=Path, default=repo / "output/validation/THLink-native-type3")
    parser.add_argument("--modes", default="asic,fpga")
    parser.add_argument("--media", default="simple,ddr")
    parser.add_argument("--depths", default="2,1")
    parser.add_argument("--cases", default="baseline,late-start,pause")
    parser.add_argument("--transactions", type=int, default=16)
    parser.add_argument("--stop-tick", type=int, default=50000000)
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--late-start-seconds", type=float, default=0.2)
    parser.add_argument("--pause-wall-ms", type=int, default=200)
    parser.add_argument("--skip-pressure", action="store_true")
    parser.add_argument("--skip-short-sync", action="store_true")
    parser.add_argument("--skip-coordinated-stop", action="store_true")
    args = parser.parse_args()
    modes, media, cases = args.modes.split(","), args.media.split(","), args.cases.split(",")
    try:
        depths = [int(value) for value in args.depths.split(",")]
    except ValueError:
        parser.error("depths must be comma-separated integers")
    if not modes or any(m not in ("asic", "fpga") for m in modes):
        parser.error("modes must contain asic/fpga")
    if not media or any(m not in ("simple", "ddr") for m in media):
        parser.error("media must contain simple/ddr")
    if not depths or any(d < 1 or d > 256 for d in depths):
        parser.error("depths must be in [1,256]")
    if not cases or cases[0] != "baseline" or any(c not in ("baseline", "late-start", "pause") for c in cases):
        parser.error("cases must start with baseline and contain baseline/late-start/pause")
    if not 3 <= args.transactions <= 1024 or args.stop_tick <= 1000000:
        parser.error("transactions must be [3,1024] for channel coverage; stop-tick must exceed 1us")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("timeout must be finite and positive")
    if not math.isfinite(args.late_start_seconds) or args.late_start_seconds < 0:
        parser.error("late-start delay must be finite and nonnegative")
    if not 0 <= args.pause_wall_ms < 2**32:
        parser.error("pause-wall-ms must fit uint32")
    binary = args.gem5.resolve()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error(f"gem5 executable is missing or not executable: {binary}")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    config = Path(__file__).with_name("THLink_fabric.py").resolve()
    summary, calibration = [], {}
    invocation = [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]]
    (output / "invocation.json").write_text(json.dumps(invocation, indent=2) + "\n")

    for mode in modes:
        for memory in media:
            for depth in depths:
                scenario = namespace(args, native_mode=mode, native_media=memory)
                baseline = None
                for case in cases:
                    path = output / mode / memory / f"depth{depth}" / case
                    result = run_case(binary, config, path, depth, minimum_ring(depth, 10000), scenario, case)
                    if baseline is None:
                        baseline = result
                    elif result != baseline:
                        raise RuntimeError(f"native {mode}/{memory}/depth{depth}: wall-clock variation changed virtual results")
                    summary.append({"mode": mode, "media": memory, "depth": depth,
                                    "case": case, "verified": True, "report": str(path / "verified.json")})
                    if memory == "simple" and depth == 2 and case == "baseline":
                        calibration[mode] = [result["results"][f"host{i}"]["tester"]["first_response"]
                                             for i in range(2)]
                    print(f"NATIVE THLink {mode} {memory} depth={depth} {case} PASS", flush=True)

        if not args.skip_pressure:
            scenario = namespace(args, native_mode=mode, native_media="simple",
                                 native_queue_size=1, require_backend_retry=True)
            path = output / mode / "native-queue1"
            run_case(binary, config, path, 2, minimum_ring(2, 10000), scenario, "baseline")
            summary.append({"mode": mode, "media": "simple", "depth": 2,
                            "case": "native-queue1", "verified": True,
                            "report": str(path / "verified.json")})
            print(f"NATIVE THLink {mode} native queue1 retry PASS", flush=True)

        if not args.skip_coordinated_stop:
            memory = "ddr" if "ddr" in media else "simple"
            path = output / mode / "coordinated-stop"
            run_coordinated_stop([
                "--gem5", str(binary), "--output", str(path), "--device-backend", "simTHLink",
                "--native-mode", mode, "--native-media", memory,
                "--transactions", str(args.transactions), "--minimum-tick", str(max(50000000, args.stop_tick)),
                "--timeout", str(max(120.0, args.timeout)),
            ])
            summary.append({"mode": mode, "media": memory, "case": "coordinated-stop",
                            "verified": True, "report": str(path / "verified.json")})

    if set(calibration) == {"asic", "fpga"}:
        deltas = [b - a for a, b in zip(calibration["asic"], calibration["fpga"])]
        if deltas != [90000, 90000]:
            raise RuntimeError(f"native protocol mode change did not add exactly 90ns: {calibration}")
        summary.append({"case": "asic-fpga-native-latency-delta", "delta_ps": deltas,
                        "calibration_ps": calibration, "verified": True})
        print("NATIVE THLink ASIC/FPGA two-way protocol delta=90ns PASS", flush=True)

    if not args.skip_short_sync:
        mode = modes[0]
        scenario = namespace(args, native_mode=mode, native_media="simple",
                             sync_interval="5ns", sync_interval_ps=5000)
        path = output / mode / "short-sync"
        run_case(binary, config, path, 2, minimum_ring(2, 5000), scenario, "baseline")
        summary.append({"mode": mode, "media": "simple", "depth": 2,
                        "case": "5ns-sync", "ring_entries": 17, "verified": True,
                        "report": str(path / "verified.json")})
        print(f"NATIVE THLink {mode} 5ns sync/minimum ring17 PASS", flush=True)

    (output / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    print("SIMBRICKS NATIVE TYPE3 FOUR-PROCESS PASS", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
