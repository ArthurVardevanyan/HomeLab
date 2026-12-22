# llama-swap (LLM Orchestrator)

llama-swap orchestrates **vLLM XPU** and **llama-server** process lifecycles on
the **Intel Arc Pro B70 (2× GPUs, 64 GB VRAM pooled)** via a config-driven
model matrix. Chat models (35B-A3B MoE, 27B dense) run on vLLM XPU with
Multi-Token Prediction (MTP) speculative decoding. Embedding models run on
llama-server (llama.cpp SYCL).

## Table of Contents

- [llama-swap (LLM Orchestrator)](#llama-swap-llm-orchestrator)
  - [Table of Contents](#table-of-contents)
  - [Model Matrix](#model-matrix)
  - [vLLM XPU Tuning Rationale](#vllm-xpu-tuning-rationale)
    - [vLLM serve flags (per-model in `llama-swap.yaml`)](#vllm-serve-flags-per-model-in-llama-swapyaml)
    - [MTP Speculative Decoding (vLLM)](#mtp-speculative-decoding-vllm)
    - [SYCL / Level Zero env](#sycl--level-zero-env)
  - [Fast model swaps (vLLM sleep mode)](#fast-model-swaps-vllm-sleep-mode)
    - [Level 2: PVC-backed (weights discarded)](#level-2-pvc-backed-weights-discarded)
    - [Wake sequence](#wake-sequence)
    - [Backend liveness monitoring](#backend-liveness-monitoring)
    - [Startup preload and `GET /`](#startup-preload-and-get-)
    - [Preload times (with vllm-wrapper)](#preload-times-with-vllm-wrapper)
    - [Sleep mode compatibility investigation](#sleep-mode-compatibility-investigation)
  - [Measured Performance (2026-09-10)](#measured-performance-2026-09-10)
    - [27B Dense (GPU-1)](#27b-dense-gpu-1)
    - [35B-A3B MoE (GPU-0)](#35b-a3b-moe-gpu-0)
    - [MoE vs Dense](#moe-vs-dense)
    - [MTP Per-Position Acceptance](#mtp-per-position-acceptance)
    - [SaaS Comparison](#saas-comparison)
    - [Known Gaps](#known-gaps)
  - [Measured Performance (2026-12-14)](#measured-performance-2026-12-14)
  - [Measured Performance (2026-12-18)](#measured-performance-2026-12-18)
    - [Workload profile (fleet reality, not synthetic)](#workload-profile-fleet-reality-not-synthetic)
    - [Production concurrency collapse (2026-12-18 1408–1423 UTC)](#production-concurrency-collapse-2026-12-18-14081423-utc)
    - [Concurrency sweep — regime A: short distinct prompts](#concurrency-sweep--regime-a-short-distinct-prompts)
    - [Concurrency sweep — regime B: realistic long-context prompts](#concurrency-sweep--regime-b-realistic-long-context-prompts)
    - [Findings](#findings)
    - [Decision](#decision)
  - [Measured Performance (2026-12-22)](#measured-performance-2026-12-22)
    - [Addendum (same day): cutover to xe-serve (config C)](#addendum-same-day-cutover-to-xe-serve-config-c)
    - [GPU budget after the split](#gpu-budget-after-the-split)
  - [Memory model](#memory-model)
    - [Per-GPU VRAM (static at load)](#per-gpu-vram-static-at-load)
    - [Host RAM](#host-ram)
    - [Summary](#summary)
  - [PCIe topology and bandwidth (gpu-1)](#pcie-topology-and-bandwidth-gpu-1)
    - [Link utilization (2026-12-15)](#link-utilization-2026-12-15)
  - [CPU KV Offloading (27b-gpu0/35b-gpu1)](#cpu-kv-offloading-27b-gpu035b-gpu1)
  - [GPU Backend: SYCL (not Vulkan)](#gpu-backend-sycl-not-vulkan)
    - [Image tag](#image-tag)
    - [Preload times](#preload-times)
  - [Scaling](#scaling)
  - [Metrics](#metrics)
    - [Proxy metrics](#proxy-metrics)
    - [Embedding model metrics (llama.cpp, via metrics-exporter sidecar)](#embedding-model-metrics-llamacpp-via-metrics-exporter-sidecar)
  - [LMCache MP Fallback (contingency)](#lmcache-mp-fallback-contingency)
  - [Community References and Tuning Checks](#community-references-and-tuning-checks)
    - [Community repositories](#community-repositories)
    - [Community claims checked against this cluster](#community-claims-checked-against-this-cluster)
    - [MTP depth A/B (2026-10-21)](#mtp-depth-ab-2026-10-21)
    - [INT4 draft head A/B (2026-10-21)](#int4-draft-head-ab-2026-10-21)
    - [27B `--max-num-seqs` 3 vs 4 (2026-10-21)](#27b---max-num-seqs-3-vs-4-2026-10-21)
    - [Not yet tried](#not-yet-tried)
  - [References](#references)

## Model Matrix

Each model runs as an independent process bound to one of the two GPUs. The
matrix guarantees **exactly one model per GPU** per set — no stacking, no
spillover.

| Model id                | Backend   | Model                                          | Context |
| ----------------------- | --------- | ---------------------------------------------- | ------- |
| `35b-gpu0` / `35b-gpu1` | vLLM      | Qwen3.6-35B-A3B (MoE, GPTQ-Int4, with vision)  | 256K    |
| `27b-gpu0` / `27b-gpu1` | vLLM      | Qwen3.8-27B (dense, GPTQ-Int4, with vision)    | 131K    |
| `embed-spread`          | llama.cpp | Qwen3-Embedding-0.6B (Q8_0 GGUF)               | 120K    |
| `flash-next`            | llama.cpp | Qwen3.8-Flash-Next (UD-IQ4_XS GGUF, both GPUs) | 256K    |

`flash-next` is commented out in `llama-swap.yaml` (inactive; listed for
reference).

**qwen4-35b-a3b is no longer a llama-swap profile** — since 2026-12-22
the default chat model is served by the standalone xe-serve deployment
([../xe-serve/README.md](../xe-serve/README.md)), which takes 9 of the 16
GPU units; llama-swap holds 2 and media-ingest holds 2. The vLLM FP8
profile qwen4 replaces is documented in
[Measured Performance (2026-12-22)](#measured-performance-2026-12-22).

> `embed-spread` previously failed to load: plain `/app/llama-server` was
> segfaulting on CPU (`-ngl 0`, immediately after "llama threadpool init")
> and hanging on GPU (`-ngl 99`, host-side stall mid-layer-0 attention —
> VRAM allocated, GPU idle, one CPU thread pinned). Root cause was NOT a
> CPU-dispatch mismatch (haswell is the correct ggml CPU variant for this
> node's Ryzen 5 3600) and NOT a Battlemage-specific bug — it was this
> image's `LD_LIBRARY_PATH` putting vLLM's `/opt/venv/lib` (SYCL 9 stack)
> ahead of oneAPI, so llama-server bound vLLM's Intel OpenMP runtime
> instead of the oneAPI 2025.3 runtime it was built against. Fixed by
> routing llama.cpp through `llama-device-wrapper.sh`, which points it at a
> hermetic runtime vendored into `/app/rt/` (see the containerfile). See
> the `embed-spread` model comment in `llama-swap.yaml` for the full
> writeup.

The **matrix** uses sets that pick exactly one model per GPU. The solver picks
a set, guaranteeing at most one model per GPU. **Only
`dual_35b0-27b1-spread` (`35b-gpu0` + `27b-gpu1` + `embed-spread`) is
currently active**; the others below are commented out in `llama-swap.yaml`
and listed for reference. `embed-spread` is the sole startup preload;
`35b-gpu0` and `27b-gpu1` load on demand alongside it — with llama-swap's
2 GPU units they no longer evict the chat model (the old `qwen4_spread`
set is gone; see
[PR #881](https://github.com/ArthurVardevanyan/HomeLab/pull/881) for the
pre-cutover topology). A model in no active set (`35b-gpu1`, `27b-gpu0`)
can only run alone, so requesting it evicts every other llama-swap model.

- **Dual** (same model on both GPUs): `dual_35b`, `dual_27b`
  — requires both GPUs, provides redundancy and doubles throughput for
  concurrent requests.
- **Mixed dual** (35B on one GPU + 27B on the other): `dual_35b0-27b1`,
  `dual_27b0-35b1` — allows mixing model families across GPUs for maximum
  flexibility.

- **Embed spread** (chat models + embedding on both GPUs): `dual_35b-spread`,
  `dual_27b-spread`, `dual_35b0-27b1-spread`, `dual_27b0-35b1-spread` —
  embedding model runs alongside chat on both GPUs.
- **Embed spread standalone** (`embed_spread`): embedding-only mode when no
  chat is needed.

| Set type      | Effect                                                                   |
| ------------- | ------------------------------------------------------------------------ |
| `dual_*`      | Same family on both GPUs (e.g. `dual_35b` = 35B on GPU 0 + 35B on GPU 1) |
| `dual_35b0-*` | 35B on GPU 0 + 27B on GPU 1                                              |
| `dual_27b0-*` | 27B on GPU 0 + 35B on GPU 1                                              |

Models with `ttl: 0` stay resident in VRAM 24/7. Real telemetry on gpu-1 shows
idle card power (6.8 W with model resident) is indistinguishable from idle with
no model (7.2 W), so unloading buys zero wattage.

> **Probes:** llama-swap health is `GET /` on port 8080 — returns HTTP 200 when
> the orchestrator is running (regardless of whether a child process is loading).
> Do **not** put liveness on a child-specific endpoint — it flaps during model
> swaps and would kill the container mid-load.
>
> **Session IDs:** llama-swap's Activity page displays per-session IDs when
> clients send `X-Session-ID` or `X-Litellm-Session-Id` headers (the
> defaults). This is now **enabled** via `FORWARD_SESSION_INFO_HEADER_CHAT_ID=X-Session-ID`
> in Open WebUI and `forward_client_headers_to_llm_api: true` in LiteLLM.
> The `X-Session-ID` header propagates: Open WebUI → LiteLLM → llama-swap.

## vLLM XPU Tuning Rationale

### vLLM serve flags (per-model in `llama-swap.yaml`)

Both 35B-A3B MoE and 27B dense models use vLLM XPU with these shared flags:

- `--quantization gptq --dtype float16` — GPTQ-Int4 weights, FP16 compute
- `--kv-cache-dtype fp8` — FP8 KV cache, ~2× context capacity vs f16.
  Essential for the 35B's 256K context target.
- `--gpu-memory-utilization 0.93` — headroom for SYCL runtime, PyTorch
  allocator, and vLLM engine overhead. Both models are hybrid GDN/linear
  attention (`full_attention_interval: 4` — only 1 in 4 layers holds a real
  KV cache), so the effective KV footprint per token is small and 0.93
  leaves generous headroom.
- `--enable-prefix-caching` — APC for prompt reuse (code, structured output)
- `--enable-auto-tool-choice` — on both models
- `--reasoning-parser qwen3` — parses `<think>...</think>` out of the
  Qwen3.6/3.8 chat template into the OpenAI-compatible `reasoning_content`
  field instead of leaving it inline in `content`. Without this flag,
  clients that render `reasoning_content` separately (e.g. OpenCode,
  Open WebUI) see raw `<think>` tags in the response body.
- `--speculative-config MTP3` — Multi-Token Prediction with 3 speculative
  tokens. MTP3 is used — position-4 acceptance is weak (13–40%), making 3 tokens the balance point
  balances acceptance rate vs verification cost.
- `--max-num-seqs 4 --max-num-batched-tokens 4096` — concurrency budget.
  `max-num-seqs` is a scheduler admission cap, not a hard rejection limit:
  requests beyond it queue (`vllm:num_requests_waiting_by_reason{reason="capacity"}`)
  rather than erroring. vLLM reports `kv_cache_max_concurrency` (via the
  `vllm:cache_config_info` metric) as the number of _full-length_
  (`max-model-len`) sequences the KV pool can hold simultaneously — on the
  35B at 256K/fp8/0.93 util this is a single-digit figure. Since most real
  requests use far less than the full context window, `--max-num-seqs 4` fits
  comfortably in practice; the worst case under sustained full-context load
  is preemption and prefill recompute (a throughput cost), not an OOM or
  crash.

Per-model specifics:

- **35B-A3B (vision)**: `--max-model-len 262144` (256K),
  `--tool-call-parser qwen3_coder`. The MoE's ~2.3B activated params per
  token make it fast to decode but expensive to spec-decode (expert union on
  verify batch). MTP3 + fp8 KV + 0.93 util fits comfortably in 32 GB.
- **27B dense**: `--tool-call-parser qwen3_xml`, `--max-model-len 172032`
  (168K). The dense model is simpler (no expert routing) and runs alongside
  the 35B at the same context window.

### MTP Speculative Decoding (vLLM)

MTP replaces the old llama.cpp n-gram speculation. The cookbook's
`patch_mtp_nightly.py` gates unquantized draft MoE/linear layer construction
on `B70_MTP_BF16_DRAFT=1`. The image (`containers/llama-swap/containerfile`)
applies these patches to the vLLM XPU nightly
(0.35.0rc1.dev866+gc6a0f5563, Python 3.14) at build time; each is idempotent
and fails the build if its anchor no longer matches:

Applied:

- `patch_mtp_nightly.py` — BF16 draft layers (and `mtp.fc`) behind
  `B70_MTP_BF16_DRAFT=1`
- `patch_mtp_boundary.py` — reclassifies a partial final speculative group
  (a request that reaches exactly `max-model-len`) as stateful non-spec
  prefill, because the XPU GDN kernel needs complete groups
- `patch_gdn_mixed_split_v5.py` — splits spec/non-spec tokens for the
  fused GDN attention kernel (causal_conv1d exclusive on spec XOR non-spec)
- `patch_fix_accepted_sync.py` — ports vllm#53919 (num_accepted_tokens D2H
  race condition, fail-closed)
- `patch_fix_backward_copy.py` — guards against destructive Mamba state
  backward copies (vllm#53505, fail-closed; the two fused-kernel sites only —
  upstream removed the V1 host path)
- `patch_fix_xpu_sleep.py` — flips `expandable_segments` off only for the
  duration of the sleep-mode pool context (pytorch#147851, see
  [SYCL / Level Zero env](#sycl--level-zero-env) below). Self-gating: inert
  unless expandable segments are configured. Sleep mode is currently off on
  every model; this patch is the safety net for when it is re-enabled
- `patch_qwen_triton_warmup_xpu.py` — fixes the CUDA-only device-sync no-op
  in `qwen_triton_warmup.py` so warmup kernel launches are actually waited
  for on XPU
- `patch_draft_lmhead_int4.py` / `patch_draft_mtp_int4.py` — runtime-gated
  INT4 draft head (`B70_DRAFT_LMHEAD_INT4=1` / `B70_DRAFT_MTP_INT4=1`), see
  [INT4 draft head A/B](#int4-draft-head-ab-2026-10-21) below

Nightly anchor notes (2026-12-12 bump to
0.35.0rc1.dev866+gc6a0f5563): all 11 patch anchors re-verified intact;
`patch_fix_accepted_sync.py` now degrades to a warning — upstream removed the
V1 `v1/worker/gpu_model_runner.py` (runner code moved under `v1/worker/gpu/`)
and the V2 runner keeps the accepted-token counters GPU-resident, so the
vllm#53919 race does not exist in the running tree. The image carries two
vllm trees (the `/vllm-workspace/vllm` source checkout and the installed
`site-packages/vllm` copy); the patches target the latter and runtime
launches go through the `/opt/venv/bin/vllm` console script, which resolves
the same tree, so the workspace copy is never imported at runtime.

Earlier anchor notes: `patch_mtp_nightly.py` is rewritten (upstream dropped the
GPTQ `-:mtp` block it extended); `patch_gdn_mixed_split_v5.py` anchors on the
`gdn_attention(` call and forwards `**checkpoint_kwargs`;
`patch_fix_eagle_drop.py` is removed (upstream replaced `drop_eagle_block` with
lookahead hashes — not verified as an equivalent fix for vllm#48375).
Earlier v0.33.0 notes: `patch_mtp_boundary.py` was re-anchored (upstream
switched the pure-spec state gather to a slice and split the finalize into
pure-spec/mixed branches); `patch_fix_xpu_sleep.py` was re-anchored onto the
new pool-retention body of `use_memory_pool`;
`patch_qwen_triton_warmup_xpu.py` anchors were confirmed unchanged. Upstream
`draft_lm_head_quantization` (vllm#59973, in v0.33.0) does not replace
`patch_draft_lmhead_int4.py`: it only quantizes drafters that _share_ the
target's `lm_head`, while the MTP drafter builds its own fp16 head.

See the [Cookbook image patch matrix](https://github.com/SergiioB/intel-arc-pro-b70-inference-cookbook)
for SHA-256 hashes of each patch against the f01e24f6 vllm source (that is the
older base the patches were written for, not the current nightly).

> Measured acceptance rates and decode throughput from this MTP configuration
> are in [Measured Performance (2026-09-10)](#measured-performance-2026-09-10)
> below.

### SYCL / Level Zero env

Same env vars as the llama.cpp era — `ZE_FLAT_DEVICE_HIERARCHY=COMPOSITE`,
`GGML_SYCL_ENABLE_GRAPH=1` for llama-server children. vLLM itself uses
`VLLM_TARGET_DEVICE=xpu`, `VLLM_XPU_ENABLE_XPU_GRAPH=1`, and
`PYTORCH_ALLOC_CONF=expandable_segments:True` (image-wide default,
anti-fragmentation). Expandable segments bypass the pluggable allocator
sleep mode needs (pytorch#147851), so `patch_fix_xpu_sleep.py` temporarily
flips this to `False` only for the duration of the sleep-mode pool context
and restores `True` on exit — the image-wide default is never changed.
**Do not** set `expandable_segments:False` globally or per-model: an earlier
attempt at exactly that fragmented every weight allocation into ~20 MiB
chunks and caused a Level Zero CAT error (device-lost crash) on the 35B MoE
model at inference time. The one exception is `qwen4-35b-a3b` (TP=2): oneCCL
2022.1.2 segfaults in libfabric on the first all-reduce when buffers come from
the expandable-segments allocator, so that entry alone sets
`PYTORCH_ALLOC_CONF=expandable_segments:False`. Watch it for device-lost
errors at inference time.

`SYCL_CACHE_PERSISTENT=0` — not enabled (causes hard crash at SYCL init,
bisected: graph-only boots clean, cache-only fails).

## Fast model swaps (vLLM sleep mode)

> **Sleep mode is currently disabled for all vLLM models (35B and 27B).** The
> 27B models previously ran `--enable-sleep-mode` with `cmdStop` /
> `unloadTimeout: 120`; both were removed (the 27B macros also drop
> `--sleep-level`). A matrix eviction now simply stops the process, and the
> next request cold-starts it. The wake-sequence and liveness material below
> still describes the wrapper's behavior if sleep is re-enabled.
>
> The `matrix:` section has **one active set**: `dual_35b0-27b1-spread`
> (`35b-gpu0` + `27b-gpu1` + `embed-spread`), restored 2026-12-22 when the
> embeddings move-out was dropped (`flash_next` remains inactive together
> with the disabled flash-next profile). All vLLM models have `ttl: 0`.
>
> `35b-gpu1` and `27b-gpu0` are in no matrix set and are `unlisted: true`
> (hidden from `/v1/models`). A model that is in no set can only run alone, so
> requesting either one **by name** evicts every resident model. LiteLLM must
> not route to them.

llama-swap uses **vllm-wrapper** as a reverse proxy in front of vLLM, enabling
vLLM's **level 2 sleep mode** (PVC-backed) for the 27B dense model. When a
model is swapped out, vLLM discards its weights from VRAM and host RAM,
freeing memory for other models. On wake, vllm-wrapper performs a multi-step
wake sequence to reload weights from the PVC-backed model cache.

### Level 2: PVC-backed (weights discarded)

- **Level 1**: Pins model weights in host RAM, keeps memory reserved. Pod memory
  limit stays at 48 GiB.
- **Level 2**: Weights are discarded on sleep and cached on PVC. The pod memory
  limit remains 48 GiB (no pinned RAM reservation). Weights are reloaded from
  the PVC cache on wake, leveraging SYCL `XpuMemAllocator` and the `XPUWorker`
  `reload_weights` mechanism.

vllm-wrapper implements the full wake sequence (`wake_tags=weights →
collective_rpc reload_weights → wake_tags=kv_cache`) with safety nets: if
`/collective_rpc` returns 404 (legacy daemon without `VLLM_SERVER_DEV_MODE`),
the wrapper falls back to a simple `/wake_up` call.

### Wake sequence

1. **`/wake_up?tags=weights`** — re-allocate weight tensor memory
2. **`/collective_rpc method=reload_weights`** — reload weights from model source
   (PVC cache). This is the key step that converts a level-2 sleep into a
   fully functional model.
3. **`/wake_up?tags=kv_cache`** — re-allocate KV cache

### Backend liveness monitoring

llama-swap's only crash-detection mechanism is `cmd.Wait()` on the OS
process it directly spawns — for vLLM models that's `vllm-wrapper`, not the
vLLM daemon itself. Before this fix, a backing vLLM process that crashed
after startup (e.g. the `UR_RESULT_ERROR_DEVICE_LOST` crash described in
[Sleep mode compatibility investigation](#sleep-mode-compatibility-investigation))
left `vllm-wrapper`'s own HTTP listener running and un-crashed, so
llama-swap kept reporting the model `loaded` and proxied every request into
a 502 indefinitely — the only recovery was a manual pod restart.

`vllm-wrapper serve` now runs a background goroutine
(`monitorBackendLiveness`) that polls the backend's health endpoint every 5
seconds once the proxy is up. After 3 consecutive failures (~15 s), it calls
`log.Fatalf`, exiting the wrapper process. That exit is exactly what
llama-swap's existing `cmd.Wait()` handler expects from an upstream that
died on its own — it transitions the model back to `Stopped`
(`internal/process/process_command.go`'s "upstream process exited
unexpectedly" path), so the next request triggers a normal cold start
instead of proxying into a permanently broken 502. The monitor is cancelled
before `vllm-wrapper`'s own intentional sleep/shutdown sequence runs, so a
normal TTL-triggered sleep is never mistaken for a crash.

### Startup preload and `GET /`

> `hooks.on_startup.preload` preloads `embed-spread` only (the block moved
> to the dedicated embeddings pod on 2026-12-22 and was restored the same
> day). The
> `vllm-wrapper` `GET /` behavior described below remains in place (harmless;
> it also backs the kubelet probes).

llama-swap v271 `hooks.on_startup.preload` warms each listed model by sending
`GET /` through the proxy and logs any status >= 400 as
`failed to preload model <id>: status 404`. vLLM has no `/` route, so every
vLLM model produced that error even though it had loaded fine (llama.cpp
serves a UI at `/`, so `embed-spread` was unaffected). The error was cosmetic:
the model was still `loaded` and served requests normally.

`vllm-wrapper serve` therefore answers `GET`/`HEAD /` itself: `200` when the
backend health endpoint passes, `503` otherwise. Every other request
(including `POST /`) is still proxied, and the control paths (`/sleep`,
`/wake_up`, `/is_sleeping`, `/collective_rpc`) stay hidden with `404`. The
change lives in `containers/llama-swap/patches/vllm-wrapper-combined.diff` and
is covered by the `TestHandler*` tests it adds.

### Preload times (with vllm-wrapper)

> `embed-spread` (llama.cpp, ~2 GB spread across both GPUs) is the sole
> preload; all vLLM models load on demand. All models have `ttl: 0`, so
> nothing unloads
> from idleness. Sleep mode is currently disabled, so an evicted model is
> stopped and cold-started on its next request (the warm-swap figures below
> apply only if sleep is re-enabled).

Cold model swaps (no cache): ~120–180 s (same as before).
Warm model swaps (PVC cache, level 2): ~60–120 s — SYCL init (~15 s) + weight
load from PVC (~45–105 s) + engine warm-up (~30–60 s). Page-cache hot path
can reduce weight load to ~30–60 s with sustained workload.

Embedding models (llama.cpp): no change, ~45–90 s.

### Sleep mode compatibility investigation

**Status: 35B disabled sleep mode pending retest; root cause of the original
failure was a global allocator misconfiguration, not an inherent MoE
limitation.**

An earlier debugging session (2026-09-17) diagnosed a 35B boot failure under
`--enable-sleep-mode`:

```text
terminate called after throwing an instance of 'sycl::_V1::exception'
  what():  level_zero backend failed with error: 40 (UR_RESULT_ERROR_OUT_OF_RESOURCES)
```

and concluded the MoE checkpoint's expert-tensor count (256 experts,
122,882 tensor entries in `model.safetensors.index.json` vs. 0 for the 27B
dense model) exhausted Level Zero physical-memory handles under vLLM's
sleep-mode `XpuMemAllocator` — each of 344 observed weight allocations maps
to a discrete handle, and the theory was that the MoE's much higher tensor
count is what exceeds the handle budget.

**That conclusion was wrong.** The same debugging session had also, as part
of isolating the failure, set:

- `PYTORCH_ALLOC_CONF=expandable_segments:False` **image-wide** in the
  containerfile (replacing the working default of `expandable_segments:True`)
- `max_split_size_mb:20` as a **per-model** override on top of that

Both changes were committed and shipped, and both remained in place through
the "35B without sleep mode" retest — so the 344-allocation count used as
evidence of an MoE-specific handle exhaustion was itself an artifact of
`max_split_size_mb:20` forcing 24 GiB of weights into ~20 MiB chunks with no
expandable-segment backing, not a property of the checkpoint. Removing only
`--enable-sleep-mode` while leaving the fragmenting allocator config in
place did not isolate the sleep-mode variable at all.

With `--enable-sleep-mode` removed but the fragmenting allocator config
still active, 35B booted successfully (graph capture, weight load, kernel
warmup all passed) but then **crashed on the first real inference request**
with a Level Zero device-lost error, correlated exactly in `dmesg` with a
GPU compute-engine reset:

```text
RuntimeError: level_zero backend failed with error: 20 (UR_RESULT_ERROR_DEVICE_LOST)
  at vllm/v1/attention/backends/gdn_attn.py:325, in build (spec_state_indices_tensor = block_table_tensor[...])

xe 0000:06:00.0: [drm] Tile0: GT0: Engine memory CAT error [18]: class=ccs, guc_id=14
xe 0000:06:00.0: [drm] Tile0: GT0: Engine reset: engine_class=ccs, guc_id=14
xe 0000:06:00.0: [drm] Tile0: GT0: Timedout job: seqno=968 ... in VLLM::EngineCor
```

A CAT (address-translation) fault and engine reset is consistent with a
severely fragmented address space (344 small, non-expandable mappings)
rather than a byte-OOM or a sleep-mode-specific defect. **35B ran
successfully on `main` before sleep mode was ever added**
(`--enable-sleep-mode` was introduced in `d7c8b8b8`), with
`expandable_segments:True` and no `max_split_size_mb` cap — i.e. under the
allocator config now being restored.

**Fix applied**: reverted `PYTORCH_ALLOC_CONF` to `expandable_segments:True`
image-wide (matching `main`) and removed the per-model `max_split_size_mb:20`
override entirely. `patch_fix_xpu_sleep.py` already handles the
sleep-mode/expandable-segments conflict correctly at the source level — it
toggles `expandable_segments` to `False` only for the duration of the
sleep-mode pool context and restores `True` on exit — so no per-model
`PYTORCH_ALLOC_CONF` override is needed once the image-wide default is
correct. See [SYCL / Level Zero env](#sycl--level-zero-env) above.

**Open question**: whether 35B can now run `--enable-sleep-mode` safely with
the corrected allocator config has not yet been retested. 35B remains
without `--enable-sleep-mode` until that retest confirms one way or the
other. If it still fails with sleep mode re-enabled under the corrected
allocator, that would be much stronger evidence of a genuine MoE-specific
incompatibility — but that evidence does not yet exist.

For reference, prior to finding the allocator regression, these variables
were tried and ruled out as the _sole_ cause of the original hang/crash
(kept here since they remain accurate observations, independent of the
allocator finding above):

- **`--enforce-eager`** (disables CUDA/XPU graph capture): converted the
  crash into an indefinite hang at the same later point
  (`warmup_kernels()`), not a fix.
- **`--speculative-config` (MTP) removed entirely**: hang persisted, only the
  specific kernel where the trace froze changed.
- **`--max-num-seqs 1`** (ruling out multi-request/mixed spec-decode GDN
  batches): hang persisted identically with a single-request batch.
- **`SYCL_PI_LEVEL_ZERO_USE_IMMEDIATE_COMMANDLISTS` unset**: no change.
- **`TRITON_CACHE_AUTOTUNING=0`**: no change.
- **`xpu-smi` telemetry during the hang**: GPU0 held a steady 90 W / 61 °C /
  99.94% memory-utilization for 10+ minutes — the device was actively
  executing, not idling on a purely host-side stall.

## Measured Performance (2026-09-10)

> **Node:** gpu-1 (2× Intel Arc Pro B70, 32 GB each, Ryzen 5 3600 host).
> **Config:** llama-swap + vLLM 0.28.1rc1, GPTQ-Int4, `--kv-cache-dtype fp8`,
> MTP speculative decoding (`num_speculative_tokens: 3`). 35B runs on GPU-0,
> 27B on GPU-1 — they are never colocated, so cross-model comparisons below
> are cross-GPU/cross-time, not a controlled head-to-head.

### 27B Dense (GPU-1)

Session 1 (fresh, GPU KV cache 25–43%, prefix cache climbing 47–53%):

| Metric                     | Value           |
| -------------------------- | --------------- |
| Mean gen throughput        | ~40 tok/s       |
| Range (clean decode)       | 31.5–59.5 tok/s |
| Mean MTP acceptance length | ~3.15           |
| Avg draft acceptance rate  | 55.2%           |

Session 2 (deeper into the same conversation, GPU KV cache 77–81%, prefix cache steady ~50%):

| Metric                     | Value           |
| -------------------------- | --------------- |
| Mean gen throughput        | ~44 tok/s       |
| Range (clean decode)       | 31.8–57.5 tok/s |
| Mean MTP acceptance length | ~3.77           |
| Avg draft acceptance rate  | 69.3%           |

**Key findings:**

- **No degradation through 81% KV cache utilization** — throughput and MTP
  acceptance were both slightly _higher_ in session 2 despite heavier KV
  pressure. A 91–99% acceptance streak (4 consecutive windows) pulled decode
  to 54–57.5 tok/s. This is evidence that **MTP acceptance rate, not KV
  pressure or raw compute, is the dominant swing factor** in decode
  throughput on this hardware. Behavior above ~90% KV utilization (near
  eviction/exhaustion) remains untested.
- **The ~2–2.5× improvement over pre-MTP llama.cpp comes from MTP itself:**
  the vLLM engine swap alone (same XPU backend, same GPTQ quant, no MTP) is
  roughly a wash with the old llama.cpp Vulkan decode (~18–22 tok/s
  estimated vs 8–25 tok/s measured). MTP3's mean acceptance length of ~3.15
  means ~3 tokens land per target-model forward pass — a ~3×
  tokens-per-forward-pass multiplier that the smaller MTP draft-head cost is
  cheap enough to justify.

### 35B-A3B MoE (GPU-0)

> Small sample: n=3–4 true clean-decode (`prompt=0`) windows in the measured
> session (n=25 total non-idle windows). Numbers below are directional, not
> final.

| Metric                                        | Value                            |
| --------------------------------------------- | -------------------------------- |
| Mean gen throughput (excl. 1 short turn, n=3) | ~72 tok/s (54.6–87.8)            |
| Mean gen throughput (incl. short turn, n=4)   | ~55 tok/s (6.7–87.8)             |
| Peak observed (lightly diluted window)        | 112.2 tok/s                      |
| Mean MTP acceptance length (all 25 windows)   | ~3.39                            |
| Avg draft acceptance rate (all 25 windows)    | ~59.8%                           |
| Prefix cache hit rate                         | climbed 0% → 87.8% over session  |
| GPU KV cache usage                            | 13–30% (well below 27B's 25–81%) |

### MoE vs Dense

| Metric                     | 27B Dense (both sessions) | 35B-A3B MoE                        |
| -------------------------- | ------------------------- | ---------------------------------- |
| Clean decode throughput    | 31.5–59.5 (avg ~40–44)    | 54.6–87.8 (avg ~55–72), peak 112.2 |
| Mean MTP acceptance length | 3.15–3.77                 | ~3.39                              |
| Avg draft acceptance rate  | 55.2–69.3%                | ~59.8%                             |
| GPU KV cache usage         | 25–81%                    | 13–30%                             |
| Prefix cache hit rate      | 47–53% → steady 50%       | climbed to 87.8%                   |

**Takeaway:** the 35B MoE (≈2.3B active params/token) decodes ~1.5–2× faster
than the 27B dense model despite being the larger checkpoint — consistent
with MoE sparsity keeping per-token compute low. It also uses noticeably less
GPU KV cache for the same conversation style. MTP acceptance is in the same
ballpark as 27B (~55–70% draft acceptance across all data), so the
throughput gap comes from the base model's per-forward-pass cost, not a
materially different MTP hit rate.

### MTP Per-Position Acceptance

Per-position acceptance decays with draft depth — the expected pattern for a
speculative-decoding head:

| Position | Typical acceptance      |
| -------- | ----------------------- |
| 1        | 0.75–0.85               |
| 2        | 0.47–0.66               |
| 3        | 0.25–0.54               |
| 4        | 0.13–0.70 (often <0.50) |

Position-4 acceptance is often very low (0.13–0.40, one instance of 0.000).
Drafting 4 tokens when the 4th almost never lands means ~1/4 of the draft
forward passes are near-waste — `num_speculative_tokens: 3` vs `4` is a
low-cost tuning lever worth testing.

### SaaS Comparison

| GPU         | Backend                      | Model              | Decode t/s             | Source                          |
| ----------- | ---------------------------- | ------------------ | ---------------------- | ------------------------------- |
| Arc Pro B70 | vLLM XPU FP16 (no MTP, TP=4) | Qwen3.6-35B-A3B    | 16.3                   | Puget Systems                   |
| Arc Pro B70 | vLLM XPU FP16 (no MTP, TP=4) | Qwen3.6-27B        | 13.1                   | Puget Systems                   |
| Arc Pro B70 | **vLLM XPU + MTP3**          | Qwen3.8-27B (GPTQ) | ~40–44 avg (31.5–59.5) | HomeLab (GPU-1, two sessions)   |
| Arc Pro B70 | **vLLM XPU + MTP3**          | Qwen3.6-35B-A3B    | ~55–72 avg (6.7–112.2) | HomeLab (GPU-0, single session) |

Puget Systems' figures use tensor-parallelism across 4 GPUs with no
speculative decoding. HomeLab's single-GPU MTP setup reaches ~3× Puget's
27B figure and ~4× its 35B figure — attributable to MTP speculative decoding
plus the absence of TP/cross-card communication overhead.

### Known Gaps

1. **Position-4 MTP acceptance is weak** (often 0.13–0.40, one 0.000).
   Tested on 2026-10-21: 35B at 4 and 27B at 2 were both no faster than 3
   (see [MTP depth A/B](#mtp-depth-ab-2026-10-21)). Keep 3 on both.
2. **No long-running decay test yet** — sessions measured were ~4–5 minutes.
   Session 2 showed no decay through 77–81% KV cache, but a 30+ minute
   session is needed to characterize decode decay near KV exhaustion.
3. **35B-A3B sample is small** — only 3–4 true clean-decode windows measured.
   Numbers are directional; need a longer dedicated 35B session for
   confidence.
4. **Concurrency barely tested (35B/27B)** — the original run was
   single-stream (`--max-num-seqs 4`, 1 running req). The 2026-10-21 A/B
   added a 2-concurrent-request pass (aggregate 114 tok/s on 27B, 257 tok/s
   on 35B), but higher concurrency is unmeasured on those models.
   `qwen4-35b-a3b` is the exception: full N=1→8 sweeps in both short- and
   long-context regimes plus a production KV collapse were measured
   2026-12-18 — see [Measured Performance (2026-12-18)](#measured-performance-2026-12-18).
5. **No Prometheus percentiles** — data above is from 10-second-window
   averages in vLLM engine logs. True p50/p99/p999 inter-token latency would
   require querying the vLLM `/metrics` endpoint directly.
6. **Speculative quality tradeoff unverified** — MTP uses a smaller draft
   model (usually quantized/truncated). Need to verify output quality is not
   degraded vs the base model (human eval or benchmark comparison).
7. **SYCL-era vs vLLM throughput measurement gap (open).** The 2026-08-18
   llama.cpp SYCL migration recorded 862–1230 t/s via llama-swap's Activity
   "Gen Speed" column; the vLLM + MTP numbers above (~40–72 tok/s) are
   10-second-window means from the vLLM engine log. These are different
   measurement methods and are **not directly comparable** — reconciling the
   apparent ~20× gap is an open question, not a confirmed regression.
8. **Sleep mode disabled on all vLLM models** — 27B had it previously and it
   was turned off for now (no `--enable-sleep-mode`, no `cmdStop`, no
   `unloadTimeout`, `--sleep-level` dropped from the 27B macros). The
   documentation above (wake sequence, backend liveness, preload times,
   compatibility investigation) is relevant only if it is re-enabled.
9. **CPU KV offloading for hidden models only (27b-gpu0/35b-gpu1)** — 27B:
   8 GiB, 35B: 4 GiB pinned host RAM each (12 GiB upper bound on the ~76 GiB
   gpu-1 node).
   The production pair (35b-gpu0/27b-gpu1) does not have offloading yet.
   The native `OffloadingConnector` in v0.33.0 subclasses `SupportsHMA` so the
   hybrid KV cache manager stays enabled, but the `--no-disable-hybrid-kv-cache-manager`
   flag is a startup-fail guard for future vLLM that may drop HMA support.
   See [LMCache MP Fallback (contingency)](#lmcache-mp-fallback-contingency)
   for the `lmcache` backend switch if native block-split assertions appear.

## Measured Performance (2026-12-14)

> **Node:** gpu-1 (2× Intel Arc Pro B70, 32 GB each, Ryzen 5 3600 host, ASUS
> ROG Crosshair VIII Dark Hero — both GPUs on symmetric Gen4 x8 PCIe links,
> see [PCIe topology and bandwidth](#pcie-topology-and-bandwidth-gpu-1)).
> **Config:** llama-swap + vLLM (XPU), `qwen4-35b-a3b` FP8, TP=2 across both
> cards, MTP speculative decoding (mean acceptance length ~2.1–2.4).

Method: 5 fixed prompts (explanation, code, refactor, JSON, prose — the same
set as the [MTP depth A/B](#mtp-depth-ab-2026-10-21)), 512 max tokens,
temperature 0, streamed with `stream_options: {"include_usage": true}`.
Decode is tokens per second after the first token, computed from the usage
`completion_tokens` (MTP batches multiple tokens per SSE chunk, so chunk
counts undercount tokens). The engine was solo for the whole run
(`Running: 1 reqs`, TTFT 0.05–0.07 s, hot prefix cache).

| Prompt (truncated)        | Completion tok | TTFT   | Decode (tok/s) |
| ------------------------- | -------------- | ------ | -------------- |
| B-tree index explanation  | 512            | 0.07 s | 103.7          |
| Merge two sorted lists    | 512            | 0.05 s | 123.8          |
| Refactor for readability  | 512            | 0.07 s | 116.7          |
| JSON object for OpenShift | 441            | 0.05 s | 119.0          |
| Lighthouse keeper story   | 512            | 0.06 s | 98.4           |

**Median decode: 116.7 tok/s** (range 98.4–123.8). The engine's own 10-second
window during the run reads 116.6 tok/s — client-side and engine-side agree.

Two measurement pitfalls found in this run:

- Prose/explanation prompts spend their early tokens as thinking output under
  the `reasoning` delta key (not `reasoning_content`, not `content`) — a
  benchmark that only counts `content` deltas sees zero tokens until the
  answer starts. Count `content` + `reasoning`.
- Without `stream_options.include_usage` there is no `completion_tokens` to
  divide by, and chunk-based rates are wrong (MTP delivers ~2.4 tokens per
  chunk).

## Measured Performance (2026-12-18)

> **Config:** `qwen4-35b-a3b` (FP8, TP=2, MTP3, `--max-model-len 229376`,
> KV pool 462,253 tokens fp8, `--max-num-batched-tokens 4096`), running
> `--max-num-seqs 8` at the time of every measurement below.
> **Method:** concurrency harness executed inside the llama-swap pod against
> the proxied engine (`127.0.0.1:8080`), streaming SSE with
> `stream_options: {"include_usage": true}`, temperature 0, 512 output
> tokens, distinct prompts (unique topics / random word-salad calibrated at
> 0.578 tok/char **on the engine**) so the prefix cache cannot dedupe.
> Engine sampled at 1 s intervals from `:8004/metrics`
> (`num_requests_running/waiting`, `kv_cache_usage_perc`,
> `num_preemptions_total`); production history from Thanos range queries on
> the same `vllm:*` series.

### Workload profile (fleet reality, not synthetic)

Thanos over this model's live traffic: **p50 prompt 47.8K tokens, p90
155.7K** — agentic clients (OpenCode-style long sessions) dominate qwen4.
One p90 request occupies a third of the entire KV pool; three of them
exceed it. Solo decode ~89–117 tok/s depending on prompt type (see
[2026-12-14](#measured-performance-2026-12-14)).

### Production concurrency collapse (2026-12-18 14:08–14:23 UTC)

An unprompted burst of agentic traffic produced a full collapse-and-recovery
cycle under the cap of 8:

| Phase                      | Concurrency                      | Aggregate gen   | TTFT p50    | ITL p50          | KV                    |
| -------------------------- | -------------------------------- | --------------- | ----------- | ---------------- | --------------------- |
| Ramp (12:47–14:07)         | 1–4 running                      | 50–100 tok/s    | 0.8–2.3 s   | 0.037 s          | ≤ 0.66                |
| **Collapse (14:08–14:23)** | **5–7 running, up to 5 waiting** | **21–24 tok/s** | **60–91 s** | **0.65 s (17×)** | **0.96, preemptions** |
| Recovery (14:24–14:48)     | 2–3 running                      | 107–122 tok/s   | ~0.8 s      | 0.038 s          | low                   |

All 4 preemptions in the pod's 3.5-day lifetime fired inside this one
15-minute window.

### Concurrency sweep — regime A: short distinct prompts

~70-token prompts, decode-bound, no KV confound:

| N   | Wall  | Aggregate tok/s | Per-req avg (min) | TTFT max |
| --- | ----- | --------------- | ----------------- | -------- |
| 1   | 5.0 s | 102.6           | 102.6             | 0.07 s   |
| 2   | 6.1 s | 167.5           | 84.1 (83.8)       | 0.35 s   |
| 4   | 7.3 s | 281.3           | 71.7 (70.3)       | 0.38 s   |
| 8   | 9.8 s | 419.8           | 56.4 (52.5)       | 0.31 s   |

**No compute knee through 8** — aggregate scales 4.1× at 8× concurrency.
The A3B MoE (~3B active params) has enormous batching headroom; a batch-8
request still decodes at 52–60 tok/s. For short prompts, 8 is strictly
better than 4.

### Concurrency sweep — regime B: realistic long-context prompts

Phase A, uniform ~50K-token prompts (≈ fleet p50). Phase B, realistic mix
at N=8 (1×150K + 3×48K + 4×10K = 73% of pool). Phase C, oversubscribed mix
(2×150K + 4×48K + 2×10K = 112% of pool):

| Level               | Wall    | Prefill rate | TTFT min→max     | Decode tps avg (min) | run_max | KV max   | preempt | all-N together |
| ------------------- | ------- | ------------ | ---------------- | -------------------- | ------- | -------- | ------- | -------------- |
| A N=1 (50K)         | 24.7 s  | 2.0K tok/s   | 19.0 s           | 88.8                 | 1       | 0.19     | 0       | 24 s           |
| A N=2               | 45.7 s  | 2.2K tok/s   | 19.0→38.7 s      | 46.2 (19.8)          | 2       | 0.34     | 0       | 26 s           |
| A N=4               | 87.5 s  | 2.3K tok/s   | 19.0→78.5 s      | 23.4 (7.8)           | 4       | 0.65     | 0       | 25 s           |
| A N=8 (87% of pool) | 172.6 s | 2.3K tok/s   | 19.0→**165.2 s** | 15.9 (4.8)           | **6**   | **0.97** | 0       | **0 s**        |
| B mix (fits)        | 177.5 s | ~1.9K tok/s  | 18.0→170.8 s     | 18.2 (7.6)           | 7       | 0.83     | 0       | 0 s            |
| C mix (over pool)   | 288.1 s | ~1.8K tok/s  | 18.1→**279.2 s** | 19.7 (3.2)           | 5       | 0.97     | 0       | 0 s            |

### Findings

1. **Prefill is the hard bottleneck at long context: ~2.3K tok/s, flat
   regardless of N.** Wall time scaled linearly with N at 50K contexts
   (≈19 s × N) — every concurrent arrival adds ~19 s of prefill queue for
   everyone behind it. TTFT grew to 165 s (N=8) and 279 s (oversubscribed),
   reproducing the production collapse (60–91 s) on demand.
2. **Long-context aggregate output is flat (~21–24 tok/s) at every N from 1
   to 8.** Slots past ~2 buy nothing for this workload — they only dilute
   decode (88.8 → 15.9 avg, worst 3.2 tok/s) and push KV to the wall.
3. **"All 8 running at once" never happened in any long-context level** —
   not even phase B with 27% KV headroom (`all-N-together = 0 s`). Under
   real context sizes `--max-num-seqs 8` is an illusion: the engine
   self-limits to 5–7 while admitting enough sequences to starve decode.
4. **Batching gains are real but regime-specific**: they exist for short
   prompts (+309% aggregate at N=8) and vanish above ~10K-token contexts —
   i.e. everywhere this fleet's traffic actually lives (p50 48K).

### Decision

`--max-num-seqs` **8 → 4** for qwen4-35b-a3b. Cap 4 keeps every batching
gain that materializes for the actual workload (short-prompt N=4 scaling is
identical at 4 or 8; long-context aggregate is flat), bounds worst-case
prefill queue to ~3 arrivals deep, and keeps 4 concurrent sessions inside
the KV pool at p50 sizes (4×48K = 192K ≪ 462K). Queued requests wait ~15 s;
thrashed requests waited 60–91 s. Watch `vllm:num_preemptions_total` and the
TTFT histogram after the rollout — if short-prompt (chat-style) traffic ever
dominates, the cap can go back up.

## Measured Performance (2026-12-22)

> **Config:** `qwen4-35b-a3b` on llama-swap **v285**
> (`v285-intel-b13559-511d20e9`), vLLM `0.36.0rc1.dev355+gbbeefbde4`,
> FP8 checkpoint **rev `96ea0a85`** (re-export with refreshed MTP draft
> weights), TP=2, MTP3, `--max-model-len 229376`, fp8 KV cache,
> `--max-num-seqs 4` (the [2026-12-18 decision](#decision) unchanged).
> **Method:** `xe-serve bench` deterministic sweep — 1024-token prompts,
> 2048-token outputs, temperature 1.0, seed 42, no warmups, 300 s
> timeout. Samples are long-thinking; thinking and answer tokens both
> count toward output. Client quirk: vLLM emits thinking deltas under
> `reasoning`, the bench counts `content` + `reasoning_content`, so
> samples that exhaust the 2048-token budget mid-thinking are recorded
> as failures; throughput columns use successful samples only.

| Profile | Output tok/s | TTFT p50 | Successful |
| ------- | ------------ | -------- | ---------- |
| c1      | 44.9 ¹       | 17.4 s   | 2/3        |
| c4      | **102.1**    | 12.8 s   | 6/12       |
| c8      | **138.9**    | 37.7 s   | 14/24      |

¹ c1 ran immediately after the viability probe (80k-token NIAH +
coherence, both pass) — KV churn inflated TTFT and one request went over
budget. Treat c1 as noise; c4/c8 are the meaningful columns.

**What changed vs the December baselines, and what it bought.** The prior
same-invocation baseline (v284 image, FP8 rev `4d35041f`) measured c1
53.8 / c4 56.0 / c8 58.5 tok/s. Two changes landed together: the v285
image bump (serving-config-neutral) and the FP8 rev refresh. The delta
tracks the spec-decode acceptance jump: engine `SpecDecoding` metrics
during this run show **mean acceptance length 2.8–3.0 of 3** (~65%
per-token acceptance) versus 41–52% on the old rev — the refreshed MTP
draft weights are doing the work. Aggregate output at c4/c8 roughly
doubled (56.0 → 102.1, 58.5 → 138.9 tok/s) with TTFT p50 _lower_ at c4
(21.0 → 12.8 s).

**Operational note (refresh procedure).** This refresh ran in-place under
a _booting_ v285 pod: vLLM read the tokenizer/config mid-swap and the
first qwen4 boot died with `ReasoningConfig: failed to tokenize reasoning
strings` (transient; retry after the download completed booted clean).
The downloader overwrites shards in place and vLLM keeps them mmap'd —
**future rev refreshes must scale llama-swap to 0 first.**

### Addendum (same day): cutover to xe-serve (config C)

Later in the same maintenance window the XeBit4 GPTQ-G16 export ran the
identical bench on the standalone **xe-serve** engine (131072 window):
c1 **225.4** / c4 **421.0** / c8 **553.2** tok/s, TTFT p50 0.40–0.70 s,
0 failed samples (engine counters: 0 request failures, MTP-1 acceptance
86%, prefill ~4.0K tok/s). An independent 80K-token passkey probe at the
131K window answered exactly (the bench's own NIAH probe false-negatives;
see `notes/xe-serve-eval.md`). Traffic for `qwen4-35b-a3b` subsequently
cut over to `xe-serve-svc`; the vLLM profile, preload, matrix set and the
extra GPU units were removed from this component. The client-vs-engine
counting caveats above apply even harder to the C numbers (the bench
counts xe-serve's `reasoning_content` deltas but not vLLM's `reasoning`
ones), so read the ratio as ~2.5–3.5×, not a clean 3.2×.

The 131072 window above is the cutover-day value; it was subsequently raised
(first to 229376 via int8 KV, then to 262144 with bf16/256K). The full
tunable-by-tunable comparison of the xe-serve engine against this
retired vLLM profile (concurrency, context window, KV pool sizing, memory
budget policy, VRAM usage) is in [xe-serve README →
Tunables](../xe-serve/README.md#tunables-xe-serve-vs-the-retired-vllm-profile).
The vLLM flag writeups in this README now describe two things: the qwen4
profile that xe-serve replaced, and the 35B/27B GPTQ profiles that remain
on-demand here. The engines are tuned and measured independently, so the
xe-serve knobs live only in the xe-serve README.

### GPU budget after the split

The node exposes a flat pool of **16 GPU units** (`gpu.intel.com/xe`): the
device plugin advertises 8 units per card (`sharedDevNum: 8`, 2× Arc Pro
B70). Steady state after the 2026-12-22 wave is **xe-serve 9 + llama-swap
2 + media-ingest 2 = 13 of 16** (3 free). xe-serve requests 9 = N+1 over
what a single card holds: the
request can never pack onto one card, so the TP=2 ranks are guaranteed one
per card regardless of allocation policy. (Before `sharedDevNum` was raised
4→8, xe-serve requested only 2 — units are scheduling tokens, not card locks
— which left the **kubelet unit lottery**: both units could land on one card
and TP=2 would fail to boot. The delete-and-reroll runbook lives in the
[xe-serve README → Rollout / rollback](../xe-serve/README.md#rollout--rollback)
and should no longer be needed.)

This pod and media-ingest each request 2 units so **both cards become
visible in each pod**: `embed-spread` layer-splits the 0.6B model
(`--split-mode layer --tensor-split 1,1`) and media-ingest enumerates both
`/dev/dri/renderD*` nodes. The `balanced` policy splits a 2-unit request
only while per-card availability is exactly even (it is a pool equalizer,
not a spread guarantee); when packed, both workloads degrade gracefully to
single-card operation — unlike xe-serve, they never crash, so no reroll is
required. The on-demand `35b-gpu0` / `27b-gpu1` vLLM profiles pin their own
card via `ZE_AFFINITY_MASK`; if the scheduler ever packs both of this pod's
units onto one card those profiles collide and the delete-and-reroll
procedure applies.

## Memory model

This section describes the measured breakdown of RAM and VRAM usage across
the llama-swap pod lifecycle. vLLM models allocate weights + KV cache in VRAM
at load time; host RAM is used for the PyTorch allocator staging area and
SYCL runtime buffers.

### Per-GPU VRAM (static at load)

VRAM usage is fixed at load and does not grow with session activity. The total
includes weights, KV cache, and vLLM engine overhead:

| Model                | Weights     | KV cache (fp8)               | Headroom     |
| -------------------- | ----------- | ---------------------------- | ------------ |
| qwen4-35b-a3b (TP=2) | ~28 GiB/GPU | ~1.7 GiB/GPU (3.4 GiB total) | ~0.3–0.9 GiB |
| 35B-A3B (256K)       | ~23.4 GiB   | ~4.8 GiB                     | ~3.8 GiB     |
| 27B (190K)           | ~18.2 GiB   | ~2.9 GiB                     | ~9.8 GiB     |
| embed-spread (120K)  | ~0.4 GiB    | ~0.5 GiB                     | ~31.1 GiB    |

> qwen4 row measured 2026-12-08 via `xpu-smi` (32.3/32.6 GiB on GPU0,
> 31.8/32.6 GiB on GPU1): it runs nearly VRAM-full by design
> (`--kv-cache-memory-bytes` skips profiling). The ~300–900 MiB headroom is
> enough for MTP scratch and normal prefills, but a fragmentation or
> long-prefill event could OOM — the lever then is lowering `--max-model-len`
> or the KV reservation, not adding memory.
>
> Figures for the other rows are approximate and predate the
> `--gpu-memory-utilization 0.93` tuning pass; the ratios (weights dominate,
> KV cache is small relative to weights on both hybrid GDN models) still
> hold. Query `vllm:cache_config_info` on the model's proxied `/metrics`
> endpoint for exact live `kv_cache_size_tokens` and `kv_cache_max_concurrency`.

VRAM headroom accounts for SYCL runtime (~1–2 GB) and vLLM engine overhead
(tokenizer, scheduler, KV cache manager). If the pod OOMs on model load or
pushes VRAM over 32 GB, reduce `--gpu-memory-utilization`, `--max-num-batched-tokens`, or `--max-model-len`.

### Host RAM

| Component                                               | Size       | Behavior                                                                                      |
| ------------------------------------------------------- | ---------- | --------------------------------------------------------------------------------------------- |
| Baseline (SYCL/Level-Zero runtime, vLLM engine)         | ~2–4 GiB   | Allocated at load, stays flat                                                                 |
| PyTorch staging buffers                                 | 0 → ~8 GiB | climbs with session load, plateaus                                                            |
| KV offload buffer (pinned host RAM, hidden models only) | ~4–8 GiB   | 35b-gpu1: 4 GiB, 27b-gpu0: 8 GiB (one instance only under current matrix)                     |
| Freed on unload                                         | yes        | When the child process is killed (model swap), all anonymous memory is returned to the cgroup |

Measured 2026-12-08 for qwen4-35b-a3b (TP=2) idle: pod cgroup 31 GiB =
**14.2 GiB anon** (2× `VLLM::Worker_TP` 4.6 GiB each, EngineCore 1.8 GiB,
vLLM frontend 1.8 GiB, llama-server 0.85 GiB, llama-swap 0.2 GiB) +
**16.6 GiB file cache** (reclaimable page cache from reading the 56 GiB
checkpoint) + 0.13 GiB slab. The anon figure matches process RSS exactly —
no hidden SYCL/driver host allocation, and the engram table
(`cpu_offload=True` in config) is not resident in host RAM.

> **Reading node memory:** the OCP console shows `MemTotal − MemAvailable`
> (58 GiB on gpu-1 at the time of measurement), while `kubectl top node`
> shows the working set (21.7 GiB). The gap is mostly reclaimable page cache;
> real headroom is `MemAvailable` (~20 GiB), not the console figure.

### Summary

- VRAM: static ~22–24 GiB per GPU for chat models at load. No spillover.
- Host anonymous: bounded by usage high-water mark; freed on model unload.
  - KV offload buffer (pinned host RAM, 27b-gpu0/35b-gpu1 only): 27B: 8 GiB,
    35B: 4 GiB per instance, retained while running. Under the current matrix
    only one of these hidden models is resident at a time → ~8 GiB (27B) or
    ~4 GiB (35B) pinned (12 GiB upper bound on the ~76 GiB gpu-1 node).

## PCIe topology and bandwidth (gpu-1)

Measured 2026-12-14. Each Arc Pro B70 carries its own onboard Intel PCIe
switch (8086:e2ff upstream / e2f0 downstream) and hangs off its own CPU root
port — the Ryzen's 16 CPU lanes are bifurcated x8/x8. Both cards negotiate
the **same Gen4 x8 link**:

| GPU | PCI path                              | Card / render      | Upstream root port  | Negotiated link                          | Measured H2D / D2H |
| --- | ------------------------------------- | ------------------ | ------------------- | ---------------------------------------- | ------------------ |
| 0   | `0000:0c:00.0` (via switch `0a:00.0`) | card0 / renderD128 | `00:03.1` (AMD GPP) | Gen4 x8 — 16 GT/s, 126 Gb/s ≈ 15.75 GB/s | 13.8 / 13.2 GB/s   |
| 1   | `0000:10:00.0` (via switch `0e:00.0`) | card1 / renderD129 | `00:03.2` (AMD GPP) | Gen4 x8 — 16 GT/s, 126 Gb/s ≈ 15.75 GB/s | 13.9 / 13.7 GB/s   |

Method: 10× 64 MiB pinned fp16 `copy_` via torch inside the llama-swap pod
(`xpu:0` / `xpu:1`), cross-checked against the kernel's dmesg bandwidth
lines:

```text
pci 0000:0a:00.0: 126.024 Gb/s available PCIe bandwidth, limited by 16.0 GT/s PCIe x8 link at 0000:00:03.1 (capable of 504.112 Gb/s with 32.0 GT/s PCIe x16 link)
pci 0000:0e:00.0: 126.024 Gb/s available PCIe bandwidth, limited by 16.0 GT/s PCIe x8 link at 0000:00:03.2 (capable of 504.112 Gb/s with 32.0 GT/s PCIe x16 link)
```

The measured ~13.8 GB/s is ~88% of the theoretical per-direction Gen4-x8
figure (15.75 GB/s). The "capable of 504 Gb/s / Gen5 x16" numbers are the
card-side switch's own capability — the bound is the CPU root port (Matisse
GPP is Gen4-max, x8 per port).

> **Do not trust `lspci`/sysfs link state on this box through the switch.**
> The GPUs and switch downstream ports report `2.5 GT/s x1` even in their
> _capability_ registers (confirmed via raw `setpci` reads) — impossible for
> these cards. Use the dmesg bandwidth lines and real copy benchmarks
> instead.

**Impact on TP=2:** all-reduces cross host memory (no P2P; hence
`CCL_TOPO_P2P_ACCESS=0`) and are bound by the PCIe link. At the current config
this is _not_ the bottleneck: decode moves ~320 KB/token (hidden 2048 × 40
layers × 2 all-reduces × 2 B) ≈ 0.02 ms of link time against ~100 ms of
compute; a 4096-token prefill chunk moves ~1.3 GB ≈ 0.08 s of link time at
15.75 GB/s. It would matter if `--max-num-batched-tokens` grew well past 4096
or under sustained heavy batching.

### Link utilization (2026-12-15)

How much of the 15.75 GB/s per-direction capacity the LLM workload actually
consumes, measured two independent ways while `qwen4-35b-a3b` (TP=2 + MTP)
served live traffic:

| Phase                            | PCIe traffic per GPU (per direction)               | Link use             |
| -------------------------------- | -------------------------------------------------- | -------------------- |
| Solo decode (steady state)       | ~14–15 MB/s sustained; per-step bursts ≤ ~260 MB/s | ~0.1% (burst ~1.6%)  |
| Prefill (~20k-token prompt)      | ~0.8–1.3 GB/s avg; ~1.7 GB/s peak                  | ~5–8% avg, ~11% peak |
| Saturating `copy_` (calibration) | 14.4 GB/s                                          | ~91% of theoretical  |

**Method 1 — device counters:** `xpu-smi stats -d <0|1> -j` exposes
`pcie.read_kbps`/`pcie.write_kbps` (H2D lands in read, D2H in write; device
index matches the torch `xpu:N` index). The counters read ~1.9× the payload
rate — calibrated against the torch `copy_` benchmark (27.15M kbps ↔
14.4 GB/s measured). Decode's ~14 MB/s matches the all-reduce estimate
(320 KB/token × ~44 MTP steps/s at ~2.4 acceptance); prefill peaks agree
with method 2.

**Method 2 — contention:** a saturating H2D copy on one GPU while the engine
prefills drops 14.4 → 12.7 GB/s — the prefill all-reduce steals ~1.7 GB/s,
matching the counter peak. The same copy during steady decode holds
14.1 GB/s: decode barely touches the link.

**Takeaway:** decode is compute/latency-bound — the link sits ~99% idle —
and prefill is the only meaningful PCIe consumer, peaking at ~11% of
capacity. Nothing in the current workload comes close to saturating the
links; they carry ~89% headroom even at prefill peaks.

## CPU KV Offloading (27b-gpu0/35b-gpu1)

The `27b-gpu0` and `35b-gpu1` models (hidden, `unlisted: true`) are configured
with **CPU KV cache offloading** to safely cache inactive/evicted multi-turn
contexts into pinned host RAM while maintaining full-speed VRAM execution for
active decode tokens.

- `--kv-cache-memory-bytes`: renames `--kv-cache-memory` (v0.32.0). Caps the
  GPU KV pool to skip startup profiling.
- `--mamba-cache-mode align`: snapshots GDN recurrent state at block boundaries
  — required for 1,600-token hash grouping under MTP k=3. vLLM v0.32.0 already
  switches to `align` by itself when prefix caching is enabled (startup log:
  `Mamba cache mode is set to 'align' ... by default`), so the explicit flag on
  the hidden models is redundant but harmless.
- `--no-disable-hybrid-kv-cache-manager`: startup-fail guard. v0.32.0's
  `OffloadingConnector` subclasses `SupportsHMA` so HMA stays on by default,
  but a future vLLM that drops HMA support for the offload connector will hard-
  error instead of silently degrading the GDN models.
- `--kv-offloading-backend native --kv-offloading-size 4` (35b-gpu1): 4 GiB
  pinned host RAM per instance.
- `--kv-offloading-backend native --kv-offloading-size 8` (27b-gpu0): 8 GiB
  pinned host RAM per instance (12 GiB upper bound on the ~76 GiB gpu-1 node
  if both are requested concurrently).

The production chat pair (`35b-gpu0`/`27b-gpu1`) does **not** have CPU
offloading yet; offloading is only on the hidden models as requested.

## GPU Backend: SYCL (not Vulkan)

llama-swap uses Intel's SYCL/Level Zero backend for both llama.cpp
(embedding models) and vLLM (chat models). Device targeting differs by
engine:

- **llama.cpp (`embed-spread`)**: `ONEAPI_DEVICE_SELECTOR=level_zero:0,1`
  — llama.cpp honors this var directly to pick/limit visible devices.
- **vLLM (`35b-*` / `27b-*`)**: `ZE_AFFINITY_MASK=0` or `=1` only.
  `ONEAPI_DEVICE_SELECTOR` is **not** set for vLLM models — verified it has
  no effect on `torch.xpu.device_count()` or device selection at all.
  vLLM's `XPUPlatform.device_control_env_var` is `ZE_AFFINITY_MASK`; vLLM
  re-translates logical↔physical device IDs through this var itself
  (`vllm/platforms/interface.py`), so it's the only lever that actually
  works, and the only one vLLM expects to own.

Chat models run on vLLM XPU (`VLLM_TARGET_DEVICE=xpu`) — the same SYCL/Level
Zero path via PyTorch/XPU. No Mesa/Vulkan userspace is needed.

### Image tag

The custom image tag is managed by Renovate and referenced in
`deployment.yaml`. The tag encodes the llama-swap version, the vLLM XPU base
image build, and a short commit SHA of the containerfile/patches. The PaC build
(Tekton) pushes on PR merge.

### Preload times

vLLM cold starts include: SYCL context init (~15 s), model weight loading
(~60–90 s), and engine warm-up (~30–60 s). Total: ~120–180 s. Embedding
models (llama.cpp) load in ~45–90 s.

Confirm the SYCL backend from inside the pod:

```bash
export KUBECONFIG=$HOME/.kube/okd
oc -n llm exec deploy/llama-swap -- /app/llama-server --help 2>&1 | grep -iE "sycl|level.zero|ze"
# or, from a debug pod with gpu.intel.com/xe request:
xpu-smi stats -d 0
clinfo | grep -i "Device Name"
```

## Scaling

The `matrix:` section is **active**: `dual_35b0-27b1-spread`
(`35b-gpu0`, `27b-gpu1`, `embed-spread`) is preloaded via
`hooks.on_startup.preload` and stays resident together. The `flash_next`
set (`flash-next` + `embed-spread`) exists but is commented out with the
disabled flash-next profile: requesting `flash-next` would evict the
35B/27B chat models but keep `embed-spread`, and requesting a chat model
would evict `flash-next`. Requests for a model in no set evict everything (the
matrix solver treats a model in no set as able to run only alone).

`flash-next` (Qwen3.8 Flash-Next, llama.cpp GGUF) is currently **disabled**
(commented out in `llama-swap.yaml` and the LiteLLM model list). When enabled it
loads on demand (~5 min) and is meant for hard agentic jobs where quality matters
more than speed. Measured: ~190 tok/s prefill, ~10.6 tok/s decode (35B/27B decode at
~40-70 tok/s). It uses `--fit on --fit-target 3072` for layer placement (the model does
not fit in VRAM, so `--fit` moves some experts to the CPU), MTP speculative decoding (`-md` Q8_0 head,
`--spec-type draft-mtp`), and a 262144-token `--kv-unified` pool shared by 2 slots
with no per-slot cap (one session can use the full 262144). See
[notes/qwen3.8-flash-next.md](../../../../notes/qwen3.8-flash-next.md).

- **Hidden models** (`35b-gpu1`, `27b-gpu0`): `unlisted: true`, in no set.
  Requesting one by name evicts everything, so LiteLLM must not route to them.
- **27B and 35B models**: `ttl: 0`, no sleep mode and no `cmdStop`; an
  eviction stops the process (27B sleep mode is disabled for now).
- **1 embedding model** (`embed-spread`): loaded at boot, shared across both
  GPUs via `--split-mode layer --tensor-split 1,1`.

For higher throughput, uncommenting more `matrix.vars` and `matrix.sets` in
`llama-swap.yaml` (and the matching LiteLLM deployments) would enable:

- **Dual** (`dual_35b`, `dual_27b`): one model per GPU, same family, both
  GPUs always required. Provides redundancy and doubles throughput for
  concurrent requests.
- **Mixed dual** (`dual_35b0-27b1`, `dual_27b0-35b1`): 35B on one GPU + 27B
  on the other, for maximum flexibility without full-model loading.
- **Embed spread** (`dual_35b-spread`, `dual_27b-spread`,
  `dual_35b0-27b1-spread`, `dual_27b0-35b1-spread`): chat models on both
  GPUs + embedding model spread across both GPUs (~2 GB total). Embed runs
  alongside chat.
- **Embed spread standalone** (`embed_spread`): embed-only mode when no chat
  is needed.
- **Multiple llama-swap replicas** with a LoadBalancer: add replicas in
  `overlays/okd/llama-swap.yaml` and expose via a LoadBalancer service.
  llama-swap's config matrix handles the shared hardware — no external
  orchestrator needed for GPU-aware scheduling.
- **Horizontal Pod Autoscaler** (HPA): not yet configured. With
  `--max-num-seqs 4` per chat model, the current setup handles concurrent
  requests well. Add HPA once load patterns are measured.

`hooks.on_startup.preload` is **active** in `llama-swap.yaml` — the 3 model
types (35B MoE, 27B dense, 0.6B embedding) load at boot and stay resident
via `ttl: 0`. With only one active set, on-demand selection is limited to
requests that fall inside it.

## Metrics

llama-swap exposes **proxy-level** Prometheus metrics on `/metrics` (port 8080).
For chat models (vLLM), token-throughput metrics come from the vLLM
`/metrics` endpoint on the child process's own ephemeral upstream port
(assigned per-model by llama-swap, not fixed). Embedding models (llama.cpp)
still expose `llamacpp:*` metrics via the metrics-exporter sidecar on port 9100.

### Proxy metrics

| Metric                          | Type    | Description                                              |
| ------------------------------- | ------- | -------------------------------------------------------- |
| `llamaswap_cpu_util_percent`    | Gauge   | CPU utilization per core (0–100)                         |
| `llamaswap_memory_used_bytes`   | Gauge   | Used system memory (bytes)                               |
| `llamaswap_memory_total_bytes`  | Gauge   | Total system memory (bytes)                              |
| `llamaswap_load_average`        | Gauge   | Load average (labels: 1m, 5m, 15m)                       |
| `llamaswap_network_bytes_total` | Counter | Network bytes transferred (labels: interface, direction) |

### Embedding model metrics (llama.cpp, via metrics-exporter sidecar)

The metrics-exporter sidecar discovers active embedding models by polling
`GET /running` on the llama-swap API every 10s, scrapes each llama-server
child's `/metrics` endpoint, and re-exposes aggregated series on port 9100:

| Metric                            | Type    | Description                      |
| --------------------------------- | ------- | -------------------------------- |
| `llamacpp:prompt_tokens_total`    | Counter | Prompt tokens processed          |
| `llamacpp:tokens_predicted_total` | Counter | Generation tokens processed      |
| `llamacpp:n_tokens_max`           | Counter | High-watermark context size seen |
| `llamacpp:requests_processing`    | Gauge   | Requests currently processing    |
| `llamacpp:requests_deferred`      | Gauge   | Requests deferred (queued)       |

Chat model metrics (vLLM) are exposed on the child process's own ephemeral
port and can be scraped via the llama-swap proxy:
`GET http://127.0.0.1:8080/upstream/<model-id>/metrics` — vLLM's `/metrics`
endpoint is proxied through llama-swap when the model is loaded. Includes
`vllm:cache_config_info` (KV cache size, `kv_cache_max_concurrency`,
`gpu_memory_utilization`) and `vllm:num_requests_waiting_by_reason`
(`capacity` = waiting for a free `max-num-seqs` slot, `deferred` = blocked
by other transient constraints).

## LMCache MP Fallback (contingency)

If the native `OffloadingConnector` backend triggers group block-split runtime
assertions at startup, switch to the LMCache `LMCacheMPConnector` with a shared
`--separate-object-groups` RPC server as a contingency:

1. Change `--kv-offloading-backend native` → `--kv-offloading-backend lmcache`
2. Start the LMCache MP connector server with `--separate-object-groups`
3. The `lmcache` backend does not propagate `--kv-offloading-size` — capacity
   is managed by the standalone LMCache server process (default
   `tcp://localhost:5555`)
4. Remove `--no-disable-hybrid-kv-cache-manager` if needed (LMCache connector
   may or may not support HMA depending on the connector version)

This requires a separate LMCache server deployment and is a one-line flag change
from the native configuration when the native assertions appear.

## Community References and Tuning Checks

Other people run vLLM and llama.cpp on Arc Pro B70 cards. This section records
what each public repo is useful for, which of their claims were tested here, and
what was measured. Most of their headline numbers use tensor parallelism across
2-4 cards with different quantizations and patched images, so they are not
drop-in comparisons for this one-model-per-GPU (TP1) GPTQ setup.

### Community repositories

| Repository                                                                                                        | Useful for                                                                                                                               | Fit here                                                                                                 |
| ----------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------- |
| [SergiioB/intel-arc-pro-b70-inference-cookbook](https://github.com/SergiioB/intel-arc-pro-b70-inference-cookbook) | Source of the image patches (`containers/llama-swap/patches/`), Qwen 35B/27B recipes, image and patch matrix, known issues. Very active. | High. The image's patch set comes from here.                                                             |
| [steveseguin/b70-optimization-lab](https://github.com/steveseguin/b70-optimization-lab)                           | Strict benchmarking and validation method, XPU graph and inductor settings, draft-only INT4 `lm_head` idea. Unlicense.                   | Medium. Headline results are TP2/TP4 with AutoRound or FP8 on 16-bit KV and its own patched images.      |
| [chriswagner-ai/intel-arc-b70-vllm-multi-gpu](https://github.com/chriswagner-ai/intel-arc-b70-vllm-multi-gpu)     | Bare-metal debugging tables (xe `force_probe`, Level Zero errors), BIOS notes, quant-format matrix. MIT.                                 | Low. Targets vLLM 0.20.2, so its "GPTQ does not load" verdict is outdated. Use for troubleshooting only. |

### Community claims checked against this cluster

Checked on 2026-10-21 against the running `27b-gpu1` and `35b-gpu0`
(GPTQ-Int4, fp8 KV, MTP 3, prefix caching on), image
`v265-intel-b11749-647a77d4`.

| Claim                                                                                                  | Source      | Result here                                                                                                                                                                                                                                         |
| ------------------------------------------------------------------------------------------------------ | ----------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Qwen3.8 27B W4A16/GPTQ gives a wrong answer (`30` instead of `14`) for `sum(i*i for i in range(4))`    | Cookbook    | Reproduced with thinking off, temp 0: `27b-gpu1` returns `30` 3 of 3 times. The 35B also returns `30` 3 of 3, so it is not specific to the 27B. With thinking on, both answer `14`. 17\*23 and "capital of Australia" are correct on both.          |
| Qwen3.8 27B W4A16 with `--enable-prefix-caching` degenerates into token salad on shared-prefix prompts | Cookbook    | Not reproduced. A 3.8K-token shared prefix sent 4 times to each model gave coherent output (identical repeats on the 35B; one wording difference on the 27B). vLLM reports ~60% (35B) and ~57% (27B) of prompt tokens served from the prefix cache. |
| 262K context kills the 35B EngineCore on vLLM GPTQ                                                     | Cookbook    | Not applicable. The 35B runs at `--max-model-len 262144` here.                                                                                                                                                                                      |
| XPU graph plus MTP corrupts output                                                                     | b70 lab     | Not seen. Graph and MTP are both on here, and output was coherent in every check above. That report was on an AutoRound TP1 nightly.                                                                                                                |
| MTP2 beats MTP3/MTP4 on the 35B                                                                        | Cookbook    | Not supported here. See the A/B below.                                                                                                                                                                                                              |
| GPTQ does not load on XPU; int4 needs `--enforce-eager`                                                | chriswagner | Not applicable. Reported on vLLM 0.20.2; GPTQ runs here on v0.32.0 with graphs.                                                                                                                                                                     |

The "30" result is a quantization weakness for non-thinking arithmetic, not a
serving bug. Use thinking mode for anything where exact arithmetic or code
tracing matters.

### MTP depth A/B (2026-10-21)

Method: 5 fixed prompts (code, explanation, refactor, JSON, prose), 512 max
tokens, temperature 0, thinking off, streamed, each run twice (10 requests per
model), plus one pass with 2 concurrent requests. Decode speed is the median
tokens per second after the first token. Acceptance comes from the deltas of
vLLM's `spec_decode_num_*` Prometheus counters over the run. Both chat models
were changed in the same run by editing the mounted ConfigMap, which made
llama-swap hot-reload (all three models restarted, about 6 minutes to ready).
The original ConfigMap was restored afterwards.

| Model      | MTP | Median decode (tok/s) | 2-concurrent aggregate (tok/s) | Accept rate | Tokens per step | Accept per draft position |
| ---------- | --- | --------------------- | ------------------------------ | ----------- | --------------- | ------------------------- |
| `27b-gpu1` | 3   | 62.9                  | 113.8                          | 0.656       | 2.97            | 0.83 / 0.64 / 0.50        |
| `27b-gpu1` | 2   | 60.7 (-3.5%)          | 117.9 (+3.6%)                  | 0.778       | 2.56            | 0.87 / 0.69               |
| `35b-gpu0` | 3   | 175.3                 | 256.5                          | 0.655       | 2.97            | 0.83 / 0.65 / 0.49        |
| `35b-gpu0` | 4   | 167.8 (-4.3%)         | 252.1 (-1.7%)                  | 0.550       | 3.20            | 0.81 / 0.61 / 0.44 / 0.34 |

Decision rule: keep a change only if median decode improves by at least 5%
without hurting the concurrent run. Neither did, so **both models stay at MTP
3**.

- 27B at MTP 2: the extra acceptance per draft does not make up for one less
  drafted token per step. Single-stream is slightly slower, and the concurrent
  gain (+3.6%) is within run-to-run noise (one 27B request in the MTP 2 run
  dropped to 42 tok/s).
- 35B at MTP 4: the fourth draft is accepted only 34% of the time and yields
  +0.23 tokens per step, which does not cover its verify cost, so decode is
  slower. This confirms the earlier Known Gap #1 finding on the current image.
- Output speed varies much more with the prompt than with MTP depth: prose
  (story) is the slowest on both models (about 45-49 tok/s on 27B, 102-128 on
  35B) and code refactoring is the fastest.

### INT4 draft head A/B (2026-10-21)

The cookbook's `patch_draft_lmhead_int4.py` and `patch_draft_mtp_int4.py` are
vendored in `containers/llama-swap/patches/` and applied at image build. Each
only acts when its env var is set per model in `llama-swap.yaml`, and each
fails closed under TP>1 (this setup is TP1). Only the draft's copy of the
weights is quantized (INT4 g128 symmetric, via the existing
`int4_gemm_w4a16` op). The target model is untouched and still verifies every
draft token, so output stays the target's.

Why it helps: at batch size 1 decode is memory-bandwidth bound, and every
MTP step runs the draft's 248K-row `lm_head` three times. On the 27B that is
about 7.6 GB of reads per step in fp16, versus about 2 GB in INT4.

Same benchmark as above (5 prompts x 2 runs, 512 tokens, temperature 0,
thinking off), median decode tok/s, MTP 3:

| Model | Config                     | Decode tok/s | vs baseline | Acceptance per draft position |
| ----- | -------------------------- | ------------ | ----------- | ----------------------------- |
| 27B   | baseline                   | 62.9         |             | 0.83 / 0.64 / 0.50            |
| 27B   | INT4 `lm_head`             | 78.9         | +25%        | 0.83 / 0.63 / 0.49            |
| 27B   | INT4 `lm_head` + MTP layer | 84.7         | +35%        | 0.84 / 0.63 / 0.48            |
| 35B   | baseline                   | 175.3        |             | 0.83 / 0.65 / 0.49            |
| 35B   | INT4 `lm_head`             | 217.6        | +24%        | 0.83 / 0.63 / 0.48            |

Two concurrent requests on the 27B went from 113.8 to 155.8 tok/s in total.
Acceptance moved by at most 0.02 at any position (the patch authors' limit is
0.03). Spot checks on both models gave correct answers (capital, `is_prime`,
and `sum(i*i for i in range(4))` with thinking on gives 14). The
non-thinking `30` answer to that last prompt is the quantization weakness
noted earlier and is unchanged. KV pool sizes did not change (27B 176,504
tokens, 35B 331,535).

Config: `B70_DRAFT_LMHEAD_INT4=1` on every vLLM model; `B70_DRAFT_MTP_INT4=1`
(with the dedicated `VLLM_CACHE_ROOT`) on both 27B models. Only `35b-gpu0` and
`27b-gpu1` were benchmarked; the hidden `35b-gpu1` and `27b-gpu0` mirror them
and have not been run.

> **Compile cache gotcha.** `B70_DRAFT_MTP_INT4` empties the draft's BF16
> linear weights at load time, but vLLM's `torch.compile` cache key does not
> include `B70_*` env vars. A draft graph cached before the flag was set is
> loaded as-is and the engine then dies during memory profiling with
> `assert_size_stride(... (5120, 10240) ...) wrong number of dimensions` in
> `Qwen3_5MTP.forward`. `27b-gpu1` therefore sets
> `VLLM_CACHE_ROOT=/var/lib/vllm-cache/mtp-int4` (a subdirectory of the same
> PVC) so it never shares compiled graphs with a run that has the flag off.
> The first start with a fresh cache recompiles and is slower. Remove the
> flag and the cache root together, never just one. The `lm_head` flag does not
> have this problem, because it only changes `compute_logits`, which is
> outside the compiled graph.

Not tried on the 35B: `B70_DRAFT_MTP_INT4`. Skipped on purpose, not
tested. The 35B's draft MLP is a sparse MoE block, which has no dense
`gate_up_proj` / `down_proj`, so the patch (see its layer list) would only
convert `fc`, `qkv_proj` and `o_proj`. From the config shapes that is roughly
70 MB of BF16 per draft pass, so INT4 saves about 50 MB per pass. This is a
back-of-envelope estimate, not a measurement: expect a low single-digit
percent gain at best, for one more restart and compile-cache split. The
experts would stay BF16. Revisit only if the patch is extended to the MoE
experts.

### 27B `--max-num-seqs` 3 vs 4 (2026-10-21)

Measured on `27b-gpu1` with the INT4 draft head live (N concurrent streams,
512 tokens each, temperature 0, two reps, aggregate tok/s):

| Concurrent requests | `--max-num-seqs 3` | `--max-num-seqs 4` |
| ------------------- | ------------------ | ------------------ |
| 1                   | 88-90              | 79-90              |
| 2                   | 138-150            | 143-144            |
| 3                   | 196-201            | 180-202            |
| 4                   | 162-163            | **235-247**        |
| 5                   | 160-180            | 162-167            |

With 3 slots the 4th request queues until a slot frees (TTFT about 7 s).
With 4 slots all four decode together at 63-77 tok/s each. At 5 requests the
5th still queues either way. Cudagraph capture sizes gained a `16` entry
(`1 2 4 8 12 16`); with 4 seqs and MTP 3 a full batch is 16 tokens, so size 12
no longer covers it. Graph capture took 0.11 GiB, KV pool size is unchanged
(176,504 tokens), no preemptions, and GPU 1 stayed around 30.5 GiB of 32.
Benchmarked on `27b-gpu1` only; the hidden `27b-gpu0` mirrors it
(unbenchmarked, and with CPU KV offloading on).

### Not yet tried

- **`UR_L0_ENABLE_RELAXED_ALLOCATION_LIMITS=1`** (chriswagner) lifts the 4 GB
  single-allocation limit. The current KV pools (4.2-6.9 GB) already allocate,
  so this is only a fallback if a larger pool fails.
- **EXL3 route for the 27B** (cookbook, `0xsero/exl3xpu`). A different engine
  with native MTP 3 and 262K context; a large change, so treat it as a future
  evaluation rather than a tweak.

## References

- [vLLM](https://github.com/vllm-project/vllm)
- [llama-swap](https://github.com/llama-swap/llama-swap)
- [Intel Arc B70 Inference Cookbook](https://github.com/SergiioB/intel-arc-pro-b70-inference-cookbook)
- [Intel Level Zero](https://github.com/oneapi-src/level-zero)
- [B70 Optimization Lab](https://github.com/steveseguin/b70-optimization-lab)
- [Intel Arc B70 vLLM multi-GPU](https://github.com/chriswagner-ai/intel-arc-b70-vllm-multi-gpu)
- [75 t/s on a single B70 (Reddit)](https://www.reddit.com/r/IntelArc/comments/1u3l4zx/qwen3635ba3b_at_75_tokens_per_second_on_a_single/)
- [Puget Systems — Multi-GPU B70 inference](https://www.pugetsystems.com/labs/articles/intel-arc-pro-b70-multi-gpu-ai-inference-performance/) — vLLM XPU TP=4 baseline (no MTP), cited in [SaaS Comparison](#saas-comparison)
