# CPU-executed memory benchmark variants

`THLink_mem_bench.c` runs ordinary scalar CPU loads/stores, with a fixed virtual
mapping installed by the gem5 SE host configuration. It is not a synthetic
THLink transaction generator.

- `stream`: Copy, Scale, Add and Triad kernels derived from the official
  STREAM definitions. Allocation, scalar volatile access, timings, ROI and
  JSON reporting are custom. Small experiments do not meet the standard
  STREAM minimum element count and must be reported as **STREAM variants**.
- `chase --pattern stride`: a reverse fixed-stride pointer ring inspired by
  `lat_mem_rd`.
- `chase --pattern random`: a seeded permutation of cacheline slots, forming
  one verified cycle; each next load depends on the previous returned pointer.
  It is not the original lmbench binary and is reported separately.

`--bytes` is the complete mapped data span. STREAM divides it into three
equal arrays, each page aligned, so it must be divisible by 12,288. Pointer
chase requires at least two slots and a total span divisible by its stride.
No benchmark data allocation/mmap occurs in formal SE runs. Initialization,
pointer-ring validation/warmup and final data checks are outside the m5 ROI.
STREAM ROI includes iteration zero but rate reporting discards that first
iteration; raw per-kernel timings are retained. MB/s is decimal (10^6 B/s).
Timers use `CLOCK_MONOTONIC`, which must be supplied by the simulator's virtual
time in the SE run; native self-test timings are never THLink results.

Build with:

```sh
python3 tests/THLink_tests/benchmarks/build.py --output output/benchmarks/bin
python3 tests/THLink_tests/benchmarks/test_native.py \
  --binary output/benchmarks/bin/THLink_mem_bench_native
```

The formal binary uses gem5 `m5_work_begin/end`; the native binary disables
those opcodes and requires `--allocate-local` for an ordinary hosted run.
`build-manifest.json` records compiler commands, executable/source SHA-256s,
and the reference URL. The measured executable uses the custom driver above;
it is not the upstream STREAM executable.

An optional licensed upstream reference can be fetched with:

```sh
python3 tests/THLink_tests/benchmarks/fetch_upstream.py
```

The initial environment could not connect to the official site (timeout) or
its raw GitHub mirror (connection refused). Therefore no upstream source or
invented upstream SHA is claimed in this checkout. On a successful later
download, `upstream/stream.c` retains the original license and `source.json`
records its origin, byte count and SHA-256. `--sha256 EXPECTED` enforces an
already reviewed reference hash. The download is not needed to build/run
the explicitly identified custom variants.
