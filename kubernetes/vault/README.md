# Vault

## Table of Contents

- [Vault](#vault)
  - [Table of Contents](#table-of-contents)
  - [HA Setup](#ha-setup)
  - [Manual Bootstrap](#manual-bootstrap)
  - [Vault Kubernetes Integration](#vault-kubernetes-integration)
  - [DC2 Vault Setup](#dc2-vault-setup)
  - [REF](#ref)

## HA Setup

```bash
helm template vault hashicorp/vault \
  --set='server.ha.enabled=true' \
  --set='server.ha.raft.enabled=true' \
  --set='csi.agent.enabled=false' \
  --namespace vault > vault-ha.yaml
```

```bash
kubectl -n vault exec -ti vault-0 -- vault operator init
kubectl -n vault  exec -ti vault-0 -- vault operator unseal

kubectl -n vault  exec -ti vault-1 -- vault operator raft  join http://vault-0.vault-internal:8200
kubectl -n vault  exec -ti vault-1 -- vault operator unseal

kubectl -n vault  exec -ti vault-2 -- vault operator raft join http://vault-0.vault-internal:8200
kubectl -n vault  exec -ti vault-2 -- vault operator unseal
```

## Manual Bootstrap

The Vault auto-unseal credential (`gcp-credentials-request` in the `vault`
namespace) is produced by the `gcp-credentials-request` ExternalSecret
([components/ha/external-secret.yaml](components/ha/external-secret.yaml)),
which ESO reads from the `vault` ClusterSecretStore. This introduces a
circular dependency on cold start:

- Vault needs the Secret to auto-unseal via GCP KMS — the StatefulSet mounts
  it and without it the pods are stuck in `ContainerCreating`.
- ESO needs an unsealed, reachable Vault to create the Secret.

On a running cluster this is a non-issue: the Secret already exists and Vault
stays unsealed across restarts. It only bites on a fresh cluster bootstrap,
Vault recovery, or after the `vault` namespace or the Secret is deleted — in
those cases there is no in-cluster path out of the deadlock and the cycle has
to be broken manually.

Note the sync-wave ordering: the ExternalSecret is wave `2` and the Vault
StatefulSet is wave `3`. While the Vault pods are unhealthy because the Secret
is missing, an ArgoCD sync stalls at wave 3 — the manual steps below unblock
it.

### Vault pods running but sealed

Unseal with the Shamir keys produced by `vault operator init` (see
[HA Setup](#ha-setup)):

```bash
kubectl -n vault exec -it vault-0 -- vault operator unseal
```

Once unsealed, ESO creates/updates `gcp-credentials-request` shortly after the
next `vault` app sync (and hourly via `refreshInterval` afterwards); later
restarts auto-unseal via KMS.

### Vault pods stuck in ContainerCreating (ConfigMap missing)

Create the credential ConfigMap by hand. `credentials_config.json` contains no
secret material — it is a GCP workload identity federation (WIF) config with
public identifiers plus a reference to the pod's own service account token:

```bash
cat <<'EOF' > /tmp/credentials_config.json
{
    "type": "external_account",
    "audience": "//iam.googleapis.com/projects/<HOMELAB_PROJECT_NUM>/locations/global/workloadIdentityPools/okd-homelab-wif/providers/okd-homelab-wif",
    "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
    "token_url": "https://sts.googleapis.com/v1/token",
    "service_account_impersonation_url": "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/vault-unseal@homelab-<PROJECT_ID>.iam.gserviceaccount.com:generateAccessToken",
    "credential_source": {
      "file": "/var/run/secrets/openshift/serviceaccount/token",
      "format": {
        "type": "text"
      }
    }
}
EOF

kubectl -n vault create configmap gcp-credentials-request \
  --from-file=credentials_config.json=/tmp/credentials_config.json
rm /tmp/credentials_config.json
```

Replace `<HOMELAB_PROJECT_NUM>` and `<PROJECT_ID>` with the Vault values
(`gcp/org/av/folders/homelab` → `homelab_project_num`, `gcp/org/av/projects` →
`project_id`; both are also visible in the GCP console). The pods start and
auto-unseal via KMS; ESO then adopts the ConfigMap (`creationPolicy: Owner`,
`deletionPolicy: Retain`) and reconciles it with the canonical values from
Vault.

## Vault Kubernetes Integration

```bash

# Vault
kubectl exec -it vault-0 -n vault -- vault operator unseal --tls-skip-verify
# https://blog.ramon-gordillo.dev/2021/03/gitops-with-argocd-and-hashicorp-vault-on-kubernetes/
# https://cloud.redhat.com/blog/how-to-use-hashicorp-vault-and-argo-cd-for-gitops-on-openshift
# https://itnext.io/argocd-secret-management-with-argocd-vault-plugin-539f104aff05
vault auth enable kubernetes

kubernetes_host="https://kubernetes.default.svc:443"

vault write auth/kubernetes/config \
   kubernetes_host=${kubernetes_host}

vault write auth/analytics-for-spotify/config kubernetes_host=${kubernetes_host}
vault write auth/arthur-vardevanyan/config kubernetes_host=${kubernetes_host}
vault write auth/arthurvardevanyan-ci/config kubernetes_host=${kubernetes_host}
vault write auth/ezservermonitor/config kubernetes_host=${kubernetes_host}
vault write auth/finance-tracker/config kubernetes_host=${kubernetes_host}
vault write auth/homelab/config kubernetes_host=${kubernetes_host}
vault write auth/kubernetes/config kubernetes_host=${kubernetes_host}

# Microshift (external cluster) requires CA cert and token reviewer JWT
MICROSHIFT_CA=$(KUBECONFIG=~/.kube/microshift kubectl config view --raw -o jsonpath='{.clusters[0].cluster.certificate-authority-data}' | base64 -d)
MICROSHIFT_JWT=$(KUBECONFIG=~/.kube/microshift kubectl create token argocd -n argocd --duration=87600h)

vault write auth/microshift/config \
  kubernetes_host="https://microshift.arthurvardevanyan.com:6443" \
  kubernetes_ca_cert="${MICROSHIFT_CA}" \
  token_reviewer_jwt="${MICROSHIFT_JWT}" \
  disable_iss_validation=true

vault write auth/kubernetes/role/kubernetes \
    bound_service_account_names=argocd \
    bound_service_account_namespaces=argocd \
    policies=argocd \
    ttl=1h

vault policy write argocd - <<EOF
path "secret/*" {
    capabilities = ["create", "read", "update", "delete", "list"]
}
EOF

vault write auth/kubernetes/login role=argocd jwt=$(cat /var/run/secrets/kubernetes.io/serviceaccount/token)
```

Additional Policy for Terraform

```hcl
path "auth/token/create" {
  capabilities = ["create", "read", "update", "list"]
}
```

```bash
export VAULT_TOKEN=$(vault login --tls-skip-verify -address=https://vault.arthurvardevanyan.com -method=userpass -token-only username=arthur)
```

## DC2 Vault Setup

DC2 requires Vault integration for its External Secrets Operator. The OKD side
is fully GitOps-managed (see
[kubernetes/argocd/README.md](../argocd/README.md#dc2-cluster)): the
`argocd/dc2-ca` ExternalSecret reads the CA below, the `argocd/dc2` cluster
secret is rotated hourly by the `dc2-credential-rotation` CronJob via KFCA,
and the `argocd` ServiceAccount on DC2 is managed by the
`okd-configuration-microshift-dc2` ArgoCD app.

Two one-time manual steps remain:

1. Store the DC2 API CA in Vault (can be done any time):

   ```bash
   export VAULT_ADDR=https://vault.arthurvardevanyan.com
   VAULT_TOKEN=$(vault login --tls-skip-verify -method=userpass -token-only username=arthur)

   DC2_CA=$(KUBECONFIG=~/.kube/microshift-dc2 kubectl config view --raw -o jsonpath='{.clusters[0].cluster.certificate-authority-data}' | base64 -d)
   vault kv put secret/microshift-dc2 ca="${DC2_CA}"
   ```

2. Create the `microshift-dc2` auth method **after** the `argocd`
   ServiceAccount exists on DC2 (i.e. after the `dc2` cluster secret is
   registered and the `okd-configuration-microshift-dc2` app has synced):

   ```bash
   export VAULT_ADDR=https://vault.arthurvardevanyan.com
   VAULT_TOKEN=$(vault login --tls-skip-verify -method=userpass -token-only username=arthur)
   DC2_CA=$(KUBECONFIG=~/.kube/microshift-dc2 kubectl config view --raw -o jsonpath='{.clusters[0].cluster.certificate-authority-data}' | base64 -d)
   DC2_JWT=$(KUBECONFIG=~/.kube/microshift-dc2 kubectl create token argocd -n argocd --duration=87600h)

   [ -z "$(vault list auth/ | grep '^microshift-dc2/')" ] && vault auth enable --path=microshift-dc2 kubernetes
   vault write auth/microshift-dc2/config \
     kubernetes_host="https://microshift.dc2.vardevanyan.com:6443" \
     kubernetes_ca_cert="${DC2_CA}" \
     token_reviewer_jwt="${DC2_JWT}" \
     disable_iss_validation=true

   vault write auth/microshift-dc2/role/microshift-dc2 \
       bound_service_account_names=argocd \
       bound_service_account_namespaces=argocd \
       policies=argocd \
       ttl=1h
   ```

   The role must be named `microshift-dc2` to match the `role` in the DC2
   External Secrets `vault` ClusterSecretStore (the older runbook named it
   `dc2-argocd`, which does not match the store).

The site-to-site tunnel is bidirectional (verified: the DC2 API is reachable
from OKD), so once step 2 is done and the `vault` namespace EgressFirewall
allows the DC2 API (managed in
[kubernetes/vault/components/openshift/egress-firewall.yaml](components/openshift/egress-firewall.yaml)),
the DC2 External Secrets store goes `Ready` without any further manual
intervention.

## REF

- <https://holdmybeersecurity.com/2021/03/04/gitlab-ci-cd-pipeline-with-vault-secrets/>
- <https://docs.gitlab.com/ee/ci/examples/authenticating-with-hashicorp-vault/>
- <https://holdmybeersecurity.com/2021/03/04/gitlab-ci-cd-pipeline-with-vault-secrets/>
- <https://learn.hashicorp.com/tutorials/vault/kubernetes-raft-deployment-guide?in=vault/kubernetes#kubernetes-namespaces>
- <https://cloud.redhat.com/blog/how-to-use-hashicorp-vault-and-argo-cd-for-gitops-on-openshift>
- <https://itnext.io/argocd-secret-management-with-argocd-vault-plugin-539f104aff05>
- <https://blog.ramon-gordillo.dev/2021/03/gitops-with-argocd-and-hashicorp-vault-on-kubernetes/>
- <https://itnext.io/argocd-secret-management-with-argocd-vault-plugin-539f104aff05>
- <https://www.vaultproject.io/docs/platform/k8s/helm/examples/ha-with-raft>
- <https://learn.hashicorp.com/tutorials/vault/agent-kubernetes>
