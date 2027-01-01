# HomeLab Infrastructure

For a detailed history of the project's evolution, see [CHANGELOG.md](CHANGELOG.md).

- [HomeLab Infrastructure](#homelab-infrastructure)
  - [Overview](#overview)
  - [Architecture Overview](#architecture-overview)
  - [Repository Structure](#repository-structure)
  - [Components](#components)
    - [1. Infrastructure \& Provisioning (`/ansible`, `/machineConfigs`)](#1-infrastructure--provisioning-ansible-machineconfigs)
  - [Hardware Inventory](#hardware-inventory)
    - [Kubernetes](#kubernetes)
      - [Machines](#machines)
        - [Storage](#storage)
      - [Kubernetes Nodes](#kubernetes-nodes)
        - [Ceph Performance Tests](#ceph-performance-tests)
        - [GPU](#gpu)
  - [Network Architecture](#network-architecture)
    - [Physical Topology](#physical-topology)
    - [Networking Machines](#networking-machines)
    - [VLAN Map](#vlan-map)
    - [2. Kubernetes Cluster (`/okd`)](#2-kubernetes-cluster-okd)
    - [3. GitOps \& Applications (`/kubernetes`)](#3-gitops--applications-kubernetes)
    - [4. Tooling (`/containers`, `main.bash`)](#4-tooling-containers-mainbash)
    - [5. Virtualization \& Cloud (`/vms`, `/terraform`)](#5-virtualization--cloud-vms-terraform)
    - [6. AI Agent Tooling (`AGENTS.md`, `.agents/`)](#6-ai-agent-tooling-agentsmd-agents)
    - [7. MCP servers (`opencode.json`)](#7-mcp-servers-opencodejson)
  - [Usage](#usage)
    - [Bootstrapping](#bootstrapping)
    - [Deploying a New App](#deploying-a-new-app)
      - [Kubernetes Commands](#kubernetes-commands)
        - [Delete Pod Using Graceful Termination Eviction Request](#delete-pod-using-graceful-termination-eviction-request)

## Overview

This repository contains the complete Infrastructure-as-Code (IaC) and GitOps configuration for my HomeLab. It manages everything from bare-metal server provisioning and virtualization to the Kubernetes (OKD) cluster and application deployment.

## Architecture Overview

The infrastructure is built in layers, starting from physical hardware management with Ansible, up to application deployment managed by ArgoCD.

```mermaid
graph TD
    User[User / Admin] -->|manages| MainScript[main.bash]

    subgraph "Provisioning Layer"
        MainScript -->|triggers| Ansible[Ansible Playbooks]
        Ansible -->|configures| BareMetal[Physical Servers]
        Ansible -->|configures| KVM[KVM Hypervisors]
    end

    subgraph "Cluster Layer (OKD)"
        AgentConfig[Agent Config] -->|bootstraps| OKD[OKD Cluster]
        InstallConfig[Install Config] -->|defines| OKD
        BareMetal -->|hosts| OKD
    end

    subgraph "GitOps Layer"
        OKD -->|runs| ArgoCD[ArgoCD]
        ArgoCD -->|syncs| Apps[Applications]

        Apps -->|source| K8sDir[./kubernetes/]
    end

    subgraph "Applications"
        K8sDir --> Monitoring[Observability]
        K8sDir --> Storage[Storage]
        K8sDir --> HomeAuto[Home Automation]
        K8sDir --> DevTools[DevOps & Security]
        K8sDir --> Media[Media]
        K8sDir --> AI[AI / LLM Inference]
    end
```

## Repository Structure

```plaintext
├── .agents/             # Skill libraries consumed by AI coding agents
├── ansible/             # Ansible playbooks for node configuration (KVM, Servers)
│   ├── playbooks/      # Reusable Ansible playbooks
│   └── inventory       # Host inventory
├── containers/         # Custom container images (Toolbox, Utilities)
├── kubernetes/         # Kubernetes manifests for all applications (GitOps source)
│   ├── argocd/         # ArgoCD bootstrap configuration
│   ├── ceph/           # Rook-Ceph storage configuration
│   ├── ...             # Individual application folders (Traefik, Vault, etc.)
├── machineConfigs/     # Ignition/Preseed configs for machine provisioning
├── okd/                # OpenShift/OKD specific installation configs
│   ├── agent-config.yaml   # Node definitions for Agent Installer
│   ├── install-config.yaml # Cluster configuration
│   └── okd-nodes/          # BareMetalHost definitions for metal3 provisioning
├── tekton/             # Tekton Pipelines and Tasks
│   ├── base/           # Base Tekton configurations
│   ├── overlays/       # Environment-specific overlays
│   └── tasks/          # Reusable Tekton Tasks
├── terraform/          # Terraform configurations for infrastructure
│   ├── agent/          # Infrastructure for the Agent Based Terraform KVM
│   ├── homelab/        # Main HomeLab infrastructure
│   └── sandbox/        # Infrastructure for the UPI Based Terraform KVM
├── vms/                # Virtual Machine definitions (KubeVirt)
├── AGENTS.md           # Entry point for AI coding agents (mirrors SKILL.md)
├── SKILL.md            # Canonical HomeLab agent skill
├── main.bash           # Central entrypoint script for management tasks
└── notes/              # Documentation, scratchpads, and manual scripts
```

## Components

### 1. Infrastructure & Provisioning (`/ansible`, `/machineConfigs`)

- **Ansible**: Used to configure the base operating system (Fedora/CentOS Stream), set up KVM, and manage networking (NMState).
- **Networking**:
  - **Subnets**: Machine Network (`10.101.10.0/24`), Cluster Network (`10.101.32.0/19`).
  - **Bonding**: Nodes utilize bonded interfaces for redundancy and performance.
    - `active-backup`: Used for split-switch topologies or where LACP is unavailable.
    - `802.3ad` (LACP): Used for bandwidth aggregation on supported switches.
  - **MTU**: Jumbo frames (9000) are enabled for storage and cluster traffic.
- **Virtualization**: KVM is used to host virtualized control plane or worker nodes where applicable.

## Hardware Inventory

### Kubernetes

<https://www.okd.io/>

| Kubernetes Channel | OKD Version | OKD Channel   | OKD OS                               | Storage Layer |
| ------------------ | ----------- | ------------- | ------------------------------------ | ------------- |
| v1.36.\*           | 5.0-\*      | stable-scos-5 | CentOS Stream CoreOS 10.0 (Coughlan) | CEPH          |

#### Machines

[CPU Benchmark](https://www.cpubenchmark.net/compare/Intel-i5-6600-vs-AMD-RX-427BB-vs-Intel-i3-2130-vs-AMD-GX-415GA-SOC-vs-AMD-Ryzen-7-5700G/2594vs2496vs755vs2081vs4323)

| Machine        | Model           | CPU        | CPU | Mem  | Storage                           | Networking              | ZFS Storage                       | Status           |
| -------------- | --------------- | ---------- | --- | ---- | --------------------------------- | ----------------------- | --------------------------------- | ---------------- |
| MicroShift     | Raspberry Pi 5  | BCM2712    | 4   | 8G   | 1TB NVME                          | 1x1GbE                  | N/A                               | MicroShift       |
| MicroShift DC2 | Minisforum S100 | Intel N100 | 4   | 8G   | 256G UFS 2.1                      | 1x2.5GbE (PoE)          | N/A                               | MicroShift       |
| server-1       | N/A             | R7-5700G   | 16  | 128G | 2x4TB NVME, 2x1TB SSD, 2x.5TB SSD | 4x10Gbe (DAC) && 4x1GbE | N/A                               | OpenShift/OKD    |
| server-2       | N/A             | R7-5700G   | 16  | 128G | 2x4TB NVME, 2x1TB SSD,2x.5TB SSD  | 4x10Gbe (DAC) && 4x1GbE | N/A                               | OpenShift/OKD    |
| server-3       | N/A             | R7-5700G   | 16  | 128G | 2x4TB NVME, 2x1TB SSD,2x.5TB SSD  | 4x10Gbe (DAC) && 4x1GbE | N/A                               | OpenShift/OKD    |
| worker-1       | MS-A1-A5870     | R7-8700G   | 16  | 32G  | 1x1TB NVME                        | 2x2.5GbE                | N/A                               | Dynamic (metal3) |
| worker-2       | MS-A1-A5870     | R7-8700G   | 16  | 32G  | 1x1TB NVME                        | 2x2.5GbE                | N/A                               | Dynamic (metal3) |
| worker-3       | MS-A1-A5870     | R7-8700G   | 16  | 32G  | 1x1TB NVME                        | 2x2.5GbE                | N/A                               | Dynamic (metal3) |
| gpu-1          | N/A             | R5-3600    | 12  | 96GB | 2x1TB NVME                        | 1x10Gbe && 1x2.5Gbe     | N/A                               | OpenShift/OKD    |
| TrueNas        | unas-pro        | Arm Cortex | 4   | 8G   | N/A                               | 1x2.5Gbe && 1x1GbE      | 3x2TB RaidZ1 SSD                  | TrueNas          |
| UNAS           | Hp ProDesk      | i5-6600    | 4   | 32G  | 120G SSD Boot Mirror              | 1x1Gbe && 1x10GbE       | 4x4TB Raid6 HDD / 3x2TB Raid5 SSD | UNAS             |
| pfSense        | Hp t730         | RX-427BB   | 4   | 4G   | 16G SSD                           | 4x1GbE                  | N/A                               | Decommissioned   |
| Bare Metal     | Hp t620         | GX-415GA   | 4   | 6G   | 16G SSD & 16G USB                 | 1x1GbE                  | N/A                               | Decommissioned   |
| Spare          | Hp p7-1226s     | i3-2130    | 4   | 8G   | 240G SSD                          |                         | N/A                               | Decommissioned   |

> `worker-1/2/3` are dynamic workers: BareMetalHosts provisioned on demand via
> **metal3 + custom iPXE** (see [okd/okd-nodes](okd/okd-nodes/)) and powered off
> when idle. **MicroShift DC2** (Minisforum S100) is the second edge site,
> running Sable DNS and a subset of workloads synced by ArgoCD.

| Machine  | PPT | CPU Curve | GFX Curve | CPU Frequency | vMem | Memory Freq | Boost    |
| -------- | --- | --------- | --------- | ------------- | ---- | ----------- | -------- |
| server-1 | 35W | -30       | -30       | -1000         | 1.30 | 3200        | Disabled |
| server-2 | 35W | -30       | -30       | -1000         | 1.30 | 3200        | Disabled |
| server-3 | 35W | -30       | -30       | -1000         | 1.30 | 3200        | Disabled |
| worker-1 | 35W |           |           |               |      | 3200        | Disabled |
| worker-2 | 35W |           |           |               |      | 5200        | Disabled |
| worker-3 | 35W |           |           |               |      | 5200        | Disabled |
| gpu-1    | 45W |           |           |               | 1.20 | 2133        | Disabled |

##### Storage

| Machine | Use                                            | Disks (SSD)                       |
| ------- | ---------------------------------------------- | --------------------------------- |
| UNAS    | Backup Nextcloud / Ceph Backup / WindowsBackup | 4x4TB HDD Raid6 / 3x2TB SSD Raid5 |
| TrueNas | UNAS Backup                                    | 3x2TB SSD RaidZ1                  |

#### Kubernetes Nodes

| Attribute             | Value                 |
| --------------------- | --------------------- |
| **NAME**              | server-1/2/3          |
| **ROLES**             | control-plane, worker |
| **CPU**               | 16                    |
| **Mem**               | 128G                  |
| **OS Disk**           | mdadm 2x5TB SSD       |
| **Container Overlay** | mdadm 2x1TB SSD       |
| **Ceph Storage**      | 2x4TB CEPH NVME       |
| **Nic's**             | 4x10GbE/1GbE A/P      |
| **Bond 0:** v10       | Host/Pod              |
| **Bond 2:** v12       | Ceph Private          |
| **Bond 3:** v13       | Ceph Public           |
| **Bond 4:** v14       | VM Live Migrate       |
| **Bond 4.3**          | IOT                   |
| **Bond 4.11**         | Virtual Machines      |
| **Bond 4.111**        | Infrastructure        |

##### Ceph Performance Tests

|  test   | class  | threads | bk-size | iops-min | iops-max | iops-avg |  MB/s   |
| :-----: | :----: | :-----: | :-----: | :------: | :------: | :------: | :-----: |
|  seq-r  | cephfs |    4    |  256k   |   3968   |   5120   |   4641   |  1216   |
|  seq-r  | block  |    4    |  256k   |   3958   |   5120   |   4584   |  1202   |
|  seq-w  | cephfs |    4    |  256k   |   1024   |   2048   |   1661   |   436   |
|  seq-w  | block  |    4    |  256k   |   1023   |   2048   |   1627   |   427   |
| rand-r  | cephfs |    4    |  256k   |   3972   |   4854   |   4441   |  1164   |
| rand-r  | block  |    4    |  256k   |   3596   |   4726   |   4385   |  1150   |
| rand-w  | cephfs |    4    |  256k   |   266    |   2048   |   1553   |   397   |
| rand-w  | block  |    4    |  256k   |   1402   |   2048   |   1617   |   423   |
| rand-rw | cephfs |    4    |  256k   |   952    |   1418   |   1202   | 313/316 |
| rand-rw | block  |    4    |  256k   |   876    |   1410   |   1190   | 310/312 |

##### GPU

| Attribute        | Value                                                                                                                              |
| ---------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| **Node**         | `gpu-1`                                                                                                                            |
| **Card**         | 2x Intel® Arc™ Pro B70 Graphics (Battlemage / Xe2, discrete)                                                                       |
| **Memory**       | ~32 GB GDDR6 per card                                                                                                              |
| **PCI Slot 1**   | `0000:0c:00.0` (card0/renderD128 — Gen4 x8 link, 16 GT/s ≈ 15.75 GB/s per direction)                                               |
| **PCI Slot 2**   | `0000:10:00.0` (card1/renderD129 — Gen4 x8 link, 16 GT/s ≈ 15.75 GB/s per direction)                                               |
| **KMD**          | `xe`                                                                                                                               |
| **K8s Resource** | `gpu.intel.com/xe` — 6 allocatable (3 per card, balanced; LLM reserves 4 to span both)                                             |
| **Workload**     | Transcoding (Plex/Immich, VA-API), LLM inference (xe-serve XeBit4 chat + vLLM BF16 embeddings), AI/ML experiments                  |
| **Power Tuning** | ~155W per GPU via privileged DaemonSet — see [gpu-power-manager.yaml](kubernetes/intel-device-plugins/base/gpu-power-manager.yaml) |

> See [kubernetes/intel-device-plugins](kubernetes/intel-device-plugins/README.md)
> for `xpu-smi`/`intel_gpu_top` monitoring commands (the `nvidia-smi`
> equivalents), and [kubernetes/llm](kubernetes/llm/README.md) for B70 LLM
> tuning.

## Network Architecture

The network spans two sites joined by a site-to-site VPN, designed for high throughput (10GbE core) and segmentation via VLANs.

- **Sites**:
  - **DC1**: Ubiquiti UDM SE (Gateway `10.101.1.1`) — 1 Gbps WAN, mobile 5G hotspot backup.
  - **DC2**: Ubiquiti UCG Fiber (Gateway `10.102.1.1`) — 2 Gbps WAN, mobile 5G hotspot backup.
  - The gateways are peered over a site-to-site VPN; DC2 reaches DC1 as `10.255.255.245/32`.
- **Remote access**: WireGuard — `10.255.255.241/28` at DC1, `10.255.254.240/24` at DC2.
- **Core Switching** (DC1):
  - **USW-Pro-HD-24**: 10GbE/2.5GbE Core Switch.
  - **USW-Aggregation** (x2): 10GbE Fiber/DAC aggregation layer.
  - **USW-Pro-Max-16**: 2.5GbE/1GbE distribution layer.
- **Wireless**: U7 Pro Max, U7 Pro Wall, U7 Long-Range & U7 Mesh (WiFi 7).

### Physical Topology

```mermaid
graph TD
 linkStyle default interpolate basis

subgraph Networking
    wan1[<center>WAN</center>]---|1 Gbps|router{<center>UDM SE<br>10.101.1.1</center>}
    wb1[<center>5G Hotspot<br>Backup</center>]---router

    router---|10GbE|switch_hd[<center>USW Pro HD 24</center>]

    switch_hd---|10GbE|switch_agg_bot[<center>Agg Switch Bottom</center>]
    switch_hd---|10GbE|switch_max[<center>USW Pro Max 16</center>]

    switch_agg_bot---|10GbE|switch_agg_top[<center>Agg Switch Top</center>]
    switch_agg_top---|10GbE|switch_max

    router---|2.5GbE|ap1{<center>U7 Pro Wall<br></center>}
    switch_hd---|2.5GbE|ap2{<center>U7 Pro Max<br></center>}
end

subgraph Storage
    switch_hd---|10GbE|unas(<center>UNAS<br>10.101.1.6 / 10.101.10.6</center>)
    switch_hd---|1GbE|unas
end

subgraph "OpenShift/OKD"
    %% Control Plane
    switch_agg_bot---|2x10GbE|server1(<center>server-1<br>10.101.10.101</center>)
    switch_agg_top---|2x10GbE|server1
    switch_max-.-|4x 1GbE|server1

    switch_agg_bot---|2x10GbE|server2(<center>server-2<br>10.101.10.102</center>)
    switch_agg_top---|2x10GbE|server2
    switch_max-.-|4x 1GbE|server2

    switch_agg_bot---|2x10GbE|server3(<center>server-3<br>10.101.10.103</center>)
    switch_agg_top---|2x10GbE|server3
    switch_max-.-|4x 1GbE|server3

    %% Workers & GPU
    switch_hd---|2.5GbE|worker1(<center>worker-1<br>10.101.10.104</center>)
    switch_max---|2.5GbE|worker1

    switch_hd---|2.5GbE|worker2(<center>worker-2<br>10.101.10.105</center>)
    switch_max---|2.5GbE|worker2

    switch_hd---|2.5GbE|worker3(<center>worker-3<br>10.101.10.106</center>)
    switch_max---|2.5GbE|worker3

    switch_hd---|10GbE|gpu1(<center>gpu-1<br>10.101.10.107</center>)
    switch_max---|2.5GbE|gpu1
end

subgraph Edge
    router---|1GbE|microshift[<center>MicroShift / Sable DNS<br>10.101.1.7</center>]
end

subgraph "DC2 (Site 2)"
    wan2[<center>WAN</center>]---|2 Gbps|router2{<center>UCG Fiber<br>10.102.1.1</center>}
    wb2[<center>5G Hotspot<br>Backup</center>]---router2

    router2---ap3{<center>U7 Long-Range<br>10.102.1.170</center>}
    router2---msdc2(<center>MicroShift DC2<br>10.102.1.7</center>)
    router2---truenas(<center>TrueNas<br>10.102.1.6<br>sometimes offline</center>)
end

router---|Site-to-Site VPN|router2
```

### Networking Machines

| Site | Name                      | Type   | Status     |
| ---- | ------------------------- | ------ | ---------- |
| DC1  | SB6183                    | Modem  |            |
| DC1  | UDM SE                    | Router |            |
| DC1  | USW Pro HD 24             | Switch |            |
| DC1  | USW Pro Max 16            | Switch |            |
| DC1  | USW Aggregation Top       | Switch |            |
| DC1  | USW Aggregation Bottom    | Switch |            |
| DC1  | USW Flex XG 10GbE         | Switch | In service |
| DC1  | UDB Switch                | Switch |            |
| DC1  | UPS 2U Zone 1             | UPS    |            |
| DC1  | UPS 2U Zone 2             | UPS    |            |
| DC1  | UPS 2U Zone 3             | UPS    |            |
| DC1  | U7 Pro Max (Upstairs)     | AP     |            |
| DC1  | U7 Pro Wall (Family Room) | AP     |            |
| DC1  | U7 Pro Wall (Nook)        | AP     |            |
| DC1  | U7 Long-Range (Garage)    | AP     |            |
| DC1  | U7 Mesh (Basement)        | AP     |            |
| DC2  | UCG Fiber                 | Router |            |
| DC2  | U7 Long-Range             | AP     |            |

### VLAN Map

| Site    | Range      |
| ------- | ---------- |
| DC1     | 10.101.X.X |
| DC2     | 10.102.X.X |
| Sandbox | 10.103.X.X |

| Site    | Name                           | VLAN ID  | Subnet         | Info                   |
| ------- | ------------------------------ | -------- | -------------- | ---------------------- |
| DC1     | infra                          | untagged | 10.101.1.0/24  |                        |
| DC1     | clients                        | 2        | 10.101.2.0/24  |                        |
| DC1     | iot                            | 3        | 10.101.3.0/24  | TODO: Enable Isolation |
| DC1     | openshift-lb                   | 9        | 10.101.9.0/24  | Load Balancers         |
| DC1     | openshift-machine-network      | 10       | 10.101.10.0/24 | Host/Pod               |
| DC1     | openshift-nad                  | 11       | 10.101.11.0/24 | Provisioning (metal3)  |
| DC1     | openshift-ceph-private         | 12       | 10.101.12.0/24 | Isolated               |
| DC1     | openshift-ceph-public          | 13       | 10.101.13.0/24 | Isolated               |
| DC1     | openshift-lm                   | 14       | 10.101.14.0/24 | Live migration         |
| DC1     | openshift-ovn-network          | 15       | 10.101.15.0/24 | Isolated               |
| DC1     | openshift-service-network      | 16       | 10.101.16.0/22 | Isolated               |
| DC1     | openshift-pod-network          | 32       | 10.101.32.0/19 | Isolated               |
| Sandbox | virt-openshift-lb              | 309      | 10.103.9.0/24  | Load Balancers         |
| Sandbox | virt-openshift-machine-network | 310      | 10.103.10.0/24 | Host/Pod               |
| Sandbox | virt-openshift-nad             | 311      | 10.103.11.0/24 | Virtual Machines       |
| Sandbox | virt-openshift-ceph-private    | 312      | 10.103.12.0/24 | Isolated               |
| Sandbox | virt-openshift-ceph-public     | 313      | 10.103.13.0/24 | Isolated               |
| Sandbox | virt-openshift-lm              | 314      | 10.103.14.0/24 | Isolated               |
| Sandbox | virt-openshift-ovn-network     | 315      | 10.103.15.0/24 | Isolated               |
| Sandbox | virt-openshift-service-network | 316      | 10.103.16.0/24 | Isolated               |
| Sandbox | virt-openshift-pod-network     | 332      | 10.103.32.0/24 | Isolated               |
| DC2     | infra                          | untagged | 10.102.1.0/24  |                        |
| DC2     | clients                        | 2        | 10.102.2.0/24  |                        |
| DC2     | iot                            | 3        | 10.102.3.0/24  |                        |
| DC2     | clients-noblock                | 4        | 10.102.4.0/24  |                        |

### 2. Kubernetes Cluster (`/okd`)

- **Distribution**: OKD (OpenShift Kubernetes Distribution).
- **Installation**: Uses the **Agent-based Installer** for bare-metal deployment.
- **Configuration**:
  - `agent-config.yaml`: Defines the physical hosts, network interfaces, and static IP assignments.
  - `install-config.yaml`: Defines the cluster name, base domain, and networking CIDRs.

### 3. GitOps & Applications (`/kubernetes`)

- **Controller**: **ArgoCD**, managed by the **Red Hat OpenShift GitOps Operator**, watches this repository and syncs the state of the cluster.
- **Storage Strategy**:
  - **Rook-Ceph**: Block, Object, and File storage for the cluster.
  - **MinIO**: S3-compatible object storage for applications.
  - **CloudNative-PG**: Cloud-native PostgreSQL operator for database workloads.
- **AI / LLM Inference**:
  - **xe-serve + llama-swap + vLLM (XPU)**: Local LLM inference on the Intel Arc GPUs — chat via standalone **xe-serve** (XeBit4), embeddings via **vLLM BF16** pooling, and 35B/27B MTP models via on-demand **vLLM XPU**.
  - **Open WebUI**: Chat frontend for local LLM inference.
  - **OpenShift Lightspeed**: Agentic runtime for cluster insights and analyses against the local models.
  - **OpenShift MCP Server**: Model Context Protocol server exposing cluster APIs to AI agents.
  - **Intel Device Plugins**: OLM operator exposing `gpu.intel.com/xe` GPU resources.
  - **Node Feature Discovery**: Labels GPU-capable nodes (Intel `xe` KMD detection).
- **Observability Stack**:
  - **VictoriaMetrics**: Long-term metrics storage (replaced Prometheus remote write).
  - **Prometheus & Grafana**: Metrics collection and visualization.
  - **Perses**: Dashboards served by the Observability Operator.
  - **Loki**: Log aggregation.
  - **Wire-Tap**: Network traffic inspection and analysis.
  - **Network Observability**: Flow logs and traffic analysis.
  - **Dragonfly Operator**: In-cluster image caching.
- **Security**:
  - **StackRox (ACS)**: Kubernetes security and compliance, run by the stackrox-operator (Central/SecuredCluster CRs).
  - **Vault**: Secret management.
  - **Cert-Manager**: Automated certificate management.
  - **External Secrets**: Syncing secrets from external providers.
  - **Coraza WAF**: Web application firewall (v0.6.0, ECDS + envoy-coraza).
- **Home Automation**:
  - **Home Assistant**: Central automation hub.
  - **ESPHome**: Microcontroller management (with device builder component).
- **DevOps**:
  - **Gitea**: Self-hosted Git service.
  - **Tekton**: CI/CD pipelines.
  - **Tekton Chains**: SBOM generation and image signing.
  - **pr-agent**: AI pull-request review (dedicated GitHub App instance).
  - **GitOps AI**: AI-assisted troubleshooting for ArgoCD syncs.
  - **ARC (Actions Runner Controller)**: Self-hosted GitHub Actions runners.
  - **Renovate**: Automated dependency management (GitHub App).
  - **Docker Registry**: In-cluster container image registry.
- **DNS**:
  - **Sable DNS**: Primary DNS server, with multi-node clustering and an anycast VIP (10.101.9.53) via BGP.
  - **External DNS (UniFi)**: Automatic DNS record management for UniFi controller.

### 4. Tooling (`/containers`, `main.bash`)

- **Toolbox**: A custom container image (`containers/toolbox`) pre-loaded with CLI tools (`oc`, `kubectl`, `ansible`, `tofu`) for managing the environment.
- **main.bash**: A wrapper script to execute common tasks like running Ansible playbooks, managing VMs, and provisioning OKD clusters.
  - `ansible`: Runs the Ansible playbooks for server configuration.
  - `stateful_workload_stop`: Suspends CronJobs and scales down monitoring/stateful workloads (useful for maintenance).

### 5. Virtualization & Cloud (`/vms`, `/terraform`)

- **KubeVirt (`/vms`)**: Defines Virtual Machines (e.g., Fedora) running on top of the OKD cluster, managed via GitOps.
- **Terraform (`/terraform`)**: Manages external cloud resources (GCP) and integrates with Vault for secret management.

### 6. AI Agent Tooling (`AGENTS.md`, `.agents/`)

- **[AGENTS.md](AGENTS.md)**: Entry point for AI coding agents (Copilot, opencode, etc.) describing repo conventions, cluster auth, and the kubeconfig discipline.
- **[SKILL.md](SKILL.md)**: Canonical HomeLab skill, mirrored at [.agents/skills/homelab/SKILL.md](.agents/skills/homelab/SKILL.md).
- **[.agents/skills/kubernetes-skill/SKILL.md](.agents/skills/kubernetes-skill/SKILL.md)**: Production-grade Kubernetes manifest, Helm, and Kustomize guidance with a failure-mode workflow.

### 7. MCP servers (`opencode.json`)

`opencode.json` registers the Model Context Protocol servers available to AI agents. Policy: read-only servers are enabled by default; write-capable servers stay `"disabled": true` and are enabled from `/mcps` when needed.

- **`unifi-dc1` / `unifi-dc2`**: local [sirkirby/unifi-mcp](https://github.com/sirkirby/unifi-mcp) stdio servers (pinned `unifi-network-mcp==X.Y.Z`, kept current by a Renovate custom manager with a PyPI datasource) giving read access to the gw1/gw2 UDM SE consoles: clients, devices, networks, VLANs, firewall, VPNs and more (224 tools, lazily registered to keep the tool list small). **Read-only is enforced by the server**: `UNIFI_READ_ONLY=true` denies every create, update and delete tool call whatever the policy gates say (an unrecognized value also turns it on), and the API-key-only transport is restricted to verified GET requests, so mutations are structurally impossible. Each console's API key (UniFi UI → Settings → Integrations → API Keys) lives at `~/.config/unifi-mcp/api-key-dc1` / `~/.config/unifi-mcp/api-key-dc2` (mode `600`, referenced via `UNIFI_API_KEY_FILE`, never committed). TLS verification of the console certificate is off (`UNIFI_VERIFY_SSL=false`, matching the external-dns UniFi webhooks).
- **`microshift-dc1` / `microshift-dc2`**: local [kubernetes-mcp-server](https://github.com/containers/kubernetes-mcp-server) stdio servers (pinned `0.2.0`) for the two MicroShift clusters, configured via `microshift.toml` / `microshift-dc2.toml` in [machineConfigs/home/home/arthur/.config/kubernetes-mcp-server/](machineConfigs/home/home/arthur/.config/kubernetes-mcp-server/). Both tomls set `read_only = true`, which the server enforces in stdio mode — write tools (`pods_exec`, `pods_delete`, `resources_delete`, ...) are not even registered. The referenced kubeconfigs are cluster-admin, so keep `read_only = true` in those tomls. The vscode-server Ansible playbook ([ansible/playbooks/vscode-server/copilot.yaml](ansible/playbooks/vscode-server/copilot.yaml)) deploys the directory recursively.
- **`redhat-docs`**: remote Red Hat documentation search — read-only, no credentials, enabled by default.
- **`openshift-mcp`**: remote OKD MCP server (OAuth). Disabled — it exposes write-capable tools (pod exec, apply/delete) against the live cluster; enable from `/mcps` when you need them.
- **`scafctl`**: local, disabled.

## Usage

### Bootstrapping

The environment is typically bootstrapped using the `main.bash` script which orchestrates the Ansible runs and prepares the OKD installer.

```bash
./main.bash
```

### Deploying a New App

1. Create a new folder in `kubernetes/<app-name>`.
2. Add Kubernetes manifests or a Kustomization file.
3. Register the application in ArgoCD (usually via `kubernetes/argocd/applications`).
4. Commit and push. ArgoCD will sync the changes automatically.

#### Kubernetes Commands

```bash
# Watch ALl Pods
watch kubectl get pods -A -o wide --sort-by=.metadata.creationTimestamp
# Watch non Health Pods
watch -n10 $(echo "kubectl get pods  -A | grep -vE 'Running|Completed'")
# Delete Pods that Have a Restart
kubectl get pods -A | awk '$5>0' | awk '{print "kubectl delete pod -n " $1 " " $2}' | bash -
# Drain Node
 oc adm drain server-3 --delete-emptydir-data --ignore-daemonsets --force
# Nextcloud
kubectl exec -it nextcloud-0 -n nextcloud -- runuser -u www-data -- php -f /var/www/html/occ
```

##### Delete Pod Using Graceful Termination Eviction Request

```bash
NAMESPACE=homelab
POD=el-webhook-6b56cc5f84-clfc6

curl --header "Authorization: Bearer $(oc whoami -t)" -H 'Content-type: application/json' \
"$(oc whoami --show-server)/api/v1/namespaces/{$NAMESPACE}/pods/{$POD}/eviction" \
-d '{"apiVersion": "policy/v1","kind": "Eviction","metadata": {"name": "'"${POD}"'","namespace": "'"${NAMESPACE}"'"}}'
```

- <https://docs.okd.io/latest/rest_api/policy_apis/eviction-policy-v1.html#eviction-policy-v1>
- <https://unofficial-kubernetes.readthedocs.io/en/latest/tasks/configure-pod-container/configure-pod-disruption-budget/>
