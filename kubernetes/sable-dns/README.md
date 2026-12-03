# Sable DNS

Sable is a single-binary, high-performance DNS server that replaces Technitium
as the homelab DNS backend. It serves authoritative + recursive (forwarding)
DNS with ad/malware blocking, a web admin console, and DNS-over-HTTPS, and
keeps all state (zones, blocklists, settings) in a SQLite database on a PVC.

## Table of Contents

- [Sable DNS](#sable-dns)
  - [Table of Contents](#table-of-contents)
  - [Why Sable](#why-sable)
  - [Ports](#ports)
  - [Configuration (GitOps)](#configuration-gitops)
  - [Clustering](#clustering)
  - [Changing the blocking policy](#changing-the-blocking-policy)
  - [Overlays](#overlays)
  - [Cutover (Technitium to Sable)](#cutover-technitium-to-sable)
  - [Rollback](#rollback)
  - [Debugging](#debugging)
  - [Notes](#notes)
  - [Links](#links)

## Why Sable

Technitium is being retired in favor of Sable. Sable mirrors the Technitium
layout one-to-one: three instances (OKD, MicroShift, MicroShift dc2) behind the
same load-balancer IPs (`10.101.1.4` MicroShift/kube-vip, `10.101.9.254`
OKD/MetalLB, `10.102.1.4` dc2/kube-vip). Sable is deployed in parallel to
Technitium; you cut over by scaling Technitium down and Sable up. The
Technitium manifests stay in place until you clean them up.

The three instances form one **Sable cluster** (see [Clustering](#clustering)).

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
Technitium keeps serving until Sable is verified.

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

## Cutover (Technitium to Sable)

The Sable ArgoCD apps are registered but **not** synced (manual sync), and
Technitium is still the live DNS. Because both use the same LB IPs, they cannot
both bind the load balancer at once — there is a brief DNS gap during the flip
(do it in a low-traffic window). Work per cluster:

1. **Export Technitium state first** (before touching the cluster): from the
   Technitium console, export every zone and take a full Technitium backup.
   Sable stores zones in its own SQLite DB, so this export is the import source.
2. **Scale Technitium down** and **free the LB IP** (scaling to 0 alone does
   not release the IP — the LoadBalancer service keeps it):
   - MicroShift (`10.101.1.4`):

     ```bash
     export KUBECONFIG=$HOME/.kube/microshift
     kubectl -n technitium-dns scale statefulset/technitium-dns --replicas=0
     kubectl -n technitium-dns delete svc technitium-dns-udp-vlan1
     ```

   - MicroShift dc2 (`10.102.1.4`): same commands with
     `KUBECONFIG=$HOME/.kube/microshift-dc2` (use the dc2 Technitium service name).
   - OKD: `kubectl -n technitium-dns scale statefulset/technitium-dns --replicas=0`
     (its MetalLB service is not active, so `10.101.9.254` is already free).
     Confirm the IP is released (MetalLB/kube-vip) before continuing.
     The apps are manual-sync, so ArgoCD will not re-create what you delete — just
     don't re-sync Technitium while Sable holds the IPs.
3. **Seed Vault, then deploy Sable.** Seed `homelab/sable-dns` first (see
   [Changing the blocking policy](#changing-the-blocking-policy)); without it the
   pods stay in `ContainerCreating`. In ArgoCD, sync the replicas first
   (`sable-dns-dc2`, then `sable-dns`), then the primary (`sable-dns-microshift`).
   The pods build `/data/sable.toml` from the core config, their `[cluster]`
   identity and the Vault blocking fragment, and rebind the LB IP.
4. **First-run setup (console/API):** open the Sable console
   (`https://sable.dc1.vardevanyan.com/` on MicroShift site 1,
   `https://sable.dc2.vardevanyan.com/` on dc2,
   `https://sable.okd.homelab.arthurvardevanyan.com/` on OKD).
   Every route redirects to `/setup` until you create the initial administrator.
   Then **import the Technitium zones** into Sable. Blocking policy comes from
   Vault. On a fresh cluster, form the Sable cluster from the **Cluster** page
   (initialize the primary, then enroll the replicas) and set each node's DNS
   service address.
5. **Verify:** `dig @10.101.1.4 <name>` / `dig @10.101.9.254 <name>` /
   `dig @10.102.1.4 <name>` for a SOA, an A record, a PTR, and a blocked name;
   confirm the console loads.
6. **Cut clients over:** no client change is needed — the UniFi gateways keep
   forwarding DNS to the same LB IPs.

To also expose OKD DNS on the load balancer, uncomment `./service.yaml` in
`overlays/okd/kustomization.yaml` (it is defined but inactive, matching
Technitium).

## Rollback

Technitium stays in the repo, so rolling back is just reversing the flip:

1. **Free the Sable IP(s)** (per cluster, mirror of step 2 above):
   - MicroShift (either site): `kubectl -n sable-dns scale statefulset/sable-dns --replicas=0`
     then `kubectl -n sable-dns delete svc sable-dns-udp-vlan1`.
   - OKD: scale `sable-dns` to 0 (no active LB service to remove).
2. **Bring Technitium back:** re-sync the `technitium-dns` /
   `technitium-dns-microshift` / `technitium-dns-dc2` ArgoCD apps (re-creates
   the LB services and pods) and restore the Technitium backup if you made
   changes to Sable.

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
IMG='docker.io/library/busybox:1.36@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662'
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
- The OKD `EgressFirewall` mirrors Technitium's allow-list plus the gateways
  and blocklist hosts (jsDelivr, raw.githubusercontent.com). If you add other
  **remote** blocklist subscriptions, add those hosts to the firewall.
- **Cleanup (later):** once Sable is confirmed, delete the `technitium-dns` /
  `technitium-dns-microshift` / `technitium-dns-dc2` ArgoCD apps,
  `kubernetes/technitium-dns/`, and the `technitium.*` DNS records.

## Links

- [Sable](https://sabledns.io)
- [GitHub](https://github.com/drudge/sable)
- [Technitium migration guide](https://sabledns.io/docs/guides/technitium-migration.md)
- Image: `ghcr.io/drudge/sable` (pinned `1.9.1`)
