# LiteLLM (API Gateway)

LiteLLM acts as the API gateway between Open WebUI and llama-swap, providing
routing with GPU affinity via a custom `llama_swap_affinity` plugin.

## Table of Contents

- [LiteLLM (API Gateway)](#litellm-api-gateway)
  - [Table of Contents](#table-of-contents)
  - [Architecture](#architecture)
  - [Configuration](#configuration)
    - [`litellm.yaml`](#litellmyaml)
    - [Public model aliases](#public-model-aliases)
    - [API keys, teams, and model allowlists](#api-keys-teams-and-model-allowlists)
    - [Pricing model](#pricing-model)
      - [Re-derivation (2026-12-22, xe-serve cutover)](#re-derivation-2026-12-22-xe-serve-cutover)
      - [Recomputing costs](#recomputing-costs)
    - [Router settings](#router-settings)
    - [Response \& cache](#response--cache)
    - [GPU affinity plugin](#gpu-affinity-plugin)
      - [Session recency protection](#session-recency-protection)
      - [vLLM load balancing (Option C — implemented)](#vllm-load-balancing-option-c--implemented)
      - [KV cache efficiency](#kv-cache-efficiency)
  - [Deployment](#deployment)
  - [OIDC / SSO](#oidc--sso)
    - [Admin UI login](#admin-ui-login)
  - [Metrics](#metrics)
  - [Storage](#storage)
  - [Database](#database)
  - [Embedding Model](#embedding-model)
    - [Cache and guard checks](#cache-and-guard-checks)
    - [Limitation: Open WebUI burst behavior](#limitation-open-webui-burst-behavior)
  - [References](#references)

## Architecture

```txt
Open WebUI → LiteLLM (Zitadel OIDC + cost tracking) → llama-swap → llama-server (GPU 0 or GPU 1)
```

LiteLLM acts as an **OpenAI API compatibility proxy**: Open WebUI sends standard
`/v1/chat/completions` and `/v1/embeddings` requests, LiteLLM authenticates the
caller via Zitadel OIDC, tracks token-level cost, and returns a streaming
response in OpenAI format.

Four public model aliases are exposed: three with two deployments (gpu0 and gpu1)
for load-aware routing, and one spread embedding model using both GPUs.
LiteLLM's **GPU affinity plugin (`llama_swap_affinity.py`) is currently
commented out** — with the llama-swap matrix disabled, all models remain
resident on their assigned GPUs and routing uses LiteLLM's built-in
`least-busy` strategy instead.

LiteLLM also provides **response caching** (via Dragonfly Redis-compatible
cache, 24h TTL) and **cost tracking** (per-model input/output cost per token,
stored in PostgreSQL via CNPG).

## Configuration

### `litellm.yaml`

The LiteLLM configuration (`components/litellm/litellm.yaml`) is mounted as a
ConfigMap at `/etc/litellm/litellm.yaml` (read-only). It defines two public
model aliases, each backed by two GPU deployments, along with routing, caching,
and cost-tracking settings.

### Public model aliases

The local chat surface is `qwen4-35b-a3b` (vLLM FP8, TP=2 on both GPUs) plus
the Lightspeed agentic alias; the qwen3 entries are commented out because
requesting one makes llama-swap evict qwen4 and load the old single-GPU models.

| Public alias            | Backend                           | Notes                                                                                                                 |
| ----------------------- | --------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| `qwen4-35b-a3b`         | `openai/qwen4-35b-a3b`            | Default for Open WebUI, pr-agent and opencode                                                                         |
| `qwen4-35b-a3b-agentic` | `openai/qwen4-35b-a3b`            | Lightspeed runs; `strip_agentic_params` hook                                                                          |
| `qwen3.8-flash-next`    | external endpoint (Vault)         | Not local llama-swap                                                                                                  |
| `qwen3-embedding-0.6b`  | `openai/embed-spread`             | RAG embeddings — llama-swap `embed-spread` profile, resident again as of 2026-12-22 (dedicated pod tried and dropped) |
| `kimi-k3.1-pro`         | `openai/moonshotai/kimi-k3.1-pro` | Cloudflare AI Gateway (Vault), see below                                                                              |

`kimi-k3.1-pro` replaced the Anthropic `claude-sonnet-5` / `claude-opus-5`
aliases on 2026-12-21. It calls the **Cloudflare AI Gateway** named `llm`
(unified chat-completions endpoint, OpenAI-compatible) with the account ID
and API token from Vault `homelab/llm/cloudflare` (`account_id` and
`api_key` AVP placeholders; the base URL is composed in
`litellm.yaml`). The token is Run-scoped to the gateway, so requests carry
`cf-aig-gateway-id: llm`, and `cf-aig-allowed-providers: primalabs`
hard-pins the request to the **US PrimaLabs** endpoint — if PrimaLabs
can't serve it, Cloudflare returns 400 instead of falling back to
Moonshot AI direct (China-hosted).

Costs use the pinned PrimaLabs list price ($1.80 / $9.00 per million input /
output tokens); the 5% Unified Billing credit fee is not modeled per token.
No Workers Paid plan is required: third-party models are pass-through billed,
so the fixed cost is $0 and the variable cost is only the tokens used.

**Cloudflare gateway checklist** (outside git, done once per account):

1. Create an AI Gateway named `llm` at Dash → AI → AI Gateway.
2. Under **Logging**, disable request/response logging — logging is ON by
   default and persists prompts to Cloudflare. ZDR covers the provider hop,
   not gateway logs.
3. Under **Privacy**, enable Zero Data Retention for Unified Billing requests.
4. Load credits (5% purchase fee) and mint an API token with **AI Gateway
   Run** scoped to the `llm` gateway (Individual AI Gateway Run); write the
   account ID and token to Vault at `secret/homelab/llm/cloudflare` as
   `account_id` and `api_key`.
5. Verify third-party unified billing works on the account's plan tier with a
   test request before relying on it.

Commented out: `qwen3.6-35b-a3b`, `qwen3.6-35b-a3b-agentic`, `qwen3.8-27b`
(their `unlisted: true` entries became fully commented entries on 2026-12-08 —
`unlisted` alone still allowed clients to trigger the qwen4 eviction).

All local deployments point to `http://llama-swap-svc.llm.svc.cluster.local.:8080/v1`
with `api_key: "dummy"`. Cost tracking is enabled via `SPEND_TRACKING: "true"`
and `store_prompts_in_spend_logs: true` — token usage is stored in the CNPG
PostgreSQL database.

### API keys, teams, and model allowlists

LiteLLM virtual keys each carry a **model allowlist stored in LiteLLM's
database — not in git**. Changing `model_name` in `litellm.yaml` does not
update them; clients whose key lacks the model get
`403 ... model ... is not available for this API key`.

**Keys attached to a team are checked against BOTH allowlists** — LiteLLM
intersects the key's `models` with the team's `models`, and a request is
denied (`403`, `type: team_model_access_denied`) if either layer lacks the
model. When switching models you must update **both** the key and its team;
updating only the key still 403s (this is exactly what happened on
2026-12-09, see the incident note below).

Current consumers (updated 2026-12-09):

| Consumer             | Key alias    | Secret (delivery)                                                                        | Team         | Allowed models                                                                 |
| -------------------- | ------------ | ---------------------------------------------------------------------------------------- | ------------ | ------------------------------------------------------------------------------ |
| OpenShift Lightspeed | `lightspeed` | `openshift-lightspeed/lightspeed-llm-credentials` (`apitoken`)                           | `lightspeed` | `qwen4-35b-a3b`, `qwen4-35b-a3b-agentic`                                       |
| pr-agent             | `pr-agent`   | `pr-agent/pr-agent-secret` (`openai_api_key`)                                            | `pr-agent`   | `qwen4-35b-a3b`                                                                |
| Open WebUI           | `open-webui` | `llm/open-webui-config` (`LITELLM_API_KEY`, from Vault `homelab/llm/litellm/open-webui`) | `open-webui` | `kimi-k3.1-pro`, `qwen4-35b-a3b`, `qwen3.8-flash-next`, `qwen3-embedding-0.6b` |

Open WebUI used to authenticate with the LiteLLM **master key** (it was the
gateway's largest consumer by volume); on 2026-12-09 it was migrated to the
dedicated virtual key above so a web-facing compromise can no longer expose
full gateway admin. The master key remains for runbook API calls only — since
`disable_env_credential_login` it no longer signs in to the admin UI (see
[Admin UI login](#admin-ui-login)).

To update after a model switch, run from inside the litellm pod with the
master key (`litellm-config/LITELLM_MASTER_KEY`) — update the key AND its
team:

```bash
# 1. key allowlist (+ alias) — plaintext key comes from the consumer's Secret
curl -X POST http://127.0.0.1:4000/key/update \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" -H "Content-Type: application/json" \
  -d '{"key": "<apitoken>", "key_alias": "<alias>", "models": ["qwen4-35b-a3b", "qwen4-35b-a3b-agentic"]}'

# 2. team allowlist — team_id from GET /team/list
curl -X POST http://127.0.0.1:4000/team/update \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" -H "Content-Type: application/json" \
  -d '{"team_id": "<team_id>", "models": ["qwen4-35b-a3b", "qwen4-35b-a3b-agentic"]}'

# 3. verify both layers
curl "http://127.0.0.1:4000/key/info?key=<apitoken>" -H "Authorization: Bearer $LITELLM_MASTER_KEY"
curl "http://127.0.0.1:4000/team/info?team_id=<team_id>" -H "Authorization: Bearer $LITELLM_MASTER_KEY"
```

Key values themselves never rotate during a model switch — only the DB-side
allowlists change, so consumers' Secrets stay untouched.

Incident 2026-12-08/09: pr-agent review runs failed with
`APIError: The requested model 'qwen4-35b-a3b' is not available for this API
key`. First pass (2026-12-08) updated the **key** allowlist but missed the
**team** allowlist — team `pr-agent` still listed `qwen3.6-35b-a3b`, so
requests kept failing with `team_model_access_denied` until 2026-12-09. The
runbook above now covers both layers. The two older unnamed keys that allowed
the nonexistent `qwen3-embedding-4b` have since been deleted (they remain in
`LiteLLM_DeletedVerificationToken` for audit only and can no longer
authenticate).

### Pricing model

Costs are based on actual wall-plug electricity consumption measured against
token throughput. For the current methodology, see
[`notes/power.log`](../../../notes/power.log) (smart plug data) and the
recomputation procedure below.

#### Re-derivation (2026-12-22, xe-serve cutover)

The flat August 2026 rate above was really prefill cost in disguise: fleet
traffic is ~99% input tokens (1.128B input vs 8.24M output). On 2026-12-22
`qwen4-35b-a3b` moved from llama-swap/vLLM (FP8) to the standalone xe-serve
engine ([`components/xe-serve/`](../xe-serve/)). Identical fixed-flag benches
on the same hardware measured prefill at ~4,000 tok/s (was ~2,300) and decode
at ~420–553 tok/s aggregate at c4–c8 (was ~139), at unchanged wall power.
Cost per token scales with throughput at fixed power, so the August plug-data
anchor ($0.227/kWh all-in, $0.0128/M blended) splits by phase:

- **input** = 0.0128 × 2300/4000 ≈ **$0.007/M** (7e-9 $/token) — prefill
- **output** = 0.0128 × 2300/450 ≈ **$0.065/M** (6.5e-8 $/token) — decode

The flat rate had been subsidizing decode ~16x: decode is memory-bound and
costs roughly 8x more per token than prefill on this hardware, so a blend
dominated by input tokens priced it far below cost. The next full smart-plug
recompute (the runbook below; requires `notes/power.log`, which is not in
this checkout) should confirm these split rates around late January 2027,
once xe-serve has a month of fleet traffic. Until then the split rates are
benchmarks anchored to August plug data, not new plug data.

#### Recomputing costs

Run these queries against Thanos (or your Prometheus endpoint) for the target
period. Replace the time range as needed.

**1. Get the electricity rate from your utility bill.**
Extract the all-in effective rate (energy charges + PSC + PSCR). For the August
2026 computation:

```log
Off-Peak energy:   $0.028780/kWh
Mid-Peak energy:   $0.055790/kWh
On-Peak energy:    $0.108000/kWh
PSC (MI):          $0.097260/kWh
PSCR:              $0.018770/kWh

All-in (mid-peak baseline): ~$0.227/kWh
```

**2. Get total tokens from LiteLLM:**

```promql
# Total input tokens
sum(increase(litellm_input_tokens_metric_total{model=~".+"}[30d]))

# Total output tokens
sum(increase(litellm_output_tokens_metric_total{model=~".+"}[30d]))
```

**3. Get total smart plug energy for the period:**

The smart plug sensor is `sensor.kvm_7_current_consumption` in Home Assistant.
Data is logged to `notes/power.log` at 1-minute intervals. Compute energy:

```bash
# Count idle vs active readings (idle < 120W, active ≥ 120W)
awk -F, 'NR>1 && $2 < 120 {idle++; total++} NR>1 {total++}
         END {print "Idle:", idle, "Active:", total-idle, "Total:", total}' notes/power.log

# Sum power values to get kWh
awk -F, 'NR>1 {sum += $2} END {printf "Total Wh: %g, kWh: %g\n", sum, sum/1000}' notes/power.log

# Split idle vs active energy
awk -F, 'NR>1 {
    if ($2 < 120) idle_sum += $2; else active_sum += $2;
    total++
}
END {
    hours_per_reading = 1.0/60.0
    printf "Idle: %.1f kWh\nActive: %.1f kWh\nTotal: %.1f kWh\n",
        idle_sum * hours_per_reading / 1000,
        active_sum * hours_per_reading / 1000,
        total * hours_per_reading / 1000
}' notes/power.log
```

**4. Compute per-token cost:**

```log
Total tokens = input_tokens + output_tokens
Total cost = total_kWh × effective_rate
$/token = total_cost / total_tokens
```

For the August 2026 data:

- 64.0 kWh total × $0.227/kWh = $14.53
- 1.136B total tokens (1.128B input + 8.24M output)
- **$0.0000000128/token ≈ $0.013/1M tokens**

**5. Model-specific adjustments:**

The base rate applies equally to all models since they share the same hardware.
Adjust for models with different throughput characteristics:

- **Embed spread**: parallel processing across both GPUs for embeddings →
  multiply base rate by 0.5

**6. Update files:**

- `kubernetes/llm/components/litellm/litellm.yaml` — `input_cost_per_token` and
  `output_cost_per_token` for each model alias
- `machineConfigs/desktop/home/arthur/.config/opencode/opencode.json` — `cost`
  fields (in $/1M tokens, not $/token)
- This README — pricing table values

The smart plug data is collected via Home Assistant (`sensor.kvm_7_current_consumption`)
and written to `notes/power.log` every minute. Ensure the sensor is on the same
circuit as the LLM system (gpu-1 node) for accurate readings.

### Router settings

> **GPU affinity plugin (`llama_swap_affinity.plugin`) is currently
> commented out.** See the [Architecture](#architecture) note above. The
> remaining router settings apply but the plugin-based routing is disabled.

- **`routing_strategy: least-busy`** — baseline strategy; superseded by the GPU
  affinity plugin for the models it covers (see below).
- **`cache_responses: true`** — caches API responses in Dragonfly for repeated
  requests.
- **`plugins: [llama_swap_affinity.plugin]`** — the custom routing plugin
  (mounted at `/etc/litellm/llama_swap_affinity.py` alongside `litellm.yaml`).
  Resolved via the dotted-path convention (`litellm.proxy.types_utils.utils.get_instance_fn`).
  **Currently commented out** in `litellm.yaml` — all models remain resident
  on their assigned GPUs so this plugin is not needed.
- **`disable_cooldowns: true`** — required by the plugin (currently disabled).
  If a deployment the plugin narrows to were ever dropped via LiteLLM's
  failure-count cooldown, the intersection with `healthy_deployments` would
  be empty and the request would hard-fail instead of falling back.
- **`health_check_interval: 300`** — backend health check period (seconds).
- **`store_model_in_db: false`** — models are defined in config, not the database.
- **`user_api_key_cache_ttl: 300`** — user API key validation cache TTL (seconds).
- **`user_header_mappings`** — maps the `X-OpenWebUI-User-Email` header to the
  `customer` role for cost attribution.

### Response & cache

LiteLLM uses **Dragonfly** (`litellm-dragonfly.llm.svc.cluster.local.:6379`) as
a Redis-compatible cache backend:

- **Response caching**: `cache: true` with `ttl: 86400` (24 hours), namespace
  `litellm-proxy`. Enabled via `cache_params` in `litellm_settings`.
- **User API key cache**: `user_api_key_cache_ttl: 300` (5 minutes) for
  validating API key lookups.
- **Authentication**: `enable_redis_auth_cache: true` — Dragonfly requires auth.

### GPU affinity plugin

> **Currently commented out.** With the llama-swap matrix disabled and all
> models resident on their assigned GPUs, the affinity plugin is no longer
> needed. The plugin code remains on disk (not deleted) for easy re-enabling.

`llama_swap_affinity.py` implements custom routing logic by overriding LiteLLM's
built-in `least-busy` counter for the two model groups. It narrows the
candidate list using llama-swap's ground truth:

1. **Embedding models**: always narrow to the resident GPU. The llama-swap matrix
   guarantees at most one model per GPU, so routing to a non-resident GPU would
   evict the active chat model. The `/running` cache uses a 5s TTL. No session
   stickiness (embeddings don't need KV cache reuse).
2. **Cold start** (no candidate is resident): leave the candidate list untouched.
   The GPU-preference ordering in `litellm.yaml`'s model_list decides which GPU
   gets loaded first.
3. **One resident**: determine which model is the exclusive occupant of the
   victim GPU (if any). Only exclusive occupants can block overflow — spread
   co-residents (e.g. `embed-spread` on both GPUs, resident again since
   2026-12-22 after its brief move to a dedicated pod) do not evict when a sibling
   model loads. If an exclusive occupant exists and is busy or recently served,
   narrow to the resident to protect the active session. If no exclusive occupant
   is present (only spread co-residents), expose both GPUs so llama-swap loads
   the sibling model and reaches a declared set like `dual_35b-spread` or
   `dual_27b-spread`. Embedding models always narrow.
4. **Both ready**: check for session stickiness first, then fall back to
   round-robin. Since both GPUs hold the same model, evicting either one for
   the other is harmless. Same-model pairs (`dual_35b`, `dual_27b`) are handled
   by this path and reach a valid matrix set that evicts nothing.
   - **Session stickiness**: the plugin computes a sha256 fingerprint from the
     model name and the first user message content (truncated to 500 chars), then
     looks up an in-memory pin map. If a valid pin (not expired, 1h TTL) exists
     and the pinned GPU is ready, the request is routed there to keep the
     conversation's KV cache hot. If the pinned GPU is not ready, it falls back
     to round-robin and creates a new pin. The pin map has an LRU eviction cap of
     10,000 entries.
   - **Round-robin**: when no pin applies, the plugin alternates between the two
     GPUs on each request — this breaks the observed skew where LiteLLM's built-in
     counter always chose the first-listed deployment.

Note: chat models (vLLM backends) now use vLLM `/metrics` polling for load
balancing (Option C — see below). Embedding models still use `/slots` polling
via `llama-swap-svc:8080/upstream/<model>/slots`.

The plugin caches `/running` (1s TTL for chat, 5s TTL for embedding) and `/slots`
(0.25s TTL, llama.cpp only) and `/metrics` (1s TTL, vLLM only) to avoid
hammering llama-swap during request bursts. HTTP calls use a 1s timeout. The
outer fail-open prevents the plugin from blocking routing entirely when
llama-swap is unreachable.

The `/slots` and `/metrics` polls are proxied through llama-swap's
`upstream.ignorePaths` guard (see `llama-swap.yaml`) which prevents these paths
from ever triggering a model load/swap — defense-in-depth against a bug in the
plugin doing otherwise.

#### Session recency protection

The plugin tracks the last time each model was routed via a Redis-backed
recency store (`llama-swap-affinity:recency:v1` keys), with an in-memory
fallback when Redis is unavailable. If a GPU was served within the 300s
recency window, the plugin treats it as "in use" and narrows to the resident
GPU for other models — preventing session eviction during the user's
read-and-reply period, tool-call round trips (when slot count drops to zero
but the session is actively waiting on external I/O), or other natural pauses.
This fills the gap between mid-generation protection (busy slots) and a user's
normal conversation rhythm.

The recency store is stamped on every routing decision: overflow exposes,
narrowed-to-resident, sticky-to-pinned, rebalanced-from-sticky, narrowed-to-least-busy,
and the `ready_candidates < 2` early exit.

Note: after a pod restart, the in-memory map is empty but Redis-backed entries
persist for up to 300s.

#### vLLM load balancing (Option C — implemented)

Chat models (qwen3.6-35b-a3b, qwen3.8-27b) run via vLLM upstream backends.
vLLM exposes a `/metrics` endpoint (Prometheus format) with
`vllm:num_requests_running` / `vllm:num_requests_waiting` counters, but lacks
a `/slots`-style endpoint.

The `/metrics` path is reachable through llama-swap
(`/upstream/<model>/metrics` → HTTP 200), confirmed with live traffic reading
`vllm:num_requests_running 2.0` on a loaded GPU.

The `/metrics` path **is** now covered by llama-swap's `upstream.ignorePaths`
guard (`^/metrics$` added) — polling `/metrics` on an unloaded model no longer
triggers a model swap.

Implementation:

1. `^/metrics$` added to `upstream.ignorePaths` in `llama-swap.yaml`
2. `/metrics` polled per candidate, parsing 2 metric lines each
3. `vllm:num_requests_running` used as the load signal in `_pick_least_busy`
   for vLLM candidates (replaces the previous unknown/None fallback)

Cost note: `/metrics` is ~690 lines per scrape — caching with a 1s TTL keeps
the hot-path budget reasonable. The metrics cache (`_vllm_metrics_cache`)
stores `(running, waiting, expiry_ts)` per model.

Same-model pairs (e.g. `dual_35b`: `35b-gpu0` + `35b-gpu1` both `ready`)
reach the two-resident path automatically. With vLLM metrics now available,
the plugin can proactively create pairs by exposing both GPUs when the
resident is fully loaded and the victim GPU has no exclusive occupant.
Spread co-residents (e.g. the former `embed-spread`) do not block overflow
since they share the GPU and do not evict when a sibling loads.

#### KV cache efficiency

Session stickiness preserves llama.cpp's per-instance KV cache across consecutive
turns in the same conversation. Without it, the round-robin tie-break caused each
turn to alternate GPUs, evicting and rebuilding the KV cache on every request.

The llama-swap Grafana dashboard's **Efficiency** row now includes panels for:

- **KV Cache Hit Ratio %**: estimated as `1 - (llamacpp:prompt_tokens_total /
litellm_input_tokens_metric_total)` — the fraction of input tokens served from
  KV cache rather than re-processed by the model.
- **KV Cache Reused Tokens**: estimated rate of tokens served from cache
  (input_tokens − prompt_tokens_processed).
- **Prompt Processing Ratio**: ratio of llama.cpp prompt tokens to LiteLLM input
  tokens. A lower ratio indicates more cache reuse.

Note: these are estimates because LiteLLM counts all API input tokens
(system messages, tool calls, etc.) while llama.cpp only counts tokens actually
processed by the model. Direct `cached_tokens` metrics from llama.cpp's
`usage.prompt_tokens_details.cached_tokens` are not exposed via the
llama-cpp-exporter's Prometheus metrics endpoint.

## Deployment

LiteLLM is deployed as a two-replica Deployment in the `llm` namespace,
scheduled on the GPU node (`gpu-1`) via `nodeSelector`:

- **Image**: `ghcr.io/berriai/litellm:v1.96.2` (Renovate-managed).
- **Strategy**: `RollingUpdate` (2 replicas, no downtime during rollout).
- **Resources**: 250m–1 CPU, 1Gi–3Gi memory, 128Mi–512Mi ephemeral storage.
  VPA (InPlaceOrRecreate) maintains a 50m CPU / 256Mi memory floor.
- **Probes**: startup probe on `/health/liveliness` (60×10s), liveness on the
  same path (30s, 5 failures), readiness on `/health/readiness` (15s, 3 failures).
- **Termination**: 30s grace period.
- **Volumes**: config (`litellm-config` ConfigMap, read-only) mounted at
  `/etc/litellm` (contains `litellm.yaml` and `llama_swap_affinity.py`).
- **Service account**: minimal permissions, `automountServiceAccountToken: false`.
- **Security**: non-root, dropped capabilities (`ALL`), `RuntimeDefault`
  seccomp profile, no privilege escalation.

The deployment is a separate ArgoCD application from llama-swap, with its own
`kustomization.yaml` composing base + component manifests.

## OIDC / SSO

LiteLLM uses **Zitadel** as the OIDC provider (same IdP used across the
homelab). Configuration is provided via environment variables in the deployment:

| Variable                         | Source                                            | Value                                                      |
| -------------------------------- | ------------------------------------------------- | ---------------------------------------------------------- |
| `GENERIC_CLIENT_ID`              | `litellm-config` secret (`GENERIC_CLIENT_ID`)     | —                                                          |
| `GENERIC_CLIENT_SECRET`          | `litellm-config` secret (`GENERIC_CLIENT_SECRET`) | —                                                          |
| `GENERIC_AUTHORIZATION_ENDPOINT` | env var                                           | `https://zitadel.arthurvardevanyan.com/oauth/v2/authorize` |
| `GENERIC_TOKEN_ENDPOINT`         | env var                                           | `https://zitadel.arthurvardevanyan.com/oauth/v2/token`     |
| `GENERIC_USERINFO_ENDPOINT`      | env var                                           | `https://zitadel.arthurvardevanyan.com/oidc/v1/userinfo`   |
| `GENERIC_SCOPE`                  | env var                                           | `openid profile email`                                     |
| `GENERIC_USER_ID_ATTRIBUTE`      | env var                                           | `sub`                                                      |
| `GENERIC_USER_EMAIL_ATTRIBUTE`   | env var                                           | `email`                                                    |
| `PROXY_BASE_URL`                 | env var                                           | `https://litellm.arthurvardevanyan.com`                    |
| `LITELLM_MASTER_KEY`             | `litellm-config` secret (`LITELLM_MASTER_KEY`)    | —                                                          |

The `X-OpenWebUI-User-Email` header from Open WebUI is mapped to the `customer`
role via `user_header_mappings`, enabling per-user cost tracking.

The LiteLLM proxy is exposed externally at `litellm.arthurvardevanyan.com` via
a Gateway API HTTPRoute (in `components/litellm-gateway/`).

### Admin UI login

The Admin UI accepts **only database users and Zitadel SSO** — `litellm.yaml`
sets `general_settings.disable_env_credential_login: true`, which closes the
shared bootstrap login (`UI_USERNAME`/`UI_PASSWORD`, or the master key as the
password when `UI_PASSWORD` is unset, which it is here). Admins are invited as
`proxy_admin` users (Internal Users → Invite User; with SSO configured, use the
user row's **Reset password** action to set a local password). The master key
remains valid for **API and runbook calls only** (`/key/update`, `/team/update`,
etc.) and no longer signs in to the UI.

If you get locked out (e.g. the flag landed before any `proxy_admin` user
existed), remove the setting and let ArgoCD roll the pods — the environment
login comes back and the master key works on the login page again.

## Metrics

LiteLLM exposes Prometheus metrics via the `prometheus` callback. The
`require_auth_for_metrics_endpoint: false` setting allows unauthenticated
access to `GET /metrics`. A `ServiceMonitor` scrapes the proxy on port 4000.

The Prometheus scrape job is defined in the combined `llm` job alongside
llama-swap and intel-gpu metrics (see the main README's [Metrics](../README.md#metrics)
section).

## Storage

LiteLLM does **not** use local disk for persistent state — it is a stateless
proxy. All state (cache, sessions, cost tracking) is external:

- **Response cache**: Dragonfly Redis-compatible cache (`litellm-dragonfly`,
  24h TTL, in-memory).
- **Database**: PostgreSQL via CNPG (`litellm-rw`, see below).
- **Stateless**: no `litellm-state-pvc` exists — the component directory does
  not define any PVC for LiteLLM. The deployment's root filesystem is writable
  only for the cache directory (`/root`), not for persistent data.

## Database

LiteLLM uses PostgreSQL for cost tracking, spend logs, and session data,
deployed via CloudNativePG (`components/cnpg-litellm/`):

- **Connection**: `postgresql://postgres@litellm-rw.llm.svc.cluster.local.:5432/litellm`
  (via the CNPG read-write service).
- **`STORE_MODEL_IN_DB: false`**: models are defined in `litellm.yaml`, not
  fetched from the database.
- **`store_prompts_in_spend_logs: true`**: prompt content is included in the
  spend tracking logs for cost attribution.

## Embedding Model

The `qwen3-embedding-4b` model runs on both GPUs through llama-swap, with
GPU 1 as primary and GPU 0 as fallback. The llama-swap matrix solver picks
the appropriate companion set:

- **GPU 1 idle, GPU 0 busy with chat**: `embed_35b0-1` or `embed_27b0-1` loads
  the embed model on GPU 1 alongside a chat model on GPU 0
- **GPU 0 idle, GPU 1 busy with chat**: `embed_35b1-0` or `embed_27b1-0` loads
  the embed model on GPU 0 alongside a chat model on GPU 1
- **Both GPUs busy with chat**: llama-swap evicts the lowest-cost model (embed,
  eviction cost 5) to free a GPU, or queues the request

LiteLLM routes embedding requests using GPU residency: the plugin always narrows
to the resident GPU since the llama-swap matrix guarantees at most one model per
GPU — routing to a non-resident GPU would evict the active chat model. When both
GPUs happen to have the embed model loaded, the plugin polls `/slots` for least-busy
selection with round-robin tie-breaking. The `/running` cache uses a 5s TTL to
reduce HTTP calls during bursts. No session stickiness (embeddings don't need KV

cache reuse). When no embedding model is resident, the plugin routes to the GPU
with the highest-cost chat model (35b-gpu0 at cost 20 > 35b-gpu1 at cost 10),
since llama-swap would evict that GPU's chat model last before evicting the other.
If no chat model is running either, the plugin returns candidates unmodified.

### Cache and guard checks

The plugin caches `/running` (1s TTL for chat, 5s TTL for embedding) and `/slots`
(250ms TTL). Before narrowing to the resident in the "one resident" path, the plugin
performs a live `/running` call as a guard check — if the model was evicted between
the cache check and this guard (a race window with llama-swap's matrix solver), the
plugin falls through to unmodified candidates, letting LiteLLM retry on a GPU that
is confirmed to be running.

| Deployment         | RPM | Requests/sec | Parallel slots | Max concurrent in-flight   |
| ------------------ | --- | ------------ | -------------- | -------------------------- |
| `qwen3-embed-gpu1` | 960 | 16 r/s       | 32             | ~16 (16 r/s × ~1s/request) |
| `qwen3-embed-gpu0` | 960 | 16 r/s       | 32             | ~16 (16 r/s × ~1s/request) |

The 960 RPM (16 r/s) per deployment limit leaves headroom so llama-swap never
exceeds 50% of its 32-parallel capacity. With two GPUs, total capacity is
~32 r/s when both embeddings are loaded.

### Limitation: Open WebUI burst behavior

Open WebUI processes documents by splitting them into chunks (default 5000
characters) and sends all chunks to LiteLLM in a single burst. When multiple
files are uploaded simultaneously, the burst can temporarily exceed the per-GPU
capacity.

**What happens:**

1. Open WebUI sends 50-100 chunk requests at once
2. LiteLLM allows the first ~16 requests through per GPU (limited by RPM and
   parallel slots)
3. Remaining requests hit the rate limit and receive HTTP 429
4. Open WebUI displays these as "Request Failed" errors

**Mitigations:**

- With two GPUs loaded, total capacity is ~32 r/s (16 r/s per GPU)
- Multi-file syncs may show transient 429s for later files
- No client-side retry is implemented in Open WebUI (it shows the 429 error)
- No sidecar/queue is deployed (to avoid extra latency and complexity)

If 429s become problematic during large document batches, consider:

- Reducing Open WebUI's `CHUNK_SIZE` to decrease per-batch burst size
- Adding a proxy-side retry mechanism (nginx/envoy sidecar with 429 backoff)
- Increasing `rpm` if llama-swap's `--parallel` is raised in the future

## References

- [LiteLLM](https://github.com/berriai/litellm)
