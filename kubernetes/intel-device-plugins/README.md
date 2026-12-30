# Intel Device Plugins (GPU)

Installs the Intel Device Plugins Operator (via OLM) and a `GpuDevicePlugin`
custom resource that advertises the Intel Arc Pro B70 (Battlemage / Xe2, `xe`
KMD) to the kubelet as the `gpu.intel.com/xe` extended resource.

> **[GPU sharing is ENABLED] (`sharedDevNum: 3`, `balanced`).** The
> `GpuDevicePlugin` CR exposes 3 virtual devices per physical Intel Arc Pro B70
> GPU (`gpu.intel.com/xe: 6` total on `gpu-1`). The `balanced` allocation
> policy spreads device registration across physical GPUs so kubelet first-fit
> distributes them evenly: llama-swap requests `"4" > 3` (max one card can
> supply) — this N+1 invariant forces the scheduler to draw from both cards
> regardless of allocation policy, so `ONEAPI_DEVICE_SELECTOR=level_zero:0/1`
> is always satisfied. The remaining 2 virtual devices (one per card) are left
> for transcode pods that share a physical GPU with a resident LLM model.
>
> **Transcode coexistence:** pods request `gpu.intel.com/xe: "1"` (one
> concurrent transcode stream per physical GPU, max 2). Measured free headroom
> with both LLM models loaded: ~2.4 GiB (35B card, `0c:00.0`) / ~0.9 GiB
> (27B card, `10:00.0`). The xe KMD has `hw_memory_demand_paging=true` (pages
> to host RAM), so slight overages degrade rather than hard-fail; keep
> transcode streams modest (1080p-class). Also, VA-API/QSV applications cannot
> auto-detect the correct render device on a multi-GPU host — transcode workloads
> need explicit device specification (e.g. ffmpeg `-vaapi_device
/dev/dri/renderDXXX`; see the Intel GPU plugin repo's `render-device.sh`
> helper for locating the right device).
>
> **To change the sharing configuration:**
>
> 1. Edit `sharedDevNum` and/or `preferredAllocationPolicy` in
>    `kubernetes/intel-device-plugins/base/gpu-device-plugin.yaml` (e.g.
>    `sharedDevNum: 4` gives 4 virtual indices per card, 8 total).
> 2. Keep llama-swap's request at `sharedDevNum + 1` for guaranteed spread.
> 3. **Redeploy the device plugin** — the DaemonSet must roll to pick up the
>    new CR spec (each card's `gpu.intel.com/xe` allocatable count will
>    change to `sharedDevNum × 2`).
> 4. **Verify** with `oc get node gpu-1 -o jsonpath='{.status.allocatable.gpu\.intel\.com/xe}'`
>    before scheduling new workloads.

## Hardware Setup

Hardware configuration for the two PCIe devices on gpu-1 (Ryzen 5 3600 / ASUS
ROG Crosshair VIII Dark Hero, X570). The kernel args and MCP are in
`okd/okd-configuration/components/gpu-kernel-args/mc.yaml` and
`okd/okd-configuration/components/gpu-kernel-args/mcp.yaml`.

For GPU power tuning rationale (160W TDP limit to reduce heat and power draw
while maintaining ~90-95% performance), see [GPU Power Tuning Notes](GPU_POWER_TUNING.md).

### GPU — 2x Intel Arc Pro B70

**PCIe & IOMMU boot lockups** (`AMD-Vi: Completion-Wait loop timed out`). The
AMD IOMMU driver on the Ryzen platform struggles to negotiate page tables for
two modern discrete GPUs simultaneously, causing an infinite loop during POST.
Solved by adding `iommu=pt` to kernel arguments via the
`99-gpu-kernel-args` MachineConfig, which forces pass-through mode for
non-isolated host PCI devices.

**Motherboard BIOS settings** — required for stable PCIe lane negotiation
with two Arc B70 cards:

- **Data Link Feature Exchange (DLFE):** Disabled — prevents PCIe link
  negotiation deadlocks during early boot.
