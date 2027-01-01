# OpenShift Console

## Table of Contents

- [OpenShift Console](#openshift-console)
  - [Table of Contents](#table-of-contents)
  - [User workload notification preference](#user-workload-notification-preference)
    - [What it controls](#what-it-controls)
    - [Where it lives](#where-it-lives)
    - [Current state](#current-state)
    - [Changing it](#changing-it)
    - [Gotchas](#gotchas)
    - [Why this is not GitOps-managed](#why-this-is-not-gitops-managed)

The `Console` resource (`consoles.operator.openshift.io/cluster`) is managed in
[base/console.yaml](base/console.yaml). This README documents per-user console
preferences that intentionally live outside GitOps.

## User workload notification preference

User-workload-monitoring (UWM) alerts are hidden from the console unless the
per-user preference `console.hideUserWorkloadNotifications` is `false`. The
frontend filter (`useNotificationAlerts` in `@console/shared`) keeps only
alerts whose _rule_ labels carry `prometheus=openshift-monitoring/k8s` when
the preference is `true`; UWM rules (ArgoCD, Ceph, etc.) do not carry that
label, so they are dropped. The data path itself is fine: the console polls
the aggregated thanos-querier endpoint (`/api/prometheus/api/v1/rules`),
which already returns platform and UWM alerts — the filtering is purely
client-side. Observe → Alerting (monitoring plugin) uses a separate data path
and a Source filter, and is unaffected by this preference.

### What it controls

- The alerts list in the Home → Overview "Status" card
- The notification bell count and drawer

It does not control Observe → Alerting.

### Where it lives

Per-user ConfigMaps in the `openshift-console-user-settings` namespace, named
`user-settings-<sha256(username)>`. The hashed name uses only the username
claim from the OIDC (Zitadel) token — the uid is not part of the hash. The
`kubeadmin` account uses the literal name `user-settings-kubeadmin`.

### Current state

Verified against OKD 5.0.0-okd-scos.10 (console build `scos-content`, channel
`stable-scos-5`):

| Account                        | ConfigMap                                                                        | Value                            |
| ------------------------------ | -------------------------------------------------------------------------------- | -------------------------------- |
| `ArthurVardevanyan` (this lab) | `user-settings-38619c5bec73fa707b52c6f40914735dc89f562cffd50dd10d63f9629e79184a` | `false` (UWM alerts shown)       |
| another username               | `user-settings-43a9a39d...`                                                      | `true` (intentionally untouched) |
| legacy (4.x-era UUID name)     | `user-settings-1e3a74db-...`                                                     | `true` (intentionally untouched) |
| `kubeadmin` (break-glass)      | `user-settings-kubeadmin`                                                        | `true` (intentionally untouched) |

Only the `ArthurVardevanyan` account was changed. The others belong to
different identities or are stale and were deliberately left alone.

### Changing it

Per user, in the console: **User Preferences → Notifications → uncheck "Hide
user workload notifications"**, then hard-refresh the page. UWM alerts (e.g.
`ArgoCDSyncAlert`) should appear in the Overview Status card and the bell.

Cluster-admin alternative (patch a single key; the console watches the
ConfigMap, so the change applies without a redeploy):

```bash
export KUBECONFIG=$HOME/.kube/okd
kubectl patch cm user-settings-38619c5bec73fa707b52c6f40914735dc89f562cffd50dd10d63f9629e79184a \
  -n openshift-console-user-settings --type merge \
  -p '{"data":{"console.hideUserWorkloadNotifications":"false"}}'
```

### Gotchas

- **The effective default is "hide".** The upstream hook falls back to `true`
  (`useUserPreference('console.hideUserWorkloadNotifications', true, true)`),
  and `useUserPreference` **auto-persists** that fallback into the ConfigMap
  whenever the key is missing — which happens on any console page load (the
  notification poller mounts app-wide). After a cluster rebuild or a fresh
  login, the key comes back as `"true"` on the first console visit and UWM
  alerts disappear again until someone flips it.
- **The preference UI contradicts the code default.** The registered
  `console.user-preference/item` extension declares `defaultValue: false`
  (unchecked / "show"), while the code above defaults to hiding.
- This behavior is present on `openshift/console` `main` (file:
  `frontend/packages/console-shared/src/hooks/useNotificationAlerts.ts`) and
  dates back to Nov 2021 (CONSOLE-2870 era). An upstream issue was
  intentionally not filed: the per-user toggle is sufficient for this cluster.

### Why this is not GitOps-managed

- The ConfigMap is **dynamic console runtime state**: the console PATCHes it on
  every settings write. ArgoCD ownership would cause drift and self-heal
  fights (cf. the `/spec/plugins` note in [base/console.yaml](base/console.yaml)),
  and the key set is dynamic (the console adds keys as features are used), so
  `ignoreDifferences` cannot cover everything except the one key we care
  about.
- The ConfigMap contains **personal usage metadata** (bookmarks, recently
  viewed resources, namespaces) — mildly private, and this repo's PRs land on
  GitHub.
- The ConfigMap **name is a hash of the username claim**; a username change or
  a different login silently orphans a Git-managed resource.

Hence: documentation only.
