# Velero

## Table of Contents

- [Velero](#velero)
  - [Table of Contents](#table-of-contents)
  - [CRDs](#crds)
  - [Ref](#ref)

```bash
helm template velero --include-crds vmware-tanzu/velero \
--namespace velero \
--create-namespace \
--set configuration.backupStorageLocation[0].name=velero-backup \
--set configuration.backupStorageLocation[0].provider=aws \
--set configuration.backupStorageLocation[0].bucket=velero-backup \
--set configuration.backupStorageLocation[0].config.region=homelab \
--set configuration.backupStorageLocation[0].config.s3Url=https://truenas.arthurvardevanyan.com:9000 \
--set configuration.volumeSnapshotLocation[0].name=velero-snapshot \
--set configuration.volumeSnapshotLocation[0].provider=aws \
--set configuration.volumeSnapshotLocation[0].config.region=homelab \
--set configuration.volumeSnapshotLocation[0].config.s3Url=https://truenas.arthurvardevanyan.com:9000  \
--set initContainers[0].name=velero-plugin-for-aws \
--set initContainers[0].image=velero/velero-plugin-for-aws:v1.9.2 \
--set initContainers[0].volumeMounts[0].mountPath=/target \
--set initContainers[0].volumeMounts[0].name=plugins \
--set initContainers[0].name=velero-plugin-for-aws \
--set initContainers[1].name=velero-plugin-for-csi \
--set initContainers[1].image=velero/velero-plugin-for-csi:v0.7.0  \
--set initContainers[1].volumeMounts[0].mountPath=/target \
--set initContainers[1].volumeMounts[0].name=plugins \
--set deployNodeAgent=true \
--set uploaderType=kopia \
--set features="EnableCSI," \
--set upgradeCRDs=false > /tmp/dump.yaml
```

## CRDs

`base/crd.yaml` is regenerated from the Velero **source tree** at the tag matching the deployed image, not from the Helm chart: the chart lags releases (as of 2026-12 the newest chart, 12.2.6, ships appVersion 1.18.2), and its `crds/` directory is a verbatim copy of the upstream CRD manifests plus a `component: velero` label (verified for all 13 CRDs: chart 12.2.6 `crds/` is byte-identical to velero v1.18.2 `config/crd/` + label).

Upstream CRD manifests live under `config/crd/v1/bases/` and `config/crd/v2alpha1/bases/` at the target tag (`vmware-tanzu/velero` redirects to `velero-io/velero`; `raw.githubusercontent.com` serves the tag). To regenerate for a target `TAG` (e.g. `v1.19.0`):

```bash
TAG=v1.19.0
for d in v1 v2alpha1; do
  curl -sL "https://api.github.com/repos/velero-io/velero/contents/config/crd/$d/bases?ref=$TAG" |
    grep '"download_url"' | cut -d'"' -f4 |
    xargs -n1 curl -sL -o /tmp/velero-crds/
done
```

For each fetched manifest: insert the chart-native label block (`labels:` with `component: velero`) into `metadata`, between `annotations` and `name`, and strip the leading `---`. Format with the repo-pinned prettier (`pre-commit run prettier --files <file>`), then concatenate sorted by CRD name using this file's header/separator convention: a `# Source: velero/crds/<name>.yaml` comment followed by `---` before each document, and a blank line before every separator `---` between documents.

Apply the CRDs before rolling the new server image, per the [upgrade instructions](https://velero.io/docs/v1.19/upgrade-to-1.19/). The ArgoCD `velero` Application has no automated sync, so sync timing is operator-controlled.

## Ref

- <https://artifacthub.io/packages/helm/vmware-tanzu/velero>
- <https://velero.io/docs/v1.13/csi/>
