# External Secrets Management Console Operator

## Table of Contents

- [External Secrets Management Console Operator](#external-secrets-management-console-operator)
  - [Table of Contents](#table-of-contents)
  - [Plugin Tuning](#plugin-tuning)
  - [Operator Resources](#operator-resources)

OpenShift Console plugin for managing secrets-related resources from the
cert-manager, External Secrets Operator, and Secrets Store CSI Driver
operators in one unified dashboard.

- Package: `external-secrets-management-console-operator` (redhat-operators)
- Namespace: `openshift-secrets-management`
- Requires OpenShift 4.22+ (kubernetes 1.35+)

The operator watches the cluster-scoped `SecretsManagementConfig` resource
(`cluster`), deploys the plugin Deployment (`secrets-management-console-plugin`,
port 9443), creates the `ConsolePlugin` CR, and registers the plugin with the
Console Operator. The plugin image is not pinned in Git: the operator defaults
it to the CSV's `RELATED_IMAGE_PLUGIN`, so image updates ride along with
operator upgrades.

```bash
kubectl kustomize kubernetes/external-secrets-management-console-operator/overlays/okd | kubectl apply -f -
```

## Plugin Tuning

The `SecretsManagementConfig` spec is committed in Git (`base/`); the operator
only reads it and overwrites the plugin Deployment's spec from it on every
reconcile, so changes take effect automatically and cannot drift back.
Beyond the operator defaults it runs with:

- `replicas: 2` plus a Git-managed `PodDisruptionBudget` (`base/pdb.yaml`) —
  the operator does not create a PDB itself.
- Explicit plugin resource requests/limits (matching the operator defaults);
  a RequestsOnly VPA (`overlays/okd/vpa.yaml`) may tune requests within its
  min/max bounds.

## Operator Resources

The operator Deployment is created and owned by OLM from the CSV, so it is
not part of the Git tree and cannot be patched via kustomize. The sync-hook
Job `overlays/okd/operator-resources-patcher.yaml` reapplies tuned resources
after every sync (limits at a 3:1 ratio to requests, memory limit 512Mi).

Caveat: after an operator upgrade, OLM resets the Deployment to the CSV spec
until the next ArgoCD sync reruns the Job. If the tuning ever needs to
survive upgrades permanently, the resources must be patched in the CSV (or
the operator's upstream defaults changed) instead.
