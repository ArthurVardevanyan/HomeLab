# Gitea

```bash
kubectl kustomize kubernetes/gitea/overlays/okd | kubectl apply -f -

helm template gitea gitea-charts/gitea -f values.yaml --namespace=gitea > temp.yaml
```
