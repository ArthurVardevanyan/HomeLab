# OpenShift MCP Server

## Table of Contents

- [OpenShift MCP Server](#openshift-mcp-server)
  - [Table of Contents](#table-of-contents)
  - [Overview](#overview)
  - [Render the Helm Chart](#render-the-helm-chart)
  - [Configuring Toolsets](#configuring-toolsets)
  - [Deploy](#deploy)
  - [Authentication](#authentication)
    - [Zitadel App](#zitadel-app)
    - [Cluster OIDC Configuration](#cluster-oidc-configuration)
    - [Vault Setup](#vault-setup)
    - [Authorization Server Metadata Rewrite](#authorization-server-metadata-rewrite)
    - [opencode.json](#opencodejson)
  - [High Availability](#high-availability)
  - [RBAC Analysis](#rbac-analysis)
  - [Notes](#notes)

## Overview

Red Hat OpenShift MCP Server (tech preview), deployed from the
`redhat-openshift-mcp-server` Helm chart rendered into
the split manifests in [base/](base/). Overrides live in
[values.yaml](values.yaml). It is exposed at
`https://mcp.okd.homelab.arthurvardevanyan.com/mcp` through the Gateway API
([components/gateway](components/gateway)).

## Render the Helm Chart

```bash
helm repo add openshift-helm-charts https://charts.openshift.io/
helm repo update

helm template openshift-mcp-server openshift-helm-charts/redhat-openshift-mcp-server \
  --version 0.3.0 --namespace openshift-mcp-server \
  -f okd/mcp-server/values.yaml --skip-tests \
  | python3 -c "
import sys, re
yaml_doc=''
for line in sys.stdin:
    if line.startswith('# Source:'): continue
    yaml_doc+=line
docs=yaml_doc.split('\\n---\\n')
for d in docs:
    k=re.search(r'^kind: (\\S+)',d.strip(),re.M).group(1)
    if k=='ConfigMap': continue  # generated from base/config.toml by configMapGenerator
    n={'Deployment':'deployment','ServiceAccount':'service-account','ClusterRoleBinding':'cluster-role-binding','Service':'service','Pod':'pod'}.get(k,k).lower()+'.yaml'
    open(f'okd/mcp-server/base/{n}','w').write('---\\n'+d.strip()+'\\n')
    print(n, k)
"
```

## Configuring Toolsets

The server config is [base/config.toml](base/config.toml), turned into the
`openshift-mcp-server` ConfigMap by a `configMapGenerator` in
[base/kustomization.yaml](base/kustomization.yaml). The Helm-rendered
ConfigMap is intentionally not used. The `oauth_audience` value is a
`{{ .client_id }}` template placeholder, rendered at sync time by the
`openshift-mcp-server` ExternalSecret (ESO generic-targets) from Vault.

Nine of the ten available toolsets are enabled: `config`, `core`, `helm`,
`kcp`, `kubevirt`, `metrics`, `netedge`, `openshift`, `tekton`.

`ossm` is intentionally omitted. It needs a Kiali instance
(`[toolset_configs.kiali].url`), which this cluster does not run; without one
its tools fail with `kiali server URL not configured`. Add `ossm` back to
`toolsets` and set that URL if Kiali is installed.

The `metrics` toolset defaults to `http://localhost:9090`, which does not exist
in the pod. `[toolset_configs.metrics]` in `config.toml` points it at the
in-cluster Thanos Querier and Alertmanager over HTTPS. With passthrough, the
user's own token is forwarded to them. The pod trusts the service CA through the
`openshift-service-ca.crt` ConfigMap mounted under `SSL_CERT_DIR`, and the
`allow-monitoring-egress` NetworkPolicy opens TCP 9091 to Thanos and 9095 to
Alertmanager.

To narrow toolsets, edit `toolsets` in `okd/mcp-server/base/config.toml`:

```toml
toolsets = ["core", "netedge"]
```

`port = "8080"` must stay set. Without it the server starts in stdio mode,
which disables OAuth and rejects the auth options.

## Deploy

Managed by ArgoCD (`openshift-mcp-server` Application). Manual:

```bash
export KUBECONFIG=$HOME/.kube/okd
kubectl kustomize okd/mcp-server/overlays/okd | kubectl apply --server-side -f -
```

## Authentication

The MCP server supports OAuth-based authentication to restrict access to
verified users and enable per-user cluster access.

### Zitadel App

A new Zitadel application (`okd-mcp`) is added to the `okd` project in
[`terraform/homelab/zitadel_okd.tf`](/terraform/homelab/zitadel_okd.tf).
It is a native app using authorization code with PKCE (public client).

```hcl
resource "zitadel_application_oidc" "okd_mcp" {
  project_id = zitadel_project.okd.id
  org_id     = zitadel_org.zitadel.id

  name = "okd-mcp"
  redirect_uris = ["http://127.0.0.1:19876/mcp/oauth/callback"]
  response_types               = ["OIDC_RESPONSE_TYPE_CODE"]
  grant_types                  = ["OIDC_GRANT_TYPE_AUTHORIZATION_CODE", "OIDC_GRANT_TYPE_REFRESH_TOKEN"]
  app_type                     = "OIDC_APP_TYPE_NATIVE"
  auth_method_type             = "OIDC_AUTH_METHOD_TYPE_NONE"
  version                      = "OIDC_VERSION_1_0"
  clock_skew                   = "0s"
  dev_mode                     = true
  access_token_type            = "OIDC_TOKEN_TYPE_JWT"
  access_token_role_assertion  = false
  id_token_role_assertion      = false
  id_token_userinfo_assertion  = true
  additional_origins           = []
  skip_native_app_success_page = true
}
```

There is no client secret. opencode runs on the user's machine, so the client
is public and PKCE protects the code exchange. The user's own access token is
what the MCP server passes to the cluster. Copy the client ID to Vault for the
server's `oauth_audience` and the cluster `Authentication` config.

### Cluster OIDC Configuration

The `okd/okd-configuration/base/authentication.yaml` file is updated to
include the MCP client ID in `issuer.audiences` so the kube-apiserver
accepts its JWTs for per-user passthrough.

### Vault Setup

The client ID must be added to Vault under the path
`secret/data/homelab/zitadel/okd-mcp` with key `client_id`.
The server config (`config.toml`) is rendered from a template by the
`openshift-mcp-server` ExternalSecret, which substitutes the
`{{ .client_id }}` placeholder in `oauth_audience`.
The cluster `Authentication` config references the MCP client ID as a
literal in `oidcProviders[].issuer.audiences` (see
[okd/okd-configuration/base/authentication.yaml](../okd-configuration/base/authentication.yaml)).

### Authorization Server Metadata Rewrite

openshift-mcp-server 0.3 advertises itself (its `server_url`,
`https://mcp.okd.homelab.arthurvardevanyan.com`) as the OAuth authorization
server in its protected resource metadata, but serves the
`/.well-known/{oauth-authorization-server,openid-configuration}` documents as
verbatim proxies of Zitadel — keeping Zitadel's `issuer`
(`https://zitadel.arthurvardevanyan.com`). Strict RFC 8414 §3.3 clients
(opencode v2 and later; v1 did not check) reject that mismatch with
"Issuer mismatch in authorization server metadata" and never start the
authorization flow.

The `components/oauth-metadata-rewrite` kustomize component (enabled in
`overlays/okd`) works around this at the edge:

- An unprivileged nginx sidecar in the MCP pod listens on 8081 and
  reverse-proxies to the server on localhost:8080. For the two
  authorization-server metadata paths it rewrites the `issuer` value to the
  MCP URL via `sub_filter`; everything else passes through unchanged.
- The gateway `HTTPRoute` gains a first (highest-priority) rule sending
  `/.well-known/*` to Service port 8081. The protected-resource metadata,
  including its path-suffixed `/mcp/.well-known/*` variants, still reaches
  the server directly on 8080.
- The `allow-gateway-wellknown` NetworkPolicy lets the ingress data plane
  reach the sidecar port.

The authorize/token endpoints in the metadata still point at Zitadel and
tokens are untouched, so server-side validation is unaffected. There is no
upstream knob for this; remove the component if
`containers/kubernetes-mcp-server` ever rewrites the issuer of its proxied
metadata itself.

### opencode.json

The `openshift-mcp` entry in `opencode.json` requires the OAuth `clientId`
and the scopes to request (Zitadel rejects the request without them).
Zitadel has no dynamic client registration, so the client ID is set
explicitly. opencode's default callback
(`http://127.0.0.1:19876/mcp/oauth/callback`) matches the Terraform redirect URI.

```json
"openshift-mcp": {
  "type": "remote",
  "url": "https://mcp.okd.homelab.arthurvardevanyan.com/mcp",
  "enabled": true,
  "oauth": {
    "clientId": "398456311055988503",
    "scope": "openid profile email offline_access"
  }
}
```

After setting up Vault, use `opencode mcp auth openshift-mcp` to
authenticate. The server will use the token's identity to make cluster
API calls (per-user passthrough mode).

## High Availability

The MCP server is deployed as a singleton because sessions are in-memory
per pod. True HA would require `extraArgs: [--stateless]` in the chart
`values.yaml` plus `replicaCount: 2`, but:

- `stateless` disables tool/prompt change notifications.
- The chart does not pass `extraArgs` to the container by default,
  requiring a patch in `base/deployment-patch.yaml`.
- Sessions are ephemeral and will be lost on pod restart.

Until a stateless mode is implemented and tested, the server should
remain a singleton with a single route and no HA.

## RBAC Analysis

### Passthrough Mode ServiceAccount Requirements

The MCP server runs with `cluster_auth_mode = "passthrough"` and `require_oauth = true`,
meaning **user OAuth tokens** handle all cluster API calls. The ServiceAccount token
is only used for **background operations** that run without a user context.

Analysis of the upstream [kubernetes-mcp-server](https://github.com/openshift/openshift-mcp-server)
source code confirms the following:

| Operation                          | RBAC Needed? | Notes                                                       |
| ---------------------------------- | ------------ | ----------------------------------------------------------- |
| Discovery (`/api`, `/apis`)        | **No**       | Public endpoints, no auth required                          |
| SelfSubjectAccessReview pre-checks | **No**       | Any authenticated user can create SARs                      |
| KCP workspace polling              | **Yes**      | `get`, `list`, `watch` on `workspaces` and `workspacenames` |

All other background polling uses discovery endpoints that don't require RBAC,
or SAR pre-checks which are per-user. The minimal `mcp-server` ClusterRole
grants only the KCP workspace permissions needed by the enabled `kcp` toolset.

### Previous Configuration

Previously the `view` ClusterRole was bound via Helm's `rbac.extraClusterRoleBindings`
value. This granted read access to **hundreds of resource types** cluster-wide —
far beyond what the ServiceAccount actually needed. The Helm-rendered binding was
replaced with a custom minimal role in `base/cluster-role.yaml`.

## Notes

- Separate from the Lightspeed-operator managed `openshift-mcp-server` in
  the `openshift-lightspeed` namespace, which OLSConfig uses.
- `cluster_provider_strategy = "in-cluster"` and
  `cluster_auth_mode = "passthrough"`: requests to the cluster use the
  caller's own Zitadel token, so users need their own RBAC bindings.
- `require_oauth = true`: the route requires a valid Zitadel JWT whose
  audience is the `okd-mcp` client ID.
- The ServiceAccount is bound to a minimal `mcp-server` ClusterRole granting
  only KCP workspace permissions (see [RBAC Analysis](#rbac-analysis)).
- Egress to Zitadel goes through the cluster ingress (`allow-zitadel-egress`).

- Netedge probe tools (`probe_ping`, `probe_tcp`, `probe_http`, `probe_dns`,
  `probe_latency`) are enabled. Egress is restricted to private CIDRs
  (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, and OpenShift service
  networks via the `allow-netedge-egress` NetworkPolicy). Egress to the
  public internet is **not** allowed and probes to public IPs will time out.
