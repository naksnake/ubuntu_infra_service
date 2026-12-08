# API Design

Conventions unchanged: session auth + CSRF header, JSON bodies, RBAC via
`@require` (mutations = `operator`, admin ops = `admin`), every mutation
audited. New endpoints below; existing endpoints keep their contracts unless
listed under **Changed**.

## Changed

### `POST /api/nodes` (operator) — now *onboarding*, not insert

```json
{ "address": "192.168.100.21", "username": "ubuntu", "password": "…",
  "name": "rack0_sled1_gpu",        // optional — taken from the node if omitted
  "ssh_port": 22, "mac": "aa:bb:…", // optional (mac set by discovery import)
  "conn": "ssh" }                   // "local" keeps the old immediate-insert path
```

→ `201 {"id": 7, "job_id": 42}`. The node row is created in state
`onboarding`; job 42 performs credential validation → key bootstrap →
execution check and flips the state to `managed` or `failed`
(`state_detail` carries the reason). Passwords are not persisted anywhere.

Errors: `400` invalid fields (same allowlists as before; username/password
required for `conn='ssh'`), `409` duplicate name/address.

### `POST /api/run/shell`, `POST /api/run/ansible` (operator)

- Silently exclude non-`managed` SSH nodes; `400` if nothing eligible
  remains, with the offending states named.
- `POST /api/run/ansible` accepts either inline `playbook` (unchanged) or
  `{"playbook_path": "site.yml", "source": "/data/ccp/ansible/slurm"}`
  referencing a scanned filesystem source.

## New — node lifecycle

| Endpoint | Role | Purpose |
|---|---|---|
| `POST /api/nodes/<id>/onboard` `{username,password}` | operator | (re)run onboarding for `discovered`/`failed`/`unverified` nodes |
| `POST /api/nodes/<id>/verify` | operator | key-only execution check; promotes `unverified`→`managed` (legacy rows) |
| `POST /api/nodes/<id>/hwscan` | operator | queue a hardware rescan job |
| `POST /api/nodes/<id>/hostname` `{hostname}` | operator | hostname job: `hostnamectl set-hostname` + `/etc/hostname` + `/etc/hosts`; on success updates name + rack/sled/role |
| `GET  /api/nodes` | viewer | full inventory JSON: state, topology, hardware summary |

All four mutations return `{"job_id": N}`; progress is the normal job log.

## New — discovery

| Endpoint | Role | Purpose |
|---|---|---|
| `GET /api/discovery` | viewer | parsed DHCP leases: `[{ip, mac, hostname, expires, expired, node_id|null}]` — `node_id` set when MAC or IP already matches inventory |
| `POST /api/discovery/import` | operator | `{"systems":[{"ip","mac","hostname"}], "username","password", "onboard":true}` → creates nodes (state `discovered`) and, when `onboard` and credentials given, queues one onboarding job per node. Returns per-system `{node_id, job_id}` |

## New — rack layout files

| Endpoint | Role | Purpose |
|---|---|---|
| `GET /api/rack/layout` | viewer | `{rows, meta}`; `?format=xlsx\|json\|yaml` downloads the layout (re-importable) |
| `GET /api/rack/layout/template?format=xlsx\|json\|yaml` | viewer | example file to fill in |
| `POST /api/rack/layout` | operator | multipart `file` (.xlsx/.xlsm/.csv/.json/.yaml/.yml, ≤5 MB, ≤5000 rows), `mode=replace\|merge`, `dry_run=1` to preview. Returns `{rows (with matched node, moves_from, rename), errors, warnings, summary, placed}`; any invalid row → 400, nothing stored |
| `DELETE /api/rack/layout` | operator | remove the layout; nodes fall back to hostname topology |

Topology precedence: layout row by MAC > by hostname > by IP > hostname parsing
(`nodes.topo_source` = `layout` \| `hostname` \| `''`). Discovery import names
a machine after its layout row's hostname when one is planned.

## Removed — clusters (2026-09-10)

`/api/clusters*` (list, create, delete, assign, unassign) and the `cluster_id`
targeting option were removed with the Clusters feature; targets are
`node_ids` and `group`.

## Jobs

