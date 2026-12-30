# xe-serve

Native C++20 / Level-Zero inference engine
([SergiioB/xe-serve](https://github.com/SergiioB/xe-serve)) serving the
**XeBit4 GPTQ-G16 export** of `Qwen4-35B-A3B` on both Arc Pro B70s of
`gpu-1`. Since 2026-12-22 it is the primary chat backend: LiteLLM routes
`qwen4-35b-a3b` (and `-agentic`) straight to `xe-serve-svc:8080`, bypassing
llama-swap, which keeps the resident `embed-spread` BF16 vLLM embedding
profile and the on-demand `35b-gpu0` / `27b-gpu1` vLLM chat profiles.
xe-serve (v0.19.0) has no `/v1/embeddings` endpoint or embedding/pooling
inference path, so embeddings remain in llama-swap.

## Table of Contents

- [xe-serve](#xe-serve)
  - [Table of Contents](#table-of-contents)
  - [Why a separate engine](#why-a-separate-engine)
  - [Vision (v0.19.0, 2026-12-22)](#vision-v0190-2026-12-22)
  - [Launcher sidecar — evaluated and removed](#launcher-sidecar--evaluated-and-removed-2026-12-22)
  - [Sizing](#sizing)
  - [Measured Performance (bf16/256K, 2026-12-22)](#measured-performance-bf16256k-2026-12-22)
    - [Real LiteLLM workload](#real-litellm-workload)
    - [BetterBench baseline (2026-12-30)](#betterbench-baseline-2026-12-30)
  - [Tunables: xe-serve vs the retired vLLM profile](#tunables-xe-serve-vs-the-retired-vllm-profile)
    - [Context window \& KV pool: before → after](#context-window--kv-pool-before--after)
    - [How the pool is sized](#how-the-pool-is-sized)
    - [VRAM reporting: capacity vs allocation](#vram-reporting-capacity-vs-allocation)
    - [Resource requests \& VPA](#resource-requests--vpa)
  - [Rollout / rollback](#rollout--rollback)
  - [Metrics](#metrics)
    - [Perses dashboard](#perses-dashboard)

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

## Vision (v0.19.0, 2026-12-22)

`qwen4-35b-a3b` accepts OpenAI `image_url` content parts since the v0.19.0
upgrade; before it the engine reported `"vision": false` on
`/v1/capabilities` and rejected images with
`Chat content part type 'image_url' is not supported (this server is text
only)`.

- **Engine**: `ghcr.io/sergiiob/xe-serve:v0.19.0` (pinned index digest).
  The image bundles its mandatory 47-module kernel pack (release tarball
  SHA-256-verified at image build time), so the deny-all egress policy
  still needs no exception. It also pins Intel Compute Runtime 26.44 +
  Level Zero 1.37, exposing **+0.95 GiB usable VRAM per B70** (31.25 vs
  30.3 GiB), which the auto-sized KV pool picks up as extra headroom at
  boot, and runs as a non-root `xe` user upstream (the SCC still injects
  the namespace UID; `HOME` stays `/tmp` for scratch writes).
- **Weights**: the XeBit4 checkpoint predates the bundled-vision repos, so
  the model downloader adds the pinned BF16 `qwen4_vision.safetensors`
  sidecar (**893179504 bytes / 851.8 MiB**, SHA-256 `8d3019f9…f86297`,
  from the XeBit4.9 repo — same base model; the ViT+merger are BF16 and
  tier-agnostic) into the checkpoint directory. No text-checkpoint
  replacement, no full-repo download.
- **Residency**: `--vision-residency ram` — the ViT is staged in host RAM
  and lifted to VRAM only while encoding (up to ~620 MiB transient) instead
  of permanently holding ~1 GiB/card (`auto`/`vram`). `--vision-residency
cpu` (new in v0.19.0) is the zero-VRAM fallback, but on the Ryzen 5 3600
  (no AVX-512BF16) it takes the slow scalar path.
- **Verify after rollout**: `/v1/capabilities` reports `"vision": true`;
  test an `image_url` chat request plus a text-only regression, and recheck
  per-card VRAM after the first image (transient encoder spike).
- **Rollback**: revert the image pin and the `--vision` /
  `--vision-residency` args; the sidecar file is inert when unused.

## Launcher sidecar — evaluated and removed (2026-12-22)

The engine ships a `launcher` subcommand with an embedded web UI, tried for
a day as a monitor-only sidecar (`:8090` + public listener at
`xe.arthurvardevanyan.com` behind a `xe-serve-gateway` component, since
deleted) before being removed. It is an ops console for engines **the
launcher itself started**: it only credits an engine as running when it
forked it (`if (srv_.pid > 0)`, `launcher_server.cpp:727`), so with the
engine owned by the Deployment the page renders it permanently "Stopped"
and `/api/start`/`/api/stop` are inert against it (port conflict; no child
to kill). Its only truthful output was the key-guarded `GET /api/state`
JSON — duplicative of the engine's own `/health` and the `xe_serve_*`
metrics in Grafana. The sidecar also carried a fail-closed Vault
dependency (`secretKeyRef` → `CreateContainerConfigError` → the `Recreate`
strategy took the engine down with it). Revival needs upstream UI support
for externally started engines, not a manifest change.

## Sizing

| Knob                 | Value                          | Why                                                                                                                                                                                                                                                                                                                                |
| -------------------- | ------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--tp 2`             | required                       | ~28 GiB weights do not fit one 30.3 GiB-usable card                                                                                                                                                                                                                                                                                |
| `--kv-quant bf16`    | highest-fidelity KV            | bf16 K/V (no quantization error); the int8 rollout of the same day traded quality for a wider window, but 256K fits in bf16 at 6 concurrent full sessions so the fleet prefers fidelity (see "Context window & KV pool")                                                                                                           |
| `--max-seq 262144`   | 256K / session                 | published Qwen4 `--max-model-len` and the xe-serve launcher default for >=28 GiB cards; fleet prompts p50 48K, **p90 155K**. Post-rollout c1/c4/c8 throughput is 176.85/386.13/477.54 tok/s; an independent 83,788-token NIAH probe passed (see "Measured Performance")                                                            |
| `--mtp-k 1`          | 86% acceptance                 | measured better than k=3 in this engine                                                                                                                                                                                                                                                                                            |
| `--max-concurrent 6` | physical full-session capacity | six slots match the measured rank-0 ceiling (~5.97 full 256K sessions) and avoid the decode collapse observed with 7-8 deep production sessions on 2026-12-29; the shorter synthetic c8 benchmark is retained below as history                                                                                                     |
| GPU units            | 9 of 16                        | 9 = sharedDevNum (8) + 1. The N+1 request can never pack onto a single card, so the scheduler draws from **both** physical cards regardless of allocation policy (TP=2 needs one unit visible per card; a plain "2" could pack onto one card). Steady-state budget on gpu-1: xe-serve 9 + llama-swap 3 + media-ingest 2 = 14 of 16 |
| Memory limit         | 40Gi (request 8Gi)             | must exceed the mmap'd weights (~28 GiB) + host working set — cgroup v2 charges the engine's mmap'd file pages to the container; see "Memory limit sizing" below                                                                                                                                                                   |

The kernel pack ships inside the image: no egress needed under the
namespace deny-all policy.

**PLE mlock — resolved 2026-12-22.** The original boot log warned that mlock
failed (`RLIMIT_MEMLOCK` = 0.01 GiB < 19.37 GiB PLE table), so the engine fell
back to the unpinned mmap-fast path — a measured -35 to -40 tok/s penalty and
sustained major page faults during generation. The blocker was the container
runtime's rlimit, not the `restricted-v2` SCC (mlock within `RLIMIT_MEMLOCK`
needs no capability; the engine only checks the rlimit value before attempting
mlock, so `CAP_IPC_LOCK` alone would not help). The gpu pool's CRI-O
`default_ulimits` now sets `memlock=-1:-1` (unlimited)
(`okd/okd-configuration/components/collector-inotify-fix/96-gpu-crio-limit-files.yaml`),
matching upstream's documented `--ulimit memlock=-1:-1`; the engine then
selects `ram-pinned` residency (mlock + `MADV_HUGEPAGE`) automatically.

**Memory limit sizing (2026-12-22 incident).** The limit must exceed the
mmap'd weights (~28 GiB) plus the host working set (~4 GiB prefix cache +
anon), because cgroup v2 charges the engine's mmap'd weight pages — read
through the unpinned mmap-fast path above — to the container cgroup. The
original `12Gi` limit forced continuous direct reclaim of those pages:
~10.6M `workingset_refault_file`, 12.1M `pgscan_direct`, and a sustained
2,400–4,700 major page faults/s on gpu-1 (`NodeMemoryMajorPagesFaults`
alert, 2026-12-22) despite ~52 GiB node-free and zero swap — the reclaim was
cgroup-limit driven, not node pressure (`kubectl top` undercounts it: the
evicted-then-refaulted pages sit in `inactive_file`, which working set
subtracts). At `40Gi` the model stays resident (cgroup grows to ~27 GiB,
`pgscan_direct` flatlines) and the alert cleared; residual faults are
traffic-correlated engine-internal mmap behavior, not reclaim thrash.
Requests stay at 8Gi — scheduling is unchanged and gpu-1 has headroom even
with the llama-swap vLLM profiles resident.

## Measured Performance (bf16/256K, 2026-12-22)

Post-rollout sweep using the image's bundled `xe-serve bench` against
`localhost:8080/v1`, with the same fixed flags as the cutover baseline:
`--concurrency c1,c2,c4,c8 --prompt-tokens 1024 --output-tokens 2048
--warmups 0 --timeout 300 --seed 42`.

| Concurrency | Measured requests | Aggregate output tok/s | Per-session output tok/s | TTFT p50 | Failures |
| ----------- | ----------------- | ---------------------- | ------------------------ | -------- | -------- |
| c1          | 3                 | 176.85                 | 176.85                   | 791.96ms | 0        |
| c2          | 6                 | 279.13                 | 139.57                   | 633.45ms | 0        |
| c4          | 12                | 386.13                 | 96.53                    | 692.69ms | 0        |
| c8          | 24                | 477.54                 | 59.69                    | 751.98ms | 0        |

Aggregate throughput continued scaling through c8 with no failed requests in
this short-prompt synthetic sample. The built-in coherence check passed. Its
NIAH check reported the known reasoning-truncation false negative, so an
independent passkey probe was also run: at **83,788 prompt tokens** it returned
the exact passkey (`57391`) and stopped normally, with 4,513 tok/s prefill and
87.5% MTP-1 acceptance.

A later 12-hour production sample (2026-12-29 07:07–19:07 UTC, 1-minute
sampling) showed why the short-prompt result did not justify eight scheduler
slots for the real, much longer agent workload. Of 721 samples, 41 had eight
active requests; requests reaching that depth waited (mean 4.1, max 9) and
active decode speed fell. Five-minute rates medians over the same window were:

| Active requests | Samples | Active decode tok/s | Aggregate generation tok/s |
| --------------- | ------: | ------------------: | -------------------------: |
| 4               |       8 |               98.05 |                     306.71 |
| 5               |       5 |               78.72 |                     305.06 |
| 6               |       2 |               65.07 |                     268.75 |
| 7               |       5 |               21.00 |                     150.07 |
| 8               |      41 |               25.19 |                     148.15 |

This is observational data rather than a controlled concurrency sweep, and the
six-active sample is small. It nevertheless exposed a sharp 7-8 session collapse
that agrees with the independently derived physical limit of roughly six full
256K KV sessions. The engine recorded no failed requests or KV-pool exhaustion
events during the window: eight slots were safe but degraded real sessions into
KV-admission queueing and decoder parking. Reducing `--max-concurrent` to 6
moves that queueing to the scheduler, where it is visible and less destructive
to admitted streams. The short-prompt c8 result remains valid for its specific
synthetic workload but is no longer the sizing basis for this fleet.

| Configuration                    | c1 aggregate tok/s | c4 aggregate tok/s | c8 aggregate tok/s |
| -------------------------------- | ------------------ | ------------------ | ------------------ |
| bf16/131K cutover baseline       | 225.4              | 421.0              | 553.2              |
| bf16/256K post-rollout           | 176.85             | 386.13             | 477.54             |
| Change from the cutover baseline | -21.5%             | -8.3%              | -13.7%             |

This comparison is **not an isolated window-size A/B**: the post-rollout pod
also has the follow-up CPU/memory limits and no launcher sidecar. The numbers
establish current performance and successful long-context retrieval, not the
individual cost of the wider window.

### Real LiteLLM workload

A separate post-rollout sample used **22 successful streaming requests** from
real LiteLLM traffic (2026-12-22 14:57–15:00 UTC). The direct synthetic bench
above bypassed LiteLLM and is not included. Timing metadata came from
`LiteLLM_SpendLogs` (`startTime`, `completionStartTime`, `endTime` and token
counts); no prompt or response content was used.

| Measurement             | p10   | p50     | p90     |
| ----------------------- | ----- | ------- | ------- |
| Prompt tokens           | —     | 98,006  | 104,834 |
| Backend decode tok/s    | 173.1 | 193.4   | 218.4   |
| TTFT                    | —     | 0.134 s | 0.500 s |
| Wall-clock output tok/s | —     | 182.5   | —       |

An OpenCode session reporting **3m 2s at 191.3 tok/s** agrees with these
per-request records. This sample therefore does not demonstrate a small-context
regression, and it contains no streaming requests below 64K prompt tokens;
collect more real small-prompt traffic before changing `max-seq`, KV precision
or pod resources based on perceived dashboard throughput.

### BetterBench baseline (2026-12-30)

[BetterBench](https://github.com/GGZ14/BetterBench) 26.12.2.2 (Apache-2.0) —
a paired-percentile LLM inference benchmark with offline HTML reports — ran a
full baseline against the live `qwen4-35b-a3b` endpoint (port-forward direct
to `xe-serve-svc:8080`, bypassing LiteLLM) on the then-current v0.20.0 image.
Settings: corpus v1.0 (29 prompts, 8 categories), 3 warmup + 20 measured
passes per category, temperature 0.7, cold prefix cache (nonce), run notes
`engine=xe-serve-v0.20.0 quant=XeBit4 tp=2 mtp=1`. Results (with the charted
HTML report) live at `~/.betterbench/runs/20261230-020456-xe-serve-baseline/`.

Single-stream (batch = 1). Every run delivered several tokens per stream
update (MTP speculative decoding), so the tool reports update-gap latency
rather than per-token ITL:

| category      | TTFT p50 (ms) | update p50 (ms) | update p99 (ms) | tok/update | decode t/s (med) |   CV |
| ------------- | ------------: | --------------: | --------------: | ---------: | ---------------: | ---: |
| chat          |          55.8 |             6.5 |             7.1 |       1.68 |            263.3 | 4.5% |
| code          |          53.8 |             6.5 |             7.2 |       1.79 |            279.4 | 2.1% |
| file_edit     |          55.9 |             6.5 |             7.1 |       1.87 |            289.2 | 3.2% |
| json          |          52.5 |             6.5 |             7.3 |       1.87 |            294.6 | 3.7% |
| math          |          59.6 |             6.5 |             7.5 |       1.87 |            287.5 | 2.8% |
| prose         |          54.4 |             6.4 |             7.1 |       1.58 |            250.2 | 3.0% |
| reasoning     |          52.3 |             6.5 |             7.1 |       1.66 |            263.6 | 6.5% |
| summarization |          56.2 |             6.5 |             7.3 |       1.76 |            278.6 | 4.3% |

Weighted combined (code 0.3, reasoning 0.2, prose 0.15, json 0.15, file_edit
0.1, summarization 0.1): **decode ≈ 275.1 tok/s**, **TTFT p50 ≈ 54 ms**,
update p99 ≈ 7.2 ms. Run-to-run CV of 2–6.5% is tight enough for 1%-resolution
A/B work.

Concurrency sweep (48 requests per level; short prompts — see caveats below):

| level | aggregate t/s | per-req t/s (med) | TTFT p50 (ms) |
| ----: | ------------: | ----------------: | ------------: |
|     1 |         260.4 |             278.9 |          56.1 |
|     2 |         381.1 |             202.5 |          57.0 |
|     4 |         509.4 |             138.3 |          66.3 |
|     8 |         510.0 |              92.3 |        1404.1 |

Prefill sweep (cold prefix cache, tiny decode):

| target depth | prompt tokens (med) | TTFT p50 (ms) | PP t/s (median) |
| ------------ | ------------------: | ------------: | --------------: |
| 2000         |                1522 |         164.7 |            9286 |
| 8000         |                5938 |         609.4 |            9727 |
| 16000        |               11842 |        1292.2 |            9132 |
| 32000        |               23576 |        2494.8 |            9435 |
| 64000        |               47097 |        4889.4 |            9628 |

Prefill is flat at ~9.3–9.7K tok/s from 2K to 64K depth.

**Caveats.**

- **79% of runs stopped at `max_tokens`** before an answer began — the corpus
  output budget is smaller than Qwen4's thinking output, so single-stream
  decode numbers mostly measure _thinking-phase_ throughput. That is fine and
  consistent for engine A/B comparisons; for answer-complete measurements the
  corpus needs a larger output budget.
- **The concurrency sweep uses short prompts** (the same corpus as the
  single-stream phase), so it measures the scheduler/throughput knee and
  cannot see KV-depth effects. Level 8 buys zero aggregate throughput over
  level 4 while TTFT p50 grows to 1.4 s. This matches the shorter synthetic
  c8 bench above (477.54 tok/s, still scaling) and the _opposite_ of the
  12-hour production sample, where 7–8 deep sessions collapsed decode to
  ~21–25 tok/s: that collapse is a KV-capacity phenomenon (~5.97 full 256K
  sessions), visible only under production prompt depths. Both datasets agree
  with keeping `--max-concurrent 6`; deep-session health continues to come
  from the production telemetry approach, not synthetic sweeps.

Reproduce:

```bash
git clone https://github.com/GGZ14/BetterBench && cd BetterBench
python3 -m venv .venv && .venv/bin/pip install -e .

export KUBECONFIG=$HOME/.kube/okd
kubectl port-forward -n llm pod/<xe-serve-pod> 8080:8080   # pod name: kubectl get pod -n llm -l app=xe-serve

.venv/bin/betterbench run --endpoint http://localhost:8080/v1 --model qwen4-35b-a3b \
  --name xe-serve-baseline --no-update-check \
  --note engine=xe-serve-v0.20.0 --note quant=XeBit4 --note tp=2 --note mtp=1
# ~20-25 min on an idle box; results land in ~/.betterbench/runs/<timestamp>-<name>/
```

## Tunables: xe-serve vs the retired vLLM profile

Side-by-side of the tunables that changed at the 2026-12-22 cutover, updated
for the bf16/256K rollout. The xe-serve column mirrors the `serve` args
in [`deployment.yaml`](deployment.yaml); the vLLM column is the retired
`qwen4-35b-a3b` profile from the commented block in
[`../llama-swap/llama-swap.yaml`](../llama-swap/llama-swap.yaml).

| Tunable                    | vLLM FP8 (retired)                                                                                                | xe-serve XeBit4 (current)                                                                                                                                                                                                                                      | Notes                                                                                                                                                                                |
| -------------------------- | ----------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Concurrent sessions        | `--max-num-seqs 4`                                                                                                | `--max-concurrent 6`                                                                                                                                                                                                                                           | 6 unified-KV slots; internal decode_batch=16                                                                                                                                         |
| Max single-session context | `--max-model-len 229376`                                                                                          | `--max-seq 262144` + `--kv-quant bf16`                                                                                                                                                                                                                         | 83,788-token independent NIAH passed at bf16/256K; post-rollout c1/c2/c4/c8 sweep completed with zero failures                                                                       |
| KV pool                    | `--kv-cache-memory-bytes 3650722202` (~3.40 GiB pinned, fp8 KV)                                                   | auto-sized physical pool; the eight-slot boot measured 18.92 GiB (rank 0) / 19.47 GiB (rank 1). With the six-slot cap, rank 0 remains near the VRAM `avail` limit while rank 1 can shrink toward the slot-topology requirement                                 | sized from VRAM headroom (`avail`), then clamped by slot topology (`all_slots_chunks`); pages created on demand                                                                      |
| Pool-vs-window semantics   | pre-allocates a static KV budget at boot (percent-of-VRAM cap + pinned bytes)                                     | auto-sizes the pool from free VRAM at boot (`--kv-pool-mb 0` default; 2 MiB pages shared across all 6 slots; virtual per-slot max_seq can exceed the physical pool)                                                                                            | neither grows elastically at runtime; xe-serve's is dynamically _sized_, vLLM's is statically _reserved_                                                                             |
| Prefill batching           | `--max-num-batched-tokens 4096`                                                                                   | `--prefill-chunk 2048`                                                                                                                                                                                                                                         |                                                                                                                                                                                      |
| Speculative decoding       | MTP `num_speculative_tokens` 3 (~65% acceptance measured)                                                         | `--mtp-k 1` (86% acceptance measured)                                                                                                                                                                                                                          |                                                                                                                                                                                      |
| Prefix cache               | `--enable-prefix-caching`                                                                                         | on by default (`xe_serve_prefix_cache_*` metrics; tunables `--prefix-cache-mb`, `--no-prefix-cache`)                                                                                                                                                           |                                                                                                                                                                                      |
| KV quantization levers     | `--kv-cache-dtype fp8`                                                                                            | in use: `--kv-quant bf16` (highest fidelity); alternatives: `int8` (~2.0x tokens/byte), k8v4 (~2.6x, but `--tp 1` + `--max-concurrent 1` + no-vision only — incompatible with our TP=2/concurrent-6 topology), `manifold_*` up to ~7.5x (similar restrictions) |                                                                                                                                                                                      |
| VRAM budget policy         | `--gpu-memory-utilization 0.86` static cap (~26.1 GiB/card of 30.3 usable)                                        | auto-size from free VRAM after base load with `--vram-reserve-mb` (default 1024 MiB), clamped by slot topology; observed (bf16/131K boot): rank 0 24.06 / rank 1 21.45 GiB used of 30.30 usable — the remainder is intentional headroom, not waste             |                                                                                                                                                                                      |
| Pod resources (host)       | ran inside llama-swap pod (requests 2 cpu / 12Gi, limits 6 cpu / 64Gi, shared with embeddings + on-demand models) | dedicated pod: requests 500m cpu / 8Gi memory / 2Gi ephemeral-storage / 9 `gpu.intel.com/xe` units; limits 4 cpu / 12Gi memory / 4Gi ephemeral-storage / 9 `gpu.intel.com/xe` units                                                                            | 9 = sharedDevNum (8) + 1 guarantees spread across both cards (see Sizing); host sizing lowered again in the 2026-12-22 follow-up (was 4cpu/16Gi → 12cpu/64Gi during the tuning wave) |

### Context window & KV pool: before → after

|                                 | bf16/131K (cutover, 2026-12-22)                                | bf16/256K (current)                                                                                   |
| ------------------------------- | -------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| Max context per session         | 131,072 tokens (`--max-seq`)                                   | 262,144 tokens (`--max-seq 262144`)                                                                   |
| KV quantization                 | bf16                                                           | bf16                                                                                                  |
| Concurrent full-length sessions | 8 (all slots fit under the topology clamp)                     | 6 configured; the eight-slot pool measured a rank-0 ceiling of ~5.97                                  |
| Physical pool (rank 0 / rank 1) | 12.69 GiB / 10.62 GiB (6,496 / 5,440 × 2 MiB pages)            | 18.92 GiB / 19.47 GiB measured at the previous eight-slot cap; six-slot auto-sizing can reduce rank 1 |
| Slots                           | 8 × 131,072 virtual                                            | 6 × 262,144 virtual                                                                                   |
| Client caps                     | opencode 131072 ctx / 98304 input; open-webui compaction 98304 | opencode 262144 ctx / 229376 input; open-webui compaction 229376                                      |

Widening the per-session window in bf16 (131K → 256K) **trades concurrent
full-length capacity**: each session now claims ~2× the depth, and bf16
doubles bytes/token vs the int8 layout, so the simultaneous-full-session
count drops from 8 to ~6. This is the right trade for this fleet: prompts are
p50 48K / p90 155K, and real mixed-depth traffic no longer needs scheduler
slots beyond the six that the rank-0 pool can support. The same-day int8 detour
(a wider window at lower KV fidelity) is superseded: 256K is feasible in bf16
at ~6 concurrent full sessions, so the fleet takes the fidelity. Reducing the
slot cap to six keeps the scheduler aligned with that physical ceiling instead
of admitting deep seventh and eighth sessions and relying on decoder parking.
The post-rollout boot log remains the source of truth for the pool geometry.

### How the pool is sized

`/health`'s `kv_pool_capacity_tokens` is printed from
`Qwen4Engine::kv_pool_capacity_tokens()` =
`kv_max_tokens_alone(shapes, chunk, vmem_max_chunks, max_seq_)` — the maximum
tokens ONE fresh request can map, **clamped to `--max-seq`** (= 262144). It is
the largest single-request admission ceiling, **not** the aggregate pool.
`kv_pool_free_tokens` is the largest _additional_ single request currently
admissible, and `kv_pool_used_tokens` = capacity − free — none of these is a
total-pool-utilization figure, so a Grafana "KV pool %" panel must not divide
them. Aggregate concurrency is bounded by the group limit (the `init_slot_pool`
log line) and surfaced instead through the `xe_serve_scheduler_*` /
`xe_serve_kv_pool_exhausted_total` metrics.

Pool sizing (`src/qwen4_model.cpp:15228-15252`) is `avail = total_vram -
fixed_used - safety` (safety = `vram_reserve_kv_pool_bytes()` =
`--vram-reserve-mb`, default 1024 MiB; the <16 GiB-card special case does not
apply to the 30.3 GiB B70), then `target_pool = (--kv-pool-mb > 0) ?
min(kv-pool-mb, avail) : avail`, finally clamped to `all_slots_chunks` — what
all slots × max_seq could ever map. Which clamp binds flips with the config:

- **bf16/131K (cutover):** topology clamp bound. 8 slots × 131K = 6,496 /
  5,440 × 2 MiB pages = 12.69 / 10.62 GiB, below the 19.19 / 19.73 GiB VRAM
  caps, so all 8 full sessions fit and the leftover VRAM was never allocated.
- **bf16/256K (eight-slot history):** the VRAM `avail` cap bound. 8 slots ×
  256K would need ~25.4 / ~21.3 GiB (12,992 / 10,880 pages), exceeding the
  ~19.2 / ~19.7 GiB caps, so the physical pool was the full `avail` — measured
  **18.92 / 19.47 GiB** (9,689 / 9,968 pages). Worst-case full-length
  concurrency was rank-0-bound: 9,689 / 1,624 pages-per-slot ≈ **5.97** full
  sessions (rank 1 allowed ~7). The eighth and seventh slots were therefore
  overprovisioned; deep bursts relied on KV-admission queueing and decoder
  parking.
- **bf16/256K (six-slot current):** rank 0 still needs ~19.03 GiB for six full
  sessions, so its automatic pool remains near the measured `avail` ceiling.
  Rank 1 needs less and can be clamped toward the six-slot topology. This is
  expected: the TP group is rank-0-bound, and the surplus on rank 1 is not
  usable aggregate KV capacity. Do not set `--kv-pool-mb` to match rank 1—
  doing so would reduce rank 0 below six full sessions without releasing any
  immediately allocatable VRAM, because pages are created on demand.

The rank asymmetry is by design: rank 0 also holds the MTP KV cache, so it has
higher bytes/token and a bigger pool for the same token count, and it is the
rank that binds the group limit (`init_slot_pool` comment, `src/qwen4_model.cpp`
~:16408 — "Pages are created on demand: the surplus on the other ranks is never
allocated").

KV-quant levers for future tuning — bf16 is the fidelity ceiling; going the
other way buys window/concurrency at quality:

- `int8` (~2.0x tokens/byte) halves bytes/token vs bf16 — this was the same-day
  detour that reached 229376 with a fully-fitting 8-slot pool, reverted for
  fidelity once 256K proved feasible in bf16.
- k8v4 (~2.6x, "1M context on one 32 GB card") forces `--tp 1` +
  `--max-concurrent 1` + no-vision — incompatible with our TP=2/six-slot topology.
- `manifold_*` modes up to ~7.5x — restrictions not documented in the usage
  text; would need empirical testing.

The fail-closed `head_dim != 256` check applies only to the int4/manifold/k8v4
layouts (`src/qwen4_model.cpp:2090`) — bf16/int8 are exempt, and Qwen4's
head_dim is 256 anyway.

Any KV-quant change trades quality for window/concurrency. The bf16/256K
post-rollout results and the independent NIAH pass are recorded in
[Measured Performance](#measured-performance-bf16256k-2026-12-22); the
bf16/131K baselines were 225.4 / 421.0 / 553.2 tok/s at c1/c4/c8.

Why was vLLM's window 229376? `--kv-cache-dtype fp8` (half the bytes/token of
bf16) + `--gpu-memory-utilization 0.86` static commitment (~26 GiB/card) +
explicit `--kv-cache-memory-bytes 3650722202` (~3.4 GiB KV budget). xe-serve
exceeds that window (262144) in bf16 with an auto-sized, on-demand paged KV
pool, at measured ~3× decode throughput.

The fleet p90 prompt length (~155K tokens) already exceeded the old 131072
window; the verified 256K rollout above removes that ceiling.

### VRAM reporting: capacity vs allocation

The eight-slot boot log's `physical pool=18.92 / 19.47 GiB` is the per-rank
**capacity ceiling** (`vmem_max_chunks × 2 MiB`), not the amount immediately
allocated.
With base VRAM around 10 GiB per rank and the default 1 GiB safety reserve,
deep sessions can take xe-serve to approximately **29.3 GiB per 30.3 GiB
card**. The retired vLLM profile was capped lower at approximately 26.1 GiB
(`--gpu-memory-utilization 0.86`) and used FP8 KV with less aggregate session
capacity, so its lower reported VRAM does not imply that its cache was more
efficient.

For TP=2, `/health`'s `vram_gib` and `vram_kv_pool_gib` **sum both ranks**.
The post-benchmark idle snapshot below is therefore fleet-wide for the two
GPUs, not per-card usage:

| Measurement                        | Post-benchmark idle value | Meaning                                                  |
| ---------------------------------- | ------------------------- | -------------------------------------------------------- |
| `/health vram_gib`                 | 25.29 GiB                 | engine allocations across both ranks                     |
| `/health vram_kv_pool_gib`         | 5.02 GiB                  | currently physical KV pages across both ranks            |
| `xe_serve_scheduler_free_slots`    | 8                         | no active requests under the then-current eight-slot cap |
| `xe_serve_scheduler_pending`       | 0                         | no queued requests                                       |
| `xe_serve_kv_pool_exhausted_total` | 0                         | no pool-exhaustion events since this engine started      |

Idle slots may retain physical pages for prefix/session reuse; the scheduler
treats those pages as available and evicts them on demand. Consequently a high
watermark can remain after requests finish without indicating a leak. External
GPU tools may also include driver/runtime allocations beyond the engine's own
`alloc_device_bytes_` counter.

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

**Rollout order.** Sync the `intel-device-plugins` app first: xe-serve
requests 9 `gpu.intel.com/xe` units, which exceeds the old 4-per-card
(8-unit) total until `sharedDevNum: 8` lands — until then the pod pends.
(It has since landed: gpu-1 advertises 16 units.)

**GPU-unit spread.** The kubelet hands `gpu.intel.com/xe` units out without
card affinity (sharedDevNum = 8 per card on the two B70s of gpu-1, 16 total).
xe-serve's 9-unit request (N+1) is larger than one card holds, so the
scheduler must spread the TP=2 ranks across both cards regardless of
allocation policy — the unit lottery no longer applies to this workload; a
CrashLoop after sync is something other than spread. The other 2-unit
consumers — llama-swap (resident `embed-spread`, vLLM TP=2) and media-ingest —
request 2 each so both cards become visible, and the `balanced` policy splits
those requests while per-card availability is even. media-ingest degrades to
single-card operation when packed; the TP=2 embedding profile may require the
same delete-and-reroll procedure as xe-serve if both units are packed. See
the llama-swap README "GPU budget after the split".

**Health/readiness**: `/health` (200) and `/v1/models`; there is no
`/ready`. The image warns "running as root" — accepted via checkov skips
upstream of the SCC; the pod's securityContext (runAsNonRoot, no privilege
escalation, drop ALL capabilities) matches the namespace's `restricted-v2`
profile.

**Rollback** is the inverse of the traffic changes: LiteLLM `api_base` →
`llama-swap-svc`, llama-swap config regains the `qwen4-35b-a3b` profile +
preload + matrix set + 4 GPU units, xe-serve component removed from the
overlay. The cutover itself is one commit (`ab026eb0f`); the int8 KV and
bf16/256K waves stack on top, so revert the specific commits (or the
range) rather than relying on `argocd rollback`, which now spans multiple
commits. Scale xe-serve to 0 first
(`kubectl -n llm scale deploy xe-serve --replicas=0`) so the GPU units are
free for llama-swap's request.

## Metrics

Two Prometheus stacks scrape `/metrics` every **15s** (port `metrics`, path
`/metrics`): User Workload Monitoring (the `xe-serve` ServiceMonitor is
selected by `prometheus-user-workload` — its namespace selector takes
namespaces without `openshift.io/cluster-monitoring=true`, which `llm` is,
so openshift-monitoring's cluster Prometheus skips it — and its results ship
to the cluster thanos-querier) and the homelab Prometheus + Thanos stack
(static target `xe-serve-svc.llm.svc.cluster.local.:8080` in
`kubernetes/prometheus/components/prometheus{,-nas}/config-map.yaml`). The
Grafana dashboard refreshes every 15s. Its 1-minute generation/prefill panels
show aggregate wall-clock burst throughput; 5-minute panels are trends, not
per-request speedometers. **Active Request Decode Rate (1m)** divides
`rate(xe_serve_decode_tokens_total[1m])` by
`rate(xe_serve_decode_seconds_total[1m])`, excluding idle wall-clock time. It
is a decode-time-weighted per-request rate, not aggregate fleet throughput.
`xe_serve_*` series: token counters (prompt/generation/prefill/decode/cached),
`spec_accepted/drafted_tokens_total` (acceptance = accepted/drafted),
`prefill/decode_seconds_total`, `num_requests_running/waiting`, scheduler
gauges (`xe_serve_scheduler_free_slots` — of 6 total — `pending`, `starting`),
`queue_wait_seconds` histograms, prefix-cache stats (`prefix_cache_bytes`
etc.), and `kv_pool_exhausted_total`. Note: the engine exposes **no
tokens-in-pool gauge** — pool occupancy is approximated by free slots +
prefix-cache bytes (see "Context window & KV pool: before → after"). The
Grafana llama-swap dashboard's `vllm:*` panels do **not** cover this engine
(no `vllm:` equivalents for TTFT/ITL histograms or KV-percentage); xe-serve
has its own dashboard (`kubernetes/grafana/base/dashboards/xe-serve.json`),
and per-model token accounting still flows through the LiteLLM
ServiceMonitor.

### Perses dashboard

The same dashboard also exists as a Perses `PersesDashboard`
([`perses-dashboard.yaml`](perses-dashboard.yaml), namespace `llm` → Perses
project `llm`), rendered in the console under **Observe → Dashboards (Perses)**
by the Cluster Observability Operator's Perses server. It is a panel-for-panel
port of the Grafana JSON (rows → Grid sections, stat panels → `StatChart`,
timeseries → `TimeSeriesChart`, 15s refresh); all PromQL is identical because
the UWM/thanos series carry the same `namespace`/`service` labels.

Queries resolve through [`perses-datasource.yaml`](perses-datasource.yaml) —
a `PersesDatasource` named `thanos-querier` pointing at
`https://thanos-querier.openshift-monitoring.svc.cluster.local:9091` (TLS via
the service-ca bundle), the default Prometheus datasource of the `llm`
project. It is namespace-scoped rather than a `PersesGlobalDatasource` (the
RH-docs pattern for platform-wide reuse): llm is its only consumer, and the
scope limits who can _select_ it in Perses — it does not change what data a
caller may read.

Access is per-user, not via a shared service-account credential: the Perses
server runs with Kubernetes auth+authz (delegated), so each caller's own
bearer token is forwarded to thanos-querier, where kube-rbac-proxy-web
authorizes it via a SubjectAccessReview for
`monitoring.coreos.com/prometheuses/api`. Viewers therefore need (a) Perses
RBAC in the `llm` project (e.g. `persesdashboard-viewer-role` +
`persesdatasource-viewer-role` via RoleBinding) to open the dashboard and run
queries, and (b) monitoring RBAC (`cluster-monitoring-view`) for the query to
return data. Egress from the Perses server to thanos-querier:9091 is already
allowed by `allow-to-openshift-monitoring` in the observability-operator
namespace; no NetworkPolicy is needed.

**Backend difference vs Grafana**: Grafana's `prometheus` datasource is the
homelab Prometheus, whose static-target labels are `app`/`job`/`instance` —
so its Engine Online panel queries `up{app="xe-serve"}`. Perses queries
thanos-querier (UWM labels `namespace`/`service`), so the same panel keeps
`up{namespace="llm", service="xe-serve-svc"}`. The two dashboards intentionally
use different label sets for that one panel; everything else is shared.
