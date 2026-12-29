# Unifi Network Application

> [!IMPORTANT]
> This app no longer runs the UniFi Network Controller. The controller now
> runs on the UniFi OS hardware (UDM/UNAS). This overlay exists only to manage
> the custom cronjobs in the `unifi-network-application` namespace.

## Table of Contents

- [Unifi Network Application](#unifi-network-application)
  - [Table of Contents](#table-of-contents)
  - [Layout](#layout)
  - [Cronjobs](#cronjobs)

## Layout

- `base/` — shared resources used by the cronjobs:
  - `namespace.yaml` — the `unifi-network-application` namespace.
  - `dns.yaml` — `DNSEndpoint` records for the UniFi devices
    (`unifi.dc1`/`unifi.dc2`/`devices.unifi`/`unas`), managed via the
    external-dns UniFi webhook.
  - `certificate.yaml` — `unifi-cert` certificate (used by the certificate
    rotation cronjobs).
  - `secret.yaml` — `udm-creds` ExternalSecret (SSH credentials for the
    UniFi devices, pulled from Vault).
  - `network-policy.yaml` — default-deny plus egress to DNS and the UniFi
    device IPs.
- `components/udm/` — `udm-certificate-rotation` cronjob (currently not
  included in the overlay).
- `components/unas/` — `unas-certificate-rotation` cronjob (currently not
  included in the overlay).
- `components/unas-nfs/` — `nfs-sync` cronjob plus its RBAC, network policy,
  script, and NFS exports ConfigMaps.
- `overlays/okd/` — the OKD overlay: `base/` plus the namespace-scoped
  `EgressFirewall` and the `unas-nfs` component.

## Cronjobs

| Cronjob                     | Component  | Purpose                                                                                                        |
| --------------------------- | ---------- | -------------------------------------------------------------------------------------------------------------- |
| `nfs-sync`                  | `unas-nfs` | Syncs NFS exports to the UNAS, restarts `nfs-server`, and checks/restarts MinIO/Immich pods on storage errors. |
| `udm-certificate-rotation`  | `udm`      | Copies `unifi-cert` to the UDM and restarts `unifi-core`.                                                      |
| `unas-certificate-rotation` | `unas`     | Copies `unifi-cert` to the UNAS and restarts `unifi-core`.                                                     |

All cronjobs are currently `suspend: true`; the `udm` and `unas` components are
commented out in `overlays/okd/kustomization.yaml`.
