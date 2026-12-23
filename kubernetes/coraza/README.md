# Coraza Kubernetes Operator

Vendored deployment manifests for the
[Coraza Kubernetes Operator](https://github.com/networking-incubator/coraza-kubernetes-operator)
(the upstream is a Red Hat-hosted networking-incubator project).

## Table of Contents

- [Table of Contents](#table-of-contents)
- [Deployment Model](#deployment-model)
- [Metrics Scrape Authentication](#metrics-scrape-authentication)
- [Release Pin](#release-pin)
- [Re-vendoring the Manifests](#re-vendoring-the-manifests)

## Deployment Model

- `base/` holds Helm-rendered manifests split per resource, plus the CRDs
  under `crds/`. The xDS/ECDS serving certificate comes from the OpenShift
  service CA: the chart renders `service-ca.yaml` (CA-bundle ConfigMap) and
  annotates the Service so the cluster issues and renews the serving Secret
  (`tls.serviceCA`, on by default when `openshift.enabled=true`). No
  cert-manager piece is needed anymore.
- `overlays/okd/` adds the VPA and the namespace EgressFirewall.
- Deliberate deviations from the raw chart render (repo compliance rules):
  named containerPorts (`xds`, `metrics`, `health`) with named probe/Service
  targets instead of numeric ports, and explicit `restartPolicy`,
  `schedulerName`, and `dnsPolicy` on the Deployment. Keep them when
  re-vendoring.
- Deployed by the ArgoCD app `coraza-operator`
  ([kubernetes/argocd/components/applications/okd/coraza.yaml](../argocd/components/applications/okd/coraza.yaml)).
- `base/metrics-auth.yaml` is a local addition (not chart-rendered): the
  scrape ServiceAccount, its RBAC, and the token Secret for the metrics
  endpoint. See [Metrics Scrape Authentication](#metrics-scrape-authentication).

## Metrics Scrape Authentication

The chart's ServiceMonitor template hardcodes `bearerTokenFile`, which
prometheus-operator rejects (`PrometheusOperatorRejectedResources` alert —
the monitor is never accepted and the metrics are never scraped). The chart
exposes no values escape hatch for this, so the vendored `servicemonitor.yaml`
deviates: it presents a dedicated ServiceAccount token via
`authorization.credentials` instead.

`base/metrics-auth.yaml` provides:

- the `coraza-metrics-reader` ServiceAccount in `coraza-system`;
- a ClusterRole/ClusterRoleBinding granting it `get` on `nonResourceURLs
/metrics` — the coraza metrics server authenticates with TokenReview +
  SubjectAccessReview, so the scrape identity needs this permission (mirrors
  the cluster's `prometheus-user-workload` grant);
- `coraza-metrics-reader-token`, an empty Secret annotated with
  `kubernetes.io/service-account.name`. The cluster's token controller
  populates `data.token` with a non-expiring token. This legacy mechanism
  still works on OKD 1.36, but Red Hat may remove it — re-verify when
  upgrading the cluster.

The `coraza-operator` ArgoCD Application ignores `/data` on that Secret so
syncs don't fight the token controller.

## Release Pin

We run published upstream release images (multi-arch, digest-pinned) and give
the maintainers OpenShift/OKD test signal through them (upstream issue #18).

| Item         | Value                                                                                                                                                                    |
| ------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Upstream     | `networking-incubator/coraza-kubernetes-operator`                                                                                                                        |
| Release      | `v0.6.0` (2026-12-11)                                                                                                                                                    |
| Commit       | `93126c031fcc0c0747070ef02bada81622914280`                                                                                                                               |
| Image        | `ghcr.io/networking-incubator/coraza-kubernetes-operator`                                                                                                                |
| Tag/digest   | `v0.6.0@sha256:775e49519d43bee75b0c901f38d5770edca7fad0fd21baf07fe935443dd3f6bc`                                                                                         |
| Bundled wasm | `coraza-rs` v0.0.3 `envoy-coraza` (`sha256:450de4f4…`, digest-verified by the operator at startup; no CRS embedded — CRS rules are delivered as RuleSource/RuleData CRs) |

Caveats:

- Upstream has not bumped `Chart.yaml` for the RCs, so the vendored
  `helm.sh/chart` / `app.kubernetes.io/version` labels still read `0.5.0`;
  the release is identified by the image tag, not the labels.
- The chart's default image tag follows `Chart.AppVersion` (also stale), so
  always set `image.repository`/`image.tag` explicitly when re-vendoring and
  paste the digest into `base/deployment.yaml`.
- Service-CA rotation requires an operator restart (the operator caches the
  CA it reads at startup); OpenShift renews the serving cert well before
  expiry, so this is rare.

## Re-vendoring the Manifests

```sh
git clone --branch <release-tag> https://github.com/networking-incubator/coraza-kubernetes-operator /tmp/coraza-op
helm template coraza-kubernetes-operator /tmp/coraza-op/charts/coraza-kubernetes-operator -n coraza-system \
  --set openshift.enabled=true \
  --set istio.revision=openshift-gateway \
  --set metrics.serviceMonitor.enabled=true \
  --set image.repository=ghcr.io/networking-incubator/coraza-kubernetes-operator \
  --set image.tag=<release-tag>
```

Split the render into `base/` (see existing file split), copy the four CRDs
from `charts/coraza-kubernetes-operator/crds/` into `base/crds/`, pin the
image digest in `base/deployment.yaml` (verify with
`skopeo inspect docker://ghcr.io/networking-incubator/coraza-kubernetes-operator:<release-tag>`),
run `pre-commit run prettier --files <changed files>` to normalize the CRD
formatting, then `k8s-gitops-ci kustomize-fix -dir kubernetes/coraza`.
