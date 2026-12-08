# Verification test plans

How CCP drives a test plan against the systems under test, and how to write a
plan. (Not to be confused with `test-plan.md`, which is the test plan for the
CCP software itself.)

## From a plan file to the unit

```
plans/incoming-check.yml          a YAML file in an Ansible source directory
        │  read + validated by testplans.py (never edited by CCP)
        ▼
POST /api/testruns                plan + selected units; the plan is copied
        │                         into the run, one "waiting" result per
        │                         (unit, step) is created
        ▼
job kind "testrun"                testrun.py walks the steps in order
        │
        ├─ shell step   ──▶ one SSH session per unit, in parallel, with the
        │                   CCP key (the same key onboarding installed):
        │                   ssh -i id_ccp user@unit \
        │                       [sudo -n] timeout -k 10 <limit> /bin/sh -c '<run>'
        │
        └─ ansible step ──▶ one ansible-playbook run, inventory generated from
                            the units still in the run; each unit's verdict
                            comes from the PLAY RECAP line for that unit
        ▼
test_results                      status, exit code, reason and saved output
                                  for every (unit, step)
```

Only managed units can be selected (the same gate as every other job), and a
unit can be in one running test at a time.

## Where plans live

A plan is a `.yml` file in a `plans/` folder inside an Ansible source directory
(`CCP_ANSIBLE_DIRS`, default `./data/ccp/ansible` on the host). To try the
examples:

```bash
cp -r docs/ccp/verification-plan-examples/lab-tests data/ccp/ansible/
```

They then appear on the **Test plans** page. A file that cannot be used is
listed there with the reason.

## Plan format

```yaml
name: Incoming check             # required
description: Shown under the plan name.
on_fail: hold                    # hold (default) | continue

steps:
  - name: No failed services     # shell step: runs on every unit
    run: systemctl --failed --no-legend | wc -l
    sudo: false                  # true: run through sudo -n for non-root users
    timeout: 1m                  # seconds, or 30s / 10m / 2h / 1d (max 7d)
    expect: No systemd unit is in the failed state.   # optional display text
    pass:
      exit_code: 0               # default 0
      output_match: '^\s*0\s*$'  # optional regex the output must contain
      output_not_match: 'error'  # optional regex the output must not contain

  - name: OS baseline            # ansible step: one run across all units
    playbook: playbooks/os-baseline.yml    # relative to the source directory
    extra_vars: {min_release: "22.04"}     # optional: mapping, key=value or JSON
    timeout: 10m
```

- `on_fail: hold` — a unit that fails a step skips the later steps; the other
  units continue. `continue` — every unit runs every step.
- Output rules are regular expressions searched in stdout and stderr together;
  `^` and `$` match at the start and end of any line.
- A command containing `: ` or starting with a quote must use the YAML block
  form (`run: |`).
- A key CCP does not know (`pas:`, `timout:`) makes the plan unusable and is
  named on the Test plans page. It is never ignored: a misspelt pass rule
  would otherwise let a step pass without checking anything.
- The time limit is enforced on the unit by `timeout` (coreutils, part of
  every Ubuntu install). When it expires the command and everything it
  started are terminated (TERM, then KILL after 10 s), so a timed-out test is
  not still loading the unit when the next step measures it. The output
  printed up to that point is kept.
- Rules are checked against the last 4 MB of a step's output.

### Unit against unit (rack level)

Every shell step sees these variables:

| Variable | Value |
|---|---|
| `CCP_UNIT` | this unit's name |
| `CCP_ADDR` | this unit's address |
| `CCP_PEERS` | addresses of the other units still in the run, space separated |
| `CCP_PEER_NAMES` | their names |

So a network step can test real links between units instead of loopback:

```yaml
  - name: Peers reachable
    run: |
      for p in $CCP_PEERS; do
        ping -c 3 -W 2 "$p" > /dev/null || { echo "cannot reach $p"; exit 1; }
      done
```

A step that needs coordination across units (one server, many clients) is
better written as an ansible step, where the playbook sees all units at once.

## Reading a run

The **Test runs** page shows one row per unit and one column per step. Each
cell is Waiting, Running, Pass, Fail or Skipped; selecting a cell shows the
pass rule, the reason, the exit code and the saved output (last 8,000
characters). For an ansible step the saved output is the unit's failed tasks
with ansible's message, followed by its recap line. A step that timed out, and
every ansible step, has no exit code of its own.

"Full log" opens the job with the complete output of every step. Clearing the
job history removes that log; the results in the run stay.

"Stop run" lets the step in progress finish and skips the rest.

## Current limits

- A run lives inside the CCP process. If CCP restarts, the run is marked
  `interrupted`; finished results are kept, unfinished steps are closed as
  skipped.
- A step cannot reboot or power-cycle the unit it runs on: the SSH session
  would end and the step would fail. Power-cycle tests need out-of-band (BMC)
  control, which CCP does not have yet.
- A shell step holds one SSH session open for its whole duration.
- There is no comparison against an expected hardware configuration yet.
