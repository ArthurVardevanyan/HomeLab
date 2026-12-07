# ArgoCD

```bash
kubectl kustomize kubernetes/argocd/overlays/okd | argocd-vault-plugin generate - | kubectl apply -f -
```

## DC2 MicroShift Wiring

The DC2 cluster is managed by ArgoCD Applications deployed from OKD. See
`kubernetes/argocd/components/applications/microshift-dc2/` for the DC2
Application CRs and `okd/okd-configuration/overlays/microshift-dc2/` for the
`argocd` ServiceAccount with the KFCA federation binding.

### DC2 Bootstrap Order (post-merge)

1. **Merge PR** → ArgoCD syncs all DC2 Application CRs to
   `https://microshift.dc2.vardevanyan.com:6443` (wave 0)
2. **`okd-configuration-microshift-dc2`** (wave 1) syncs → creates the
   `argocd` namespace + `argocd` SA on DC2, carrying the
   `kfca_1: { "issuer": "https://storage.googleapis.com/okd-homelab-wif-oidc",
"subject": "system:serviceaccount:argocd:argocd-creds" }` binding.
   Also creates the `argocd-cluster-admin` ClusterRoleBinding + `anyuid` SCC.
3. **Run Vault step 1** (workstation):

   ```bash
   VAULT_ADDR=... VAULT_TOKEN=... vault kv put secret/microshift-dc2 \
     ca="$(cat ~/.kube/microshift-dc2.crt)"
   ```

4. **Run Vault step 2** (workstation): create auth method + role
   `microshift-dc2` (commands in `kubernetes/vault/README.md`).
5. **OKD cronjob** (`dc2-credential-rotation`) runs hourly — the `argocd-creds`
   SA token is minted on OKD, POSTed to DC2's KFCA, verified against the
   GCS-bucket JWKS, and a 1h DC2 token is minted. The `dc2` secret is created
   and ArgoCD's remote cluster registration completes.
6. **Verify**: `argocd cluster list -n argocd | grep dc2`

### KFCA Federation

OKD issues `argocd-creds` ServiceAccount tokens with `iss` pointing to the
Google Storage bucket `okd-homelab-wif-oidc` (mirrored via `okd-configuration`
WIF Terraform). DC2's KFCA API verifies tokens by fetching the JWKS from the
bucket over internet egress — no DC2→OKD network path is required. The DC2
`k8s-federated-credential` namespace has `allow-internet-egress` to
`0.0.0.0/0` (Google CIDRs + all other internet).

## REF

- <https://blog.ramon-gordillo.dev/2021/03/gitops-with-argocd-and-hashicorp-vault-on-kubernetes/>
- <https://cloud.redhat.com/blog/how-to-use-hashicorp-vault-and-argo-cd-for-gitops-on-openshift>
- <https://computingforgeeks.com/how-to-install-argocd-on-openshift-cluster/>
- <https://github.com/argoproj/argo-cd/issues/3474>
- <https://github.com/argoproj/argo-cd/issues/5886>
- <https://github.com/argoproj-labs/argo-cd-operator/issues/204>
- <https://github.com/argoproj-labs/argo-cd-operator/pull/455>
- <https://itnext.io/argocd-secret-management-with-argocd-vault-plugin-539f104aff05>
- <https://argocd-vault-plugin.readthedocs.io/en/stable/>
