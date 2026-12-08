# CCP Target Architecture

Companion to [RFC-0001](RFC-0001-lifecycle-platform.md).

## Design tenets

1. **Preserve the foundations**: auth, RBAC, audit, job history, ClusterShell
   and Ansible execution are reused, not rebuilt.
2. **Keep the process model**: one Flask worker, in-process job threads,
   SQLite/WAL, per-job log files. It comfortably serves a lab-scale control
   plane (tens to a few hundred nodes) and keeps the deployment a single
   container with one bind mount.
3. **Everything long-running is a job**: onboarding, hardware scans, hostname
   changes and file deployments all go through `executor.start_job`, so they
   inherit history, logs, audit, timeouts and the Jobs UI for free.
4. **Discovery first, derive don't ask**: DHCP leases feed the inventory;
   rack/sled/role derive from hostnames. Operators type usernames, passwords
   and hostnames — nothing else.
5. **CCP is not an IDE**: playbooks and roles are developed outside CCP and
   consumed from local filesystem paths.

## Component view

```
┌────────────────────────── lab_ccp container ──────────────────────────┐
│  Flask app (gunicorn, 1 worker × N threads)                           │
│                                                                       │
│  auth / RBAC / CSRF / audit          pages + JSON API                 │
│        │                                   │                          │
│  ┌─────┴─────────┐   ┌────────────────────┴──────────────────┐        │
│  │ discovery.py  │   │ lifecycle / topology / files           │        │
│  │ lease parser  │   │ (app.py routes + helpers)              │        │
│  └─────┬─────────┘   └───────────────┬────────────────────────┘        │
│        │                             │ start_job(kind, spec, secret)   │
│        │                     ┌───────▼────────┐                        │
│        │                     │  executor.py   │  job threads           │
│        │                     │  shell│ansible │──▶ /data/ccp/jobs/*.log│
│        │                     │  onboard│hwscan│                        │
│        │                     │  hostname│files│                        │
│        │                     └───────┬────────┘                        │
│        │                             │ ssh / sshpass / clush /         │
│        │                             │ ansible-playbook                │
│  ┌─────▼─────────────────────────────▼─────┐                           │
│  │ SQLite /data/ccp/ccp.db  (WAL)          │                           │
│  │ users nodes hardware scripts jobs files │                           │
│  │ audit rack_layout test_runs/_results/   │                           │
│  │ _metrics node_health node_samples       │                           │
│  └─────────────────────────────────────────┘                           │
└───────────────────────────────────────────────────────────────────────┘
     ▲ ro mount                                   ▲ rw mount
 ./data/dnsmasq.leases (written by lab_dhcp)   ./data/ccp (db, jobs, ssh key,
                                               files, ansible sources)
```

New modules keep `app.py` from growing unbounded:

- `discovery.py` — dnsmasq lease parsing (v4 + v6 lines, same format the
  monitor parses) and cross-referencing against the nodes table by MAC/IP.
- `topology.py` — hostname → (rack, sled, role) parsing and validation.
- `executor.py` — gains job kinds `onboard`, `hwscan`, `hostname`,
  `filedeploy`, `testrun`, plus `ensure_ssh_key()` (ed25519 keypair generated
  at startup when missing).
- `rack_layout.py` — rack plan files (Excel / CSV / JSON / YAML).
- `testplans.py`, `testrun.py` — test plans and the run engine.
- `monitor.py` — background health sampler (its own thread, not a job).
- `benchmark.py` — built-in benchmark tests, run through `testrun.py`.
- `snapshot.py` — hardware / software / kernel-log snapshot of a unit and its comparison.
- `cycletest.py` — composes the cycle test, run through `testrun.py`.
- `default_plans/` — test plans shipped with CCP (System check).
- `reports.py` — read-only views and exports over all of the above.

## Node lifecycle engine

States: `discovered` → `onboarding` → `managed`, with `failed` (retryable)
and `unverified` (legacy rows; promoted by Verify or re-onboard).
`conn='local'` nodes are always `managed`.

The onboarding job (kind `onboard`) is the only writer that can set
`state='managed'` on an SSH node, and it does so only after all three checks
pass in order:

| Step | Mechanism | Failure state_detail |
|------|-----------|----------------------|
| 1. credential validation | `sshpass -e ssh <user>@<addr> true` | `auth failed` / `unreachable` |
| 2. key bootstrap | append CCP pubkey to `~/.ssh/authorized_keys` (idempotent, mkdir+chmod) via password auth | `bootstrap failed` |
| 3. execution check | `ssh -i id_ccp -o BatchMode=yes <user>@<addr> hostname` | `key auth failed` |

