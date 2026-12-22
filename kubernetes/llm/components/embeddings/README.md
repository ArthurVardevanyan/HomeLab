# embeddings

Dedicated llama.cpp embedding server for `qwen3-embedding-0.6b` (Q8_0 GGUF),
serving the OpenAI-compatible `/v1/embeddings` API on :8080. Split out of
llama-swap's `embed-spread` profile on 2026-12-22: embeddings no longer
compete with chat models for GPU slots or get evicted by the matrix, and they
get an independent lifecycle and their own (single) GPU unit.

## Table of Contents

- [embeddings](#embeddings)
  - [Table of Contents](#table-of-contents)
  - [Image and runtime](#image-and-runtime)
  - [Flags](#flags)
  - [Resources and GPU budget](#resources-and-gpu-budget)
  - [LiteLLM wiring](#litellm-wiring)
  - [Networking and metrics](#networking-and-metrics)

## Image and runtime

Same image as llama-swap
(`registry.arthurvardevanyan.com/homelab/llama-swap`): it ships
`/app/llama-server` plus the hermetic `/app/rt` oneAPI runtime behind
`/app/llama-device-wrapper.sh`. The wrapper is mandatory — plain
`/app/llama-server` binds vLLM's SYCL 9 OpenMP stack (the image's
`LD_LIBRARY_PATH` puts `/opt/venv/lib` ahead of oneAPI) and fails; the full
writeup lives in the old `embed-spread` profile's comment block in
[`../llama-swap/llama-swap.yaml`](../llama-swap/llama-swap.yaml) and
`containers/llama-swap/containerfile`.

## Flags

Carried over from the old `embed-spread` profile, with these changes:

- `--split-mode layer` / `--tensor-split 1,1` dropped — the pod gets **one**
  GPU unit (single device), not the layer-split pair.
- `--host 0.0.0.0` (was 127.0.0.1) so LiteLLM can reach it through the
  Service; fixed `--port 8080` (was `${PORT}`), exposed by `embeddings-svc`.
- `--flash-attn on` — matches `cmd_base_llama`'s proven setting on this node
  (the old profile left it at default).
- `--alias qwen3-embedding-0.6b` — pins the API model name to what LiteLLM
  sends (`openai/qwen3-embedding-0.6b`).

Unchanged: `-ngl 99`, `--ctx-size 81920`, `--cache-type-k/v q8_0`,
`--embedding`, `--parallel 20`, `--kv-unified`, `--metrics`, `-t/--threads 8`.
The model loads from the shared `llm-models` PVC
(`/data/models/Qwen3-Embedding-0.6B-Q8_0.gguf`).

## Resources and GPU budget

Requests 1 cpu / 2Gi / 1 `gpu.intel.com/xe` unit; limits 2 cpu / 4Gi / 1 unit
(0.6B Q8_0 weights are ~1–2 GB; the 81920 ctx KV pool adds a few hundred MB).
GPU-unit budget on gpu-1 (16 total, sharedDevNum 8 per card): **xe-serve 9 +
llama-swap 2 + media-ingest 4 + embeddings 1**. `ONEAPI_DEVICE_SELECTOR` is
intentionally unset — the image default (`level_zero:*`) resolves to whatever
the device plugin makes visible, which with 1 allocated unit is the allocated
card alone.

## LiteLLM wiring

[`../litellm/litellm.yaml`](../litellm/litellm.yaml) routes
`qwen3-embedding-0.6b` to `openai/qwen3-embedding-0.6b` with
`api_base: http://embeddings-svc.llm.svc.cluster.local:8080/v1`. RAG
embeddings for Open WebUI and the other consumers flow through LiteLLM as
before — only the backend moved.

## Networking and metrics

Ingress is LiteLLM-only (`allow-embeddings-ingress`; the matching egress half
lives in `../litellm/network-policy.yaml`). Prometheus scraping is covered by
the namespace-level `allow-prometheus-monitoring` / `allow-openshift-monitoring`
policies (port 8080). llama-server's native `/metrics` (`--metrics`) serves
`llamacpp:*` series on the same port; the ServiceMonitor mirrors llama-swap's
relabelings. The pod satisfies `restricted-v2` (runAsNonRoot, no privilege
escalation, drop ALL capabilities).
