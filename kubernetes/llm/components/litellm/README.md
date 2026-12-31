# LiteLLM (API Gateway)

LiteLLM acts as the API gateway between Open WebUI and the local inference
backends (xe-serve and llama-swap), providing OpenAI-compatible routing,
authentication, caching, and cost tracking.

## Table of Contents

- [LiteLLM (API Gateway)](#litellm-api-gateway)
  - [Table of Contents](#table-of-contents)
  - [Architecture](#architecture)
  - [Configuration](#configuration)
    - [`litellm.yaml`](#litellmyaml)
    - [Public model aliases](#public-model-aliases)
    - [API keys, teams, and model allowlists](#api-keys-teams-and-model-allowlists)
    - [Fallbacks](#fallbacks)
    - [Agentic rate limit](#agentic-rate-limit)
    - [Pricing model](#pricing-model)
      - [Re-derivation (2026-12-22, xe-serve cutover)](#re-derivation-2026-12-22-xe-serve-cutover)
      - [Recomputing costs](#recomputing-costs)
    - [Router settings](#router-settings)
    - [Response \& cache](#response--cache)
    - [KV cache efficiency](#kv-cache-efficiency)
  - [Deployment](#deployment)
  - [OIDC / SSO](#oidc--sso)
    - [Admin UI login](#admin-ui-login)
  - [Self-service onboarding](#self-service-onboarding)
    - [Email notifications](#email-notifications)
  - [Metrics](#metrics)
  - [Storage](#storage)
  - [Database](#database)
  - [Embedding Model](#embedding-model)
    - [Cache and guard checks](#cache-and-guard-checks)
    - [Limitation: Open WebUI burst behavior](#limitation-open-webui-burst-behavior)
  - [References](#references)

## Architecture

```txt
Open WebUI → LiteLLM (Zitadel OIDC + cost tracking) → xe-serve or llama-swap → vLLM XPU (GPU 0 / GPU 1)
```

LiteLLM acts as an **OpenAI API compatibility proxy**: Open WebUI sends standard
`/v1/chat/completions` and `/v1/embeddings` requests, LiteLLM authenticates the
caller via Zitadel OIDC, tracks token-level cost, and returns a streaming
response in OpenAI format.

The public surface includes the xe-serve qwen4 chat aliases, an external
flash-next alias, local 35B/27B chat aliases (commented out), and the resident
`embed-spread` embedding profile. The historical GPU affinity plugin
(`llama_swap_affinity.py`) was **removed on 2026-12-22** — routing uses
LiteLLM's built-in default strategy; the active llama-swap matrix set keeps
`embed-spread` resident alongside on-demand chat profiles.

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

| Public alias            | Backend                           | Notes                                                                                                                        |
| ----------------------- | --------------------------------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `qwen4-35b-a3b`         | `openai/qwen4-35b-a3b`            | Default for Open WebUI, pr-agent and opencode                                                                                |
| `qwen4-35b-a3b-agentic` | `openai/qwen4-35b-a3b`            | Lightspeed runs; `strip_agentic_params` hook; `max_parallel_requests: 1` cap — see [Agentic rate limit](#agentic-rate-limit) |
| `qwen4-35b-a3b-nh`      | `openai/Qwen4-35B-A3B-Q5-128K-Q8` | Nerd Heroes fallback target; internal alias — see [Fallbacks](#fallbacks)                                                    |
| `qwen3.8-flash-next`    | external endpoint (Vault)         | Not local llama-swap                                                                                                         |
| `qwen3-embedding`       | `openai/embed-spread`             | RAG embeddings — BF16 vLLM pooling profile (TP=2) in llama-swap, preloaded                                                   |
| `kimi-k3.1-pro`         | `openai/moonshotai/kimi-k3.1-pro` | Cloudflare AI Gateway (Vault), see below                                                                                     |

`kimi-k3.1-pro` replaced the Anthropic `claude-sonnet-5` / `claude-opus-5`
aliases on 2026-12-21. It calls the **Cloudflare AI Gateway** named `llm`
(unified chat-completions endpoint, OpenAI-compatible) with the account ID
and API token from Vault `homelab/llm/cloudflare` (`account_id` and
`api_key`, injected via the ExternalSecrets in `secret.yaml`; the base
URL is composed in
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

Current consumers (updated 2026-12-29):

| Consumer               | Key alias     | Secret (delivery)                                                                        | Team         | Allowed models                                                            |
| ---------------------- | ------------- | ---------------------------------------------------------------------------------------- | ------------ | ------------------------------------------------------------------------- |
| OpenShift Lightspeed   | `lightspeed`  | `openshift-lightspeed/lightspeed-llm-credentials` (`apitoken`)                           | `lightspeed` | `qwen4-35b-a3b`, `qwen4-35b-a3b-agentic`                                  |
| pr-agent               | `pr-agent`    | `pr-agent/pr-agent-secret` (`openai_api_key`)                                            | `pr-agent`   | `qwen4-35b-a3b`                                                           |
| pr-agent (jw instance) | `pr-agent-jw` | `pr-agent/pr-agent-jw-llm-secret` (`openai_api_key`)                                     | `pr-agent`   | `qwen4-35b-a3b`                                                           |
| Open WebUI             | `open-webui`  | `llm/open-webui-config` (`LITELLM_API_KEY`, from Vault `homelab/llm/litellm/open-webui`) | `open-webui` | `kimi-k3.1-pro`, `qwen4-35b-a3b`, `qwen3.8-flash-next`, `qwen3-embedding` |

Open WebUI used to authenticate with the LiteLLM **master key** (it was the
gateway's largest consumer by volume); on 2026-12-09 it was migrated to the
dedicated virtual key above so a web-facing compromise can no longer expose
full gateway admin. The master key remains for runbook API calls only — since
`disable_env_credential_login` it no longer signs in to the admin UI (see
[Admin UI login](#admin-ui-login)). The pr-agent jw instance (second pr-agent
deployment, `kubernetes/pr-agent/overlays/jw`) likewise uses a dedicated
`pr-agent-jw` key on the shared `pr-agent` team, so spend attribution,
rotation, and revocation are per-consumer.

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

### Fallbacks

`qwen4-35b-a3b` (the default chat model) fails over to `qwen4-35b-a3b-nh` —
Nerd Heroes' hosted `Qwen4-35B-A3B-Q5-128K-Q8` — when the xe-serve deployment
errors out after its retries (connection refused, 5xx, timeout):

```yaml
litellm_settings:
  fallbacks:
    - qwen4-35b-a3b: ["qwen4-35b-a3b-nh"]
```

The rule is keyed on the plain alias only: `qwen4-35b-a3b-agentic` (Lightspeed
runs) has no fallback and always stays on xe-serve. The Lightspeed guardrail
classifier calls the plain alias, so it inherits the fallback; NH advertises
grammar-constrained output, so its `json_schema` requests are expected to work
there (untested).

- **Context:** NH serves 128K vs xe-serve's 256K — prompts over 128K are not
  rescued and fail as they would without a fallback. Fleet prompts are p50
  ~48K / p90 ~155K, so most traffic is covered.
- **Key/team allowlists:** current LiteLLM enforces the caller's key/team model
  access on fallback targets — an unauthorized target is skipped and the caller
  gets the primary's error. After the first sync, add `qwen4-35b-a3b-nh` to the
  `open-webui`, `pr-agent` and `lightspeed` keys **and teams** with the runbook
  above (both layers, per the 2026-12-09 incident). Side effect: the alias
  shows up in Open WebUI's model picker (`/v1/models` is key-filtered).
- **Verification:** fallback-served spend-log rows carry
  `attempted_fallbacks: 1` and `original_model_group: qwen4-35b-a3b` in the
  `metadata` column.
- **Cost:** the NH entry mirrors the flash-next per-token rates pending NH's
  actual Qwen4 pricing.

### Agentic rate limit

`qwen4-35b-a3b-agentic` (Lightspeed runs) is the lowest-priority traffic on
the shared xe-serve engine, so it carries a concurrency cap:

```yaml
litellm_params:
  max_parallel_requests: 1
```

- **Why 1:** xe-serve runs `--max-concurrent 6` and decode collapse was
  observed at 7–8 deep sessions (2026-12-29, xe-serve README). The cap is
  counted **per proxy process**, so with 2 replicas the effective fleet-wide
  cap is 2 — leaving ≥4 of the engine's 6 slots for priority traffic
  (Open WebUI, pr-agent, OLS chat) even during alert storms.
- **Burst behavior:** over-cap requests get an immediate 429 (`throttling_error`,
  no queue — LiteLLM rejects rather than waits). The sandbox's OpenAI client
  retries 429s with backoff (default 2 retries), so short bursts are absorbed;
  only sustained contention fails runs, which is acceptable for the
  lowest-priority consumer.
- **Measured justification** (LiteLLM spend logs, 30 days to 2026-12-29):
  average concurrency 0.04 (Little's law), peak burst 43 req/min, p50 request
  latency 0.6–22 s. Bursts are short, so the cap rarely rejects.
- **Related load reduction:** the turn-steering thresholds in
  `strip_agentic_params.py` (`NUDGE_AFTER_TURNS`/`FORCE_FINISH_AFTER_TURNS`)
  were tightened from 20/25 to 12/15 on 2026-12-29 to shorten runs — see the
  Lightspeed README's turn-steering note.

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
- `machineConfigs/home/home/arthur/.config/opencode/opencode.json` — `cost`
  fields (in $/1M tokens, not $/token)
- This README — pricing table values

The smart plug data is collected via Home Assistant (`sensor.kvm_7_current_consumption`)
and written to `notes/power.log` every minute. Ensure the sensor is on the same
circuit as the LLM system (gpu-1 node) for accurate readings.

### Router settings

- **`optional_pre_call_checks: [enforce_model_rate_limits]`** — enforces
  per-key/per-model rate limits before routing.
- **`router_settings` (Redis/Dragonfly-backed)** — `redis_host`/`redis_port`/
  `redis_password` plus `polling_interval: 0.03` share router state across the
  two replicas.
- **No explicit `routing_strategy`** — LiteLLM's built-in default applies. The
  historical GPU affinity plugin that overrode routing was removed on
  2026-12-22 (see [References](#references) for the original design notes in
  git history).
- **`health_check_interval: 300`** — backend health check period (seconds).
- **`store_model_in_db: true`** — models are mirrored into the database
  (manageable via the Admin UI).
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

### KV cache efficiency

The former llama.cpp embedding panels estimated cache reuse from
`llamacpp:prompt_tokens_total` versus LiteLLM input tokens. Those panels were
removed when `embed-spread` moved to vLLM. Use vLLM's direct prefix-cache
metrics instead:

```promql
rate(vllm:prefix_cache_hits_total{model="embed-spread"}[5m])
  /
rate(vllm:prefix_cache_queries_total{model="embed-spread"}[5m])
  * 100
```

A zero or absent ratio is expected when prefix caching is not enabled or the
workload has little reusable prefix.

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
  `/etc/litellm` (contains `litellm.yaml` and `strip_agentic_params.py`).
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
| `PROXY_BASE_URL`                 | env var                                           | `https://ai-gateway.arthurvardevanyan.com`                 |
| `LITELLM_MASTER_KEY`             | `litellm-config` secret (`LITELLM_MASTER_KEY`)    | —                                                          |

The `X-OpenWebUI-User-Email` header from Open WebUI is mapped to the `customer`
role via `user_header_mappings`, enabling per-user cost tracking.

The LiteLLM proxy is exposed externally at `ai-gateway.arthurvardevanyan.com`
(canonical hostname) via a Gateway API HTTPRoute (in
`components/litellm-gateway/`). The former hostname `litellm.arthurvardevanyan.com`
is kept as an alias on the same route and certificate during the transition;
retire it once no consumer references it. The Zitadel OIDC app's redirect URIs
for both hostnames are managed in
[terraform/homelab/zitadel_litellm.tf](../../../terraform/homelab/zitadel_litellm.tf).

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

## Self-service onboarding

Anyone with a Zitadel account can onboard themselves — no per-person admin
action beyond the one-time setup:

1. The user creates their own Zitadel account (self-service signup).
2. They log in to the LiteLLM UI (`/ui/`) with Zitadel SSO. LiteLLM
   auto-provisions their account on first login (JIT upsert) — no invite
   needed.
3. New accounts get the defaults in `litellm_settings.default_internal_user_params`
   (`litellm.yaml`): `internal_user` role and the `qwen4-35b-a3b` model only.
   The model allowlist is the spend cap — it excludes the paid `kimi-k3.1-pro`
   and `qwen3.8-flash-next` aliases, so self-service users can only run the
   local model (electricity-scale cost). No budget is set for now; add
   `max_budget`/`budget_duration` there if that changes.
4. The user mints their own API keys in the UI and points any
   OpenAI-compatible client at `https://ai-gateway.arthurvardevanyan.com/v1`
   with their key.

Notes:

- `default_internal_user_params` applies only to users auto-provisioned on
  first SSO login. Invited/managed users (admins, programmatic consumers in
  the table above) keep whatever role and allowlist they were created with —
  see [API keys, teams, and model allowlists](#api-keys-teams-and-model-allowlists).
- Self-service users are `internal_user`: they see and manage only their own
  keys and spend. `proxy_admin` remains admin-only (invite via Internal
  Users → Invite User).
- If a self-service user later needs another model (e.g.
  `qwen4-35b-a3b-agentic` for running their own Lightspeed against this
  gateway), add it to `default_internal_user_params.models` (applies to
  future sign-ins) or set it on their user/key/team directly — remember the
  key ∩ team allowlist intersection.

### Email notifications

The `smtp_email` callback (in `litellm_settings.callbacks`) sends user-invite,
key-created, and budget-alert emails through the same PurelyMail account
Zitadel uses (Vault `secret/smtp` — `host`/`username`/`password`, pulled into
`litellm-config` by `secret.yaml`). The sender address is the SMTP username
(same convention as the Zitadel Terraform email provider). `SMTP_PORT`/`SMTP_TLS`
are pinned in `deployment.yaml` (587/STARTTLS); the `llm` namespace
EgressFirewall allows `smtp.purelymail.com` on 465/587 because the broad
public egress blocks only carry 80/443. `EMAIL_INCLUDE_API_KEY=false` keeps
keys out of email bodies — they remain visible in the UI.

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

The public `qwen3-embedding` alias routes to llama-swap's single
`embed-spread` deployment. The profile uses the BF16 Hugging Face checkpoint
with vLLM's pooling runner, `--tensor-parallel-size 2`, a memory-constrained
24K context (the checkpoint also supports 32K), and `--max-num-seqs 20`. It is preloaded, has `ttl: 0`, and keeps
`concurrencyLimit: 20`; LiteLLM allows 1200 RPM and 20 parallel requests.

The alias was renamed from `qwen3-embedding-0.6b` to the size-agnostic
`qwen3-embedding` on 2026-12-22 so it stays accurate whichever checkpoint the
ongoing 4B size trial keeps (the backend currently runs the same-family **4B**
checkpoint, measuring per-card VRAM alongside xe-serve). The 4B checkpoint
emits 2560 dimensions, truncated to Open WebUI's
`PGVECTOR_INITIALIZE_MAX_VECTOR_LENGTH` (768) — within its Matryoshka
32–2560 range. The 0.6B checkpoint and the retired Q8_0 GGUF remain on the
model PVC for fallback/rollback; the active path is vLLM BF16. The rename
runbook (LiteLLM allowlist + knowledge-base embedder updates) lives in
[Open WebUI README → Embedding engine changes](../open-webui/README.md#embedding-engine-changes).

### Cache and guard checks

The historical affinity plugin is commented out. Its `/running` cache used a
5s TTL for embeddings and a guard check before narrowing to a resident model;
that logic is not part of the current routing path.

### Limitation: Open WebUI burst behavior

Open WebUI splits documents into 4000-character chunks with 400-character
overlap and can send many chunks concurrently. vLLM queues internally
(continuous batching, `--max-num-seqs 20`) and llama-swap caps the profile at
`concurrencyLimit: 20`, so LiteLLM's `max_parallel_requests: 20` simply
aligns with that queue depth and `rpm: 1200` lets reindex bursts drain
through the vLLM queue instead of being throttled to the old llama.cpp-era
480 rpm / 10-parallel ceiling. Retries (`num_retries: 2`, `retry_after: 5`)
cover only genuine failures such as preload/restart windows, not "busy"
backpressure.

After changing the embedding engine or checkpoint, existing vector-store rows
must be regenerated so stored and query vectors come from the same model.

## References

- [LiteLLM](https://github.com/berriai/litellm)
