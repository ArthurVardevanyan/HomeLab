# frigate: NVR with Intel GPU detection

[Frigate](https://frigate.video) NVR recording four Reolink cameras on
VLAN3, with OpenVINO object detection on gpu-1's Intel Arc Pro B70 and
footage stored on the UNAS NFS share.

> **STAGED — do not sync until Frigate >= 0.19.0.** This app is prepared
> for the first rootless Frigate release (0.19.x, dev-branch feature). The
> image is pinned to 0.18.4, which hard-requires root and therefore cannot
> run the (SCC-less, `restricted` PSA) spec below. The ArgoCD Application
> is manual-sync on purpose; Renovate's 0.19.0 bump is what makes it
> deployable. See [Rootless](#rootless) and the upstream
> [non-root docs](https://frigate.video/configuration/non_root) (not yet
> published for a stable release).

## Table of Contents

- [frigate: NVR with Intel GPU detection](#frigate-nvr-with-intel-gpu-detection)
  - [Table of Contents](#table-of-contents)
  - [Topology](#topology)
  - [Storage \& SSD wear](#storage--ssd-wear)
  - [Cameras](#cameras)
  - [Authentication](#authentication)
  - [Exposure](#exposure)
  - [GPU](#gpu)
  - [Rootless](#rootless)
  - [Generative AI (planned)](#generative-ai-planned)
  - [Setup checklist](#setup-checklist)

## Topology

Single-replica `Recreate` Deployment on gpu-1 (only node with Intel Arc
GPUs). Two network paths: the OVN pod network for the web UI/API
(Service `frigate`: 5000 internal, 8971 authenticated) and a multus
`bond4-nad-vlan3` interface (static `10.101.3.10/24`) for direct RTSP
access to the cameras, which live on VLAN3 and cannot be reached from the
cluster network.

## Storage & SSD wear

UNAS has SSDs only, so the design minimizes write amplification:

- `/tmp/cache` is a 2Gi memory `emptyDir`: ffmpeg writes recording
  segments to RAM and only retained (event) segments are moved to the NFS
  export. Continuous footage never hits the SSDs.
- `record.retention` keeps 7 days of motion, 14 days of detections
  (motion-mode) and 30 days of alerts (motion-mode), no continuous
  recording. The schema (top-level `record.motion` / `record.detections` /
  `record.alerts` with `retain.days` + `mode`) is unchanged in the Frigate
  dev branch, so this file needs no edits at 0.19.
- The NFS mount uses `noatime` so constant stats do not dirty the export.
  Switching the UNAS export from `sync` to `async` would cut SSD writes
  further (at the cost of durability on UNAS power loss).
- `/config` (sqlite DB, JWT secret, users) is a small 5Gi
  `rook-ceph-block` PVC; footage on the 1Ti NFS PV is excluded from
  velero backups.

## Cameras

`camera1`–`camera4` map to Reolink cams `10.101.3.202`, `.159`, `.59`
(user `homeassistant`) and `.155` (user `admin`). `Preview_01_main` is
recorded, `Preview_01_sub` feeds detection at 5 fps. RTSP password comes
from Vault (`homelab/reolink#password`) via
[base/secret.yaml](base/secret.yaml).

## Authentication

Frigate native auth (gateway terminates TLS; `cookie_secure` on). Users
are **not** seeded from config: on first boot Frigate generates a random
`admin` password in the pod logs — retrieve it with `oc logs` and change
it under Settings > Users. The JWT signing secret lives in the sqlite DB
on `/config` and survives restarts. `trusted_proxies` covers the cluster
pod network so the gateway's `X-Forwarded-For` is honored by the login
rate limiter.

## Exposure

`frigate.arthurvardevanyan.com` via ListenerSet on the shared
`https-gateway`, cert-manager `letsencrypt` certificate and
external-dns (`externaldns.k8s.io: unifi` annotation on the HTTPRoute).
Only port 8971 (authenticated) is reachable from the gateway; port 5000
stays in-cluster for Prometheus (`/api/metrics`) and Home Assistant.

## GPU

`gpu.intel.com/xe: 1` from the shared-device Intel plugin (gpu-1 reports
12 virtual devices: llama-swap 4 + media-ingest 4 + frigate 1).
Detection uses OpenVINO on `device: GPU` with the SSDLite MobileNet v2 IR
model bundled in the image (zero egress). ffmpeg transcodes with
`preset-vaapi`. An optional YOLOv9-s/c upgrade path is documented inline
in [config/config.yml](config/config.yml) — note the dev branch has no
OpenVINO/YOLO commits yet, so the yolov9-m/Arc caveat likely still
applies at 0.19.

## Rootless

No dedicated SCC and no capabilities: the namespace runs `restricted`
PSA and the pod takes the arbitrary UID/GID that `restricted-v2`
admission injects. This only works on Frigate >= 0.19, whose dev branch
added non-root support (nginx config rendered into `/tmp/nginx` with
`user root;` stripped, s6 runs `S6_READ_ONLY_ROOT=1`, boot-script chowns
gated on euid, TLS material persisted to `/config/tls`). The pod mounts
emptyDirs at `/tmp` (memory) and `/run` (s6 scratch) to back the
read-only rootfs; `/dev/shm` (512Mi memory) covers ffmpeg/go2rtc/nginx
caches. In this "docker-user equivalent" mode Frigate never re-owns
volumes — ownership comes from OpenShift's fsGroup handling of the RBD
PVC and the `no_root_squash` NFS export.

Known unknowns to verify at first sync (upstream docs are Docker-only):

1. s6-overlay booting under the injected arbitrary UID (the `/run`
   emptyDir should cover it).
2. OpenVINO GPU + VAAPI device access under arbitrary UID — llama-swap
   and media-ingest already prove the device plugin path works
   non-root on this node.
3. First-boot write access to the NFS/RBD volumes via fsGroup.

## Generative AI (planned)

Frigate's GenAI features (event descriptions, review summaries) call an
OpenAI-compatible chat API with image inputs. The homelab already serves
that interface: `qwen4-35b-a3b` on xe-serve **v0.19.0** with native Qwen4
vision enabled (PR #970; verified 2026-12-22 — `image_url` chat through
LiteLLM answered correctly). A commented `genai` block in
[config/config.yml](config/config.yml) sketches the wiring.

Scope — what the VLM does and does not replace:

- **GenAI descriptions/summaries: yes.** Send snapshots to Qwen4-35B via
  LiteLLM, get prose back. This is the only Frigate feature the VLM is for.
- **Detection: no.** The OpenVINO SSDLite/YOLO detector above stays; a 35B
  VLM is not a per-frame detector.
- **Semantic search: no.** Frigate uses CLIP-style joint image+text
  embeddings (its own ONNX model). `qwen3-embedding` is text-only and does
  not cover the image-embedding half.

Planned rollout when GenAI is enabled:

1. Add a dedicated LiteLLM alias `qwen4-35b-a3b-vision` with reasoning
   **off** by default (Qwen4 defaults to `reasoning_effort: high`, which
   adds latency and verbose thinking to simple caption prompts; Frigate
   cannot pass `chat_template_kwargs` itself) and a dedicated virtual key
   for the frigate namespace.
2. Point the `genai` block at LiteLLM with that alias and key.
3. Keep xe-serve's `--vision-residency ram`: the ViT encodes on the GPU
   with only ~620 MiB transient VRAM per encode and 0 MiB steady-state.
   Moving the ViT to permanent VRAM residency is not worth it — it pins
   ~1 GiB/card and shrinks the chat KV pool to speed up only the encode,
   while the 35B decode dominates caption latency.
4. Re-evaluate a **dedicated small VLM** (Qwen3-VL-4B class on one card
   with its own memory cap) only if real event volume shows caption
   latency or chat-slot contention; a small model isolates camera bursts
   from interactive chat. Home-NVR event rates are expected to be fine on
   the shared 35B.

## Setup checklist

1. Wait for the Frigate 0.19.0 release and the Renovate bump (do not
   sync before that).
2. Create the UNAS share directory `/var/nfs/shared/frigate` owned so the
   `no_root_squash` export works (uid 0).
3. Add Vault KV entry `homelab/reolink` with property `password` (the
   shared Reolink RTSP password).
4. Let the `nfs-sync` CronJob (unifi-network-application app) push
   `shared-c961074b-*.exports` to UNAS; the first run also restarts
   `nfs-server` and the minio/immich workloads that mount other shares.
5. Sync the `frigate` Application in ArgoCD, watch the startup logs
   (s6 boot, volume ownership, detector init), then grab the generated
   admin password and change it in the UI.
