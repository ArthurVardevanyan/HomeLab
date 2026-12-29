# StackRox

StackRox is deployed with the [StackRox operator][chart]. The operator owns the
operand workload set, while this app contains the CRDs, `Central` and
`SecuredCluster` custom resources, ExternalSecrets, CNPG database configuration,
SCCs, VPAs, Gateway API exposure, and DNS records that sit around it.

## Table of Contents

- [StackRox](#stackrox)
  - [Table of Contents](#table-of-contents)
  - [Layout](#layout)
  - [ArgoCD applications](#argocd-applications)
  - [Sync ordering](#sync-ordering)
  - [What the operator owns](#what-the-operator-owns)
  - [Secrets](#secrets)
  - [External sensor exposure](#external-sensor-exposure)
    - [central-tls must carry the sensor hostname SAN](#central-tls-must-carry-the-sensor-hostname-san)
  - [Operations](#operations)
    - [Upgrades](#upgrades)
    - [Cluster Registration Secrets](#cluster-registration-secrets)
    - [Maintenance](#maintenance)
  - [Migration history](#migration-history)
    - [Issue #931: operator cutover](#issue-931-operator-cutover)
    - [Issue #953: remote-sensor exposure](#issue-953-remote-sensor-exposure)
    - [Application consolidation](#application-consolidation)
    - [Rollback](#rollback)

## Layout

| Path                                    | Contents                                                                                                  |
| --------------------------------------- | --------------------------------------------------------------------------------------------------------- |
| `base/operator/`                        | StackRox operator CRDs, RBAC, deployment, metrics service, and `stackrox-operator` namespace              |
| `base/central/`                         | `Central` CR, password ExternalSecrets, Gateway API exposure, Central VPAs, and commented Velero schedule |
| `base/secured-cluster/`                 | `SecuredCluster` CR skeleton and the `stackrox` namespace                                                 |
| `components/cnpg/`                      | CNPG `stackrox` cluster, ScheduledBackup, NetworkPolicies, and PodMonitor                                 |
| `components/secured-cluster-openshift/` | Sensor, admission-control, and collector SCCs                                                             |
| `overlays/okd/`                         | Operator + Central + secured cluster, CNPG, SCCs, EgressFirewall, VPAs, CRS ESO                           |
| `overlays/microshift/`                  | Operator + secured cluster with MicroShift overrides and CRS ESO                                          |
| `overlays/microshift-dc2/`              | Operator + secured cluster with MicroShift overrides and CRS ESO                                          |
| `overlays/sandbox/`                     | Render-only secured-cluster overlay; no ArgoCD Application is registered                                  |

The `stackrox` namespace is intentionally rendered by the secured-cluster base.
The operator base uses its own `stackrox-operator` namespace, so combining the
bases does not flatten their namespace transformers into one another.

## ArgoCD applications

One Application is registered per cluster:

| Application               | Cluster server                             | Source path               | Contents                       |
| ------------------------- | ------------------------------------------ | ------------------------- | ------------------------------ |
| `stackrox`                | OKD (`https://kubernetes.default.svc`)     | `overlays/okd`            | Operator, Central, secured CRs |
| `stackrox-microshift`     | `https://microshift.arthurvardevanyan.com` | `overlays/microshift`     | Operator and secured CR        |
| `stackrox-microshift-dc2` | `https://microshift.dc2.vardevanyan.com`   | `overlays/microshift-dc2` | Operator and secured CR        |

The unified Applications intentionally omit `spec.destination.namespace`: they
manage resources in both `stackrox` and `stackrox-operator`, and every
namespaced resource carries its namespace explicitly through Kustomize or the
manifest.

## Sync ordering

The old per-component Applications used `argocd.argoproj.io/sync-wave`
annotations on the Application objects. Those waves only ordered Application
registration; they did not order reconciliation of their contents.

The unified Application uses resource-level waves instead:

1. StackRox CRDs use wave `-2`.
2. Remaining operator and sidecar resources use ArgoCD's default wave `0`.
3. `Central` and `SecuredCluster` CRs also use wave `0`, after the CRDs exist.

The CRs retain `SkipDryRunOnMissingResource=true`. They do not wait for the
operator Deployment to become ready; the API server accepts them once the CRD
is established, and the operator reconciles them when it starts.

## What the operator owns

- Workloads: `central`, `central-worker`, `config-controller`,
  `scanner-v4-{db,indexer,matcher}`, `sensor`, `admission-control`, and the
  `collector` DaemonSet.
- TLS and credentials: `central-tls`, scanner TLS secrets, sensor/service
  certificates, `central-htpasswd`, and `scanner-v4-db-password`.
- NetworkPolicies, PrometheusRules, ServiceMonitors, webhook configurations,
  the `central-ocp` service, and `injected-cabundle-*` ConfigMaps.
- Operand image versions. Renovate tracks the operator image; operand versions
  follow the operator release.

Cluster-specific sidecars remain in this repository: SCCs, EgressFirewall,
VPAs, Gateway API resources, DNS records, CNPG configuration, and ExternalSecrets.

## Secrets

Only values that must originate outside the operator use ExternalSecrets:

| Secret                        | Vault path / property                    | Consumer                                            |
| ----------------------------- | ---------------------------------------- | --------------------------------------------------- |
| `central-admin-password`      | `homelab/stackrox/common#admin-password` | `spec.central.adminPasswordSecret` (key `password`) |
| `central-db-password`         | `homelab/stackrox/db#password`           | `spec.central.db.passwordSecret` (key `password`)   |
| `cluster-registration-secret` | `homelab/stackrox/<cluster>#crs`         | Operator secured-cluster registration               |

The operator derives `central-htpasswd` from `central-admin-password` and
generates `scanner-v4-db-password` and operand certificates itself. Do not
reintroduce ExternalSecrets for operator-managed TLS material.

The Central database is external to the operator workload:
`spec.central.db.connectionString` targets the CNPG `stackrox` cluster's
`stackrox-rw` service. The pg_dump configuration additionally consumes
`homelab/stackrox/postgres#uri`; keep that key when rotating database secrets.

## External sensor exposure

Two Gateway API paths serve two different client types:

| Client                                      | Hostname                                             | Path                                                                                                                  |
| ------------------------------------------- | ---------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| UI / REST API                               | `central-stackrox.okd.homelab.arthurvardevanyan.com` | `https` listener, **Terminate** with the Let's Encrypt cert (`central-default-tls-cert`), re-encrypt to `central-ocp` |
| Remote sensors (microshift, microshift-dc2) | `central-sensor.okd.homelab.arthurvardevanyan.com`   | `sensor` listener, **Passthrough** + `TLSRoute` → `central:443`                                                       |

Sensor registration is mTLS gRPC. A Terminate or re-encrypt hop drops the
registrant client certificate and stalls the handshake, so remote sensors must
use the passthrough listener. The `central-sensor` A record is managed by
external-dns from `base/central/gateway/dns.yaml`; external-dns does not watch
TLSRoute resources.

### central-tls must carry the sensor hostname SAN

The sensor verifies both the CA and hostname of Central's certificate.
`central-tls` is issued by Central's own StackRox CA and by default only
contains `central.stackrox` / `central.stackrox.svc`. Neither the operator nor a
Central restart adds external SANs.

Add the sensor hostname by reissuing the service certificate **with the same CA
and the same private key**, so the CA embedded in existing cluster registration
secrets remains valid:

```bash
export KUBECONFIG="$HOME/.kube/okd"
work="$(mktemp -d)" && cd "$work"
kubectl -n stackrox get secret central-tls -o jsonpath='{.data.ca\.pem}' | base64 -d > ca.pem
kubectl -n stackrox get secret central-tls -o jsonpath='{.data.ca-key\.pem}' | base64 -d > ca-key.pem
kubectl -n stackrox get secret central-tls -o jsonpath='{.data.key\.pem}' | base64 -d > key.pem
openssl req -new -key key.pem \
  -subj "/OU=CENTRAL_SERVICE/CN=CENTRAL_SERVICE: Central" -out central.csr
cat > v3_ext <<'EOF'
subjectAltName = DNS:central.stackrox, DNS:central.stackrox.svc, DNS:central-sensor.okd.homelab.arthurvardevanyan.com
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth, clientAuth
EOF
openssl x509 -req -in central.csr -CA ca.pem -CAkey ca-key.pem \
  -CAcreateserial -days 365 -extfile v3_ext -out cert-new.pem
openssl verify -CAfile ca.pem cert-new.pem
kubectl -n stackrox patch secret central-tls --type=merge \
  -p "{\"data\":{\"cert.pem\":\"$(base64 -w0 cert-new.pem)\"}}"
kubectl -n stackrox delete pod -l app=central
```

Never remove `ca.pem` or `ca-key.pem` from `central-tls`: that rotates the StackRox
CA and invalidates every Cluster Registration Secret. Repeat this procedure if
the service certificate is regenerated without the sensor SAN.

## Operations

### Upgrades

Bump the operator image in `base/operator/deployment.yaml`. The pin is manual
by design (unmanaged by Renovate, #1071): bump it only through a human PR that
reviews the full release surface, with CRDs and RBAC re-rendered from the
`stackrox-operator` Helm chart. On operator upgrade, the reconciler re-renders
its bundled charts and upgrades each existing release; operand workloads roll to
the new version automatically. CRDs carry `helm.sh/resource-policy: keep`.

### Cluster Registration Secrets

Each secured cluster uses a Cluster Registration Secret (CRS) stored in Vault and
synchronized by the overlay's `cluster-registration-secret` ExternalSecret. The
operator refuses to render secured workloads until the Secret exists.

Generate a CRS from the central pod (`roxctl` is not installed locally). Use the
in-cluster service endpoint and Central's CA:

```bash
export KUBECONFIG="$HOME/.kube/okd"
ADMIN_PASSWORD="$(kubectl -n stackrox get secret central-admin-password \
  -o jsonpath='{.data.password}' | base64 -d)"

cluster=microshift
kubectl -n stackrox exec deploy/central -- \
  roxctl -e central.stackrox.svc:443 \
  --ca /run/secrets/stackrox.io/certs/ca.pem \
  --password "${ADMIN_PASSWORD}" \
  central crs generate "${cluster}" -o "/tmp/crs-${cluster}.yaml"
kubectl -n stackrox exec -i deploy/central -- \
  cat "/tmp/crs-${cluster}.yaml" > "/tmp/crs-${cluster}.yaml"
crs="$(yq -r '.data.crs' "/tmp/crs-${cluster}.yaml" | base64 -d)"
vault kv patch "secret/homelab/stackrox/${cluster}" "crs=${crs}"
rm -f "/tmp/crs-${cluster}.yaml"
```

Generated `data.crs` is double base64-encoded: the value stored in Vault is
decoded once, matching the sensor's Secret decoding. If a CRS with the cluster
name already exists, generation fails with `init bundle or CRS already exists`;
revoke the stale CRS first with `roxctl central crs revoke <name>`. ESO refreshes
every hour; patching an annotation on the ExternalSecret forces an earlier
reconcile.

### Maintenance

Use `./main.bash stackrox_stop` and `./main.bash stackrox_start` for maintenance.
The stop path freezes the operator first. The start path restores workload
replicas explicitly because operator-managed workloads are not restored by an
ArgoCD sync.

## Migration history

### Issue #931: operator cutover

The hand-vendored `stackrox-central-services` and
`stackrox-secured-cluster-services` Helm renders were replaced by the operator.
Central data was preserved by retaining the CNPG `stackrox` database. The old
Helm-managed workloads and certificates were removed, fresh CRSs were issued,
and stale pre-cutover cluster registrations were deleted from Central before
re-registration.

### Issue #953: remote-sensor exposure

Remote sensors initially failed through the Let's Encrypt Terminate listener
because their mTLS client certificate could not reach Central. A dedicated
Gateway API passthrough listener and TLSRoute were added, and `central-tls` was
reissued with the `central-sensor.okd.homelab.arthurvardevanyan.com` SAN while
preserving its CA and private key.

### Application consolidation

The former `stackrox-operator`, `stackrox-central`, and `stackrox-secure`
directories and their seven ArgoCD Applications were folded into this directory
and three cluster-scoped Applications. The migration changes GitOps ownership
and ordering only; rendered resource specifications are unchanged. No workload,
database, namespace, CRD, or certificate is recreated by the consolidation.

### Rollback

The previous split layout remains in Git history. To roll back, revert this
consolidation commit, remove the unified Applications without cascade, restore
the prior ArgoCD registrations, and sync them without pruning. The CNPG database
and operator-managed resources are unaffected by either layout.

[chart]: https://github.com/stackrox/helm-charts/tree/main/opensource/stackrox-operator