| Endpoint | Role | Purpose |
|---|---|---|
| `GET /api/jobs/<id>/log` | viewer | raw job log as a text attachment (the job page offers Copy log / Download log) |
| `DELETE /api/jobs/<id>` | admin | delete one job **and its log file**; `409` while it is running |
| `GET /api/jobs/stats` | viewer | `{total, running, success, failed, log_files, log_bytes, oldest_at, retention_days, retention_keep}` |
| `POST /api/jobs/cleanup` | admin | **clear all history**: every finished job with its log file, plus orphan log files → `{deleted, orphans_removed, bytes_freed, stats}`. Running jobs are kept. `CCP_JOB_RETENTION_DAYS` does the same for jobs older than N days automatically whenever a job starts |

## Removed — Slurm (2026-09-10)

`/api/clusters/<id>/slurm/*` (generate, deploy, action, auto) and
`PATCH /api/clusters/<id>` were removed together with the Slurm builder;
membership endpoints return `{ok}` again. Last commit with them: `f381985`.

## New — Ansible sources

| Endpoint | Role | Purpose |
|---|---|---|
| `GET /api/ansible/sources` | viewer | scan `CCP_ANSIBLE_DIRS`: `[{source, playbooks:[…], roles:[…], inventories:[…]}]` |

Path safety: `source` must be one of the configured dirs verbatim;
`playbook_path` is a validated relative path resolved and containment-checked
under it (same layered defense as the files API).

## Test plans, test runs, benchmark

| Endpoint | Role | Purpose |
|---|---|---|
| `GET /api/testplans` | viewer | plans found in the Ansible sources and those shipped with CCP (`builtin: true`), each with its steps, `reboots` (number of restart steps) or the reason it cannot be used |
| `POST /api/testruns` | operator | `{source, plan, node_ids \| group}` → `201 {run_id, job_id}`; `409` when a unit is already in a running test |
| `GET /api/testruns/<id>` | viewer | `{run, on_fail, steps, units:[{node_id, name, cells:[{status, detail, exit_code, …}]}], measurements:[{step, name, unit, rule, values:[{node_name, hw_class, value, ref, worse_pct, flagged}]}]}` |
| `GET /api/testruns/<id>/result?node_id=&step=` | viewer | one cell with its saved output and `metrics` |
| `POST /api/testruns/<id>/stop` | operator | the step in progress finishes, the rest is skipped |
| `POST /api/benchmarks` | operator | `{tests:[cpu, memory, disk, gpu, network], size: quick \| thorough, spread, node_ids \| group}` → `201 {run_id, job_id}` (a test run of kind `benchmark`) |
| `GET /api/benchmarks` | viewer | `{headline, latest}`: the most recent value of every benchmark figure per unit |
| `POST /api/cycletests` | operator | `{cycles: 1–200, method: reboot \| power, compare:[hardware, software, kernel_log], on_difference: hold \| continue, timeout_min: 2–120, node_ids \| group}` → `201 {run_id, job_id}` (a test run of kind `cycle`; restarts the units) |
| `GET /api/cycletests` | viewer | `{latest}`: per unit its most recent cycle test — verdict, cycles passed, boot times, first difference |

Cell statuses: `waiting`, `running`, `pass`, `fail`, `na`, `skipped`. Run
statuses: `running`, `passed`, `failed`, `stopped`, `interrupted`.

## Monitoring

| Endpoint | Role | Purpose |
|---|---|---|
| `GET /api/monitor` | viewer | `{enabled, interval, checked_at, summary, capacity, groups, nodes}` |
| `GET /api/monitor/nodes/<id>?hours=` | viewer | latest reading and the sample history of one unit |
| `POST /api/monitor/refresh` | operator | probe every managed unit now (`202`) |

## Reports (downloads)

All viewer, all audited as `report.export`:
`GET /reports/inventory.csv`, `/reports/inventory.json`,
`/reports/runs/<id>/results.csv`, `/reports/runs/<id>/measurements.csv`,
`/reports/runs/<id>/report.json`. Columns are listed in `reports.md`.

## Job kinds

`jobs.kind` values after the redesign: `shell`, `ansible`, `onboard`,
`hwscan`, `hostname`, `filedeploy`, `testrun` (test plans, benchmarks and cycle tests). The generic job
endpoints (`GET/DELETE /api/jobs/<id>`) are unchanged and cover all kinds.
