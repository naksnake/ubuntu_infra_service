# Benchmark

The **Benchmark** page runs a built-in set of performance tests on the units
you select and compares the units with each other. Its purpose is to find the
unit that is slower than its identical neighbours — a half-seated DIMM, a GPU
on a narrow PCIe link, a tired SSD, a bad cable — without anyone having to
know the "right" number for a machine in advance.

The figures are comparison figures. They are not published benchmark scores
and should not be quoted as such.

## The tests

| Test | What it does on each unit | Reported |
|---|---|---|
| CPU | sha256 over a fixed amount of data, first on one core, then on all cores at once | `cpu_one_core`, `cpu_all_cores` (MB/s) |
| Memory | writes a file into `/dev/shm` and reads it back (at most a quarter of the free memory) | `mem_write`, `mem_read` (MB/s) |
| Disk | writes a file in `/var/tmp` with direct I/O, flushes it, reads it back with direct I/O | `disk_write`, `disk_read` (MB/s) |
| GPU | asks `nvidia-smi` for every GPU: all GPUs from the hardware scan must answer, each on its full PCIe link width | `gpu_count`, `gpu_temp_max`, `gpu_memory_total` |
| Network, unit to unit | every unit sends TCP traffic to the **next unit in the run** (name order; the last sends to the first) and measures the round-trip time on the same path | `net_throughput` (Mbit/s), `net_round_trip` (ms), `net_link_speed` when the driver reports it |

Notes on what each test needs and does not do:

- Everything runs with tools a stock Ubuntu install has: coreutils, awk, and
  `python3` for the network test. Nothing is installed on the units.
- **Disk** tests the filesystem that holds `/var/tmp` (normally the system
  disk), needs twice the test size free there, and removes its file — also
  when the test is stopped or times out. Where the filesystem does not support
  direct I/O the write is still measured (flushed to disk) and the read is
  skipped, because it would come from memory.
- **GPU** covers NVIDIA GPUs. A unit without one is **N/A**. The test checks
  presence and link width; it does **not** measure compute throughput. To add
  that, write a test plan step around your own tool and report the number with
  a `CCP_METRIC` line (see [verification-plans.md](verification-plans.md)).
- **Network** is not a loopback test: traffic leaves each unit for its
  neighbour. It needs two or more units (a single unit is **N/A**), TCP port
  `CCP_BENCH_NET_PORT` (default 50555) open between the units, and at most 64
  units per run — run larger sets rack by rack. Each unit's figure is the link
  *to its next unit*; a slow figure points at that pair.

## Sizes

| Size | CPU, per core | Memory | Disk | Network | Step time limit |
|---|---|---|---|---|---|
| Quick | 1 GiB | 2 GiB | 1 GiB | 5 s | 10 min |
| Thorough | 8 GiB | 8 GiB | 8 GiB | 30 s | 45 min |

## How a unit fails

A test fails on a unit when the command fails (for example: not enough free
disk space, a GPU missing, the next unit not answering), or when its figure is
more than the allowed difference — 20% by default, set on the page — **worse
than the median of the other units with the same hardware** in the same run.
"Same hardware" comes from the hardware scan: CPU model and count, memory
size, GPU count and model. Therefore:

- Scan the hardware before benchmarking. A unit without a scan, or with no
  equal in the run, is measured but not compared; its result says so.
- Benchmark identical units together. One unit alone can only fail on errors.

Every selected test runs on every unit even after an earlier test failed.

## Reading the results

A benchmark is a test run: it opens on the run page with the pass/fail matrix,
the **Measurements** table (each value against the median of its hardware
group) and the saved output per unit and test. It has a job with the full log,
can be stopped, and is audited (`benchmark.start`).

The Benchmark page keeps, per unit, the most recent value of every headline
figure with a link to the run it came from. A value marked "test failed" broke
its limit in that run, or belongs to a test that failed for another reason.

## API

```
POST /api/benchmarks      operator
  {"tests": ["cpu","memory","disk","gpu","network"],
   "size": "quick" | "thorough",        default quick
   "spread": 20,                        allowed difference in percent, 1–90
   "node_ids": [..] | "group": "gpu"}
  → 201 {"run_id": 12, "job_id": 340}   then use /api/testruns/12

GET /api/benchmarks       any signed-in user
  → {"headline": [{name, title, unit}], "latest": [{node_id, name, hw_class,
     run_id, at, values: {metric: {value, unit, run_id, failed}}}]}
```

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `CCP_BENCH_NET_PORT` | 50555 | TCP port the network test listens on and connects to |
| `CCP_BENCH_NET_GRACE` | 20 | seconds a unit keeps listening after its own measurement, for a neighbour that started late |

## Limits

- Not verified against real hardware in this repository's test environment:
  the tests run there on local units, with a stand-in `nvidia-smi`. The
  network test is exercised over real TCP sockets, on one host.
- No GPU compute benchmark (see above), no InfiniBand-specific test, no
  random-I/O disk test.
- The comparison is within one run. Figures from different runs are shown
  side by side on the Benchmark page but not judged against each other.
