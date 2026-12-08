# Reports

The **Reports** page puts together what CCP already knows about the lab — from
discovery, the hardware scan, monitoring and the test runs — for reading,
printing and exporting. Reports measure nothing and change nothing; any
signed-in user (viewer and up) can open and export them. Every export is
written to the audit log (`report.export`).

## Reports page

**Verification counts** — the managed units by the result of each unit's most
recent *finished* test-plan run:

| Result | Meaning |
|---|---|
| Passed | every step passed or was N/A |
| Failed | at least one step failed |
| Incomplete | no step failed, but the run was stopped or interrupted before the unit finished it |
| Not tested | the unit has not finished any test-plan run |

A run still in progress is not counted. A cycle test counts like a test-plan
run: a unit that failed its last cycle test is Failed. Benchmarks are reported
in their own column and do not change these counts, so a passed benchmark
never hides a failed incoming check. The same counts are on the Dashboard.

**Units** — one row per unit in the inventory (managed or not): place,
hardware, current health, last test run and last benchmark. A failed entry
shows the first step that failed and its reason. The table filters by result
and by name.

**Hardware consistency** — units with the same role in their hostname
(`…_gpu`, `…_cpu`) are expected to be the same machine. Per role the page
lists the hardware configurations found (CPU model and count, installed
memory size, GPU count and model), the most common first. A configuration
found on a quarter of that many units or fewer is called out as **Differs**,
with what is different — "3 GPUs (others: 4)", "256 GB memory (others: 512
GB)". Units without a hardware scan are listed as not scanned. Two
configurations of similar size are both shown without a flag: that is two
kinds of machine, not a fault.

Memory is shown as the installed size: the operating system reports a little
less than the DIMM total, so 503 GiB reported is shown as 512 GB.

## Run report

`Report` on a test run (or `/reports/runs/<id>`) is the run for reading top to
bottom and for printing: the verdict and duration, the units that failed with
every failed step and its reason, the unit × step matrix, the measurements
grouped by hardware, and the steps with their pass rules.

A failed step's reason ends with the last line the command printed, so the
report says "exit code 1, expected 0: PSU 2 reports no input" rather than
only the exit code. Write test commands so that their last line says what is
wrong.

## Unit report

`/reports/units/<id>` (linked from the Reports page and from a unit's
Monitoring page): identity and place, hardware, health now with the reasons,
the latest benchmark figures and the unit's last 25 test runs with the reason
for each failure. Use it as the record that goes with a unit.

## Printing

Every report page has a Print button. The print layout drops the navigation
and buttons and switches to dark text on white; "Save as PDF" in the browser's
print dialog gives a PDF.

## Exports

| Path | Content |
|---|---|
| `/reports/inventory.csv` | one row per unit: name, address, MAC, state, groups, rack, sled, role, CPU, memory, GPUs, OS, kernel, disks, NICs, health and its reasons, last test run / plan / verdict, last benchmark run / verdict |
| `/reports/inventory.json` | the same units with the verification counts |
| `/reports/runs/<id>/results.csv` | one row per unit and step: status, exit code, reason, start, finish, seconds |
| `/reports/runs/<id>/measurements.csv` | one row per unit and metric: value, unit, hardware, median of the other units with the same hardware, percent worse, whether it broke the limit |
| `/reports/runs/<id>/report.json` | the whole run report |

CSV files are UTF-8 with a byte-order mark (so Excel reads them correctly) and
CRLF line ends. A cell that a spreadsheet would execute as a formula — text
starting with `=`, `+`, `-` or `@`, which can arrive in a reason printed by a
unit — is prefixed with an apostrophe. `memory_gb` in the inventory is the
figure the system reports, rounded to whole GiB.

## Limits

- Reports show stored results. Clearing job history removes job logs, not
  results; deleting a unit removes its hardware and health, while its past
  results stay in the runs under the name it had.
- There is no scheduled or e-mailed report and no PDF generator in CCP; use
  the browser's print dialog.
- Hardware consistency compares units with each other. It does not compare
  against a bill of materials.
