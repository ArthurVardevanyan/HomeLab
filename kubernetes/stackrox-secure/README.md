# StackRox Secure

Secured clusters are deployed as [`SecuredCluster` custom resources][cr]
reconciled by the [StackRox operator](../stackrox-operator) — the
hand-vendored Helm renders, the `manual-certs` component, and the per-component
TLS ExternalSecrets were removed in the issue #931 migration. This app
contains the CR, the per-cluster Cluster Registration Secret (CRS)
ExternalSecret, the `stackrox` namespace, and the SCC sidecar.

## Table of Contents

- [StackRox Secure](#stackrox-secure)
  - [Table of Contents](#table-of-contents)
  - [Layout](#layout)
  - [Per-cluster configuration](#per-cluster-configuration)
  - [Cluster Registration Secret (CRS)](#cluster-registration-secret-crs)
  - [What changed in the operator migration](#what-changed-in-the-operator-migration)

## Layout

| Path                        | Contents                                                            |
| --------------------------- | ------------------------------------------------------------------- |
| `base/secured-cluster.yaml` | `SecuredCluster` CR skeleton (OKD defaults + shared resources)      |
| `base/namespace.yaml`       | `stackrox` namespace (PSA `privileged`, `app-ingress`, `ca-bundle`) |
| `components/openshift/`     | SCCs (`stackrox-{sensor,admission-control,collector}`)              |
| `overlays/okd/`             | CRS ESO, VPAs, OpenShift component                                  |
| `overlays/microshift/`      | CRS ESO + Pi CR overrides                                           |
| `overlays/microshift-dc2/`  | CRS ESO + Pi CR overrides                                           |
| `overlays/sandbox/`         | CRS ESO + CR overrides (dry run — no ArgoCD app)                    |

## Per-cluster configuration

The base CR targets OKD (`clusterName: homelab`, in-cluster endpoint, CORE_BPF
collection, 2 admission-control replicas). Overlays patch the CR:

| Field                          | okd (`homelab`)                                                | microshift / microshift-dc2                                  | sandbox      |
| ------------------------------ | -------------------------------------------------------------- | ------------------------------------------------------------ | ------------ |
| `clusterName`                  | `homelab`                                                      | `microshift` / `microshift-dc2`                              | `sandbox`    |
| `centralEndpoint`              | `central.stackrox.svc:443`                                     | `central-stackrox.app.okd.homelab.arthurvardevanyan.com:443` | gateway host |
| `admissionControl.replicas`    | 2                                                              | 1                                                            | 2 (base)     |
| `perNode.collector.collection` | `CORE_BPF`                                                     | `NoCollection` (compliance-only Pi)                          | `CORE_BPF`   |
| `monitoring.openshift.enabled` | true (default)                                                 | **false** (no monitoring stack)                              | true         |
| `scannerV4.scannerComponent`   | AutoSense (default; sibling Central exists → no local scanner) | **Disabled** (no sibling Central)                            | AutoSense    |

The Pis must set `monitoring.openshift.enabled: false` and
`scannerV4.scannerComponent: Disabled` explicitly: MicroShift has no
OpenShift monitoring stack, and without a sibling `Central` CR in the namespace
the operator's AutoSense policy would deploy a local scanner-v4 on the Pi.

The `advanced-cluster-security` ConsolePlugin is rendered by the operator on
OKD; the Pi operator deployments disable it via
`ROX_OCP_CONSOLE_INTEGRATION=false` (see the [operator README](../stackrox-operator/README.md#layout)).

## Cluster Registration Secret (CRS)

Each overlay syncs a per-cluster CRS from Vault into the
`cluster-registration-secret` Secret (key `crs`) in the `stackrox` namespace.
The operator reads it (`crs.DeserializeSecret`) and refuses to render the
secured workloads until it exists — it requeues until ESO delivers it.

Generate a CRS with `roxctl` (run inside the central pod — roxctl is not
installed locally):

```bash
export KUBECONFIG="$HOME/.kube/okd"
ADMIN_PASSWORD="$(kubectl -n stackrox get secret central-admin-password \
  -o jsonpath='{.data.password}' | base64 -d)"

kubectl -n stackrox exec deploy/central -- \
  roxctl --ca-pem /run/secrets/stackrox.io/certs/ca.pem \
  --password "${ADMIN_PASSWORD}" \
  central crs generate microshift -o /tmp/crs-microshift.yaml
kubectl -n stackrox exec -i deploy/central -- cat /tmp/crs-microshift.yaml \
  > /tmp/crs-microshift.yaml

# Store the decoded data.crs value in Vault:
yq '.data.crs' /tmp/crs-microshift.yaml | base64 -d \
  | vault kv patch secret/homelab/stackrox/microshift crs=@-
```

Full cutover procedure (including revoking old CRSs and Vault cleanup):
[operator README — cutover runbook](../stackrox-operator/README.md#cutover-runbook-issue-931).

## What changed in the operator migration

- Sensor, admission-control, the collector DaemonSet, RBAC, webhooks,
  services, NetworkPolicies, monitoring, and all TLS secrets
  (`sensor-tls`, `admission-control-tls`, `collector-tls`, `service-ca`,
  `tls-cert-*`) are rendered by the operator — the vendored
  `deployment.yaml`, `daemon-set.yaml`, `rbac.yaml`, `service.yaml`,
  `webhook.yaml`, `network-policy.yaml`, `config-map.yaml`, and
  `base/secret.yaml` are gone.
- `components/manual-certs` is retired: certificate refresh is now
  CRS-driven, so the chart's default `helmManaged=true` behavior
  (`tls-cert-*` secret names written by Sensor at registration time) works
  as-is.
- The `config-fingerprint` ExternalSecret and the Vault `config-fingerprint`
  keys are retired — the operator computes its own config fingerprint (this
  also fixes the dc2 sensor `config-fingerprint: 2` panic).
- The vendored `console-plugin.yaml` (OKD overlay) is gone: the operator
  renders the `advanced-cluster-security` ConsolePlugin itself when the
  install method is `operator`.
- Cluster names are hardcoded in the CRs (`homelab`, `microshift`,
  `microshift-dc2`, `sandbox`); the `cluster-name` Vault keys and
  `helm-cluster-config` secrets are no longer used.

[cr]: https://pkg.go.dev/github.com/stackrox/stackrox/operator/api/v1alpha1#SecuredCluster