The remote hostname reported by step 3 refreshes `nodes.name` (if the node
was imported nameless) and the topology columns. On success the executor
chains a `hwscan` job automatically.

**Secrets path**: passwords travel `request JSON → in-memory dict keyed by
job id → job thread → sshpass via environment`, and are deleted from the
dict when the job thread starts. They never touch `jobs.spec`, the DB, or
logs. A worker restart during onboarding leaves the job `failed` (existing
orphan-reaping already handles this) — the operator retries.

## Targeting gate

`_selected_nodes` (shell/ansible launch) and `_resolve_nodes` (executor)
both filter to `state='managed' OR conn='local'`. Targets are node ids or a
group name (`nodes.groups`), expanded to eligible members.

## Hardware discovery

`hwscan` runs a POSIX-sh fact script over SSH (single `ssh` subprocess per
node — no ClusterShell needed for a per-node job) that emits `KEY=VALUE`
sections for OS, kernel, CPU (model/sockets/cores/threads), memory, block
devices, NICs, GPUs (`nvidia-smi` first, `lspci` fallback) and optional
InfiniBand. The executor parses it into the `hardware` row (summary columns +
`raw_json`) — the input to the node detail view and the rack view.

## Hostname-driven topology

`rack(\d+)[_-]sled(\d+)[_-](role)` parsed from `nodes.name` at write time
into `rack`, `sled`, `role` columns (NULL when the name doesn't match — the
node still works, it just doesn't place in the rack view). The `hostname`
job applies `hostnamectl set-hostname` (falling back to `/etc/hostname` +
`hostname`) and rewrites `/etc/hosts`, using `sudo -n` when the SSH user is
not root; on success it updates `nodes.name` + topology columns in the same
transaction, so the inventory reflects the change immediately.

## Monitoring

`monitor.py` runs one daemon thread in the worker. Every
`CCP_MONITOR_INTERVAL` seconds (default 60, 0 = off) it probes each managed
unit in parallel with a single key-SSH command (`/bin/sh` for `conn='local'`)
— a POSIX-sh script that prints `key=value` lines between markers, the same
shape as the hardware fact script: uptime, load, CPU busy over one second,
memory, filesystems, failed systemd units, the hottest thermal zone and one
line per GPU from `nvidia-smi`.

- `node_health` holds the latest reading and verdict per unit: `ok`, `warn`,
  `crit` or `down`, with one reason per line and `since` (when that status
  began). `node_samples` keeps the headline numbers for the per-unit charts
  and is pruned after `CCP_MONITOR_RETENTION_HOURS` (default 72).
- Rules (`monitor.evaluate`): a filesystem at 85 % / 95 %, memory at 90 % /
  97 %, a GPU at 85 °C / 92 °C, failed systemd units (warning), and fewer
  GPUs answering than the hardware scan recorded (critical). A busy CPU is
  not a fault.
- Probes are not jobs — they would bury the job history — but they pass the
  same gate (`executor._resolve_nodes`: managed units, re-validated fields).
  Monitoring never changes a lifecycle state: a unit that stops answering
  stays `managed` and shows as Unreachable.
- A reading older than three intervals is shown as "No data" rather than as
  the last known status.
- Readers: `GET /api/monitor` (summary, capacity, groups, units),
  `GET /api/monitor/nodes/<id>?hours=`, `POST /api/monitor/refresh`
  (operator: probe now). The dashboard and the rack view read the same
  overview.

## Removed: Clusters (2026-09-10)

The first-class `clusters` table, membership (`nodes.cluster_id`), the
Clusters page, the cluster selector on the ClusterShell/Ansible/Deploy-files
pages and the dashboard cluster cards were removed at the operator's request
together with the Slurm builder. Grouping is done with `nodes.groups` (comma
separated tags) as before. Existing databases keep the unused table and
column; nothing reads them.

## Removed: Slurm builder and lifecycle (2026-09-10)

Phases 6–7 (slurm.conf/gres.conf generation from hardware, the built-in
deployment playbook with version gates and source builds, the
INIT→…→CLEANUP lifecycle actions, the automatic deployment pipeline and its
Clusters-page controls) were removed at the operator's request after repeated
deployment failures in the reference lab. The last commit that contains the
complete feature, with its tests, is `f381985`; everything generic that the
work produced stays: per-host output framing and the ordered multi-stage
console renderer, the job-log copy/download, readable YAML Ansible results,
GPU-device awareness in hardware facts, and the hostname/`/etc/hosts` fixes.
Databases created before the removal keep their unused `slurm_*` columns.

## Ansible sources

`CCP_ANSIBLE_DIRS` (colon-separated container paths, e.g.
`/data/ccp/ansible`) are scanned read-only for `*.yml`/`*.yaml` playbooks
(top-level list with `hosts:`), with sibling `roles/`, `group_vars/`,
`host_vars/`, `inventories/` honored by running `ansible-playbook` with the
playbook's directory as cwd. CCP never edits these files.

## Test plans and test runs

`testplans.py` reads plan files (`<source>/plans/*.yml`) from the Ansible
sources and validates them; `testrun.py` executes one as a job of kind
`testrun`. Steps run in order. A `shell` step opens one key-auth SSH session
per unit in parallel (`conn='local'` units use `/bin/sh`) and judges each unit
by exit code and optional output patterns; an `ansible` step calls the existing
`_run_ansible` once for the units still in the run and reads each unit's
verdict from the play recap. Every (unit, step) pair is a `test_results` row;
the plan is snapshotted into `test_runs.plan_json`. Both tables outlive job
clean-up. A worker restart marks a running run `interrupted` (same reaper as
jobs). Operator documentation: `verification-plans.md`.

Measurements: a shell step reports numbers as `CCP_METRIC <name> <value>
[unit]` lines; they are stored in `test_metrics` with a snapshot of the unit's
hardware class (CPU model and count, installed memory size, GPU count and
model). A pass rule can limit a metric (`min` / `max`) and set a `spread`:
after every unit has finished the step, a unit more than that many percent
worse than the median of the *other* units with the same hardware fails. Exit
code 77 marks a step as not applicable to a unit (`na`), which neither fails
nor holds it. Step commands also see `CCP_NEXT` / `CCP_NEXT_NAME` (the next
unit in name order, as a ring) and `CCP_GPUS`.

## Benchmark

`benchmark.py` holds the built-in tests (CPU, memory, disk, GPU, unit-to-unit
network) as shell scripts and composes the chosen ones into a test plan — one
step per test, each measured test with a `spread` rule — which then runs
through the test-run engine as a run of `kind='benchmark'`. There is no second
execution path: a benchmark has the run page, job log, stop button and audit
of any test run. The network test starts a TCP listener on every unit and
sends from each unit to its `CCP_NEXT`, so traffic crosses real links.
Operator documentation: `benchmark.md`.

## Snapshots, the cycle test and shipped plans

`snapshot.py` holds one POSIX-sh script that prints a unit's hardware,
software and error-level kernel log as `key=value` lines, a parser, and
`diff()`, which states in words what differs between two snapshots. The test
engine has two step kinds on top of it: `snapshot` (a unit's first snapshot in
a run is its baseline, held in memory for the run; later ones are compared)
and `reboot` (hand the restart command to the unit detached, watch the boot id
until it changes, wait for the boot to finish, snapshot, compare; the time
away is the metric `boot_seconds`). A `conn='local'` unit is never restarted.
`cycletest.py` composes a baseline step and N reboot steps into a plan that
runs as `kind='cycle'` — like the benchmark, no second execution path.
Operator documentation: `cycle-test.md`.

`default_plans/` is a read-only plan source inside the image, listed after
the Ansible sources; it carries the System check.

## Reports

`reports.py` only reads: the fleet view (per unit the verdict of its last
finished test-plan run and of its last benchmark), hardware consistency (per
hostname role, the configurations found and the units that differ), the run
report and the unit report, and flat tables for CSV / JSON export. Exports are
audited. Operator documentation: `reports.md`.

## Not built

- **Out-of-band control (BMC / IPMI / Redfish).** CCP reaches a unit only
  over SSH, so it cannot power on a unit that is off or read its sensors
  while the OS is down. The cycle test's power cycle is in-band (`ipmitool`
  on the unit). Out-of-band control needs stored BMC credentials and a design
  for them; it is not in the charter.
- **Alerting.** Monitoring shows health; it does not send e-mail or chat
  messages.
- **GPU compute benchmark, InfiniBand tests, random-I/O disk tests.** The
  measurement hook (`CCP_METRIC`) lets a lab add these as plan steps around
  its own tools.
- **Clusters and Slurm.** Built, then removed (see above).

## Sizing and limits

SQLite/WAL + threaded jobs holds to ~hundreds of nodes and low concurrent
job counts — the stated target (lab, not fleet). Known ceilings, accepted:
single host, no HA, job concurrency bounded by threads, lease file polling
(no dnsmasq DBus). Revisit only if the target changes.
