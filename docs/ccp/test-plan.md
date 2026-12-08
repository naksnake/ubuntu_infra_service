# Test Plan

Style: keep the repo's existing harness — plain-python test scripts using
Flask's test client (`test_userfiles.py` pattern: env-isolated temp DB,
`check()` assertions, exit non-zero on failure). No network or real SSH in
unit tests: the executor's SSH entry points are monkeypatchable functions so
lifecycle logic is tested by stubbing them.

## Unit / functional (automated, per phase)

### Phase 1 — node lifecycle (`test_lifecycle.py`)
- `POST /api/nodes` (ssh) without username/password → 400.
- Onboard happy path (SSH stubs succeed): node passes
  `onboarding → managed`, `onboarded_at` set, audit rows written.
- Step failures: password auth fails / key install fails / key exec fails →
  `failed` + correct `state_detail`; retry via `/onboard` works.
- **Secret hygiene**: after onboarding, the password string appears nowhere
  in `jobs.spec`, the job log file, or the audit table.
- Targeting gate: run/shell with only a `failed` node → 400; mixed selection
  executes only managed/local nodes; executor `_resolve_nodes` re-filters.
- Legacy migration: pre-migration DB (row without `state`) upgrades in place;
  `conn='local'` → managed, ssh → unverified; `/verify` promotes when the
  key-check stub succeeds.
- RBAC: viewer cannot onboard/verify; anonymous gets 401.

### Phase 2 — discovery (`test_discovery.py`)
- Lease parser: v4 lines, `*` hostname, expired, infinite (0), DHCPv6 lines,
  malformed lines skipped.
- Cross-reference: lease matching an existing node by MAC (case-insensitive)
  or IP carries `node_id`.
- Import: creates `discovered` nodes with MAC; with credentials queues one
  onboard job each; duplicate import → existing node reported, not duplicated.

### Phase 3 — hardware (`test_hardware.py`)
- Fact-output parser: full fixture (GPU node), CPU-only node, missing
  sections tolerated; summary columns + raw_json populated.
- Rescan replaces the row (single row per node).

### Phase 4 — topology (`test_topology.py`)
- `parse()`: `rack0_sled1_gpu`, `rack12-sled3-cpu`, non-matching names → None
  fields; case handling; backfill sets columns on migration.
- Hostname API: invalid target names rejected (allowlist); success stub
  updates `nodes.name` + rack/sled/role immediately; failure leaves name
  untouched.

### Phase 5 — clusters
Removed with the Clusters feature (2026-09-10); `test_clusters.py` deleted.

### Phase 6 — slurm
Removed with the Slurm builder (2026-09-10); `test_slurm*.py` were deleted in
the same commit.

### Test plans and measurements (`test_testplans.py`)
- Plan parsing and validation (unknown keys, path containment, metric rules).
- Engine on local units: exit-code and output rules, hold / continue,
  timeout kills the command and keeps its output, ansible step judged from
  the recap, ssh + sudo command line through a stand-in `ssh`.
- `CCP_METRIC` parsing, min / max, same-hardware spread (one slow unit among
  four), N/A, `CCP_NEXT` ring, `CCP_GPUS`.
- API: RBAC, busy units, stop, start failure; restart reaper.

### Monitoring (`test_monitoring.py`)
- Probe parsing, health rules, real probe of a local unit, unreachable ssh
  unit, storage and pruning, API RBAC, pages.

### Benchmark (`test_benchmark.py`)
- Plan composition and request validation, RBAC, ring size limit.
- Real runs on local units: CPU / memory / disk figures, temp files removed,
  network test over real TCP sockets between two units, a broken link fails
  only its own direction, single unit is N/A.
- GPU checks against a stand-in `nvidia-smi` (missing GPU, reduced PCIe
  link); a slowed-down unit fails against identical units.
- Latest result per unit; pages.

### Reports (`test_reports.py`)
- Fleet verdicts (last finished run wins, running runs ignored, benchmarks
  separate), hardware consistency (odd unit named with the difference).
- Run and unit reports; CSV writer (formula guard), every export, audit,
  login required.

### Snapshots, cycle test, system check (`test_cycletest.py`)
- Snapshot parsing and comparison: missing DIMM / disk / GPU, narrower PCIe
  link, link speed, kernel, packages, mounts, newly failed service, new
  kernel error (same message with other numbers is not new), chosen parts.
- Plan format for `snapshot` and `reboot` steps; plans shipped with CCP are
  listed and path-checked.
- Cycle test composition and API (RBAC, CSRF, limits, audit).
- Restarts against simulated units (stand-in `ssh` and `systemctl`; nothing
  real is restarted): a GPU missing after one boot fails exactly that cycle,
  hold / continue, unit that never goes down, unit that never comes back,
  missing restart tool, unreadable kernel log, the CCP host is never
  restarted.
- System check on local and simulated units, each check on its pass, fail
  and N/A path where a stand-in tool makes that possible.

## Regression
- `test_userfiles.py` (existing 64 checks) must stay green every phase.

## Manual / integration checklist (per release, on the reference lab)
1. Fresh `./deploy.sh`; compose reports **ccp healthy** (healthcheck fix).
2. PXE-boot a node → appears in Discovery with IP/MAC/hostname.
3. Import & onboard with username/password → state walks
   onboarding → managed; `~/.ssh/authorized_keys` on the node contains the
   CCP key exactly once (idempotent on re-onboard).
4. Wrong password → failed + "auth failed"; retry with correct password.
5. Hardware facts visible after onboarding (CPU/mem/GPU/OS correct).
6. Rename node to `rack0_sled1_gpu` → `hostnamectl status` on the node,
   `/etc/hosts` updated, Rack View places it, inventory shows new name
   without reload tricks.
7. ClusterShell + Ansible run against a cluster target; non-managed node is
   not selectable.
8. Deploy files to a group target: every member receives the file, the
   job log shows one collapsible per host.
9. Job history/audit shows every step with the acting user; no password
   anywhere in `/data/ccp`.
10. Monitoring: every managed node shows a reading within a minute; power a
    node off → Unreachable on Monitoring, Dashboard and Rack View; GPU
    utilisation / temperature match `nvidia-smi` on the node.
11. Test plan on two or more real nodes over SSH: pass / fail cells match
    what the commands do on the nodes; a timed-out step leaves no process
    behind on the node (`pgrep`).
12. Benchmark (quick) on two or more identical nodes: figures are plausible
    for the hardware; network figure is near the link speed; nothing left in
    `/var/tmp` or `/dev/shm`; port `CCP_BENCH_NET_PORT` closed between nodes →
    the network test fails naming the node and the port.
13. Reports: counts match the Test runs page; inventory CSV opens in a
    spreadsheet with correct columns; print preview of a run report is
    readable on white.

14. System check on real nodes: every step is Pass, Fail or N/A for a reason
    that is true for the node; SMART and EDAC steps run where the hardware
    has them.
15. Cycle test, one node, one warm reboot, then several nodes and cycles:
    the node goes down and comes back, `boot_seconds` matches a stopwatch,
    no difference on a healthy node; pull a DIMM or disable a NIC port
    between cycles → the cycle fails naming it. Power cycle on a node with
    a BMC and `ipmitool`.

Items 10–15 have **not** been run on real hardware by the automated suite:
it has no SSH server and no GPU, and exercises these paths on local units
with stand-ins.

## How to run

```bash
cd services/ccp
for t in test_*.py; do python3 $t || exit 1; done
```

(Tests require Flask and PyYAML; SSH is a stand-in, local units run through
`/bin/sh`. `test_benchmark.py` takes about a minute: it waits out a real
connection failure.)
