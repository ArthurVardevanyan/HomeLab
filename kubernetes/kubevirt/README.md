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
Whereabouts IPAM. Its allocation range is `10.101.14.128` through
`10.101.14.254` on VLAN 14.

### Whereabouts Reconciler

The Whereabouts reconciler removes leases whose pods no longer exist. The
Cluster Network Operator (CNO) does **not** deploy it automatically for NADs
created directly from YAML, including this ArgoCD-managed NAD. Without it,
stale leases can exhaust the pool.

The `whereabouts-shim` additional network in
[okd/ovn.yaml](../../okd/ovn.yaml) makes CNO deploy and maintain the
reconciler. The shim is only a deployment trigger; do not attach workloads to
it.

To enable or restore the reconciler:

1. Preserve the `whereabouts-shim` block in
   [okd/ovn.yaml](../../okd/ovn.yaml) for future cluster installations.
2. On an existing cluster, merge that file's `spec.additionalNetworks` entry
   into the live CNO resource. Do not apply the whole bootstrap file:

   ```bash
   export KUBECONFIG=$HOME/.kube/okd
   kubectl edit network.operator.openshift.io cluster
   ```

3. Verify the rollout:

   ```bash
   kubectl rollout status daemonset/whereabouts-reconciler \
     -n openshift-multus --timeout=180s
   kubectl get network.operator.openshift.io cluster \
     -o jsonpath='{.spec.additionalNetworks}'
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

Check both Whereabouts data stores:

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
   recovery=/tmp/whereabouts-recovery
   mkdir -p "$recovery"
   kubectl get ippool 10.101.14.0-24 -n openshift-multus -o yaml \
     > "$recovery/ippool.yaml"
   kubectl get overlappingrangeipreservations.whereabouts.cni.cncf.io \
     -A -o yaml > "$recovery/reservations.yaml"
   kubectl get pods -A -o json > "$recovery/pods.json"
   ```

2. Compare each entry's `spec.podref` with the current `namespace/name` pod
   list. Remove only entries whose referenced pod no longer exists, from
   **both** data stores. Guard an IPPool edit with its
   `metadata.resourceVersion` so a concurrent CNI allocation is not
   overwritten.
3. Do **not** delete the entire IPPool or reservations belonging to live pods.
   Delete the stuck workload pod after cleanup to request a fresh sandbox.
4. Verify recovery and that the reconciler remains ready:

   ```bash
   kubectl rollout status deployment/virt-synchronization-controller \
     -n kubevirt-hyperconverged --timeout=180s
   kubectl get daemonset whereabouts-reconciler -n openshift-multus
   ```

## VM Example

The VM template at [vms/base/fedora.yaml](../../vms/base/fedora.yaml) uses
`EPYC-IBPB` as its CPU model for this reason — the cluster has nodes with
different Ryzen generations, so `host-passthrough` would break live migration.
