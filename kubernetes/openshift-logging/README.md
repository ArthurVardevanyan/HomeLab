# OpenShift Logging

Cluster logging stack deployed via ArgoCD GitOps.

## Table of Contents

- [OpenShift Logging](#openshift-logging)
  - [Table of Contents](#table-of-contents)
  - [Components](#components)
  - [Metrics Job-Label Injection](#metrics-job-label-injection)
  - [File Descriptor Limits](#file-descriptor-limits)
  - [Deploy](#deploy)

## Components

- **Base:** Shared resources (namespace, service accounts, RBAC)
- **Overlays:** Cluster-specific configurations (okd, microshift, etc.)

## Metrics Job-Label Injection

The `cluster-logging-operator` generates ServiceMonitors for both the `full` and
the `telemetry` collection profiles, and both select the same metrics Services
(`collector`, `logfilesmetricexporter`). Each ServiceMonitor uses a different
`jobLabel` (`monitor-collector` vs `monitor-telemetry-collector`, and
`monitor-logfilesmetricexporter` vs `monitor-telemetry-logfilesmetricexporter`),
but the operator does not set those labels on the Services. Both ServiceMonitors
therefore derive the same `job` label for the same scrape target, so Prometheus
records two samples for one series — the `PrometheusOutOfOrderTimestamps` alert
and `prometheus_target_scrapes_sample_out_of_order_total` (2.68M samples counted
on `k8s-0`, 2026-12-25).

`base/map-openshift-logging-metrics-joblabel.yaml` (+ `-binding.yaml`) is a
MutatingAdmissionPolicy that injects the missing `monitor-*` jobLabel labels. It
matches Services in `openshift-logging` carrying
`logging.observability.openshift.io/service-type=metrics` and an
`app.kubernetes.io/component` of `collector` or `logfilesmetricexporter`, and adds
the corresponding keys. The patch is additive and re-applied on every CREATE and
UPDATE, so it survives operator reconciles that would otherwise strip the labels
(the Services are field-managed by `cluster-logging-operator`).

Only the `full` and `telemetry` profiles need labels: the platform Prometheus
(`Prometheus/k8s`) selects ServiceMonitors with `collection-profile NotIn
[minimal]`, so the `minimal` profile monitors are never scraped and cannot
collide. The root cause is upstream operator behavior; reported to
`openshift/cluster-logging-operator`.

## File Descriptor Limits

The Vector log collector requires elevated file descriptor limits to watch thousands of log files. These limits are configured in:

- [collector-inotify-fix/README.md](../../okd/okd-configuration/components/collector-inotify-fix/README.md)

This component applies:

- TuneD CR for inotify settings (runtime)
- MachineConfigs for CRI-O ulimit and `fs.nr_open` (boot)

## Deploy

The `okd-configuration` ArgoCD application manages this namespace. Changes are synced automatically from `okd/okd-configuration/overlays/<cluster>`.
