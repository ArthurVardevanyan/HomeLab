# KubeVirt

```bash
kubectl kustomize kubernetes/kubevirt/overlays/okd | argocd-vault-plugin generate - | kubectl apply -f -
```

## Table of Contents

- [KubeVirt](#kubevirt)
  - [Table of Contents](#table-of-contents)
  - [CPU Models](#cpu-models)
    - [Available Models](#available-models)
    - [Mixed CPU Environments](#mixed-cpu-environments)
    - [Recommendation](#recommendation)
  - [Live Migration Network](#live-migration-network)
    - [Whereabouts Reconciler](#whereabouts-reconciler)
    - [IP Exhaustion Runbook](#ip-exhaustion-runbook)
    - [Issue Ownership](#issue-ownership)
  - [VM Example](#vm-example)

## CPU Models

KubeVirt supports several CPU models that expose different instruction sets and
features to the guest VM. The choice of CPU model determines what instructions
the guest can use and whether live migration is possible between hosts with
different CPU architectures.

### Available Models

| Model              | Architecture | Key Features                                                        | AVX-512         | Live Migration                  |
| ------------------ | ------------ | ------------------------------------------------------------------- | --------------- | ------------------------------- |
| `host-passthrough` | Host-native  | Exposes the exact host CPU                                          | Depends on host | Only between identical CPUs     |
| `EPYC-IBPB`        | AMD Zen 2+   | Baseline AMD Zen 2 feature set with Indirect Branch Predict Barrier | No              | Between Zen 2/3/4 AMD CPUs      |
| `EPYC-Rome`        | AMD Zen 2    | AMD Rome server CPU model                                           | No              | Between Zen 2+ AMD CPUs         |
| `host-model`       | Host-native  | Closest host CPU model with fallback                                | Depends on host | Between CPUs with same features |

### Mixed CPU Environments

When the cluster contains hosts with different CPU generations (e.g. mixing a
Ryzen 5 3600 with Zen 2, a Ryzen 7 5700G with Zen 3, and a Ryzen 7 8700G
with Zen 4), `host-passthrough` **will not work** for live migration because
the instruction sets differ between hosts.

The cluster's oldest CPU defines the instruction-set ceiling for any uniform
CPU model. In this environment:

- **Ryzen 5 3600** (Zen 2, Matisse) — oldest, limits the cluster to Zen 2
  feature set; no AVX-512 support (AVX2 ceiling)
- **Ryzen 7 5700G** (Zen 3, Cezanne) — improved IPC over Zen 2; no AVX-512
- **Ryzen 7 8700G** (Zen 4, Phoenix) — newest, adds native AVX-512, XDNA NPU

Because the Ryzen 5 3600 (Zen 2) is the oldest, `host-passthrough` would
prevent live migration to that node from newer CPUs. The safe choice is
**`EPYC-IBPB`**, which maps to the Zen 2 feature set and provides a common
instruction-set baseline across all AMD Zen 2/3/4 CPUs, enabling live
migration between any hosts in the cluster.

### Recommendation

- **Mixed CPU types**: use `EPYC-IBPB` (or `EPYC-Rome`) to ensure live
  migration compatibility across different AMD CPU generations.
- **Identical CPUs only**: `host-passthrough` or `host-model` for maximum
  performance with native CPU features.

## Live Migration Network

The `live-migrate` NetworkAttachmentDefinition (NAD) in
[overlays/okd/nad.yaml](overlays/okd/nad.yaml) uses macvlan on `bond4` and
Whereabouts IPAM. Its shared allocation range is `10.101.14.128` through
`10.101.14.254` (127 addresses) on VLAN 14.

The 2026-12-29 stale-lease incident and its follow-up work are tracked in
[HomeLab issue #1066](https://github.com/ArthurVardevanyan/HomeLab/issues/1066).

### Whereabouts Reconciler

The Whereabouts reconciler removes allocations whose pods no longer exist. The
Cluster Network Operator (CNO) does **not** deploy it automatically for a NAD
created directly from YAML, including this ArgoCD-managed `live-migrate` NAD.
Without the reconciler, repeated `virt-handler` recreation eventually exhausts
the pool with stale leases.

The documented `whereabouts-shim` additional network in
[okd/ovn.yaml](../../okd/ovn.yaml) makes CNO deploy and maintain the
reconciler. This shim is only a deployment trigger; do not attach workloads to
it. The KubeVirt ArgoCD application does not manage the cluster-scoped CNO
`Network` resource, so the shim must also remain present in the live cluster
configuration.

To enable or restore the reconciler:

1. Preserve the `whereabouts-shim` block in
   [okd/ovn.yaml](../../okd/ovn.yaml) for future cluster installations.
2. Merge the same `additionalNetworks` entry into the live CNO resource with
   `kubectl edit network.operator.openshift.io cluster`. Do not apply the whole
   bootstrap `okd/ovn.yaml` file to an existing cluster.

   ```yaml
   spec:
     additionalNetworks:
       - name: whereabouts-shim
         namespace: default
         type: Raw
         rawCNIConfig: |-
           {
             "name": "whereabouts-shim",
             "cniVersion": "0.3.1",
             "type": "bridge",
             "ipam": {
               "type": "whereabouts"
             }
           }
   ```

3. Wait for CNO to roll out the reconciler, then verify the shim and DaemonSet:

   ```bash
   export KUBECONFIG=$HOME/.kube/okd
   kubectl rollout status daemonset/whereabouts-reconciler \
     -n openshift-multus --timeout=180s
   kubectl get network.operator.openshift.io cluster \
     -o jsonpath='{.spec.additionalNetworks}'
   kubectl get daemonset whereabouts-reconciler -n openshift-multus
   ```

Reference:
[OKD: Create a whereabouts-reconciler daemon set](https://docs.okd.io/latest/networking/multiple_networks/secondary_networks/configuring-ip-secondary-nwt.html#nw-multus-creating-whereabouts-reconciler-daemon-set_configuring-additional-network).

### IP Exhaustion Runbook

A full pool causes `FailedCreatePodSandBox` and `ContainerCreating`, with this
error in the pod events:

```text
error adding container to network "live-migrate": error at storage engine:
Could not allocate IP in range: ip: 10.101.14.128 - 10.101.14.254 / range: 10.101.14.0/24
```

Check both Whereabouts data stores. On 2026-12-29, each contained 127 entries,
but only eight referenced live pods; the other 119 entries in each store were
stale `virt-handler` leases.

```bash
export KUBECONFIG=$HOME/.kube/okd
kubectl get ippool 10.101.14.0-24 -n openshift-multus -o json \
  | jq '.spec.allocations | length'
kubectl get overlappingrangeipreservations.whereabouts.cni.cncf.io \
  -n openshift-multus -o json \
  | jq '[.items[] | select(.metadata.name | startswith("10.101.14."))] | length'
```

For recovery:

1. Snapshot the IPPool, all `OverlappingRangeIPReservation` objects, and the
   current pod list:

   ```bash
   mkdir -p /tmp/opencode/whereabouts-recovery
   kubectl get ippool 10.101.14.0-24 -n openshift-multus -o yaml \
     > /tmp/opencode/whereabouts-recovery/ippool.yaml
   kubectl get overlappingrangeipreservations.whereabouts.cni.cncf.io \
     -A -o yaml > /tmp/opencode/whereabouts-recovery/reservations.yaml
   kubectl get pods -A -o json \
     > /tmp/opencode/whereabouts-recovery/pods.json
   ```

2. Compare every allocation's and reservation's `spec.podref` with the current
   `namespace/name` pod list. Remove only entries whose referenced pod no
   longer exists. **Clean both data stores**; cleaning only the IPPool leaves
   the overlapping reservations blocking new allocations. Guard an IPPool edit
   with its `metadata.resourceVersion` so a concurrent CNI allocation is not
   overwritten.
3. Do **not** delete the entire IPPool or reservations belonging to live pods.
   Existing interfaces can lose their IPAM ownership, and subsequent
   allocations can conflict with addresses still in use.
4. Delete the stuck workload pod to request a fresh sandbox after the stale
   entries are removed.
5. Confirm that the `whereabouts-reconciler` DaemonSet is ready so the problem
   does not recur.

Verification for the incident workload:

```bash
kubectl rollout status deployment/virt-synchronization-controller \
  -n kubevirt-hyperconverged --timeout=180s
kubectl get events -n kubevirt-hyperconverged --sort-by=.lastTimestamp \
  | grep 'Add migration0' | tail
```

The incident was resolved after pruning the 119 stale entries from each store
and enabling the CNO-managed reconciler. The synchronization controller returned
to **2/2 ready**, and its new pod received `10.101.14.144/24` on `migration0`.

### Issue Ownership

Use [HomeLab issue #1066](https://github.com/ArthurVardevanyan/HomeLab/issues/1066)
for local configuration, monitoring, and runbook follow-up. If automatic
reconciler deployment for directly applied NADs should be improved upstream,
open an enhancement issue with the component that owns that behavior:

- OKD Cluster Network Operator:
  [openshift/cluster-network-operator](https://github.com/openshift/cluster-network-operator/issues/new)
- Whereabouts IPAM engine:
  [k8snetworkplumbingwg/whereabouts](https://github.com/k8snetworkplumbingwg/whereabouts/issues/new)
- OKD's downstream Whereabouts fork:
  [openshift/whereabouts-cni](https://github.com/openshift/whereabouts-cni/issues/new)

Do not file the reconciler-deployment request against KubeVirt: Multus,
Whereabouts, and CNO own secondary-network IPAM. For supported Red Hat
OpenShift, use Red Hat Jira (`OCPBUGS`) or a support case instead of GitHub.

## VM Example

The VM template at [vms/base/fedora.yaml](../../vms/base/fedora.yaml) uses
`EPYC-IBPB` as its CPU model for this reason — the cluster has nodes with
different Ryzen generations, so `host-passthrough` would break live migration.
