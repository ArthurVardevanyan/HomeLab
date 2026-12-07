# ArgoCD

## Table of Contents

- [ArgoCD](#argocd)
  - [Table of Contents](#table-of-contents)
  - [DC2 Cluster](#dc2-cluster)
  - [REF](#ref)

```bash
kubectl kustomize kubernetes/argocd/overlays/okd | argocd-vault-plugin generate - | kubectl apply -f -
```

## DC2 Cluster

ArgoCD runs on OKD and manages the DC2 MicroShift cluster via a registered
cluster secret named `dc2` (server `https://microshift.dc2.vardevanyan.com:6443`).

Wiring:

- `argocd/dc2-ca` — ExternalSecret syncing the DC2 API CA from Vault
  (`secret/microshift-dc2`, property `ca`).
- `argocd/dc2` — ArgoCD cluster secret (bearer token + CA). Created and
  rotated hourly by the `dc2-credential-rotation` CronJob, which exchanges the
  OKD `argocd` ServiceAccount token with DC2's KFCA
  (`https://kfca.dc2.vardevanyan.com/exchangeToken`).
- `argocd` namespace `EgressFirewall` — allows DC2 API (`10.102.1.7/32`,
  `microshift.dc2.vardevanyan.com`) and the KFCA endpoint
  (`kfca.dc2.vardevanyan.com`).
- `k8s-federated-credential-dc2` app — KFCA on DC2; the central DNS record
  `kfca.dc2.vardevanyan.com` (CNAME → `microshift.dc2.vardevanyan.com`) is
  published by the OKD `kfca` app so OKD pods can resolve it.
- `argocd-sa-dc2` app — creates the `argocd` namespace/ServiceAccount on DC2
  (see [kubernetes/argocd-sa](../../argocd-sa/)). Vault's `microshift-dc2`
  Kubernetes auth method binds this ServiceAccount.
- `vault` namespace `EgressFirewall` — allows Vault to reach the DC2 API for
  token review (needed by the DC2 External Secrets store).
- The 17 `*-dc2` Application CRs under `components/applications/microshift-dc2/`
  deploy the DC2 workloads.

### Bootstrap order

1. Merge/apply this app — ArgoCD syncs all DC2 Application CRs to the DC2
   cluster (wave 0). The `okd-configuration-microshift-dc2` app (wave 1)
   creates the `argocd` namespace + `argocd` ServiceAccount on DC2, carrying
   the `kfca_1` federation annotation that binds the SA to the OKD
   `argocd-creds` SA via the GCS-bucket OIDC issuer. It also syncs the
   `argocd-cluster-admin` ClusterRoleBinding and the `anyuid` SCC.
2. One-time Vault setup: store the DC2 CA at `secret/microshift-dc2` (see
   [kubernetes/vault/README.md](../../vault/README.md#dc2-vault-setup)).
3. The `dc2-credential-rotation` CronJob runs hourly — the `argocd-creds` SA
   token is minted on OKD, POSTed to DC2's KFCA, verified against the
   GCS-bucket JWKS, and a 1h DC2 token is minted. The `dc2` cluster secret is
   created and ArgoCD's remote cluster registration completes. To trigger it
   immediately:

   ```bash
   kubectl get cronjob dc2-credential-rotation -n argocd -o jsonpath='{.spec.jobTemplate}' |
     jq '{apiVersion: "batch/v1", kind: "Job", metadata: {name: "dc2-credential-rotation-manual", namespace: "argocd"}, spec: .}' |
     kubectl create -f -
   ```

4. One-time Vault setup (needs the SA from step 1): create the `microshift-dc2`
   auth method + role with a long-lived token minted from the `argocd` SA on
   DC2 (see the Vault README).
5. The DC2 External Secrets `vault` store then validates and syncs
   (`cert-manager`, `sable-dns`, ...).

## REF

- <https://blog.ramon-gordillo.dev/2021/03/gitops-with-argocd-and-hashicorp-vault-on-kubernetes/>
- <https://cloud.redhat.com/blog/how-to-use-hashicorp-vault-and-argo-cd-for-gitops-on-openshift>
- <https://computingforgeeks.com/how-to-install-argocd-on-openshift-cluster/>
- <https://github.com/argoproj/argo-cd/issues/3474>
- <https://github.com/argoproj/argo-cd/issues/5886>
- <https://github.com/argoproj-labs/argocd-operator/issues/204>
- <https://github.com/argoproj-labs/argocd-operator/pull/455>
- <https://itnext.io/argocd-secret-management-with-argocd-vault-plugin-539f104aff05>
- <https://argocd-vault-plugin.readthedocs.io/en/stable/>
