# ArgoCD Service Account

## Table of Contents

- [ArgoCD Service Account](#argocd-service-account)
  - [Table of Contents](#table-of-contents)
  - [Clusters](#clusters)
  - [Bootstrap](#bootstrap)

Creates the `argocd` namespace and ServiceAccount on external (non-OKD)
clusters. The `argocd` ServiceAccount is the identity that:

- Vault's Kubernetes auth method (e.g. `microshift-dc2`) binds and uses for
  token review, and
- the cluster's External Secrets `vault` store presents when authenticating
  to Vault.

Without it, the store fails validation (`unable to create client`) and Vault
cannot verify ServiceAccount tokens from the cluster.

## Clusters

| Overlay          | Cluster        |
| ---------------- | -------------- |
| `microshift-dc2` | DC2 MicroShift |

The non-DC2 MicroShift cluster still uses a manually created ServiceAccount;
adopting it here is a follow-up.

## Bootstrap

The Vault side (auth method + role) is a one-time manual step — see
[kubernetes/vault/README.md](../vault/README.md#dc2-vault-setup). The
`token_reviewer_jwt` it stores must be minted from the `argocd`
ServiceAccount this app manages, so sync this app before bootstrapping Vault.
