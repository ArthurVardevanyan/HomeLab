# Minecraft Server

Friends-only vanilla Minecraft (Java Edition) server for the OKD cluster,
exposed directly via a MetalLB LoadBalancer — no gateway involved.

## Table of Contents

- [Minecraft Server](#minecraft-server)
  - [Table of Contents](#table-of-contents)
  - [Why no gateway?](#why-no-gateway)
  - [Traffic flow](#traffic-flow)
  - [Configuration](#configuration)
  - [Manual setup](#manual-setup)
  - [Operations](#operations)
  - [References](#references)

## Why no gateway?

Minecraft is raw TCP, not HTTP(S):

- The cluster's Gateway API stack (istiod + cluster-ingress-operator) only
  installs `HTTPRoute`, `GRPCRoute`, and `TLSRoute` — there are no
  `TCPRoute`/`UDPRoute` CRDs, so a Gateway cannot route this traffic.
- The Cloudflare proxy cannot carry raw TCP on port 25583 either; the public
  DNS record must be **DNS-only** (gray cloud) pointing at the home public IP.

Therefore the server is fronted by a dedicated MetalLB LoadBalancer Service
(`10.101.9.242:25583`), the same pattern as `ntp-bgp` and `sable-dns`.

## Traffic flow

```plaintext
Player -> mc.arthurvardevanyan.com (Cloudflare DNS-only A + SRV)
       -> home public IP:25583 (UniFi port-forward)
       -> MetalLB VIP 10.101.9.242:25583 (BGP)
       -> minecraft Service (TCP 25583 -> 25565)
       -> minecraft pod (itzg/minecraft-server, rook-ceph-block PVC)
```

LAN clients resolve `mc.arthurvardevanyan.com` to the VIP directly via the
UniFi DNS override in `overlays/okd/dns.yaml` (no hairpin NAT).

## Configuration

| Item              | Value                                                             |
| ----------------- | ----------------------------------------------------------------- |
| Server type       | `VANILLA` (switch `TYPE` to `PAPER` later — see below)            |
| Minecraft version | `26.4` (Deep Freeze; Renovate opens a PR for new Mojang releases) |
| Image             | `itzg/minecraft-server:2026.12.0-java25` (MC 26.x needs Java 25)  |
| External port     | `25583` (non-default to reduce scan noise)                        |
| Auth              | `ONLINE_MODE=true` + whitelist + ops from Vault                   |
| Difficulty        | `hard` (hardest difficulty — not hardcore mode)                   |
| Distances         | view 15 / simulation 10 chunks                                    |
| Heap              | `MEMORY=4G` (requests 2Gi / limits 6Gi)                           |
| Autoscaling       | VPA (`InPlaceOrRecreate`, requests-only; memory floored at 4Gi    |
|                   | so requests never drop below the fixed 4G heap)                   |
| Storage           | `rook-ceph-block` 20Gi, backed up daily by Velero                 |

Whitelist and ops usernames are personal information and live in Vault at
`secret/homelab/minecraft` (keys `whitelist`, `ops`; comma-separated Java
Edition profile names). ESO syncs them into the `minecraft-config` Secret.

Game settings are env-driven: `OVERRIDE_SERVER_PROPERTIES=true` makes the
container re-apply the StatefulSet's env vars to `server.properties` on
every start — edit the manifest, not the file on the PVC. In-game
`whitelist.json`/`ops.json` changes (e.g., `/whitelist add`) are preserved.

## Manual setup

1. **Vault** — populate the whitelist/ops (then restart the pod so the env
   is picked up):

   ```bash
   vault kv put secret/homelab/minecraft whitelist="player1,player2" ops="player1"
   kubectl rollout restart statefulset/minecraft -n minecraft
   ```

2. **Cloudflare** — create both records for `arthurvardevanyan.com`, both
   **DNS-only** (gray cloud — the proxy cannot carry raw TCP):

   - `A mc.arthurvardevanyan.com` -> home public IP
   - `SRV _minecraft._tcp.mc.arthurvardevanyan.com` — priority `0`, weight
     `0`, port `25583`, target `mc.arthurvardevanyan.com.`

   With the SRV record in place, players just type
   `mc.arthurvardevanyan.com` in the server list — no port needed.

3. **UniFi gateway** — port-forward `WAN:25583 -> 10.101.9.242:25583` (TCP),
   next to the existing `443` origin rule for the external gateway.

## Operations

- **Console/RCON**: RCON listens inside the pod only (random password per
  start, not exposed by the Service). For admin commands use
  `kubectl exec -n minecraft minecraft-0 -- ...` or port-forward.
- **Adding friends in-game**: `/whitelist add <user>` works, and the default
  `SYNC_FILE_MERGE_LIST` behavior keeps those additions across restarts
  (the Vault list is merged, never overwritten). GitOps-pure alternative:
  update the Vault value and restart the pod.
- **Switching to Paper**: snapshot the world first (a Velero backup or a
  manual copy), set `TYPE=PAPER` in `base/statefulset.yaml`, uncomment the
  PaperMC egress rules in `overlays/okd/egress-firewall.yaml`, and let ArgoCD
  roll it. Note: Paper had no STABLE build for 26.4 yet (ALPHA only as of
  2026-12-16) — wait for one, or stay on vanilla until then.
- **Maintenance/drain**: single replica — use `./main.bash
stateful_workload_stop` or accept a short downtime; there is no PDB.

## References

REF: <https://github.com/itzg/docker-minecraft-server> — container image source code
REF: <https://docker-minecraft-server.readthedocs.io/en/latest/> — image documentation (env vars, whitelist/ops handling, server types)
REF: <https://piston-meta.mojang.com/mc/game/version_manifest_v2.json> — authoritative Mojang version manifest (used to pick/pin `VERSION`)
REF: <https://minecraft.wiki/w/Java_Edition_version_history> — Java Edition version history (latest stable drop)
REF: <https://developers.cloudflare.com/fundamentals/reference/network-ports> — why the public record must be DNS-only (the proxy only carries HTTP/HTTPS on fixed ports)
REF: <https://www.cloudflare.com/learning/dns/dns-records/dns-srv-record> — SRV record format used for `_minecraft._tcp`
REF: <https://developers.cloudflare.com/dns/manage-dns-records/reference/dns-record-types> — Cloudflare DNS record types reference (SRV fields)
