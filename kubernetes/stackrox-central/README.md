# StackRox Central

Central is deployed as a [`Central` custom resource][cr] reconciled by the
[StackRox operator](../stackrox-operator) — the hand-vendored Helm renders
were removed in the issue #931 migration. This app contains the CR, the
ExternalSecrets it consumes, and the cluster-specific sidecars the operator
does not render.

## Table of Contents

- [StackRox Central](#stackrox-central)
  - [Table of Contents](#table-of-contents)
  - [Layout](#layout)
  - [Secrets](#secrets)
  - [What changed in the operator migration](#what-changed-in-the-operator-migration)
  - [External sensor exposure (Gateway API)](#external-sensor-exposure-gateway-api)
    - [central-tls must carry the sensor hostname SAN](#central-tls-must-carry-the-sensor-hostname-san)
  - [Operations](#operations)

## Layout

| Path                | Contents                                                                                                   |
| ------------------- | ---------------------------------------------------------------------------------------------------------- |
| `base/central.yaml` | `Central` CR (`stackrox-central`) — resources, DB, scanner sizing                                          |
| `base/secret.yaml`  | ExternalSecrets: `central-admin-password`, `central-db-password`                                           |
| `base/gateway/`     | Gateway API exposure (ListenerSet, HTTPRoute, TLSRoute, DNSEndpoint, Certificate, BackendTLSPolicy, Probe) |
| `base/vpa.yaml`     | VerticalPodAutoscalers for central, config-controller, scanner-v4-*                                        |
| `base/velero.yaml`  | Velero schedule (commented out)                                                                            |
| `components/cnpg/`  | CNPG cluster `stackrox` (external Central database), backup, netpols                                       |
| `overlays/okd/`     | SCCs, EgressFirewall, CNPG component                                                                       |

## Secrets

Only two ExternalSecrets remain; everything else is operator-managed:

| Secret                   | Vault path / property                    | Consumer                                            |
| ------------------------ | ---------------------------------------- | --------------------------------------------------- |
| `central-admin-password` | `homelab/stackrox/common#admin-password` | `spec.central.adminPasswordSecret` (key `password`) |
| `central-db-password`    | `homelab/stackrox/db#password`           | `spec.central.db.passwordSecret` (key `password`)   |

The operator derives `central-htpasswd` from `central-admin-password` and
auto-generates `scanner-v4-db-password`. The `central-tls`,
`scanner-v4-{db,indexer,matcher}-tls`, and legacy `central-htpasswd`
ExternalSecrets (and the Vault TLS/cert fields they sourced) are retired —
the operator owns the full certificate lifecycle (issue #843 superseded).

The Central database is external: `spec.central.db.connectionString` points at
the CNPG cluster `stackrox` (`stackrox-rw` read-write service), so the
operator does not manage a central-db workload or PVC.

## What changed in the operator migration

- Workloads, services, RBAC, config maps, NetworkPolicies, monitoring
  resources, webhooks, and the `central-ocp` service are rendered by the
  operator from the CR — the vendored `deployment.yaml`, `service.yaml`,
  `rbac.yaml`, `config-map.yaml`, `network-policy.yaml`, `prometheusRule.yaml`,
  `service-monitor.yaml`, `hpa.yaml`, `pvc.yaml`, and `crds.yaml` are gone.
- The `scanner-v4-db` PVC (50Gi, `rook-ceph-block-ci`) is reused; the CR pins
  the same claim name, size, and storage class.
- scanner-v4 indexer/matcher run with fixed 2 replicas (`autoScaling:
Disabled`) to preserve the pre-migration behavior (no HPA).
- `central-worker` is new (operator default `enabled: true`).
- The Gateway API exposure is unchanged: `central-ocp` carries the
  `service.beta.openshift.io/serving-cert-secret-name: central-ocp-tls`
  annotation, so the BackendTLSPolicy keeps validating against the
  cert-manager-managed `ca-bundle` ConfigMap (OpenShift service-serving CA).
- Certificate renewal runbooks and `scripts.sh` are obsolete — see
  [the operator README](../stackrox-operator/README.md#cutover-runbook-issue-931)
  for the cutover procedure.

## External sensor exposure (Gateway API)

Two exposures serve two different client types:

| Client                                      | Hostname                                             | Path                                                                                                                    |
| ------------------------------------------- | ---------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------- |
| UI / REST API                               | `central-stackrox.okd.homelab.arthurvardevanyan.com` | `https` listener, **Terminate** with the Let's Encrypt cert (`central-default-tls-cert`), re-encrypted to `central-ocp` |
| Remote sensors (microshift, microshift-dc2) | `central-sensor.okd.homelab.arthurvardevanyan.com`   | `sensor` listener, **Passthrough** + `TLSRoute` → `central:443`                                                         |

Sensors must use passthrough: their registration handshake is mTLS gRPC, and
a Terminate/re-encrypt hop drops the registrant client certificate (the
handshake then stalls with `DeadlineExceeded`). With passthrough the raw TLS
stream reaches Central, which presents `central-tls`.

### central-tls must carry the sensor hostname SAN

The sensor verifies both the CA and the hostname of Central's certificate.
`central-tls` is issued by Central's own StackRox CA and by default only
contains `central.stackrox` / `central.stackrox.svc` — neither the operator
nor a Central restart adds external SANs (verified during the #931 cutover).
The sensor hostname is added by re-issuing the service certificate **with the
same CA and the same private key**, so the CA embedded in the cluster
registration secrets stays valid:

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
openssl verify -CAfile ca.pem cert-new.pem   # must print: cert-new.pem: OK
kubectl -n stackrox patch secret central-tls --type=merge \
  -p "{\"data\":{\"cert.pem\":\"$(base64 -w0 cert-new.pem)\"}}"
kubectl -n stackrox delete pod -l app=central
```

**Never delete `ca.pem`/`ca-key.pem` from `central-tls`** — that rotates the
StackRox CA and invalidates every cluster registration secret. Repeat this
procedure if the service certificate is ever regenerated without the SAN
(e.g. after deleting `cert.pem`/`key.pem`).

The `central-sensor` A record (`10.101.9.240`, the https-gateway LB IP) is
managed by external-dns via the `DNSEndpoint` in `base/gateway/dns.yaml`.

## Operations

- **Admin password**: rotate in Vault
  (`vault kv patch secret/homelab/stackrox/common admin-password=...`); ESO
  re-syncs and the operator updates `central-htpasswd` on the next reconcile.
- **Maintenance stop/start**: `./main.bash stackrox_stop` / `stackrox_start`
  freezes the operator first, then hibernates CNPG and scales the workloads;
  `stackrox_start` restores replicas explicitly (the workloads are
  operator-managed, so ArgoCD syncs do not restore them).
- **Upgrades**: bump the operator image in
  [`kubernetes/stackrox-operator`](../stackrox-operator); operand images and
  chart templates follow the operator release.

[cr]: https://pkg.go.dev/github.com/stackrox/stackrox/operator/api/v1alpha1#Central
