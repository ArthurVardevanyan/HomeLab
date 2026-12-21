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
| `overlays/okd`         | Unmodified base                                                                            |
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

Delete the ArgoCD applications **before** syncing the new ones, so the old
Helm-rendered resources (and their ExternalSecret-managed TLS secrets) are
pruned instead of fighting the operator over ownership:

```bash
export KUBECONFIG="$HOME/.kube/okd"
argocd app delete stackrox-central-services stackrox-secured-cluster-services \
  --cascade || kubectl -n argocd delete application \
  stackrox-central-services stackrox-secured-cluster-services --cascade

export KUBECONFIG="$HOME/.kube/microshift"
kubectl -n argocd delete application stackrox-secured-cluster-services-microshift --cascade
# (same for the microshift-dc2 cluster)
```

If prune is unavailable, delete the rendered workloads and the retired
ExternalSecrets manually (deleting an ExternalSecret garbage-collects its
target Secret):

```bash
kubectl -n stackrox delete externalsecret \
  central-htpasswd central-tls scanner-v4-db-password scanner-v4-db-tls \
  scanner-v4-indexer-tls scanner-v4-matcher-tls \
  config-fingerprint service-ca admission-control-tls collector-tls sensor-tls
kubectl -n stackrox delete deploy,ds,svc,netpol,cm,secret,secrettoken \
  -l app.kubernetes.io/part-of=stackrox-central-services
# ... and the secured-cluster equivalents
```

Keep: the `scanner-v4-db` PVC (the operator reuses it; the CR pins
`rook-ceph-block-ci`/50Gi), the `stackrox` namespace, the CNPG cluster, and
the cert-manager `ca-bundle` ConfigMap.

### 3. Sync the operator apps

```bash
kubectl -n argocd patch application stackrox-operator \
  --type=merge -p '{"operation":{"initiatedAt":0}}'  # or use the ArgoCD UI
kubectl -n stackrox-operator rollout status deploy/stackrox-operator-controller-manager
```

(Same for `stackrox-operator-microshift` / `stackrox-operator-microshift-dc2`
on the Pi clusters.)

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
pod. Generate one CRS per cluster and store the **decoded** `data.crs` value
in Vault:

```bash
export KUBECONFIG="$HOME/.kube/okd"
ADMIN_PASSWORD="$(kubectl -n stackrox get secret central-admin-password \
  -o jsonpath='{.data.password}' | base64 -d)"

for cluster in homelab microshift microshift-dc2 sandbox; do
  kubectl -n stackrox exec deploy/central -- \
    roxctl --ca-pem /run/secrets/stackrox.io/certs/ca.pem \
    --password "${ADMIN_PASSWORD}" \
    central crs generate "${cluster}" -o "/tmp/crs-${cluster}.yaml"
  kubectl -n stackrox exec -i deploy/central -- \
    cat "/tmp/crs-${cluster}.yaml" > "/tmp/crs-${cluster}.yaml"
  # Extract the raw CRS (base64-decoded data.crs) and store it in Vault:
  yq '.data.crs' "/tmp/crs-${cluster}.yaml" | base64 -d \
    | vault kv patch "secret/homelab/stackrox/${cluster}" crs=@-
done
```

One CRS file can register multiple clusters, but per-cluster paths keep
rotation independent. Force ESO re-sync on the `cluster-registration-secret`
ExternalSecrets (or wait up to `refreshInterval: 1h`).

### 6. Sync the secured-cluster apps

Sync `stackrox-secured-cluster-services` (OKD), then the microshift and dc2
apps. The operator refuses to render secured workloads until
`cluster-registration-secret` exists — it requeues until ESO delivers it.
Verify registration in the Central UI (Clusters page) on each cluster.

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
