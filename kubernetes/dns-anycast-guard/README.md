# dns-anycast-guard

Health-aware withdrawal guard for the anycast DNS VIP `10.101.9.53` on OKD —
phase 3 of issue #964.

## Table of Contents

- [dns-anycast-guard](#dns-anycast-guard)
  - [Table of Contents](#table-of-contents)
  - [Why this exists](#why-this-exists)
  - [Behavior](#behavior)
  - [Safety rules](#safety-rules)
  - [Deployment](#deployment)
  - [Follow-ups](#follow-ups)

## Why this exists

The anycast VIP `10.101.9.53` is advertised from two sites so no client
resolver list depends on a single box's liveness:

- **dc1 (Pi, MicroShift)**: kube-vip BGP advertises `10.101.9.53/32` and wins
  while it is up (longest-prefix preference over OKD's aggregate).
- **OKD**: MetalLB + frr-k8s advertise the wider `10.101.9.0/26` aggregate as
  the fallback.

Phase 3 ties advertisement to _application_ health, not just node liveness:
when a site's sable-dns cannot answer DNS, that site must stop attracting
anycast traffic so queries fall through to the healthy site.

On the Pi this is handled by a DNS-aware readiness probe plus kube-vip's
endpoint-aware reconciliation (the `/32` is only reconciled while a Ready
sable-dns endpoint exists on the node) — see
`kubernetes/sable-dns/components/sable-dns/statefulset.yaml`. On OKD the `/26`
pool aggregate is **not** endpoint-aware, so this guard bridges that gap: it
probes the site-local sable-dns backends and creates or deletes the
`BGPAdvertisement` that makes frr-k8s advertise the `/26` across all seven
speakers.

## Behavior

- **Probe**: reads the Endpoints of the headless `sable-dns-service` in the
  `sable-dns` namespace and sends a real DNS query straight to a Ready backend's
  pod IP (port 8053). It never probes via the anycast VIP (the other site could
  answer) and never via cluster DNS (its upstreams include the VIP).
- **Health criterion**: any valid DNS reply counts as healthy. A SERVFAIL means
  the listener is alive and the fault is upstream — the two sites share
  forwarders, so withdrawing the `/26` would not help and would only flap the
  route. Only a listener that does not answer at all (no Ready endpoints, or no
  reply before the timeout) counts as a failure.
- **Hysteresis**: withdraw after 3 consecutive probe failures (~15 s at the
  default 5 s interval); re-advertise only after 3 consecutive successes.
- **Reconcile**: drives the live `BGPAdvertisement` toward the desired state
  every tick, so the guard also repairs drift (e.g. the object deleted
  out-of-band while healthy). On startup it adopts the existing advertisement
  if present, so the handover from ArgoCD ownership is seamless.

Source: `containers/dns-anycast-guard/` (built with `ko`, image published to
`registry.arthurvardevanyan.com/homelab/dns-anycast-guard`).

## Safety rules

The guard only ever toggles the advertisement-only `BGPAdvertisement` CRD
(`sable-dns-anycast-advertisement` in `metallb-system`). It **never** creates,
modifies, or deletes any traffic-serving object (the anycast Service, the
`IPAddressPool`, the sable-dns workload). Withdrawing the route must not
disturb the thing that answers traffic. RBAC is deliberately narrow:

- `metallb-system`: `bgpadvertisements.metallb.io` — `create` (unscoped) plus
  `get/update/patch/delete` restricted to the one advertisement name.
- `sable-dns`: `endpoints` — `get` restricted to `sable-dns-service`.

## Deployment

The image is built and pushed; the manifests live here. **This app is not yet
registered in ArgoCD** — registration is a deliberate follow-up (see below) so
the guard can be deployed and verified before the metallb app stops owning the
advertisement.

Deploy order (all manual syncs — none of these apps auto-sync):

1. Register the `dns-anycast-guard` Application (follow-up) and sync it.
2. Verify the guard pod is running and has adopted the live
   `sable-dns-anycast-advertisement` (`kubectl -n dns-anycast-guard logs
deploy/dns-anycast-guard` should log `initialAdvertised=true`).
3. Only then sync the `metallb` app, whose Git no longer contains
   `anycast-adds.yaml`.

Expected transient: after step 3, the metallb app shows **OutOfSync** because
the advertisement it created is still tracked by it but no longer in Git. This
is harmless — do **not** prune. It resolves by itself the first time the guard
deletes and recreates the advertisement (the recreated object carries no
ArgoCD tracking and stays out of every app's tree).

## Follow-ups

- Register `dns-anycast-guard` in
  `kubernetes/argocd/components/applications/okd/` (manual sync, same pattern
  as the other okd apps) once the guard is verified.
- Runtime verification (deferred from phase 1): confirm kube-vip actively
  withdraws the Pi's `/32` — not merely stops re-advertising — when the
  sable-dns endpoint goes NotReady. Do not rely on `.53`-only resolvers until
  that is proven.
- Optional: per-neighbor BGP timers on the UDM (`neighbor 10.101.10.108 timers
10 30`) or a BFD daemon to shrink the ~180 s hard-power-cut withdrawal window
  (the UDM currently runs zebra + bgpd only, so BFD sessions cannot form).
