# xe-serve

Native C++20 / Level-Zero inference engine
([SergiioB/xe-serve](https://github.com/SergiioB/xe-serve)) serving the
**XeBit4 GPTQ-G16 export** of `Qwen4-35B-A3B` on both Arc Pro B70s of
`gpu-1`. Since 2026-12-22 it is the primary chat backend: LiteLLM routes
`qwen4-35b-a3b` (and `-agentic`) straight to `xe-serve-svc:8080`, bypassing
llama-swap, which keeps the resident `embed-spread` embedding model and the
on-demand `35b-gpu0` / `27b-gpu1` vLLM profiles.

## Table of Contents

- [xe-serve](#xe-serve)
  - [Table of Contents](#table-of-contents)
  - [Why a separate engine](#why-a-separate-engine)
  - [Launcher GUI (monitor-only)](#launcher-gui-monitor-only)
  - [Sizing](#sizing)
  - [Tunables: xe-serve vs the retired vLLM profile](#tunables-xe-serve-vs-the-retired-vllm-profile)
    - [Context window \& KV pool: before → after](#context-window--kv-pool-before--after)
    - [How much more context is there?](#how-much-more-context-is-there)
    - [Resource requests \& VPA](#resource-requests--vpa)
  - [Rollout / rollback](#rollout--rollback)
  - [Metrics](#metrics)

## Why a separate engine

- 2026-12-22 eval window (full data: `notes/xe-serve-eval.md` and the llm
  README "Measured Performance (2026-12-22)"): on the identical fixed-flag
  bench, XeBit4 on xe-serve beat the refreshed FP8+vLLM path ~3× on decode
  (c1 225 / c4 421 / c8 553 tok/s vs 44.9 / 102.1 / 138.9) and prefill
  ~4,000 vs ~2,300 tok/s, with true sub-second TTFT, 0 failed samples and
  MTP-1 acceptance 86% (vs ~65% on vLLM MTP-3).
- The alternative — running XeBit4 _inside_ llama-swap through the
  `vllm-hf-int4-g16-xpu` plugin — is blocked: plugin v0.8.0 rejects the
  checkpoint (`unsupported layout/version xe2_dpas_native_v1/xebit_qwen4/1`)
  and the prebuilt xe-serve binary needs GLIBC 2.43, which the llama-swap
  image base cannot exec. A from-source in-image build is the future
  consolidation path, not this PR.

## Launcher GUI (monitor-only)

The pod ships a second container running the engine's built-in `launcher`
subcommand (`xe-serve launcher`) as a monitor-only sidecar: it serves the
web UI on :8090 and probes the in-pod engine's `/health` on `--serve-port
8080`. It is exposed at the hostname
**xe.arthurvardevanyan.com** (https) through the `xe-serve-gateway`
component (ListenerSet + HTTPRoute on `https-gateway`, cert via
cert-manager, blackbox probe included).

- **Known limitation: the web page's status pill always reads "Stopped".**
  The launcher only marks an engine "running" if it forked the process
  itself (`if (srv_.pid > 0)`, `launcher_server.cpp:727`); the
  Deployment-owned engine is probed successfully but rendered stopped, and
  the page never prompts for the API key (panels stay empty until the key
  is typed into its settings field once; it persists in `localStorage`).
  Upstream-UI limitation, not manifest-fixable. The accurate live view is
  the JSON endpoint:
  `curl -H "Authorization: Bearer <key>" https://xe.arthurvardevanyan.com/api/state`
  — its `server.health` block is the engine's full `/health` snapshot
  (KV pool occupancy, active requests, `effective_max_seq`).
- **Monitor-only by design**: the sidecar gets no GPU units, and `/api/start`
  is inert — a sidecar-spawned engine would fail on the port conflict and the
  missing allocation (`/api/stop` is equally inert: no child to kill). It is
  a read-only view of the engine container.
- **Auth**: the UI page (`/`) is unauthenticated; `/api/*` is guarded by an
  API key from Vault (`homelab/llm/xe-serve-ui`, property `api_key`) via the
  `xe-serve-ui` ExternalSecret. `parse_launcher_args` accepts CLI flags only
  (no env fallback), so the key is injected through `$(XE_SERVE_UI_API_KEY)`
  arg expansion — the literal key never appears in the pod spec.
- **Seed the Vault key before the first sync**: the sidecar's `secretKeyRef`
  fails closed (missing secret → `CreateContainerConfigError`), and with the
  `Recreate` strategy that takes the engine pod down too.

## Sizing

| Knob                 | Value                 | Why                                                                                                                                                                                                                                                                                                                                |
| -------------------- | --------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--tp 2`             | required              | ~28 GiB weights do not fit one 30.3 GiB-usable card                                                                                                                                                                                                                                                                                |
| `--kv-quant int8`    | ~2.0x tokens per byte | halves bytes/token vs bf16 so the topology-clamped pool holds ~256K tokens; at bf16 the VRAM cap would limit the window to ~193K tokens (see "How much more context is there?")                                                                                                                                                    |
| `--max-seq 229376`   | ~256K pooled tokens   | fleet prompts p50 48K, **p90 155K**; the retired vLLM served 224K. 229376 fits inside the int8 pool's ~256K-token group limit; requests over 229,376 tokens are rejected by the engine. Re-run the 80K NIAH probe + long-context bench after rollout (baselines at bf16/131K: 225.4/421.0/553.2 tok/s at c1/c4/c8)                 |
| `--mtp-k 1`          | 86% acceptance        | measured better than k=3 in this engine                                                                                                                                                                                                                                                                                            |
| `--max-concurrent 8` | recipe default        | bench scaled to c8 without saturation                                                                                                                                                                                                                                                                                              |
| GPU units            | 9 of 16               | 9 = sharedDevNum (8) + 1. The N+1 request can never pack onto a single card, so the scheduler draws from **both** physical cards regardless of allocation policy (TP=2 needs one unit visible per card; a plain "2" could pack onto one card). Steady-state budget on gpu-1: xe-serve 9 + llama-swap 2 + media-ingest 2 = 13 of 16 |

The kernel pack ships inside the image: no egress needed under the
namespace deny-all policy.

**Known follow-up — PLE mlock.** The boot log warns that mlock failed
(`RLIMIT_MEMLOCK` = 0.01 GiB < 19.37 GiB PLE table) and the engine fell back
to the unpinned mmap-fast path — a measured -35 to -40 tok/s penalty. This is
not fixable under the `restricted-v2` SCC (no `IPC_LOCK` capability; the
container runtime caps rlimits), so it stays a known follow-up.

## Tunables: xe-serve vs the retired vLLM profile

Side-by-side of the tunables that changed at the 2026-12-22 cutover, updated
for the int8 KV-quant rollout. The xe-serve column mirrors the `serve` args
in [`deployment.yaml`](deployment.yaml); the vLLM column is the retired
`qwen4-35b-a3b` profile from the commented block in
[`../llama-swap/llama-swap.yaml`](../llama-swap/llama-swap.yaml).

| Tunable                    | vLLM FP8 (retired)                                                                                                | xe-serve XeBit4 (current)                                                                                                                                                                                                                                                        | Notes                                                                                                                                                                                |
| -------------------------- | ----------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Concurrent sessions        | `--max-num-seqs 4`                                                                                                | `--max-concurrent 8`                                                                                                                                                                                                                                                             | 8 unified-KV slots; internal decode_batch=16                                                                                                                                         |
| Max single-session context | `--max-model-len 229376`                                                                                          | `--max-seq 229376` + `--kv-quant int8`                                                                                                                                                                                                                                           | 80,268-token NIAH verified at bf16/131K; re-run NIAH + long-context bench after the int8 rollout                                                                                     |
| KV pool                    | `--kv-cache-memory-bytes 3650722202` (~3.40 GiB pinned, fp8 KV)                                                   | auto-sized physical pool 12.69 GiB (rank 0) / 10.62 GiB (rank 1); int8 halves bytes/token, so the same pool holds ~256K tokens (group limit)                                                                                                                                     | sized from VRAM headroom, then clamped by slot topology (`all_slots_chunks`); pages created on demand — surplus never allocated                                                      |
| Pool-vs-window semantics   | pre-allocates a static KV budget at boot (percent-of-VRAM cap + pinned bytes)                                     | auto-sizes the pool from free VRAM at boot (`--kv-pool-mb 0` default; 2 MiB pages shared across all 8 slots; virtual per-slot max_seq can exceed the physical pool)                                                                                                              | neither grows elastically at runtime; xe-serve's is dynamically _sized_, vLLM's is statically _reserved_                                                                             |
| Prefill batching           | `--max-num-batched-tokens 4096`                                                                                   | `--prefill-chunk 2048`                                                                                                                                                                                                                                                           |                                                                                                                                                                                      |
| Speculative decoding       | MTP `num_speculative_tokens` 3 (~65% acceptance measured)                                                         | `--mtp-k 1` (86% acceptance measured)                                                                                                                                                                                                                                            |                                                                                                                                                                                      |
| Prefix cache               | `--enable-prefix-caching`                                                                                         | on by default (`xe_serve_prefix_cache_*` metrics; tunables `--prefix-cache-mb`, `--no-prefix-cache`)                                                                                                                                                                             |                                                                                                                                                                                      |
| KV quantization levers     | `--kv-cache-dtype fp8`                                                                                            | in use: `--kv-quant int8` (~2.0x tokens/byte); alternatives: `--kv-dtype bf16\|bf16-shared\|int8-shared`; k8v4 (~2.6x, but `--tp 1` + `--max-concurrent 1` + no-vision only — incompatible with our TP=2/concurrent-8 topology), `manifold_*` up to ~7.5x (similar restrictions) |                                                                                                                                                                                      |
| VRAM budget policy         | `--gpu-memory-utilization 0.86` static cap (~26.1 GiB/card of 30.3 usable)                                        | auto-size from free VRAM after base load with `--vram-reserve-mb` (default 1024 MiB), clamped by slot topology; observed (bf16/131K boot): rank 0 24.06 / rank 1 21.45 GiB used of 30.30 usable — the remainder is intentional headroom, not waste                               |                                                                                                                                                                                      |
| Pod resources (host)       | ran inside llama-swap pod (requests 2 cpu / 12Gi, limits 6 cpu / 64Gi, shared with embeddings + on-demand models) | dedicated pod: requests 500m cpu / 8Gi memory / 2Gi ephemeral-storage / 9 `gpu.intel.com/xe` units; limits 4 cpu / 12Gi memory / 4Gi ephemeral-storage / 9 `gpu.intel.com/xe` units                                                                                              | 9 = sharedDevNum (8) + 1 guarantees spread across both cards (see Sizing); host sizing lowered again in the 2026-12-22 follow-up (was 4cpu/16Gi → 12cpu/64Gi during the tuning wave) |

### Context window & KV pool: before → after

|                                       | bf16 (cutover, 2026-12-22)                                     | int8 (this rollout)                                                            |
| ------------------------------------- | -------------------------------------------------------------- | ------------------------------------------------------------------------------ |
| Max context per session               | 131,072 tokens (`--max-seq`)                                   | 229,376 tokens (`--max-seq 229376`)                                            |
| KV quantization                       | bf16                                                           | int8 (~2.0× tokens per byte)                                                   |
| Pooled tokens (group limit, per rank) | ~128K                                                          | ~256K expected — **verify from the boot log after rollout**                    |
| Physical pool (rank 0 / rank 1)       | 12.69 GiB / 10.62 GiB (6,496 / 5,440 × 2 MiB pages)            | same physical size; pages are created on demand, VRAM footprint grows with use |
| Slots                                 | 8 × 131,072 virtual                                            | verify from the boot log (topology re-clamps with int8)                        |
| Client caps                           | opencode 131072 ctx / 98304 input; open-webui compaction 98304 | opencode 229376 / 196608; open-webui compaction 196608                         |

"Total pool size" in bytes is unchanged (23.31 GiB across both ranks) — what
int8 buys is **tokens per byte**: the same physical pool stretches from ~128K
to ~256K pooled tokens per rank, which is what lets the window exceed the
~193K bf16 VRAM clamp (see below). The post-rollout boot log is the source
of truth for the new slot/pool geometry; the numbers above marked
"verify" get filled in after the first sync.

### How much more context is there?

The boot log's "largest request 131072 tokens" (at bf16) is printed from
`Qwen4Engine::kv_pool_capacity_tokens()` =
`kv_max_tokens_alone(shapes, chunk, vmem_max_chunks, max_seq_)` — the
maximum tokens ONE request can map, capped by `--max-seq`. It is not a
vLLM-style total-pool ceiling. The pool's actual capacity is the group
limit from the `init_slot_pool` log line: ~128K tokens shared across all 8
slots at bf16/131072.

Pool sizing (`src/qwen4_model.cpp:15228-15252`) is `avail = total_vram -
fixed_used - safety` (safety = `vram_reserve_kv_pool_bytes()` =
`--vram-reserve-mb`, default 1024 MiB; the <16 GiB-card special case does not
apply to the 30.3 GiB B70), then `target_pool = (--kv-pool-mb > 0) ?
min(kv-pool-mb, avail) : avail`, finally clamped to `all_slots_chunks` — what
all slots × max_seq could ever map. At bf16 the topology clamp binds hard:
the pool is 6496 × 2 MiB pages = 12.69 GiB (rank 0) / 5440 × 2 MiB = 10.62
GiB (rank 1), far below the 19.19 / 19.73 GiB VRAM-based caps. The rank
asymmetry is by design: rank 0 also holds the MTP KV cache, so it has higher
bytes/token and gets a ~2 GiB bigger pool for the same ~128K tokens
(`init_slot_pool` comment, `src/qwen4_model.cpp` ~:16408 — "Pages are created
on demand: the surplus on the other ranks is never allocated"). The remaining
VRAM headroom — the cards show 24.06 / 30.30 GiB and 21.45 / 30.30 GiB used —
is intentional, not waste: the surplus is never allocated.

At bf16 the window cannot reach 229376: with bf16 bytes/token, even the
relaxed topology clamp would VRAM-limit the pool to ~193K tokens (the ~19 GiB
avail cap), below the 229376 window. The real lever is KV quantization, and
this PR rolls it out: `--kv-quant int8` + `--max-seq 229376` (was bf16 +
131072). int8 halves bytes/token, so the current-sized pool holds ~256K
tokens — comfortably above the 229376 window; the group limit is ~256K pooled
tokens. The fail-closed `head_dim != 256` check applies only to the
int4/manifold/k8v4 layouts (`src/qwen4_model.cpp:2090`) — plain int8 is
exempt, and Qwen4's head_dim is 256 anyway. The other quantization modes stay
out:

- k8v4 (~2.6x, "1M context on one 32 GB card") forces `--tp 1` +
  `--max-concurrent 1` + no-vision — incompatible with our TP=2/8-slot
  topology.
- `manifold_*` modes up to ~7.5x — restrictions not documented in the usage
  text; would need empirical testing.

Any KV-quant change trades quality for window/concurrency — re-run the 80K
NIAH probe + long-context bench after rollout; baselines at bf16/131K were
225.4 / 421.0 / 553.2 tok/s at c1/c4/c8.

Why was vLLM higher? `--kv-cache-dtype fp8` (half the bytes/token of bf16)

- `--gpu-memory-utilization 0.86` static commitment (~26 GiB/card) +
  explicit `--kv-cache-memory-bytes 3650722202` (~3.4 GiB KV budget) → 229376
  window. xe-serve reaches the same window with int8 KV + auto-sized pool +
  paging, at measured ~3× decode throughput.

The fleet p90 prompt length (~155K tokens) already exceeded the old 131072
window; the int8 rollout above is the fix, pending the post-rollout NIAH +
long-context benchmark.

### Resource requests & VPA

The xe-serve pod's requests/limits are first-guess values from the cutover
day. Observed peak usage over the last hour: 5.99 GiB RAM / 0.87 cpu — the
workload is too young to right-size yet. A VerticalPodAutoscaler
([`vpa.yaml`](vpa.yaml)) is deployed in recommender-only mode
(`updateMode: Off`) to collect recommendations: VPA-driven pod recreation
would re-roll the GPU-unit placement, so recommendations are reviewed
manually before anything is applied. As Prometheus data accumulates (the new
xe-serve ServiceMonitor + dashboard; `container_memory_working_set_bytes` /
`container_cpu_usage_seconds_total` via the standard cadvisor series),
right-size cpu/memory requests.

The GPU units are an integer extended resource — scheduling tokens, not
memory locks — and stay fixed at 9 (sharedDevNum 8 + 1) so the request can
never pack onto one card and always spans both physical GPUs. Note also that
the retired vLLM profile ran inside the shared llama-swap pod, so its
host-resource footprint was never isolated; the standalone pod makes
right-sizing meaningful for the first time.

## Rollout / rollback

**Rollout order.** (1) Sync the `intel-device-plugins` app first: xe-serve
requests 9 `gpu.intel.com/xe` units, which exceeds the old 4-per-card
(8-unit) total until `sharedDevNum: 8` lands — until then the pod pends.
(2) Seed the Vault key `homelab/llm/xe-serve-ui` (property `api_key`) before
the `llm` sync: the GUI sidecar's `secretKeyRef` fails closed and, with the
`Recreate` strategy, takes the engine down with it.

**GPU-unit spread.** The kubelet hands `gpu.intel.com/xe` units out without
card affinity (sharedDevNum = 8 per card on the two B70s of gpu-1, 16 total).
xe-serve's 9-unit request (N+1) is larger than one card holds, so the
scheduler must spread the TP=2 ranks across both cards regardless of
allocation policy — the unit lottery no longer applies to this workload; a
CrashLoop after sync is something other than spread. The other 2-unit
consumers — llama-swap (resident `embed-spread`, layer-split) and
media-ingest — request 2 each so both cards become visible, and the
`balanced` policy splits those requests while per-card availability is
even; when packed they degrade to single-card operation instead of
crashing. See the llama-swap
README "GPU budget after the split".

**Health/readiness**: `/health` (200) and `/v1/models`; there is no
`/ready`. The image warns "running as root" — accepted via checkov skips
upstream of the SCC; the pod's securityContext (runAsNonRoot, no privilege
escalation, drop ALL capabilities) matches the namespace's `restricted-v2`
profile.

**Rollback** is the inverse of the traffic changes: LiteLLM `api_base` →
`llama-swap-svc`, llama-swap config regains the `qwen4-35b-a3b` profile +
preload + matrix set + 4 GPU units, xe-serve component removed from the
overlay. The cutover itself is one commit (`ab026eb0f`); the int8 KV /
GUI wave stacks on top, so revert the specific commits (or the
range) rather than relying on `argocd rollback`, which now spans multiple
commits. Scale xe-serve to 0 first
(`kubectl -n llm scale deploy xe-serve --replicas=0`) so the GPU units are
free for llama-swap's request.

## Metrics

Two Prometheus stacks scrape `/metrics` (port `metrics`, path `/metrics`):
the OpenShift monitoring stack (ServiceMonitor) and the homelab
Prometheus + Thanos stack (static target `xe-serve-svc.llm.svc.cluster.local.:8080`
in `kubernetes/prometheus/components/prometheus{,-nas}/config-map.yaml`).
`xe_serve_*` series: token counters (prompt/generation/prefill/decode/cached),
`spec_accepted/drafted_tokens_total` (acceptance = accepted/drafted),
`prefill/decode_seconds_total`, `num_requests_running/waiting`, scheduler
gauges (`xe_serve_scheduler_free_slots` — of 8 total — `pending`, `starting`),
`queue_wait_seconds` histograms, prefix-cache stats (`prefix_cache_bytes`
etc.), and `kv_pool_exhausted_total`. Note: the engine exposes **no
tokens-in-pool gauge** — pool occupancy is approximated by free slots +
prefix-cache bytes (see "Context window & KV pool: before → after"). The
Grafana llama-swap dashboard's `vllm:*` panels do **not** cover this engine
(no `vllm:` equivalents for TTFT/ITL histograms or KV-percentage); xe-serve
has its own dashboard (`kubernetes/grafana/base/dashboards/xe-serve.json`),
and per-model token accounting still flows through the LiteLLM
ServiceMonitor.