- **PCIe Slot Speeds:** Hardcoded per slot — CPU-attached slots to **Gen4**,
  chipset slots to **Gen3** — stops auto-negotiation failures.

**Kernel args** in `okd/okd-configuration/components/gpu-kernel-args/mc.yaml`:

```yaml
kernelArguments:
  - iommu=pt
  - pcie_aspm=force
  - pcie_aspm.policy=powersave
```

Applied to the `gpu` MachineConfigPool (`mc.yaml` in the same component).

**PCIe link (verified 2026-12-14):** each B70 carries its own onboard Intel
PCIe switch (`8086:e2ff` upstream / `e2f0` downstream) and hangs off its own
CPU root port (`00:03.1` / `00:03.2`) — the Ryzen's 16 CPU lanes run x8/x8.
Both cards negotiate **Gen4 x8** (16 GT/s; 126 Gb/s ≈ 15.75 GB/s per
direction); measured torch `copy_` bandwidth is ~13.8 GB/s (~88% of
theoretical). Topology details and methodology:
[llama-swap README — PCIe topology and bandwidth](../llm/components/llama-swap/README.md#pcie-topology-and-bandwidth-gpu-1).

**Verify PCIe link status:**

```bash
# Authoritative: the kernel's dmesg bandwidth lines (one per GPU, keyed on the
# switch upstream ports 0a:00.0 / 0e:00.0). Expect:
#   "126.024 Gb/s available PCIe bandwidth, limited by 16.0 GT/s PCIe x8 link"
sudo dmesg | grep -i "available PCIe bandwidth"

# NB: do NOT trust lspci/sysfs LnkSta on the GPUs or switch downstream ports —
# through the onboard Intel switch they report a bogus 2.5 GT/s x1, even in
# LnkCap (confirmed via raw setpci reads).
```

### NIC — bond (enp4s0 10G primary + enp5s0 2.5G backup)

The Realtek RTL8125 2.5G NIC had auto-negotiation instability with the
switch, dropping to 100M/1G or failing link entirely. The workaround applied
was to force 2.5G on the switch side, but ASPM (Active State Power
Management) interference from the host kernel args can contribute to
negotiation loops on some Realtek controllers.

`gpu-1` carries three NICs; the first two are bonded active-backup:

- `enp4s0` — Aquantia AQC107 10G (bond primary, cabled to the USW Pro HD 24)
- `enp5s0` — Realtek RTL8125 2.5G (bond backup)
- `enp6s0` — Intel I211 1G (unused, uncabled; commented out in the node config)

The Aquantia and Intel ports are not affected by the Realtek EEE/clkpm
workarounds.

The existing `pcie_aspm=force` in the
`99-gpu-kernel-args` MachineConfig may need to be tuned (e.g. `pcie_aspm=off`
or `pcie_aspm.policy=powersave` only) if NIC link instability persists. Any
NIC-specific kernel args would go in the same MachineConfig.

**Verify negotiated speed and EEE (Energy Efficient Ethernet):**

```bash
ethtool enp4s0
ethtool enp5s0
```

## Table of Contents

- [Intel Device Plugins (GPU)](#intel-device-plugins-gpu)
  - [Hardware Setup](#hardware-setup)
    - [GPU — 2x Intel Arc Pro B70](#gpu--2x-intel-arc-pro-b70)
    - [NIC — bond (enp4s0 10G primary + enp5s0 2.5G backup)](#nic--bond-enp4s0-10g-primary--enp5s0-25g-backup)
  - [Table of Contents](#table-of-contents)
  - [Scheduling](#scheduling)
  - [GPU Monitoring (nvidia-smi equivalents)](#gpu-monitoring-nvidia-smi-equivalents)
    - [From the host / a node debug shell](#from-the-host--a-node-debug-shell)
    - [From inside a gpu-toolbox debug pod](#from-inside-a-gpu-toolbox-debug-pod)
    - [From Kubernetes (scheduling / capacity view)](#from-kubernetes-scheduling--capacity-view)
  - [Verify the plugin and node labels](#verify-the-plugin-and-node-labels)
  - [Re-rendering the chart](#re-rendering-the-chart)

## Scheduling

The `GpuDevicePlugin` DaemonSet and the GPU workloads are pinned to the GPU
node (`gpu-1`) via the NFD label
`feature.node.kubernetes.io/custom-intel.xe.gpu=true` (produced by the
`intel-xe-gpu` `NodeFeatureRule` in the
`node-feature-discovery-operator` app) and tolerate the
`node-role.kubernetes.io/gpu:NoSchedule` taint.

## GPU Monitoring (nvidia-smi equivalents)

Intel GPUs do not use `nvidia-smi`. The closest equivalents are `xpu-smi`
(System Management Interface, the direct analog), `intel_gpu_top` (live
utilization, like `nvtop`), and raw sysfs reads.

### From the host / a node debug shell

Open a root shell on the GPU node:

```bash
export KUBECONFIG=$HOME/.kube/okd
oc debug node/gpu-1
# then, inside the debug pod:
chroot /host
```

Confirm the card and driver binding (equivalent to `nvidia-smi -L`):

```bash
# Which driver claims the Intel GPU (want: xe)
lspci -nnk | grep -iA3 'VGA\|Display\|8086'

# xe module loaded?
lsmod | grep -E '^xe|^i915'

# DRI render/card device nodes present?
ls -l /dev/dri/ /dev/dri/by-path/
```

Live utilization (closest to `watch nvidia-smi` / `nvtop`), if
`intel-gpu-tools` is available on the host:

```bash
# Whole-GPU engine utilization, memory, power, frequency
intel_gpu_top

# One-shot, machine-readable
intel_gpu_top -J -s 1000    # JSON samples every 1000 ms
```

Sysfs frequency / power (no tools required):

```bash
# Current / max GPU frequency (MHz)
cat /sys/class/drm/card*/gt/gt0/rps_cur_freq_mhz 2>/dev/null
cat /sys/class/drm/card*/gt/gt0/rps_max_freq_mhz 2>/dev/null

# Energy counter (microjoules) — sample twice and diff for power
cat /sys/class/drm/card*/device/hwmon/hwmon*/energy1_input 2>/dev/null
```

### From inside a gpu-toolbox debug pod

The `gpu-toolbox` image ships VA-API/FFmpeg and Intel diagnostics (`clinfo`,
`xpu-smi`, `vainfo`, `intel-gpu-tools`). Run it as a debug pod with access to
`/dev/dri/render` — the `render` supplementalGroup (`44`) is required for
device access on OpenShift.

```bash
export KUBECONFIG=$HOME/.kube/okd

# Option A: ephemeral container on the GPU node (preferred)
oc debug node/gpu-1 -- chroot /host /bin/bash
# Inside: clinfo -l, xpu-smi, vainfo, ffmpeg (no extra setup)

# Option B: standalone pod
oc run gpu-toolbox-debug --image=ghcr.io/arthurvardevanyan/gpu-toolbox:latest \
  --restart=Never -it --rm \
  --overrides='{"spec":{"supplementalGroups":[44],"volumes":[{"name":"dri","hostPath":{"path":"/dev/dri"}}],"containers":[{"name":"gpu-toolbox-debug","imagePullPolicy":"IfNotPresent","securityContext":{"runAsNonRoot":false},"volumeMounts":[{"name":"dri","mountPath":"/dev/dri"}]}]}}'

POD=$(oc get pod -l run=gpu-toolbox-debug -o name --field-selector=status.phase=Running)
```

Device enumeration and encoding verification:

```bash
# OpenCL device enumeration (like nvidia-smi -L)
oc exec "$POD" -- clinfo -l

# SMI: list devices + static info
oc exec "$POD" -- xpu-smi discovery
# SMI: live stats for device 0
oc exec "$POD" -- xpu-smi stats -d 0

# VA-API: check for VAEntrypointEncSlice support
oc exec "$POD" -- vainfo --display drm --device /dev/dri/renderD128

# Hardware encode smoke test: 5s of 1080p30 → h264_vaapi → null
oc exec "$POD" -- ffmpeg -y -hide_banner \
  -init_hw_device vaapi=hw:/dev/dri/renderD128 \
  -f lavfi -i testsrc=size=1920x1080:rate=30:duration=5 \
  -vf format=nv12,hwupload \
  -c:v h264_vaapi -f null -
```

`xpu-smi stats -d 0` metric groups map roughly to `nvidia-smi` columns:
GPU Utilization, GPU Memory Used, GPU Power, GPU Frequency, GPU Temperature.

Note: `intel_gpu_top` may fail against the `xe` KMD — Ubuntu 24.04 ships
`igt-gpu-tools` 1.28, but `xe` support requires 1.29+. Use the sysfs reads
in the host section above as a fallback.

### From Kubernetes (scheduling / capacity view)

This is the "how many GPUs does the scheduler see" view — not live
utilization, but confirms the device plugin is advertising the resource.

```bash
export KUBECONFIG=$HOME/.kube/okd

# Allocatable Intel GPU resource on the node (xe fan-out = sharedDevNum)
oc get node gpu-1 -o jsonpath='{.status.allocatable.gpu\.intel\.com/xe}{"\n"}'

# Everything using the resource, and how much
oc describe node gpu-1 | grep -A15 'Allocated resources'

# Pods currently requesting the Intel GPU
oc get pods -A -o json \
  | jq -r '.items[] | select(
      [.spec.containers[].resources.limits // {} | keys[]]
      | index("gpu.intel.com/xe")
    ) | "\(.metadata.namespace)/\(.metadata.name)"'
```

## Verify the plugin and node labels

```bash
export KUBECONFIG=$HOME/.kube/okd

# GpuDevicePlugin CR status (Desired / Ready node counts)
oc get gpudeviceplugins.deviceplugin.intel.com intel-gpu-plugin

# Plugin DaemonSet pods — should run ONLY on gpu-1
oc -n intel-device-plugins-operator get pods -o wide

# Confirm the NFD label that gates scheduling actually landed on gpu-1
oc get node gpu-1 -o jsonpath='{.metadata.labels}' \
  | tr ',' '\n' | grep -i 'custom-intel.xe.gpu'
```

If the `custom-intel.xe.gpu` label is absent, the `intel-xe-gpu`
`NodeFeatureRule` did not match — check that the `xe` module is loaded and the
Intel display-class PCI device is present (`lspci -nnk` on the node), then
inspect the nfd-worker logs in the `openshift-nfd` namespace.

## Re-rendering the chart

After changing `values.yaml`, regenerate the manifest files:

```bash
helm template xpumd oci://ghcr.io/intel/xpumanager/charts/xpumd \
  --version 2.4.0 --namespace intel-device-plugins-operator \
  -f kubernetes/intel-device-plugins/values.yaml \
  > /tmp/xpumd-rendered.yaml
```

Chart 2.4.0 is the latest published chart version (there is no 2.4.1 chart
yet; image and chart versions are tracked independently). Note that chart
≥ 2.1.0 renamed the xpumd config modules (`intelxpu` → `intel_xpu`,
`intelxpustatus` → `intel_xpu_status`, `intelxpuinfo` → `intel_xpu_info`);
xpumd ≥ v2.1.0 rejects the old module names at startup, so `values.yaml`
and `base/xpumd/` use the new names.

Then apply post-render edits (namespace, sync-waves, PodSpec defaults,
renovate annotations) to the individual YAML files under
`base/xpumd/` and remove any resources not rendered for the active
`gpuAccess` mode (e.g. `ResourceClaimTemplate` when `gpuAccess: plugin`).

The `intel_xpu_info` exporter, `intel_crashlog` receiver, and both hostPath
volumes (`/run/xpumd`, `/var/log/crashlog`) are deleted post-render because
the chart hard-codes them in the daemonset template. After any ConfigMap
change, restart the DaemonSet so the rolling update picks up the new values:

```bash
oc -n intel-device-plugins-operator rollout restart ds/xpumd
```
