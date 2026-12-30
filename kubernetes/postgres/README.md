# pgAdmin

Standalone pgAdmin 4 web UI for administering the homelab's CloudNativePG
clusters, served at `pgadmin.okd.homelab.arthurvardevanyan.com`. Runs in the
`postgres` namespace — a legacy app name from when this app hosted the (now
retired) Crunchy Postgres Operator; see issue #1096.

## Table of Contents

- [pgAdmin](#pgadmin)
  - [Table of Contents](#table-of-contents)
  - [REF](#ref)

```bash
kubectl kustomize kubernetes/postgres/overlays/okd | argocd-vault-plugin generate - | kubectl apply -f -
```

## REF

- <https://www.pgadmin.org/docs/pgadmin4/latest/>
- <https://github.com/pgadmin-org/pgadmin4>
