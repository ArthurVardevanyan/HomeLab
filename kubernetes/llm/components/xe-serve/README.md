# xe-serve

Native C++20 / Level-Zero inference engine
([SergiioB/xe-serve](https://github.com/SergiioB/xe-serve)) serving the
**XeBit4 GPTQ-G16 export** of `Qwen4-35B-A3B` on both Arc Pro B70s of
`gpu-1`. Since 2026-12-22 it is the primary chat backend: LiteLLM routes
`qwen4-35b-a3b` (and `-agentic`) straight to `xe-serve-svc:8080`, bypassing
llama-swap, which keeps only `embed-spread` (preloaded) plus the on-demand
`35b-gpu0` / `27b-gpu1` profiles.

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

## Sizing

| Knob                 | Value                 | Why                                                                                                                                                                                                                                              |
| -------------------- | --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `--tp 2`             | required              | ~28 GiB weights do not fit one 30.3 GiB-usable card                                                                                                                                                                                              |
| `--max-seq 131072`   | KV pool 12.7/10.6 GiB | fleet prompts p50 48K; **p90 155K exceeds the window** — requests over 131,072 tokens are rejected by the engine (vLLM served 224K). Watch for 400s from LiteLLM; raise only if KV math changes (`--kv-dtype int8-shared` is the fallback lever) |
| `--mtp-k 1`          | 86% acceptance        | measured better than k=3 in this engine                                                                                                                                                                                                          |
| `--max-concurrent 8` | recipe default        | bench scaled to c8 without saturation                                                                                                                                                                                                            |
| GPU units            | 2 of 8                | llama-swap 2 + xe-serve 2 + media-ingest 4                                                                                                                                                                                                       |

The kernel pack ships inside the image: no egress needed under the
namespace deny-all policy.

## Rollout / rollback

**GPU-unit lottery.** `gpu.intel.com/xe` is a flat 8-unit pool (4 units per
card) and the kubelet hands units out without card affinity. Both this
engine (TP=2) and llama-swap (embed-spread + per-GPU profiles) need at
least one unit on _each_ card. After the first sync check `kubectl -n llm
get pod -l app=xe-serve`; on CrashLoopBackOff with weight/OOM messages the
two units landed on one card — `kubectl delete pod` to re-roll, or restart
llama-swap first so it grabs the better spread and xe-serve takes the rest.

**Health/readiness**: `/health` (200) and `/v1/models`; there is no
`/ready`. The image warns "running as root" — accepted via checkov skips
upstream of the SCC; the pod uses the namespace `anyuid` SCC like the debug
workloads did.

**Rollback** is the inverse of the three traffic changes, one commit back:
LiteLLM `api_base` → `llama-swap-svc`, llama-swap config regains the
`qwen4-35b-a3b` profile + preload + matrix set + 4 GPU units, xe-serve
component removed from the overlay. Because the whole cutover is one commit,
`argocd rollback` on the `llm` app restores serving on vLLM; scale xe-serve
to 0 first (`kubectl -n llm scale deploy xe-serve --replicas=0`) so the GPU
units are free for llama-swap's 4-unit request.

## Metrics

Prometheus scrapes `/metrics` (ServiceMonitor, port `metrics`) →
`xe_serve_*` series: `generation/prompt/prefill/decode` token counters,
`spec_accepted/drafted_tokens_total` (acceptance = accepted/drafted),
`prefill/decode_seconds_total`, `num_requests_running/waiting`,
`queue_wait_seconds` histograms, prefix-cache stats, `kv_pool_exhausted_total`.
The Grafana llama-swap dashboard's `vllm:*` panels do **not** cover this
engine (no `vllm:` equivalents for TTFT/ITL histograms or KV-percentage);
per-model token accounting still flows through the LiteLLM ServiceMonitor.
Dashboard port is tracked separately.
