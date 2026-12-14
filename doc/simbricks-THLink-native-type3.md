# Iteration 1: a CPU-less device using native SimTHLink Type-3 logic

## Scope and preserved baseline

The initial multi-process implementation is preserved at commit `44fae110`
on branch `codex/THLink-fabric-v0`. Its memory endpoint forwards transactions
directly to `SimpleMemory` (through an IOXBar in the full-system endpoint).
The origin URL is now `https://github.com/cqujk/SimCXL.git`. The initial
push could not authenticate; publication is deferred at the user's request.

This iteration is developed separately on `codex/THLink-type3-native-v1`.
It reuses the original SimTHLink Type-3 controller and memory components.
It does not implement a new switch, shared-memory coherence, or runtime
partition reassignment.

## What the original project implements

The repository's original README describes THLink.io for Classic and Ruby,
THLink.mem for Classic and Ruby, and THLink.cache for Ruby. It includes Type-1
and Type-2 accelerator examples as well as the Type-3 memory expander.
This iteration reuses the Classic Type-3 path; it does not revalidate the
Ruby accelerators or claim that every part of the THLink specification is
implemented.

| Original component | Implemented behavior relevant to this iteration |
| --- | --- |
| `src/mem/THLink_bridge.*` | Host-side THLink range recognition, command marking, bridge/protocol delay, bounded request/response buffering, and native gem5 retry handling. |
| `src/dev/x86/THLink_mem_ctrl.*` | `THLinkMemCtrl`: separate request/response queues, response-capacity reservation when accepting a request, per-direction protocol-processing delay, scheduled queue forwarding, retry callbacks, and traffic/queue/latency statistics. |
| `src/dev/x86/THLinkDevice.py` | PCI identity, controller parameters, `configTHLink()`, and `connectMemory()` wiring to the original `THLinkMemBar`. |
| `src/mem/XBar.py` | `THLinkMemBar`: a native noncoherent interconnect with its own width, forwarding/response delays, and arbitration/backpressure. |
| `src/python/gem5/components/memory/` | Native `MemCtrl`/DRAM interfaces, address-range setup, channel interleaving, DDR5 and DDR4 component configurations. |
| Original board and guest examples | Full-system integration, CPU-less NUMA memory exposure, and guest examples using NUMA allocation or the project's driver. These are software/platform integrations, not a requirement to run a CPU inside the memory-device process. |

The board's original presets are ASIC: 15 ns per controller direction,
48-entry request/response queues, two-channel `DIMM_DDR5_4400`; and FPGA:
60 ns per direction, 36-entry queues, `SingleChannelDDR4_3200`.

Important original boundaries remain:

- `THLinkMemCtrl::recvFunctional()` is a stub. Validation uses timing requests.
- The controller's PIO handlers are basic placeholders; this reuse does not
  add complete DVSEC/HDM decoder/mailbox/LD-management behavior.
- The original `src/mem/protocol/THLink_mem.hh` is empty. Native `Packet`
  command markers and queue timing are not a wire-accurate THLink flit stack.
- The original README explicitly lists ATS and Back-Invalidate as unimplemented.
- The atomic path and timing path are different APIs. This iteration's new
  command-completion check and validation target timing mode.

## No CPU or guest OS, but a minimal gem5 System

The memory endpoint has no CPU, guest kernel, disk image, or program workload.
It runs `Root(full_system=False)` and gem5's normal event loop.

An original `System` object is retained. It supplies requestor IDs, the
cache-line size, physical-memory ownership, and memory initialization.
The inherited `DmaPort` needs this context even when the device issues no DMA.
`THLinkMemCtrl` also inherits from `PciDevice`, which registers with a PCI host
during construction. A minimal `Pc`/`IOXBar` context follows the existing
CPU-less `tests/THLink_tests/type3_smoke.py` precedent.

Thus **no CPU/no guest OS** is supported; **removing the gem5 System and
all PCI context while keeping the original objects unchanged** is not.

## Device data path

```text
Host A/B, with the existing host-side THLinkBridge
  <-> SimBricks links <-> THLinkSwitch <-> SimBricks link
  <-> THLinkMemoryDevice
        message validation, host partition -> DPA, local Packet creation
        |
        +-- THLinkMemCtrl.THLink_rsp_port
              original request/response queues, delay, capacity and retry
              |
              +-- THLinkMemCtrl.mem_req_port
                    |
                    +-- THLinkMemBar (connectMemory)
                          |
                          +-- original DDR5/DDR4 memory controllers
```

The native controller and DRAM objects are reused rather than copied.
The device process does not add a second `THLinkBridge`; the host-side bridge
already models that part of the original path.

The adapter's `request_latency` and `response_latency` remain zero in
these configurations. The original controller supplies its request and
response processing delays. SimBricks link and message-send delays are
separate model terms and remain enabled.

The old direct `simple` backend remains available as a baseline. Native
`simTHLink` mode also supports a fixed-latency SimpleMemory **behind** the
original controller for a controlled latency experiment. This calibration
mode does not stand in for the default native DDR path.

## Command completion and observations

The original timing media returns an ordinary gem5 response, but did not
complete the separate `THLink_cmd` marker. The controller's timing response
entry now validates recognized M2S read/write markers and changes them to
S2MDRS/S2MNDR. It does not call `makeResponse()` a second time or add another
copy of the protocol delay. Unmarked legacy traffic keeps its old behavior.

Native configurations set `THLinkMemoryDevice.require_THLink_response=True`.
The adapter then requires the backend to return the expected S2M marker;
it cannot silently synthesize a successful native command completion.
The old direct-media mode retains its existing marker normalization.

