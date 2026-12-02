# cpufreq-eco

## Table of Contents

- [cpufreq-eco](#cpufreq-eco)
  - [Table of Contents](#table-of-contents)
  - [Why](#why)
  - [What It Does](#what-it-does)
  - [Configuration](#configuration)
  - [Reverting](#reverting)

## Why

The 6.12 kernel's `amd-pstate` driver defaults to
`governor=performance` + `EPP=performance` whenever the ACPI preferred
power management profile is "server" or undefined
(`amd_pstate_epp_cpu_init()`), which is exactly what our AMD boards
report (observed on the B550 masters and gpu-1). Effect: cores sit
pinned at the BIOS-capped maximum (3.67 GHz on the masters, 4.2 GHz on
gpu-1) whenever there is any activity at all, regardless of the PPT
limit. No MachineConfig or BIOS setting causes this — it is the stock
OS default for these boards.

The `available preferences: performance only` sysfs output is a
**display quirk**, not a lock: `show_energy_performance_available_preferences()`
only prints `performance` while the performance governor is active,
but the EPP remains writable.

## What It Does

One MachineConfig per role — `99-cpufreq-eco` (role `master`, the 3
masters), `99-cpufreq-eco-worker` (role `worker`, currently
decommissioned — applied when the workers come back) and
`99-cpufreq-eco-gpu` (role `gpu`, i.e. gpu-1) — installs:

- `/usr/local/bin/cpufreq-eco.sh` — idempotent applier. Per cpufreq
  policy it writes, in order:
  1. `scaling_governor` = `GOVERNOR`
  2. `scaling_min_freq` = `MIN_FREQ`
  3. `energy_performance_preference` = `EPP`

  The order is a kernel constraint:
  `amd_pstate_set_energy_pref_index()` returns `-EBUSY` for any
  non-zero EPP while the `performance` policy is active, so the
  governor must switch first. Non-`amd-pstate` drivers are skipped.

- `/etc/cpufreq-eco.conf` — the knobs (see below).
- `cpufreq-eco.service` (oneshot, no `RemainAfterExit`) +
  `cpufreq-eco.timer` — applies the settings 30 s after boot and then
  every 5 minutes, so a reboot (or anything re-asserting the kernel
  default) self-heals within minutes.

Expected effect: frequency becomes demand-driven (cores drop to the
deepest supported frequency when idle — 420 MHz on the 5700G masters,
558 MHz on the 3600 gpu — ramping to the BIOS cap under real load) —
roughly 5–15 W saved per node at the current
~42–45% CPU utilisation.

## Configuration

Edit `/etc/cpufreq-eco.conf` on the node(s) (takes effect within one
timer cycle, ≤ 5 min). To make a change permanent across node reboots,
change the base64-embedded copy in the corresponding
`99-cpufreq-eco*.yaml` (the script and conf are identical for all
roles; only the role label differs) and re-deploy.

| Key        | Default               | Meaning                                                                                       |
| ---------- | --------------------- | --------------------------------------------------------------------------------------------- |
| `EPP`      | `balance_performance` | `performance` (0x00) / `balance_performance` (0x80) / `balance_power` (0xBF) / `power` (0xFF) |
| `GOVERNOR` | `powersave`           | `powersave` or `performance` (must be `powersave` for any EPP other than `performance`)       |
| `MIN_FREQ` | `auto`                | `auto` = `cpuinfo_min_freq` (deepest supported), or an explicit kHz value                     |

Ratchet `EPP` to `balance_power` if `balance_performance` does not
save enough; the cost is a slightly higher latency tail on
etcd/apiserver (consistent with the already-accepted
`controlPlaneHardwareSpeed: Slower`).

## Reverting

- **Soft revert** (keep the component, stock kernel behaviour): set
  `EPP=performance` and `GOVERNOR=performance` in
  `/etc/cpufreq-eco.conf` on each node (leaving `MIN_FREQ=auto` is
  fine — writing `performance` as the governor resets the EPP to 0x00
  and the min/max range to the max-frequency cap) — applied within one
  timer cycle (≤ 5 min).
- **Full revert** (remove the component): `kubectl delete mc
99-cpufreq-eco 99-cpufreq-eco-worker 99-cpufreq-eco-gpu` plus
  dropping `../../components/cpufreq-eco` from the overlay's
  kustomization. Note ignition changes are applied at node reboot, so
  do the soft revert (or reboot the nodes) to clear the settings
  immediately.
