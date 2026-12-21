# StackRox Operator

Vendored render of the [StackRox operator Helm chart][chart] (`5.0.2`). The
operator reconciles `Central` and `SecuredCluster` custom resources
(`platform.stackrox.io/v1alpha1`) and owns the full StackRox workload set:
deployments, services, RBAC, config maps, network policies, monitoring,
webhooks, and the complete TLS certificate lifecycle.

This app replaces the hand-vendored `stackrox-central-services` /
`stackrox-secured-cluster-services` Helm renders (issue #931). The companion
apps [`kubernetes/stackrox-central`](../stackrox-central) and
[`kubernetes/stackrox-secure`](../stackrox-secure) now contain only the CRs,
ExternalSecrets, and cluster-specific sidecars.

## Table of Contents

- [StackRox Operator](#stackrox-operator)
  - [Table of Contents](#table-of-contents)
  - [Layout](#layout)
  - [What the operator owns](#what-the-operator-owns)
  - [Upgrades](#upgrades)
  - [Cutover runbook (issue #931)](#cutover-runbook-issue-931)
    - [0. Prerequisites](#0-prerequisites)
    - [1. Vault preparation](#1-vault-preparation)
    - [2. Delete the old applications](#2-delete-the-old-applications)
    - [3. Sync the operator apps](#3-sync-the-operator-apps)
    - [4. Sync Central and verify](#4-sync-central-and-verify)
    - [5. Generate and store CRSs](#5-generate-and-store-crss)
    - [6. Sync the secured-cluster apps](#6-sync-the-secured-cluster-apps)
    - [7. Clean up Vault and obsolete resources](#7-clean-up-vault-and-obsolete-resources)
    - [8. Post-cutover verification](#8-post-cutover-verification)
    - [Rollback](#rollback)

## Layout

| Path                   | Contents                                                                                   |
| ---------------------- | ------------------------------------------------------------------------------------------ |
| `base/crd.yaml`        | `centrals`, `securedclusters`, `securitypolicies` CRDs (`helm.sh/resource-policy: keep`)   |
| `base/rbac.yaml`       | Operator ServiceAccount, ClusterRoles/Bindings, leader-election Role                       |
| `base/deployment.yaml` | `stackrox-operator-controller-manager` (PSA `restricted` + `RuntimeDefault` seccomp patch) |
| `base/service.yaml`    | Metrics service                                                                            |
| `base/namespace.yaml`  | `stackrox-operator` namespace (PSA `restricted`)                                           |
| `overlays/okd`         | Adds a VPA for the operator manager (Pi clusters run no VPA controller)                    |
| `overlays/microshift*` | Sets `ROX_OCP_CONSOLE_INTEGRATION=false` (see below)                                       |

The Pi overlays disable the OpenShift console integration because MicroShift
exposes the `console.openshift.io/v1` API (so the operator would render a
`ConsolePlugin`), but does not run the `sensor-proxy` service the plugin
proxies to (that service is only rendered on real OpenShift). On OKD the
operator renders the `advanced-cluster-security` ConsolePlugin itself, so the
vendored `console-plugin.yaml` and the `okd/okd-configuration` plugins entry
stay as they are.

## What the operator owns

- All workloads: `central`, `central-worker`, `config-controller`,
  `scanner-v4-{db,indexer,matcher}`, `sensor`, `admission-control`,
  `collector` DaemonSet.
- All TLS secrets (`central-tls`, `scanner-v4-{db,indexer,matcher}-tls`,
  `sensor-tls`, `admission-control-tls`, `collector-tls`, `service-ca`,
  `central-htpasswd`, `scanner-v4-db-password`, ...) — **do not** create or
  manage these with ExternalSecrets anymore.
- NetworkPolicies, PrometheusRules, ServiceMonitors, webhook configurations,
  the `central-ocp` service, and the `injected-cabundle-*` config map.
- Operand image versions (`quay.io/stackrox-io/{main,collector,scanner-v4,
scanner-v4-db}:<operator version>`) — Renovate tracks only the operator
  image here; operand versions follow the operator release.

Cluster-specific sidecars that remain in the companion apps: SCCs,
EgressFirewall, VerticalPodAutoscalers, the Gateway API exposure, the CNPG
database, and Velero schedules.

## Upgrades

Bump the image tag in `base/deployment.yaml` (Renovate does this; the
`# renovate:` comment above the image pins `datasource=docker`). On operator
upgrade the reconciler re-renders the bundled charts and performs a Helm
upgrade of each existing release, so operand workloads roll to the new version
automatically. CRDs are annotated `helm.sh/resource-policy: keep` and are
never removed by the chart lifecycle.

## Cutover runbook (issue #931)

Fresh cutover: the old Helm-rendered workloads are uninstalled and recreated
by the operator. **Central data is preserved** — the CNPG cluster `stackrox`
keeps serving as the external database via
`spec.central.db.connectionString`.

### 0. Prerequisites

- `roxctl` matching the StackRox version (`5.0.x`), logged in to the new
  Central (or run roxctl inside the central pod — see step 5).
- Vault CLI logged in (`vault login`).
- Kubeconfigs: `~/.kube/okd`, `~/.kube/microshift`, `~/.kube/microshift-dc2`.

### 1. Vault preparation

Store empty CRS placeholders so the ExternalSecrets can sync before real CRSs
exist (they will be overwritten in step 5):

```bash
for cluster in homelab microshift microshift-dc2 sandbox; do
  vault kv patch "secret/homelab/stackrox/${cluster}" crs=placeholder || \
    vault kv put "secret/homelab/stackrox/${cluster}" crs=placeholder
done
```

Nothing is deleted from Vault yet — cleanup happens in step 7 after the new
stack is verified.

### 2. Delete the old applications

Deregister the four ArgoCD applications **without cascade** — `argocd app
delete` cascades by default, and the old apps still own resources this
cutover must keep: the CNPG `Cluster/stackrox` (Central's data), its
`ScheduledBackup`, the `stackrox` Namespace, and the `scanner-v4-db` PVC.
A cascading delete would destroy the database. Deregistering with cascade
off leaves every live resource in place; step 2b then removes the old
operands by label so the operator renders its own without Helm ownership
conflicts. All four apps — including the two Pi ones, which are
remote-destination apps — live in the **OKD** ArgoCD (the Pi clusters run no
ArgoCD), so one kubeconfig covers the whole runbook.

**2a. Deregister** (no `argocd` CLI locally; the `cascade-deletion`
annotation is what makes the Application finalizer skip pruning):

```bash
export KUBECONFIG="$HOME/.kube/okd"
for app in stackrox-central-services stackrox-secured-cluster-services \
  stackrox-secured-cluster-services-microshift \
  stackrox-secured-cluster-services-dc2; do
  kubectl -n argocd patch application "${app}" --type=merge \
    -p '{"metadata":{"annotations":{"argocd.argoproj.io/cascade-deletion":"false"}}}'
  kubectl -n argocd delete application "${app}" --wait=false
done
```

**2b. Delete the old operands** — on OKD first, then the same two commands
on each Pi (the Pi workloads carry the same `part-of` label; the Pi ESOs are
a subset of the names below, hence `--ignore-not-found`). Deleting an
ExternalSecret garbage-collects its target Secret:

```bash
kubectl -n stackrox delete externalsecret \
  central-htpasswd central-tls scanner-v4-db-password scanner-v4-db-tls \
  scanner-v4-indexer-tls scanner-v4-matcher-tls \
  config-fingerprint service-ca admission-control-tls collector-tls sensor-tls \
  --ignore-not-found
kubectl -n stackrox delete deploy,ds,svc,netpol,cm,secret \
  -l 'app.kubernetes.io/part-of in (stackrox-central-services,stackrox-secured-cluster-services)' \
  --ignore-not-found
```

The selector matches only old chart operands (verified on the live
namespace); `ca-bundle`, the CNPG cluster, and its instance PVCs
(`stackrox-1*`/`stackrox-4*`) carry no `part-of` label. **Never delete**:
the CNPG `Cluster/stackrox` + `ScheduledBackup/stackrox`, the
`scanner-v4-db` PVC (the operator reuses it; the CR pins
`rook-ceph-block-ci`/50Gi), the `stackrox` namespace, or the `ca-bundle`
ConfigMap. The central/secure apps keep their existing names, so their
tracking-id annotations survive step 2a and the re-synced apps adopt the
remaining CNPG resources.

### 3. Sync the operator apps

After the PR is merged, sync the parent `argocd` application (manual sync —
UI, or `argocd app sync argocd`) so the three new `stackrox-operator*`
registrations are created, then sync them the same way (all three are
registered in the OKD ArgoCD), then verify:

```bash
export KUBECONFIG="$HOME/.kube/okd"
kubectl -n stackrox-operator rollout status deploy/stackrox-operator-controller-manager
# Pi operators: same check with ~/.kube/microshift / ~/.kube/microshift-dc2
```

### 4. Sync Central and verify

Sync `stackrox-central-services`. The `Central` CR triggers a fresh render;
the operator waits for the CNPG database to become reachable. Verify:

```bash
kubectl -n stackrox get central stackrox-central
kubectl -n stackrox rollout status deploy/central
kubectl -n stackrox logs deploy/central --tail=20
```

Log in to the UI with the Vault admin password
(`vault kv get --field=admin-password secret/homelab/stackrox/common`) — the
operator derives `central-htpasswd` from the `central-admin-password` secret.

### 5. Generate and store CRSs

`roxctl` is not installed locally; either install it or exec into the central
pod. If a CRS with that name already exists (e.g. from the pre-cutover
stack), generation fails with `init bundle or CRS already exists` — revoke
the old one first (`roxctl central crs revoke <name>`, same flags as below);
the stale CRSs have no consumers left once the old operands are gone, so
revoking is safe. Generate one CRS per cluster and store the **once-decoded**
`data.crs` value in Vault (it is `base64(base64(JSON{version,CAs,cert,key}))`;
the sensor reads the Secret as `base64(JSON)`):

```bash
export KUBECONFIG="$HOME/.kube/okd"
ADMIN_PASSWORD="$(kubectl -n stackrox get secret central-admin-password \
  -o jsonpath='{.data.password}' | base64 -d)"

for cluster in homelab microshift microshift-dc2 sandbox; do
  kubectl -n stackrox exec deploy/central -- \
    roxctl -e central.stackrox.svc:443 \
    --ca /run/secrets/stackrox.io/certs/ca.pem \
    --password "${ADMIN_PASSWORD}" \
    central crs generate "${cluster}" -o "/tmp/crs-${cluster}.yaml"
  kubectl -n stackrox exec -i deploy/central -- \
    cat "/tmp/crs-${cluster}.yaml" > "/tmp/crs-${cluster}.yaml"
  crs="$(yq -r '.data.crs' "/tmp/crs-${cluster}.yaml" | base64 -d)"
  vault kv patch "secret/homelab/stackrox/${cluster}" "crs=${crs}"
done
```

One CRS file can register multiple clusters, but per-cluster paths keep
rotation independent. ESO picks the value up on its next refresh
(`refreshInterval: 1h`); to force it sooner, touch the ExternalSecret's
metadata (any annotation patch re-triggers the reconcile). `vault kv patch
... crs=@-` does **not** work (no stdin support) — use the argument form
above.

### 6. Sync the secured-cluster apps

The preserved database still contains the pre-cutover cluster registrations,
and Central refuses to register a CRS for a cluster name that already exists
(`PermissionDenied: ... already-existing cluster "homelab"`). Delete the
stale registrations first — UI: Platform Configuration → Clusters → delete,
or via the API:

```bash
kubectl -n stackrox port-forward svc/central 8443:443 &
curl -sk -u "admin:${ADMIN_PASSWORD}" https://localhost:8443/v1/clusters
curl -sk -X DELETE -u "admin:${ADMIN_PASSWORD}" \
  https://localhost:8443/v1/clusters/<cluster-id>
```

Sync `stackrox-secured-cluster-services` (OKD), then the microshift and dc2
apps. The operator refuses to render secured workloads until
`cluster-registration-secret` exists — it requeues until ESO delivers it. A
stale pre-migration Secret of the same name is no obstacle: ESO overwrites it
and adopts it (ownerReference) on its next refresh. If the sensor stays in
`Init:Error` after the Secret updates, delete its pod to force an immediate
re-registration. Verify registration in the Central UI (Clusters page) on
each cluster.

### 7. Clean up Vault and obsolete resources

After the new stack is verified:

- Revoke the old CRSs and the old init bundle
  (`roxctl central crs revoke ...`, and delete the retired
  `stackrox-init-bundle` Secret from any cluster where it was applied — the
  obsolete `notes/stackrox-init-bundle.yaml` render was removed in this
  migration).
- Delete retired Vault keys: `homelab/stackrox/central#central-htpasswd`,
  `homelab/stackrox/central#central-tls-*`, `homelab/stackrox/common#ca-pem`
  (StackRox CA — only if nothing else uses it),
  `homelab/stackrox/scanner-v4#*`, `homelab/stackrox/secure#*`, and the
  `config-fingerprint` / `cluster-name` keys under
  `homelab/stackrox/{homelab,microshift,microshift-dc2,sandbox}`.
- Re-check `config-fingerprint` references in monitoring/alerting (the
  operator computes its own fingerprint; the old dc2 sensor panic
  `config-fingerprint: 2` disappears with the old workloads).

### 8. Post-cutover verification

- `kubectl -n stackrox get central,securedcluster` — status conditions healthy.
- Console: ACS plugin present, clusters registered, scanner healthy
  (`scanner-v4-indexer`/`matcher` have no HPA — fixed 2 replicas).
- `kubectl -n stackrox get vpa` — VPAs adopted the new pods.
- `kubectl -n stackrox get netpol` — operator-rendered NetworkPolicies present.
- `./main.bash stackrox_stop` / `stackrox_start` cycle works (operator is
  frozen first, replicas restored explicitly — the workloads are no longer
  ArgoCD-managed).

### Rollback

The old manifests live in git history (commit before this migration). To roll
back: delete the operator/CR applications, restore the previous commit of
`kubernetes/stackrox-central` + `kubernetes/stackrox-secure` + the ArgoCD
registrations, and re-sync. The CNPG database is untouched by either path.

[chart]: https://github.com/stackrox/helm-charts/tree/main/opensource/stackrox-operator
