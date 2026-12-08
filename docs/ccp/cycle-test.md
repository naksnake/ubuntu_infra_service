# Cycle test

A cycle test restarts units again and again and checks after every restart
that each unit came back as the same machine: the same hardware, the same
software, and no kernel errors that were not there before. It finds the DIMM,
disk, GPU or network port that sometimes does not come back, the link that
trains at a lower speed, and the unit that now and then does not boot at all.

A cycle test is a test run. It has the unit × step matrix, the Stop button,
the job log, the audit entry (`cycletest.start`) and the reports of every
other test run, and a failed cycle test counts as the unit's last verification
result on the Reports page.

## Running one

**Cycle test** page (operator role):

| Setting | Meaning |
|---|---|
| Number of restarts | 1 to 200 |
| A unit must be back within | time limit for one cycle, 2 to 120 minutes (default 15). Counts from the restart request until the unit answers over SSH on a new boot. |
| How a unit is restarted | **Warm reboot** — `systemctl reboot`. **Power cycle** — `ipmitool chassis power cycle`, run on the unit itself, so the unit's own BMC cuts and restores power. |
| Compare | Hardware, Software, Kernel log — any combination |
| When a unit differs or does not come back | **Stop restarting that unit** (it stays in the state that differs, for a look) or **keep restarting it** (to count how often it happens) |

All selected units restart at the same time, cycle after cycle. Whatever runs
on them is interrupted; the page asks for confirmation.

What a unit needs:

- root as the onboarding user, or `sudo` without a password. A unit without
  either fails its first cycle with that reason and is not restarted.
- For the power cycle: `ipmitool` installed and a BMC the operating system can
  reach (`/dev/ipmi0`). A unit without `ipmitool` fails with "ipmitool is not
  installed on this unit" and is not restarted.

The machine CCP itself runs on is never restarted. If it is among the selected
units its baseline is taken and every cycle reads **N/A**.

## What happens in a cycle

1. **Baseline** (once, before the first restart): a snapshot of the unit.
2. The restart command is handed to the unit: filesystems are synced and the
   command runs two seconds later, so the SSH session ends cleanly.
3. CCP looks at the unit every 5 seconds. Each boot has its own boot id
   (`/proc/sys/kernel/random/boot_id`), so a unit counts as restarted only when
   it answers with a *new* boot id — a unit that only dropped off the network
   for a moment is not mistaken for one that restarted, and a restart quicker
   than one look is still seen.
4. When the unit is back CCP waits for the boot to finish
   (`systemctl is-system-running --wait`) and then for the settle time
   (10 seconds), so a driver that loads late is not reported as missing.
5. A new snapshot is taken and compared with the baseline.

A cycle fails when:

| Reason shown | Meaning |
|---|---|
| `not restarted: …` | the restart could not be requested (no root or sudo, tool missing, unit unreachable beforehand) |
| `the unit did not go down within 180 s …` | the restart command was accepted but the unit is still on the same boot |
| `the unit was not back within 15 m: …` | it went down and did not answer again in time, or never stopped answering |
| a list of differences | it came back, but not as it was |

The time from the restart request until the unit answers again is stored as
the measurement `boot_seconds` for every cycle. The Cycle test page shows the
median and the slowest per unit.

## What is compared

The comparison is always with the **baseline**, not with the previous cycle:
a GPU that is missing after cycle 3 and back after cycle 4 fails cycle 3 and
passes cycle 4; one that stays missing fails every cycle from 3 on.

| Part | What is recorded | What counts as a difference |
|---|---|---|
| Hardware | CPU model, sockets, CPUs present and online | any change |
| | memory total | more than 64 MB up or down (a few MB vary between boots; a DIMM does not) |
| | DIMMs: slot, size, speed, part number (`dmidecode`, needs root or sudo) | a slot missing, new, or changed |
| | disks: size, model, serial — not the device name, which may change between boots | a disk missing or new |
| | network interfaces: name, MAC, link state, speed | missing, new, link down, another speed |
| | PCI devices (`lspci`, when installed) | missing, new, changed |
| | GPUs: UUID, model, memory, PCIe link width now and maximum (`nvidia-smi`) | a GPU missing or new, a narrower link, `nvidia-smi` failing |
| | InfiniBand ports: state and rate | missing, new, changed |
| Software | OS release, kernel, kernel command line, BIOS version and date, system model, NVIDIA driver version | any change |
| | installed packages: count and a hash of all names and versions (`dpkg`) | packages added or removed, or versions changed |
| | mounted disk and network filesystems: mount point, type, read-only or read-write | missing, new, changed |
| | failed systemd units | a unit that failed and had not failed before |
| | IPv4 addresses | missing or new |
| Kernel log | error-level messages (`dmesg --level=emerg,alert,crit,err`, needs root or sudo) | a message that was not in the baseline. Numbers and addresses are ignored when comparing, so the same message for another CPU or address is not new. |

When the kernel log cannot be read on a unit (no root, no password-less sudo)
the result says "kernel log not readable on this unit, not compared" instead
of passing silently. DIMM details are simply absent without `dmidecode` or
root; the memory total is still compared.

Select a cell in the run to see the snapshot and, at the end of the saved
output, the full list of differences. The cell's reason shows the first two.

## Snapshot and reboot steps in your own plans

The cycle test is built from two step kinds that any plan file can use — for
example snapshot, update a driver, reboot, compare. See
[verification-plans.md](verification-plans.md#snapshot-and-reboot-steps).

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `CCP_REBOOT_POLL` | 5 | seconds between looks at a restarting unit |
| `CCP_REBOOT_DOWN_GRACE` | 180 | seconds a unit may stay on its old boot after the restart command |
| `CCP_REBOOT_SETTLE` | 10 | seconds waited after the boot has finished, before the snapshot |

## Limits and things to know

- **Not verified on real hardware.** The automated tests restart simulated
  units (a stand-in `ssh` and `systemctl`); they prove the logic, not that
  your machines, BMCs and drivers behave. Try one unit and one cycle first.
  The power-cycle method in particular has never been run against a real BMC.
- The power cycle is in-band: the unit asks its own BMC. CCP holds no BMC
  credentials and cannot power on a unit that stays off. It cuts power without
  a clean shutdown (after a `sync`), which is the point of the test and also
  a risk for data that is being written.
- The kernel-log baseline is the log as it is when the test starts. A message
  that the unit prints on every boot but that had already scrolled out of the
  kernel buffer shows up as "new" after the first restart.
- Software that changes by itself during the test (unattended upgrades, a
  DHCP address that moves) is reported as a difference. Switch such things
  off, or compare hardware and kernel log only.
- A unit that is held after a failure, or that never came back, stays as it
  is. CCP does not try to recover it.
- "Stop run" lets the cycle in progress finish (at most the time limit) and
  skips the rest.
- If CCP itself restarts during a run, the run is marked interrupted; units
  that were restarting at that moment simply finish booting.
- At most 200 cycles per run. With more than 64 units in a run, they are
  restarted 64 at a time.
