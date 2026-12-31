# Sable DNS

Sable is a single-binary, high-performance DNS server serving the homelab. It
provides authoritative + recursive (forwarding) DNS with ad/malware blocking,
a web admin console, and DNS-over-HTTPS, keeping all state (zones, blocklists,
settings) in a SQLite database on a PVC.

## Table of Contents

- [Sable DNS](#sable-dns)
  - [Table of Contents](#table-of-contents)
  - [Anycast DNS failover](#anycast-dns-failover)
  - [Ports](#ports)
  - [Configuration (GitOps)](#configuration-gitops)
  - [Clustering](#clustering)
  - [Changing the blocking policy](#changing-the-blocking-policy)
  - [Overlays](#overlays)
  - [Deploy](#deploy)
  - [Debugging](#debugging)
  - [Notes](#notes)
  - [Links](#links)

## Anycast DNS failover

The anycast VIP `10.101.9.53` is advertised to the UDM SE from both sites.
MicroShift announces the more-specific `10.101.9.53/32`, so the Pi is the
preferred path. OKD announces the `10.101.9.0/26` aggregate as hot standby.
This is route-based failover, not active-active load balancing.

```mermaid
flowchart TD
    Q["Client queries 10.101.9.53"] --> U{"UDM BGP route selection"}
    U -->|"Preferred: 10.101.9.53/32"| P["Pi: kube-vip → Sable DNS"]
    U -.->|"Fallback: 10.101.9.0/26"| O["OKD: MetalLB + frr-k8s → Sable DNS"]
    U -.->|"Last resort: connected /24"| D["No anycast advertiser: blackhole"]

    P --> PR{"DNS-aware readiness probe"}
    PR -->|"healthy: valid local DNS reply"| KEEP["Keep /32 advertised"]
    PR -->|"listener down or no reply"| DOWN["Endpoint becomes NotReady"]
    DOWN --> WI["kube-vip withdraws /32"]
    WI --> U

    O --> OR{"Local Sable endpoint Ready?"}
    OR -->|"yes"| KEEP2["Keep OKD node announcement"]
    OR -->|"no"| WO["MetalLB withdraws OKD announcement"]
    WO --> U
```

The readiness probe queries a local name through Sable's own listener. An
internet outage therefore does not withdraw a healthy Pi listener, but a dead
listener or unreachable DNS transport flips the endpoint `NotReady`. Both
kube-vip and MetalLB are endpoint-aware, so pod, listener, or node failure
removes the corresponding anycast advertisement; no separate health-aware
withdrawal guard is needed. The UDM's connected `10.101.9.0/24` route remains
as a last-resort blackhole, while client resolver lists keep `10.101.9.254`
and `10.101.1.4` as direct fallbacks.

Loose reverse-path filtering (`net.ipv4.conf.all.rp_filter=2`) is configured on
both MicroShift and OKD because queries can arrive over the BGP uplink while
responses leave through the default gateway.

## Ports

| Port  | Protocol | Description                                           |
| ----- | -------- | ----------------------------------------------------- |
| 53    | TCP/UDP  | DNS (LB port; Sable listens on container port `8053`) |
| 5380  | TCP      | Web console (HTTP)                                    |
| 53443 | TCP      | DNS-over-HTTPS + HTTPS console                        |

## Configuration (GitOps)

Sable reads one strict TOML file and has no include mechanism, so the
`sync-config` init container builds `/data/sable.toml` on **every pod start**
from three parts:

| Part                              | Source                                                                 | Holds                                                                      |
| --------------------------------- | ---------------------------------------------------------------------- | -------------------------------------------------------------------------- |
| `components/sable-dns/sable.toml` | Git, `sable-dns-config` ConfigMap (generated, hash-suffixed)           | Listeners, database, resolver (`fastest` forwarders), TLS, security        |
| `[cluster]` table                 | Git, `NODE_NAME` / `ADVERTISE_URL` env vars patched in by each overlay | This node's name and advertised HTTPS URL                                  |
| `blocking.toml`                   | Vault `homelab/sable-dns` key `blocking`, `sable-dns-blocking` Secret  | `[blocking]`, block lists, all rule sets and allowlists, all `[[clients]]` |

The core file and the `[cluster]` table are public. The blocking policy is
**not in Git**: the allowlists name employer and client domains, and this
repository is public. The core file must not contain `[cluster]`, `[blocking]`,
`[[blocking.*]]` or `[[clients]]`, because TOML forbids a table appearing twice.

Editing the core `sable.toml` changes the ConfigMap's hash suffix, kustomize
re-points the StatefulSet volume, and ArgoCD rolls the pod. Changes made in the
console rewrite `/data/sable.toml` at runtime and survive only until the pod is
recreated. Restarting just the Sable container (for example the console's
**Restart & Continue**) does not re-run the init container.

The ExternalSecret is not optional: if `homelab/sable-dns` has not been seeded,
the Secret never exists and the pod stays in `ContainerCreating`. That is
deliberate — Sable should not serve DNS without its blocking policy.
It stays in `ContainerCreating` until the Vault secret is seeded.

Per-node identity, as shown on the console's **Cluster** page:

| Overlay          | `node_name`                | `advertise_url`                                   |
| ---------------- | -------------------------- | ------------------------------------------------- |
| `microshift`     | `sable-dns-microshift-dc1` | `https://sable.dc1.vardevanyan.com`               |
| `microshift-dc2` | `sable-dns-microshift-dc2` | `https://sable.dc2.vardevanyan.com`               |
| `okd`            | `sable-dns-okd`            | `https://sable.okd.homelab.arthurvardevanyan.com` |

These are part of the cluster's identity. Members reach each other through
their Ingress/Route (Let's Encrypt certificates), so renaming a console
hostname without changing the matching `advertise_url` breaks replication.

Authoritative zones, the admin account, cluster membership and each node's
**DNS service addresses** live in Sable's database and `/data/cluster`, not in
the TOML. The init container never touches them. Set each node's DNS service
address to its load-balancer IP (`10.101.1.4:53`, `10.101.9.254:53`,
`10.102.1.4:53`) on the Cluster page, not the pod IP the setup wizard prefills.

## Clustering

One writable **primary** plus read-only **replicas**. Replicas apply the
primary's resolver, blocking and `[[clients]]` settings, zones and users
through replication; listeners, certificates, database paths and the advertised
URL stay node-local.

| Node                       | Role    | Cluster          |
| -------------------------- | ------- | ---------------- |
| `sable-dns-microshift-dc1` | Primary | `microshift`     |
| `sable-dns-microshift-dc2` | Replica | `microshift-dc2` |
| `sable-dns-okd`            | Replica | `okd`            |

The cluster domain is `dns.vardevanyan.com` (it identifies the deployment and
does not replace the advertised URL). Every node uses the same forwarder list
with `forwarder_order = "fastest"`: each query starts at the forwarder with the
lowest smoothed response time on that node, so the local site's gateway
normally wins, and every 32nd query probes the least recently used one. A
failing forwarder is moved behind the healthy ones. If that behaves badly with
the peer site down, fall back to `in_order` plus a per-site `[resolver]`
fragment.

## Changing the blocking policy

Edit the policy in Vault and restart **only the primary**; the replicas pick it
up through replication.

Reloader is scoped per overlay so a blocking change never restarts all three
clusters at once (which would take every anycast path down): the primary
(`microshift`) watches the blocking and TLS cert Secrets
(`secret.reloader.stakater.com/auto`), while the replicas watch only their own
TLS cert (`secret.reloader.stakater.com/reload: sable-dns-cert`) and pick up
blocking changes through replication. The core `sable.toml` ConfigMap is
hash-suffixed, so ArgoCD syncs roll it via the StatefulSet template change —
sync the apps in the staged order from [Deploy](#deploy).

1. Update Vault:

   ```bash
   vault kv put homelab/sable-dns blocking=@blocking.toml
   ```

2. Force the ExternalSecret to sync (otherwise it refreshes hourly) and restart
   the primary (`microshift`):

   ```bash
   ./main.bash sable_blocking_rollout
   ```

3. On the console's **Cluster** page, confirm all three nodes are **In sync**
   at the same applied/current generation.

Rolling the replicas by hand is not needed. If a replica does not pick up the
change, check that the primary's generation advanced.

## Overlays

| Overlay        | Description                                                                                                                                     |
| -------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| okd            | OKD cluster: Gateway API HTTPRoute, UniFi DNSEndpoint, Velero backup, VPA, Prometheus Probe. MetalLB LB is defined but commented out (standby). |
| microshift     | MicroShift (site 1): topolvm storage, Kubernetes Ingress, kube-vip LB on `10.101.1.4`.                                                          |
| microshift-dc2 | MicroShift (site 2): topolvm storage, Ingress on `*.dc2.vardevanyan.com`, kube-vip LB on `10.102.1.4`. ArgoCD app `sable-dns-dc2`.              |

Console hostnames: `sable.dc1.vardevanyan.com` (MicroShift, site 1),
`sable.dc2.vardevanyan.com` (MicroShift, site 2) and
`sable.okd.homelab.arthurvardevanyan.com` (OKD). The OKD cluster's
`external-dns` (UniFi provider) publishes the `sable.*` console records from
the `okd` overlay DNSEndpoint. There are no dedicated `*.dns.*` hostnames:
clients query the UniFi gateways (`10.101.1.1` / `10.102.1.1`), which forward
to Sable by IP.

## Deploy

Seed `homelab/sable-dns` in Vault (see [Changing the blocking
policy](#changing-the-blocking-policy)) and sync the ArgoCD apps: replicas
first (`sable-dns-dc2`, then `sable-dns`), then the primary
(`sable-dns-microshift`). The pods build `/data/sable.toml` from the core config,
their `[cluster]` identity and the Vault blocking fragment, and rebind the LB
IP.

1. **First-run setup (console/API):** open the Sable console
   (`https://sable.dc1.vardevanyan.com/` on MicroShift site 1,
   `https://sable.dc2.vardevanyan.com/` on dc2,
   `https://sable.okd.homelab.arthurvardevanyan.com/` on OKD).
   Every route redirects to `/setup` until you create the initial administrator.
   On a fresh cluster, form the Sable cluster from the **Cluster** page
   (initialize the primary, then enroll the replicas) and set each node's DNS
   service address.
2. **Verify:** `dig @10.101.1.4 <name>` / `dig @10.101.9.254 <name>` /
   `dig @10.102.1.4 <name>` for a SOA, an A record, a PTR, and a blocked name;
   confirm the console loads.
3. **OKD DNS (optional):** to also expose OKD DNS on the load balancer,
   uncomment `./service.yaml` in `overlays/okd/kustomization.yaml`.

## Debugging

The Sable image has no shell and no `tar`, so `kubectl exec ... sh` and
`kubectl cp` fail. A second pod also cannot mount `sable-dns-data`: it is an xfs
TopoLVM volume that the running pod already holds, and the kernel refuses to
mount the same device twice (even read-only).

To read a live file (for example `/data/sable.toml`) without restarting the pod,
attach an **ephemeral container** that shares the Sable process namespace and
read through `/proc/1/root`. Use the digest-pinned busybox image (the `toolbox`
image is amd64 only and fails with `Exec format error` on the arm64 MicroShift
nodes) and the `restricted` profile, which keeps the container `restricted-v2`
and running as the pod's UID:

```bash
export KUBECONFIG=$HOME/.kube/microshift   # or okd
IMG=$(yq '.spec.template.spec.initContainers[] | select(.name == "sync-config") | .image' kubernetes/sable-dns/components/sable-dns/statefulset.yaml)
kubectl -n sable-dns debug sable-dns-0 -c debug-read-toml --target=sable-dns \
  --image="$IMG" --profile=restricted --quiet -- \
  sh -c 'cat /proc/1/root/data/sable.toml'
kubectl -n sable-dns logs sable-dns-0 -c debug-read-toml
```

- `kubectl debug` does not print the command's output; read it with
  `kubectl logs -c <container>`.
- Use a fresh `-c` name for every run. Ephemeral containers cannot be removed
  and disappear when the pod is recreated.
- The live file is Sable's normalized rewrite (single quotes, every default
  spelled out), not the file the init container built.
- This does not restart the pod. **Pod recreation** (scale to 0 and back, node
  reboot, eviction, a template change synced by ArgoCD) re-runs `sync-config`
  and rebuilds `/data/sable.toml`, discarding console edits to it.

## Notes

- Sable runs as **nonroot** (UID dynamically assigned by the SCC); the pod uses
  `supplementalGroups: [0]` for PVC access (matching the Grafana pattern).
  The init container runs as the same UID so the synced file is owned by Sable.
- Forwarding uses `forwarder_order = "fastest"` with both site gateways on
  every node (see [Clustering](#clustering)). Client recursion is restricted
  to private sources.
- The OKD `EgressFirewall` allows upstream DNS resolvers, Cloudflare IPs,
  DNS forwarders (UniFi gateways), blocklist CDN hosts (jsDelivr,
  raw.githubusercontent.com), and internal services. If you add other
  **remote** blocklist subscriptions, add those hosts to the firewall.

## Links

- [Sable](https://sabledns.io)
- [GitHub](https://github.com/drudge/sable)
- Image: `ghcr.io/drudge/sable` (digest-pinned in the manifest)
