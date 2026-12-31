# Reloader

[Reloader](https://github.com/stakater/Reloader) watches Secrets and ConfigMaps
and triggers rollouts of the workloads that reference them. This closes the gap
where External Secrets Operator (ESO) updates a target Secret in place (fixed
name, no content hash): pods consuming it via `secretKeyRef`/`envFrom` keep
stale values until an unrelated restart. ConfigMap content produced by
`configMapGenerator` is not a gap (content-hashed names, so ArgoCD sync rolls
out on change).

Implements the installation part of
[HomeLab issue #1130](https://github.com/ArthurVardevanyan/HomeLab/issues/1130).
Nothing is opted in yet — workloads are annotated in a follow-up "usage" phase
(pilot: the `llm` namespace).

## Table of Contents

- [Reloader](#reloader)
  - [Table of Contents](#table-of-contents)
  - [Version decision: v1 over v2](#version-decision-v1-over-v2)
  - [Layout](#layout)
  - [Rendering the Helm chart](#rendering-the-helm-chart)
  - [Label hygiene](#label-hygiene)
  - [OpenShift / restricted-v2 notes](#openshift--restricted-v2-notes)
  - [RBAC scope](#rbac-scope)
  - [High availability](#high-availability)
  - [MicroShift edge boxes](#microshift-edge-boxes)
  - [GitOps drift](#gitops-drift)
  - [Follow-up: usage phase](#follow-up-usage-phase)
  - [References](#references)

## Version decision: v1 over v2

**Decision: install Reloader v1 (chart `stakater/reloader` 2.2.21, app
`v1.4.25`).**

|             | v1 (`master`)                                                                                            | v2 (`v2` branch)                                                                                                                                                         |
| ----------- | -------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Status      | Stable, still released (v1.4.25, Nov 2026)                                                               | Pre-release only (v2.0.0-beta.3, Nov 2026)                                                                                                                               |
| Maintenance | Feature-frozen, but security/critical fixes continue (e.g. v1.4.24 fixed CVE-2026-78661/97045)           | All new development happens here                                                                                                                                         |
| Shape       | Single Deployment + RBAC                                                                                 | Operator SDK operator + CRDs + `Reloader` instance CR                                                                                                                    |
| Packaging   | Helm chart renders plain manifests — vendors cleanly as kustomize manifests like other apps in this repo | More moving parts (operator deployment, CRDs, CR); image pipeline still in flux (moved out of `stakater/hardened-images` in Dec 2026, GHCR rebuild path not settled yet) |
| Risk        | Low; API surface is stable for the lifetime of v1                                                        | Beta; chart 3.0.0-beta.x requires `--devel`; migration from v1 will need a chart major bump and values review                                                            |

Rationale:

- v2 is still beta. Running a beta operator (with CRDs and an operator
  Deployment) for a niche "restart pods on Secret change" need is more surface
  than this repo wants right now.
- v1 is feature-frozen but actively security-patched and its release cadence is
  steady (~2 weeks), so the CVE-fix path that matters for a Secret-watching
  controller remains covered.
- v1's Deployment+RBAC shape matches this repo's vendored-manifest conventions
  (see [external-secrets-operator](../external-secrets-operator/)).
- Re-evaluate when v2 leaves beta (`v2.0.0` stable): the migration path is a
  separate issue.

## Layout

```text
kubernetes/reloader/
├── base/                    # Namespace (restricted PSA) + LimitRange
├── components/
│   ├── helm/                # Vendored `helm template` output (Deployment, RBAC)
│   └── openshift/           # NetworkPolicy (deny-all + allows) + EgressFirewall
├── overlays/
│   ├── okd/                 # OKD (HA: 2 replicas + NetworkPolicies/EgressFirewall)
│   ├── microshift/          # Edge box (singleton; openshift component skipped)
│   └── microshift-dc2/      # Second edge box (inherits ../microshift)
├── values.yaml              # Inputs used to render the Helm chart
└── README.md
```

Registered in
[kubernetes/argocd/components/applications/okd/reloader.yaml](../argocd/components/applications/okd/reloader.yaml),
[kubernetes/argocd/components/applications/microshift/reloader.yaml](../argocd/components/applications/microshift/reloader.yaml)
(`reloader-microshift`), and
[kubernetes/argocd/components/applications/microshift-dc2/reloader.yaml](../argocd/components/applications/microshift-dc2/reloader.yaml)
(`reloader-dc2`).

## Rendering the Helm chart

`components/helm/` is vendored output of the upstream chart — do not hand-edit
except for the OpenShift/SCC adjustments noted below (image digest + renovate
comment). To re-render after a version bump:

```bash
helm repo add stakater https://stakater.github.io/stakater-charts
helm repo update stakater
helm pull stakater/reloader --version <chart-version> --untar --untar-dir /tmp/reloader-chart
helm template reloader /tmp/reloader-chart/reloader -n reloader \
  -f kubernetes/reloader/values.yaml > /tmp/reloader-rendered.yaml
```

Then split the output back into `components/helm/deployment.yaml` and
`components/helm/rbac.yaml`, and re-apply:

- the `# renovate:` comment + `@sha256:` digest on the image line (Renovate
  bumps the chart values too; keep `values.yaml`'s `image.tag` in sync),
- removal of `runAsUser: 65534` from the pod `securityContext` (nulled in
  `values.yaml`; see below),
- explicit PodSpec defaults that the chart does not expose (`dnsPolicy`,
  `enableServiceLinks`, `restartPolicy`, `schedulerName`) — repo
  PodSpec-defaults compliance baseline. Everything else the compliance check
  wants (`automountServiceAccountToken`, container `privileged`/`runAsNonRoot`/
  `seccompProfile`) is set through `values.yaml`,
- removal of the `meta.helm.sh/release-*` annotations (helm release metadata,
  meaningless for kustomize-managed resources; same as the ESO vendoring),
- removal of the version-pinned labels the chart's label helper always renders
  (`helm.sh/chart`, `chart`, `app.kubernetes.io/version`, `heritage`,
  `app.kubernetes.io/managed-by`) — not values-configurable, must be stripped
  post-render (see [Label hygiene](#label-hygiene)).

## Label hygiene

Labels are kept simple and stable so they do not churn on every Reloader
upgrade. Only these are kept:

- `app: reloader` and `release: reloader` — the Deployment selector labels
  Reloader actually needs (selector `matchLabels` + pod template),
- `app.kubernetes.io/name: reloader` and `app.kubernetes.io/instance: reloader`.

Stripped from the vendored manifests:

- `app.kubernetes.io/version`, `helm.sh/chart`, `chart`, and the upstream
  `version`/`provider`/`group` deployment labels (version-pinned — churn on
  every upgrade). The `version`/`provider`/`group` labels are nulled via
  `values.yaml` (`reloader.deployment.labels`); the rest are not
  values-configurable and are removed post-render (see
  [Rendering the Helm chart](#rendering-the-helm-chart)).
- `heritage: Helm` and `app.kubernetes.io/managed-by: Helm` — misleading here:
  the resources are kustomize/ArgoCD-managed, not helm-managed.
- `meta.helm.sh/release-*` annotations — helm release metadata.

## OpenShift / restricted-v2 notes

The upstream chart defaults are not restricted-v2 compliant; `values.yaml`
patches them:

- `reloader.deployment.securityContext.runAsUser: null` removes the chart's
  `runAsUser: 65534`. OpenShift's restricted-v2 SCC rejects fixed UIDs outside
  the namespace's allocated range and assigns an arbitrary UID instead. The
  image is `distroless/static:nonroot` (static Go binary, `USER 65532`, no
  startup filesystem writes), so it runs fine with an arbitrary UID.
- `runAsNonRoot: true`, `seccompProfile: RuntimeDefault` (pod level),
  `allowPrivilegeEscalation: false`, `capabilities.drop: [ALL]` (container
  level) are set explicitly.
- `reloader.readOnlyRootFileSystem: true` sets
  `readOnlyRootFilesystem: true` and mounts an `emptyDir` at `/tmp`.
- No `privileged`, `hostNetwork`, `hostPID`, `hostIPC`, `hostPath`, host ports,
  or added capabilities.

NetworkPolicy: `deny-all` plus egress allows to the kube-apiserver (6443) and
DNS (5353, per repo convention). No ingress allow is needed for the kubelet
probes (port 9090, /live + /metrics): OVN-Kubernetes exempts probe traffic from
the pod's own node from ingress NetworkPolicy enforcement, so probes pass under
`deny-all`.

EgressFirewall (`components/openshift/egress-firewall.yaml`): per-namespace
OVN-Kubernetes egress firewall restricting the `reloader` namespace to the
kube-apiserver (control-plane nodes, TCP 6443) with a final explicit
`Deny 0.0.0.0/0`. Reloader is purely in-cluster (watches Secrets/ConfigMaps,
patches workloads, Lease leader election — all via the API server) and needs
no external endpoints. Cluster-internal pod/service-network traffic (e.g.
CoreDNS) is not subject to the OVN egress firewall, which is why no
DNS/service rules are needed.

## RBAC scope

`watchGlobally: true` (upstream default) means the ClusterRole grants, in all
namespaces: `get/list/watch` on Secrets and ConfigMaps (the watch that is the
whole point), `get/list/update/patch` on Deployments/DaemonSets/StatefulSets
(the rollout trigger), `get/list` on CronJobs and `create/delete/list/get` on
Jobs (Reloader recreates Jobs to restart them), and `create/patch` on Events.
Plus namespace-local Roles for the release namespace (metadata Role for
leader-election state — ConfigMaps, and Leases when `enableHA` is set; see
[High availability](#high-availability)). This is the minimum Reloader can
function with — there is no namespace-scoped mode that still covers the `llm`
pilot plus future opt-ins without listing namespaces explicitly
(`reloader.namespaces`).

## High availability

Reloader runs with **2 replicas and leader election** (`values.yaml`):

- `reloader.enableHA: true` — leader election via a Kubernetes Lease named
  `stakater-reloader-lock`. Only the leader acts on reload events; the
  standby takes over on failure. **Running more than one replica without
  `enableHA` causes duplicate reloads**, so `enableHA` and `replicas: 2` must
  always ship together.
- `reloader.deployment.replicas: 2` — the second replica is a hot standby.
- `reloader.syncAfterRestart: true` — when a replica wins leader election it
  re-syncs tracked workloads and **replays reloads missed while it was down**
  (e.g. a Secret rotated during a failover window). Without it, changes missed
  during the downtime window are dropped silently.
- `reloader.reloadOnCreate: true` — also trigger reloads when a
  ConfigMap/Secret is **created**, not just updated. This is required for
  `syncAfterRestart` to work: the new leader's re-sync replays the missed
  reloads through the create path.

**Failover timing:** the leader-election timings are left unset
(`reloader.leaderElection`), so client-go defaults apply: `leaseDuration: 15s`,
`renewDeadline: 10s`, `retryPeriod: 2s` — a standby takes over leadership
after roughly **15 seconds** if the leader stops renewing the Lease.

**Lease RBAC:** the chart adds the Lease permissions to the namespace-local
`reloader-metadata-role` (bound by `reloader-metadata-role-binding`):

- `coordination.k8s.io/leases`: `create` (unscoped — to acquire the lock),
- `coordination.k8s.io/leases` with `resourceNames: stakater-reloader-lock`:
  `get`, `update` (scoped to the single lock Lease — to hold/renew it).

**Replica spreading:** with `enableHA: true` the chart automatically renders a
`preferredDuringSchedulingIgnoredDuringExecution` podAntiAffinity on
`kubernetes.io/hostname` (weight 100, matching
`app.kubernetes.io/instance: reloader`), so the two replicas prefer to land on
different nodes. No extra patch is needed. The HA replicas also get
`POD_NAME`/`POD_NAMESPACE` env vars from the chart (leader-identity for
events/annotations).

**Edge exception:** the two MicroShift boxes run a **single replica** —
singleton is accepted there (see [MicroShift edge boxes](#microshift-edge-boxes)).
`enableHA` stays enabled: harmless with one replica, and it keeps the vendored
manifest identical across clusters.

## MicroShift edge boxes

Reloader also runs on the two edge MicroShift boxes — apps
`reloader-microshift` and `reloader-dc2` (registered under
[kubernetes/argocd/components/applications/microshift/](../argocd/components/applications/microshift/reloader.yaml)
and
[kubernetes/argocd/components/applications/microshift-dc2/](../argocd/components/applications/microshift-dc2/reloader.yaml)),
rendered from `overlays/microshift` (`overlays/microshift-dc2` inherits it).
Two deliberate differences from OKD:

- **Singleton.** Each edge box is a single-node host, so one replica is
  accepted — `overlays/microshift` patches `replicas: 2 → 1`. `enableHA`
  (leader election) stays enabled: harmless with one replica, and it keeps the
  vendored manifest identical across clusters.
- **`components/openshift` is skipped.** The OVN `EgressFirewall` CRD
  (`k8s.ovn.org/v1`) does not exist on MicroShift, and the NetworkPolicies are
  tuned for OKD: `allow-api-server` targets the `openshift-kube-apiserver` pod,
  but on MicroShift the API server is not a pod (the `kubernetes` Service
  endpoints are the kube-vip VIP). Applying `deny-all` there would cut reloader
  off from the API server, so the edge boxes run without NetworkPolicies.

**Image digest:** `components/helm/deployment.yaml` pins the **multi-arch
index** digest (not a platform-specific child manifest), so the same manifest
runs on both edge boxes (`microshift` is arm64, `microshift-dc2` is amd64) and
on OKD. Renovate's kustomize manager keeps the digest in sync on version bumps.

## GitOps drift

`reloader.reloadStrategy: annotations` is set (upstream recommendation for
GitOps): instead of injecting a dummy `STAKATER_*` env var into containers
(default strategy), Reloader adds a `reloader.stakater.com/last-reloaded-from`
annotation to the target workload's **pod template metadata**. The pod template
diff still triggers a rolling update, but the container spec stays untouched.

ArgoCD would flag that annotation as drift on every Application owning an
opted-in workload. This is handled **globally**, not per-Application: both
ArgoCD CRs ([`../argocd/components/argocd/argocd.yaml`](../argocd/components/argocd/argocd.yaml)
and [`../argocd/components/apps/argocd-apps.yaml`](../argocd/components/apps/argocd-apps.yaml))
set `spec.resourceIgnoreDifferences`, which the operator maps into argocd-cm
`resource.customizations.ignoreDifferences.*`:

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

(Restate for `StatefulSet`/`DaemonSet` kinds as opted in. The JSON pointer
escapes `/` as `~1` per RFC 6901; dots are literal and need no escaping —
a backslash-escaped `reloader.stakater\.com~1...` variant does NOT match.)
Per-Application `ignoreDifferences` entries are only needed for workloads owned
by an ArgoCD instance outside this repo. Reloader's own manifests never carry
the annotation, so the reloader Application itself needs no ignore.

## Follow-up: usage phase

- Opt-ins ship with the AVP→ESO migration (PR #1134): workloads that consume
  ESO-managed Secrets at startup carry `reloader.stakater.com/auto: "true"` on
  the workload's top-level `metadata.annotations`.
- Verify a real ESO Secret rotation triggers exactly one rollout.
- Optionally expose metrics: enable the chart's `service` + `podMonitor` and
  extend the NetworkPolicy for openshift-monitoring scraping (port 9090).
- Re-evaluate v2 when it reaches stable.

## References

- <https://github.com/stakater/Reloader>
- <https://docs.stakater.com/reloader/latest/>
- <https://docs.stakater.com/reloader/latest/how-to-guides/use-reloader-with-argocd.html>
- [HomeLab issue #1130](https://github.com/ArthurVardevanyan/HomeLab/issues/1130)
