# Reloader

[Reloader](https://github.com/stakater/Reloader) watches Secrets and ConfigMaps
and triggers rollouts of the workloads that reference them — closing the gap
where ESO updates a target Secret in place (fixed name, no content hash) and
pods consuming it via `secretKeyRef`/`envFrom` keep stale values until an
unrelated restart. `configMapGenerator` output is not a gap (content-hashed
names, ArgoCD sync rolls out on change).

Implements the installation part of
[HomeLab issue #1130](https://github.com/ArthurVardevanyan/HomeLab/issues/1130).
Runs on OKD (2 replicas, HA) and the two MicroShift edge boxes (singleton).
Opt-in is per-workload via `reloader.stakater.com/auto: "true"` on the
workload's top-level `metadata.annotations` (shipped in #1134 — `llm` pilot —
and #1136 — the remainder).

**Version: v1** (chart `stakater/reloader` 2.2.21, app `v1.4.25`). v2 is still
beta (operator + CRDs — more surface than this niche need warrants) while v1 is
feature-frozen but security-patched; re-evaluate v2 when it reaches stable.

## Table of Contents

- [Reloader](#reloader)
  - [Table of Contents](#table-of-contents)
  - [Layout](#layout)
  - [Rendering the Helm chart](#rendering-the-helm-chart)
  - [OpenShift / restricted-v2 notes](#openshift--restricted-v2-notes)
  - [RBAC scope](#rbac-scope)
  - [High availability](#high-availability)
  - [MicroShift edge boxes](#microshift-edge-boxes)
  - [GitOps drift](#gitops-drift)
  - [Follow-up](#follow-up)
  - [References](#references)

## Layout

```text
kubernetes/reloader/
├── base/                    # Namespace (restricted PSA) + LimitRange
├── components/
│   ├── helm/                # Vendored `helm template` output (Deployment, RBAC)
│   └── openshift/           # NetworkPolicy + EgressFirewall (OKD only)
├── overlays/
│   ├── okd/                 # OKD: 2 replicas + openshift component
│   ├── microshift/          # Edge: singleton, no openshift component
│   └── microshift-dc2/      # Inherits ../microshift
├── values.yaml              # Inputs used to render the Helm chart
└── README.md
```

Registered per-cluster under
[kubernetes/argocd/components/applications/](../argocd/components/applications/)
(`okd/reloader.yaml`, `microshift/reloader.yaml`,
`microshift-dc2/reloader.yaml`).

## Rendering the Helm chart

`components/helm/` is vendored `helm template` output — do not hand-edit
except for the post-render adjustments below. Re-render after a version bump:

```bash
helm repo add stakater https://stakater.github.io/stakater-charts
helm repo update stakater
helm pull stakater/reloader --version <chart-version> --untar --untar-dir /tmp/reloader-chart
helm template reloader /tmp/reloader-chart/reloader -n reloader \
  -f kubernetes/reloader/values.yaml > /tmp/reloader-rendered.yaml
```

Split the output into `deployment.yaml` + `rbac.yaml`, then re-apply:

- the `# renovate:` comment + `@sha256:` digest on the image line — keep it
  the **multi-arch index digest** (a platform-specific child manifest breaks
  arm64); keep `values.yaml`'s `image.tag` in sync,
- removal of `runAsUser: 65534` from the pod `securityContext` (nulled in
  `values.yaml` — restricted-v2 assigns an arbitrary UID; the image is
  distroless and runs fine with any UID),
- explicit PodSpec defaults the chart does not expose (`dnsPolicy`,
  `enableServiceLinks`, `restartPolicy`, `schedulerName`),
- stripping of helm metadata: `meta.helm.sh/release-*` annotations and the
  version-pinned labels the chart's label helper always renders
  (`helm.sh/chart`, `chart`, `app.kubernetes.io/version`, `heritage`,
  `app.kubernetes.io/managed-by`) — these churn on every upgrade. Keep only
  `app`, `release`, `app.kubernetes.io/name`, `app.kubernetes.io/instance`.

`topologySpreadConstraints` is chart-native
(`.Values.reloader.deployment.topologySpreadConstraints`) — re-rendering
reproduces it from `values.yaml` automatically; it is not a post-render
adjustment.

## OpenShift / restricted-v2 notes

- Security context: `runAsNonRoot: true`, pod-level `seccompProfile:
RuntimeDefault`, container-level `allowPrivilegeEscalation: false` +
  `capabilities.drop: [ALL]`, `readOnlyRootFileSystem: true` (emptyDir at
  `/tmp`). No privileged, host* namespaces, hostPath, host ports, or added
  capabilities.
- NetworkPolicy (OKD only): `deny-all` + egress allows to kube-apiserver
  (6443) and DNS (5353, repo convention). No ingress allow is needed for
  kubelet probes (9090, `/live` + `/metrics`): OVN-Kubernetes exempts probe
  traffic from the pod's own node under ingress NetworkPolicy enforcement.
- EgressFirewall (OKD only): restricts the `reloader` namespace to
  kube-apiserver (control-plane nodes, TCP 6443) with a final explicit `Deny
0.0.0.0/0`. Reloader is purely in-cluster; cluster-internal pod/service
  traffic (e.g. CoreDNS) is not subject to the OVN egress firewall.

## RBAC scope

`watchGlobally: true` (upstream default) — the ClusterRole grants, in all
namespaces: `get/list/watch` on Secrets/ConfigMaps (the watch is the whole
point), `get/list/update/patch` on Deployments/DaemonSets/StatefulSets (the
rollout trigger), `get/list` on CronJobs, `create/delete/list/get` on Jobs
(Reloader recreates Jobs to restart them), `create/patch` on Events; plus
namespace-local Roles for leader-election state (Leases when `enableHA`). This
is the minimum Reloader can function with.

## High availability

OKD runs **2 replicas with leader election** (`enableHA: true`, Lease
`stakater-reloader-lock`): only the leader acts on reload events, and
**running more than one replica without `enableHA` causes duplicate reloads**,
so the two must always ship together. Failover takes ~15s (client-go
defaults). The edge boxes are the exception: **single replica** — singleton is
accepted there (see [MicroShift edge boxes](#microshift-edge-boxes)).

Replicas are hard-spread across nodes (`topologySpreadConstraints`: maxSkew 1
on `kubernetes.io/hostname`, `DoNotSchedule`). The chart's auto-added
anti-affinity is only `preferred` — on 2026-12-31 both replicas landed on
server-2 and one node's API-connectivity blip stepped down _both_, doubling
the damage.

`syncAfterRestart` is **off**. Reloader v1 persists no state, so a new
leader's informer initial LIST arrives as _create_ events for every watched
Secret and ConfigMap; with the replay enabled (`syncAfterRestart: true` +
`reloadOnCreate: true`) the create path reloads **every opted-in workload
regardless of whether anything changed**. On 2026-12-31 two brief API blips
(~04:58–05:06 and ~11:53–11:55 UTC) restarted the replicas and each restart
rolled ~22 workloads cluster-wide (two overlapping waves — the pods seen
"restarting at 7am" EST were this). With the flag off, restarts and failovers
are no-ops for workloads: initial-list objects are skipped
(`RecordSkipped("initial_list")`); only genuinely new resources
(`reloadOnCreate: true`) and genuinely changed resources (update path,
SHA-compared) trigger reloads.

**Tradeoff:** a change landing while _no_ replica leads is missed until the
resource changes again. ESO re-writes a Secret only when its data differs
(`reconcile.external-secrets.io/data-hash`), so:

- ESO writes **after** reloader recovers → caught by the update path (SHA
  differs) → reload.
- ESO wrote **during** the outage → the Secret already holds the new data and
  no further write comes → the workload stays stale until the next change.
  Volume-mounted Secrets self-heal via kubelet's periodic remount;
  `envFrom`/`secretKeyRef` env vars do not.

The outage window is seconds-to-minutes (leader election + container restart),
and the hard spread shrinks it further (one node's blip no longer removes the
leader). The residual risk is accepted: the alternative (replay-on-restart)
turns every blip into a cluster-wide rollout storm. `reloadOnCreate: true`
stays on — it covers resources created _after_ startup (e.g. an ExternalSecret's
first sync); initial-list objects are skipped even with `syncAfterRestart:
false`, so there is no replay side effect.

## MicroShift edge boxes

`overlays/microshift` (inherited by `overlays/microshift-dc2`) differs from
OKD in two ways:

- **Singleton** — patches `replicas: 2 → 1` (single-node hosts, no HA need).
  `enableHA` stays enabled: harmless with one replica, keeps the vendored
  manifest identical across clusters.
- **`components/openshift` skipped** — the OVN EgressFirewall CRD does not
  exist on MicroShift, and the OKD NetworkPolicies would cut reloader off from
  the API server: `allow-api-server` targets the `openshift-kube-apiserver`
  pod, but on MicroShift the API server is not a pod (the `kubernetes` Service
  endpoints are the kube-vip VIP). The edge boxes run without NetworkPolicies.

The pinned image digest is the multi-arch index digest, so the same manifest
runs on arm64 (`microshift`) and amd64 (`microshift-dc2`).

## GitOps drift

`reloadStrategy: annotations` (upstream recommendation for GitOps): instead of
injecting a dummy `STAKATER_*` env var, Reloader adds a
`reloader.stakater.com/last-reloaded-from` annotation to the target workload's
**pod template metadata** — the pod template diff still triggers a rolling
update, the container spec stays untouched.

Both ArgoCD CRs set `spec.resourceIgnoreDifferences` (mapped by the operator
into argocd-cm `resource.customizations.ignoreDifferences.*`), so the drift is
ignored **globally** — no per-Application entries needed:

```yaml
spec:
  resourceIgnoreDifferences:
    resourceIdentifiers:
      - group: apps
        kind: Deployment
        customization:
          jsonPointers:
            - /spec/template/metadata/annotations/reloader.stakater.com~1last-reloaded-from
```

(Restate for `StatefulSet`/`DaemonSet` as opted in. The JSON pointer escapes
`/` as `~1` per RFC 6901; dots are literal — a backslash-escaped
`reloader.stakater\.com~1...` variant does NOT match.) Reloader's own
manifests never carry the annotation, so the reloader Application itself needs
no ignore.

## Follow-up

- Verify a real ESO Secret rotation triggers exactly one rollout.
- Optionally expose metrics: enable the chart's `service` + `podMonitor` and
  extend the NetworkPolicy for openshift-monitoring scraping (port 9090).
- Investigate the 2026-12-31 API-connectivity blips (~04:58–05:06 and
  ~11:53–11:55 UTC, both hitting the replicas on server-2): root trigger of
  the restarts. Workload impact is gone (replay off), but leaderless windows
  still miss changes.
- Upstream: step-down sets `/live` to 500 by design (the stepped-down process
  is a zombie — it never re-enters election), so kubelet restarts the
  container on every API blip. File an issue; re-evaluate on v2.
- Re-evaluate v2 when it reaches stable.

## References

- <https://github.com/stakater/Reloader>
- <https://docs.stakater.com/reloader/latest/>
- <https://docs.stakater.com/reloader/latest/how-to-guides/use-reloader-with-argocd.html>
- [HomeLab issue #1130](https://github.com/ArthurVardevanyan/HomeLab/issues/1130)
