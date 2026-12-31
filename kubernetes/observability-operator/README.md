# Observability Operator

Installs the [Cluster Observability Operator](https://github.com/rhobs/observability-operator)
(COO) via OLM. COO backs the console's observability plugins (Dashboards,
Troubleshooting Panel, Monitoring) and runs the Perses dashboard server they
render. Everything lives in the `observability-operator` namespace; the OLM
subscription pins the version (Renovate bumps it).

## Table of Contents

- [Observability Operator](#observability-operator)
  - [Table of Contents](#table-of-contents)
  - [Perses server](#perses-server)
  - [High availability](#high-availability)
  - [Troubleshooting](#troubleshooting)

## Perses server

[perses.yaml](base/perses.yaml) captures the live Perses CR: the COO creates
and owns it (via `UIPlugin/monitoring`; the operator-managed ownerReferences
and finalizers are not in git), ArgoCD keeps the spec in sync. The COO may
rewrite fields on adoption or upgrades — after a COO update, re-capture from
live if drift appears.

The one deliberate deviation from the COO defaults is `spec.storage`: a 1Gi
`rook-ceph-block` PVC instead of `emptyDir`. The emptyDir default wiped the
Perses database when the pod was recreated on 2026-12-30, silently losing
every datasource and dashboard (see [Troubleshooting](#troubleshooting)).
The PVC turns the workload into a StatefulSet; the database now survives pod
restarts (verified). There is no default StorageClass on this cluster, so
`storageClassName` must be set explicitly.

## High availability

The metrics data plane (CMO-managed, not COO) is HA: `prometheus-k8s` ×2,
`alertmanager-main` ×2, `thanos-querier` ×2, user-workload Prometheus ×2.

The COO control plane is single-replica by enforcement: scaling its
Deployments is reverted by the COO, restarting CSV-managed ones is killed by
OLM (tested 2026-12-31). Perses itself cannot exceed one replica with the
file database; HA would need a SQL backend — not worth it for a console
dashboard server. Resilience comes from pod rescheduling.

## Troubleshooting

Console dashboards error with `No datasource found for kind 'PrometheusDatasource'
and name 'thanos-querier'` (or render empty) while the `PersesDatasource` /
`PersesDashboard` CRs report `Available`: the perses-operator only pushes
resources into Perses on CR changes, so a rebuilt Perses server stays empty.
Force a re-push by touching every affected CR:

```bash
export KUBECONFIG=$HOME/.kube/okd
kubectl annotate persesdatasource thanos-querier -n llm \
  perses.dev/push-trigger="$(date +%s)" --overwrite
kubectl annotate persesdashboard xe-serve -n llm \
  perses.dev/push-trigger="$(date +%s)" --overwrite
# repeat for the other PersesDatasource/PersesDashboard CRs, then verify:
kubectl exec -n observability-operator sts/perses -- ls -R /perses
```
