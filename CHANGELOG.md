# Changelog

Versions are those of the Cluster Control Panel (`services/ccp/VERSION`,
shown in the panel's sidebar).

## 0.1.0 — 2026-12-08

Initial version.

### Lab
- **Discovery** from the DHCP leases; bulk import and onboarding with one
  username and password.
- **Onboarding with validated access**: a node is managed only after the
  credentials, the SSH key deployment and a command over key auth all
  succeed. Passwords are never stored.
- **Hardware scan**: CPU, memory, disks, NICs, GPUs, OS, InfiniBand.
- **Hostname-driven topology**, one-click hostname change, **Rack View**, and
  rack layout files (Excel, CSV, JSON, YAML).
- **Monitoring** over SSH with nothing installed on the nodes: reachability,
  CPU, memory, disks, load, per-GPU utilisation, temperature and power;
  health with reasons; history charts.

### Verify
- **Test plans and test runs**: YAML plans of shell and playbook steps, a
  pass / fail / N/A cell per unit and step, measurements with limits and
  same-hardware comparison.
- **System check**: a read-only health check that ships with CCP and needs no
  setup — hardware against the scan, CPUs, memory errors, kernel log,
  services, filesystems, disk health, network, GPUs, temperatures, clock.
- **Cycle test**: restart units up to 200 times (warm reboot, or power cycle
  through the unit's own BMC) and compare hardware, software and the kernel
  log with the state before the first restart after every cycle.
- **Benchmark**: CPU, memory, disk, GPU and unit-to-unit network tests.
- **Reports**: verification counts, hardware consistency, printable run and
  unit reports, CSV and JSON exports.

### Operate
- ClusterShell, Ansible from local source directories, scripts, file
  deployment, job history.

### Administration
- Users with viewer / operator / admin roles, audit log.

### Known limits
- Not run against real hardware by the automated tests: remote SSH at scale,
  real GPUs, the multi-host network test, restarts and power cycles. See the
  manual checklist in `docs/ccp/test-plan.md`.
- No out-of-band (BMC) control held by CCP, no alerting, no GPU compute
  benchmark.
- Clusters and the Slurm builder and lifecycle, named in the project charter,
  were built and removed in September 2026 and are not part of this version.