Device results include `backend_request_rejects` and
`backend_retry_callbacks` to distinguish a native backend stall from a
wire-credit stall. Native-controller traffic counters and the actual
configured port chain are checked in addition to returned data.

Completion of all fabric transactions is not sufficient to prove that DDR
has drained. The original `MemCtrl` can acknowledge a queued write before
its DRAM write completes, and reads may be forwarded from that write queue.
The endpoint therefore performs a separate, terminal drain after the fabric
has stopped: it verifies idle state and returned credits, cancels its
SimBricks polling/synchronization events with `quiesceTransport()`, then
calls `m5.drain()` to satisfy the original native drain contract. This operation
cannot resume or reconnect the transport. The common fabric stop Tick and
the local drain completion Tick are recorded separately.

Per-channel backing-store access counts and actual DRAM burst counts are
reported separately. Queue merging and read forwarding mean that these
counters need not be equal. A matching `numWrites` count does not establish
drain completion, and periodic DRAM refresh events may still exist normally.
There is also a boundary inherited from this gem5 version: with default
DRAM powerdown disabled, `allRanksDrained()` does not explicitly inspect
every private `writeDoneEvent`. The result therefore proves the original
DrainManager contract and actual media command issue, rather than claiming
that every internal DRAM completion event has been individually verified.

## Validation and reproduction

From the repository root, build and run the two independent suites:

```bash
JOBS=1 bash scripts/build_simbricks.sh
python3 tests/simbricks/THLink_fabric_runner.py \
    --gem5 build/X86/gem5.opt \
    --output output/validation/THLink-native-legacy-simple
python3 tests/simbricks/THLink_native_runner.py \
    --gem5 build/X86/gem5.opt \
    --output output/validation/THLink-native-type3
```

The native runner launches four separate gem5 processes per scenario:
two deterministic host traffic generators, one switch, and one device.
Each host checks returned data against its own expected pattern, including
different data at the same host physical addresses in the two isolated
partitions. These tests do not boot Linux.

Validation must distinguish the following experiments:

1. The unchanged direct-media baseline and its 220/230 ns first-response oracle.
2. Native-controller calibration with identical fixed-latency media; changing
   the per-direction protocol delay from 15 to 60 ns must add 90 ns to an
   otherwise unqueued round trip, subject to configured clock alignment.
3. The original full DDR presets, including all configured memory channels.
4. Small native queues that produce a real request rejection/retry, shallow
   fabric credit capacity, wall-clock scheduling variation, and drained stop.

The checked-in [validation report](simbricks-THLink-native-validation.json) records the
commands, binary identity, individual outcomes, and scope. A successful
CPU-less deterministic test does not imply a complete two-Linux-host ROI
or standards-control-plane validation. Earlier full-Linux attempts remain
recorded separately in `doc/simbricks-THLink-fs-validation.json`.

Local validation on November 26, 2026 passed all 9 legacy checks, 29 native
four-process scenarios plus the ASIC/FPGA delay-difference check, and both
original 1,000-read Type-3 smoke tests. Generated `config.ini` files were
also checked for the real controller/media port chain, `StubWorkload`,
`full_system=false`, and absence of CPU objects.

| Depth-two first response, absolute simulation time | Host A | Host B |
| --- | ---: | ---: |
| Preserved direct SimpleMemory baseline | 220 ns | 230 ns |
| Native ASIC controller with 30 ns SimpleMemory | 250 ns | 260 ns |
| Native FPGA controller with 30 ns SimpleMemory | 340 ns | 350 ns |
| Original ASIC DDR5 preset, observed | 282 ns | 329 ns |
| Original FPGA DDR4 preset, observed | 369 ns | 415 ns |

The initial host requests start at 100 ns, so these are response timestamps,
not durations. Only the fixed-media calibration isolates the protocol-delay
difference; the full presets also differ in DDR type and channel count.
Each normal scenario completes 66 transactions: 34 reads and 32 writes,
with adapter, original controller, and media-request accounting agreeing.
ASIC DDR5 issues 16 write bursts on each channel; FPGA DDR4 issues 32 on
its single channel. Native queue-size-one scenarios record 66 ASIC and
127 FPGA backend rejection/retry pairs, rather than merely wire-credit stalls.

The Linux fabric launcher uses this same helper and now defaults to the
native ASIC/DDR endpoint. Its explicit configuration is:

```bash
python3 scripts/run_simbricks_THLink_fs.py \
    --device-backend simTHLink --native-media ddr --native-mode asic \
    --cpu TIMING --timeout 7200
```

This is an integration entry point, not a claim of a completed Linux ROI
in this iteration. `--native-mode fpga` selects the original FPGA preset;
`--device-backend simple` selects the preserved direct-memory baseline.

## Later iterations, deliberately separate

| Stage | Planned objective | This iteration |
| --- | --- | --- |
| Initial (`v0`) | Standalone host/switch/device processes and basic memory path | Preserved as its own commit/branch |
| Iteration 1 | Reuse native SimTHLink Type-3 processing in the standalone device | Current work |
| Iteration 2 | A more detailed THLink switch model | Design only |
| Later sharing stage | Define shared-resource visibility, ownership, ordering/coherence, and protection | Design only |
| Later dynamic allocation | Change memory partitions/mappings at runtime with safe transition rules | Design only |

Runtime repartitioning is a resource/mapping-management feature; it need
not mean physically changing the process-link topology. Neither is added
by selecting the native device backend.
