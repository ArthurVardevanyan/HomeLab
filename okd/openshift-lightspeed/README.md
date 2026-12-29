# OpenShift Lightspeed

## Table of Contents

- [OpenShift Lightspeed](#openshift-lightspeed)
  - [Table of Contents](#table-of-contents)
  - [Overview](#overview)
  - [OIDC Auth Fix](#oidc-auth-fix)
    - [The Problem](#the-problem)
    - [The Fix](#the-fix)
    - [Rollout](#rollout)
    - [Verification](#verification)
    - [Rollback](#rollback)
  - [Tool-Result Inspection Guardrail](#tool-result-inspection-guardrail)
  - [Directory Structure](#directory-structure)
  - [Components](#components)
  - [ArgoCD](#argocd)
  - [Agentic (Tech Preview)](#agentic-tech-preview)
    - [Giving agentic runs tools (MCP)](#giving-agentic-runs-tools-mcp)
    - [Chat tools (MCP)](#chat-tools-mcp)
    - [Agent Sandbox (evaluated, not used)](#agent-sandbox-evaluated-not-used)
    - [Alert-triggered runs](#alert-triggered-runs)
  - [Known Issues](#known-issues)
    - [1. Missing `lightspeed-agent` RBAC (fixed)](#1-missing-lightspeed-agent-rbac-fixed)
    - [2. Sandbox pods cannot reach LiteLLM (fixed)](#2-sandbox-pods-cannot-reach-litellm-fixed)
    - [3. MCP session 404 with multiple replicas (fixed, inferred)](#3-mcp-session-404-with-multiple-replicas-fixed-inferred)
    - [4. Chat has no tools by default (workaround)](#4-chat-has-no-tools-by-default-workaround)
    - [5. Model never calls tools (backend bugs, workaround)](#5-model-never-calls-tools-backend-bugs-workaround)
    - [6. `result CR missing options` (open)](#6-result-cr-missing-options-open)
    - [7. `tokenUsage` always 0 (open)](#7-tokenusage-always-0-open)
    - [8. Sandbox pod and logs deleted immediately (open)](#8-sandbox-pod-and-logs-deleted-immediately-open)
    - [9. Console "Loading logs..." never finishes (open, upstream)](#9-console-loading-logs-never-finishes-open-upstream)
    - [10. `disable_auth` patch lost on reconcile (fixed)](#10-disable_auth-patch-lost-on-reconcile-fixed)
    - [11. MCP tools filtered (open, not analyzed)](#11-mcp-tools-filtered-open-not-analyzed)
    - [12. Chat tool result fails the safety inspection (fixed)](#12-chat-tool-result-fails-the-safety-inspection-fixed)
    - [13. Chat aborts: "Tool results exceeded the remaining token budget" (fixed)](#13-chat-aborts-tool-results-exceeded-the-remaining-token-budget-fixed)
    - [14. Runs fail: "Recursion limit of 40 reached" (fixed)](#14-runs-fail-recursion-limit-of-40-reached-fixed)
    - [15. Runs stopped: "A possible security issue was detected in the tool output" (fixed)](#15-runs-stopped-a-possible-security-issue-was-detected-in-the-tool-output-fixed)
    - [16. Guided shaping stalls with zero output tokens (fixed)](#16-guided-shaping-stalls-with-zero-output-tokens-fixed)
    - [17. Final JSON misses harness-required fields (fixed)](#17-final-json-misses-harness-required-fields-fixed)
  - [Troubleshooting](#troubleshooting)
    - [Console shows "Loading logs..." forever for an AgenticRun](#console-shows-loading-logs-forever-for-an-agenticrun)
    - [`ValueError: Invalid user ID`](#valueerror-invalid-user-id)
    - [Operator reverting ConfigMap changes](#operator-reverting-configmap-changes)
    - [No User/Identity objects created](#no-useridentity-objects-created)
    - ["A tool result failed the safety inspection"](#a-tool-result-failed-the-safety-inspection)

## Overview

OpenShift Lightspeed (OLS) is an AI assistant deployed on OKD 5.x. It provides a chat UI and, as a tech preview, agentic runs that investigate the cluster and propose fixes. Both use LLMs served through LiteLLM (currently qwen4-35b-a3b on xe-serve).

## OIDC Auth Fix

> **Status: reverted 2026-12-20.** The upstream fix shipped:
> [lightspeed-service PR #3186](https://github.com/openshift/lightspeed-service/pull/3186)
> replaced the `uuid.UUID(user.uid)` check with a bounded opaque-string check
> (merge commit `8e05ba8`), and it is bundled in the lightspeed-operator
> **v2.0.3** OLM release running on the cluster. The `uid` claim mapping and
> `claimValidationRules` block were removed from the Authentication CR
> ([okd/okd-configuration](../okd-configuration/)), so OLS accepts ZITADEL's
> raw snowflake `sub` again. The rest of this section documents the former
> workaround for historical reference. See issue
> [#897](https://github.com/ArthurVardevanyan/HomeLab/issues/897).

### The Problem

OKD 5.x uses `type: OIDC` (not `type: OpenID`) and does not create OpenShift User/Identity objects: the upstream OIDC `sub` claim flows straight through to the TokenReview `user.uid`. ZITADEL issues snowflake user IDs (e.g. `305070630980550817`), and the OLS app server validates the authenticated user with `uuid.UUID(user.uid)`, so every chat query failed with:

```bash
ValueError: Invalid user ID 305070630980550817
```

This cannot be fixed inside the OLS config:

- The lightspeed-operator v2.0.0 CRD has no field that passes an `authentication_config` through to the app server, and the operator regenerates the `olsconfig` ConfigMap on every reconcile.
- The earlier workaround of hand-patching the ConfigMap (`authentication_config.module: noop-with-token` + `dev_config.disable_auth: true`) was itself broken: that module returns an empty user UUID and `NO_USER_TOKEN`, so MCP servers logged `MCP server openshift requires kubernetes token but none available` and chat lost cluster access. The operator also kept reverting the patch (issue 10).

### The Fix

Map `user.uid` to a UUID-shaped value at the cluster authentication layer, which is GitOps-owned and reversible: [okd/okd-configuration/base/authentication.yaml](../okd-configuration/base/authentication.yaml).

```yaml
claimMappings:
  uid:
    expression: "'00000000000000000000000000000000'.substring(0, 32 - claims['sub'].size()) + claims['sub']"
```

- The expression zero-pads `sub` to 32 characters. Decimal digits are a subset of hex, so `uuid.UUID('00000000000000305070630980550817')` parses and OLS accepts the user. The mapping is one-to-one, so the conversation cache keeps a stable per-user key.
- OLS keeps the real `k8s` auth module with real TokenReviews: user tokens are validated as usual and passed through to MCP servers, so chat keeps cluster access.
- A `claimValidationRules` guard rejects tokens whose `sub` is not a decimal ID of at most 32 characters, so a non-conforming identity fails at authentication time instead of breaking later inside OLS. ZITADEL user IDs are 18-19 digit decimals, so no real user is ever rejected.
- Chain: Authentication CR → cluster-authentication-operator (validates the CEL) → kube-apiserver-operator sync → kube-apiserver `auth-config.json` (`jwt[0].claimMappings.uid`). The `ExternalOIDC` and `ExternalOIDCWithUIDAndExtraClaimMappings` feature gates are enabled on this cluster (v1.36).

This was a stopgap, framed as such: it was to be retired when upstream either made the lightspeed-service user-ID check format-agnostic (it was hardcoded in `ols/utils/suid.py:check_suid`, and the `user_id` column is already `text`) or the operator gained an `authenticationConfig` passthrough. The former happened (PR #3186, operator v2.0.3), and the workaround was retired — see the status note above and the rollback note below.

### Rollout

ArgoCD applies this from `okd/okd-configuration`. Editing the Authentication CR rolls the kube-apiservers one at a time (brief; existing console/CLI sessions stay logged in, and the `admin` context in `~/.kube/okd` uses a client certificate and is unaffected). After the sync:

1. Wait for the rollout: `kubectl get co kube-apiserver` reaches `PROGRESSING=False`.
2. Confirm the kube-apiserver picked the mapping up:

   ```bash
   kubectl -n openshift-kube-apiserver get configmap auth-config \
     -o jsonpath='{.data.auth-config\.json}' | jq '.jwt[0].claimMappings.uid'
   ```

3. Confirm the uid is padded: `kubectl auth whoami -o yaml` as a regular OIDC user shows `status.userInfo.uid` = `sub` zero-padded to 32 chars.
4. Restore the OLS operator, which was scaled to 0 during the workaround:

   ```bash
   kubectl scale deploy/lightspeed-operator-controller-manager \
     -n openshift-lightspeed --replicas=1
   ```

It regenerates the `olsconfig` ConfigMap from the CR, which drops the hand-patched `disable_auth`/`noop-with-token` keys and renders the guardrails field (see below). App server pods restart with `module k8s`.

### Verification

- `kubectl auth whoami -o yaml` shows a 32-character uid for OIDC users.
- App server logs show `Authentication retrieval for module k8s` (not `noop-with-token`).
- A chat query that hits MCP tools succeeds: no `ValueError: Invalid user ID` and no `MCP server openshift requires kubernetes token but none available` log lines.
- New conversation rows in the OLS database carry the padded uid in the `user_id` column (the column is `text`).

### Rollback

**Executed 2026-12-20** as part of the revert described in the status note above. Procedure as documented here: delete the `uid` mapping and the `claimValidationRules` block from the Authentication CR and sync. The cluster-authentication-operator re-defaults uid to the raw `sub` claim (another kube-apiserver roll). Nothing was needed on the OLS side: the app server (operator v2.0.3) now validates user IDs with `check_user_id`, a bounded opaque-string check, so the raw snowflake `sub` is accepted and `ValueError: Invalid user ID` does not return. Post-revert verification: `kubectl auth whoami -o yaml` as a regular OIDC user shows the raw `sub` as uid, and OLS chat works with new conversation rows carrying the raw `sub` in `user_id`.

## Tool-Result Inspection Guardrail

OLS runs a tool-result inspection guardrail: an LLM classifier that screens each tool result for prompt injection before the model sees it. The classifier calls the **plain** chat model (`qwen4-35b-a3b`) with `response_format: json_schema` and no tools.

**The problem (vLLM era).** On the retired vLLM backend the classifier failed all three retries (`outcome=classifier_error` in the `tool_result.inspection` span) and OLS aborted the turn with:

> Lightspeed stopped the operation because a tool result failed the safety inspection.

The guardrail itself was working as designed; the failure came from the vLLM backend's structured-output handling, the same limitation as issue 5 showing up in a second, non-agentic consumer. Workaround: `spec.ols.guardrails.toolResultInspection.enabled: false` in the OLSConfig CR (`base/olsconfig.yaml`). The v2.0.0 operator renders this field into the generated ConfigMap as `ols_config.guardrails.tool_result_inspection.enabled`, so the setting is GitOps-managed and survives reconciles. This is the only flag that controls the classifier (it is built in `docs_summarizer.py` and only when the flag is `true`). Earlier this repo disabled it by hand-patching the operator-managed ConfigMap, which the operator kept reverting; do not do that again, keep the setting in the CR.

**Re-enabled 2026-12-23.** The backend is now xe-serve, whose structured-output backend accepts the classifier's schema: the pydantic-derived schema uses only `type`/`properties`/`enum`/`required`/`additionalProperties`, all verified supported against the serving v0.18.0 build (probed 2026-12-22; the full accepted/rejected keyword matrix is in [issue 5](#5-model-never-calls-tools-backend-bugs-workaround)). The flag is back to `true` in `base/olsconfig.yaml`. If `classifier_error` returns, check the backend's `response_format` support before suspecting the guardrail.

Verify after a chat query that triggers an MCP tool:

```bash
kubectl logs -l app.kubernetes.io/name=lightspeed-service-api -n openshift-lightspeed --tail=200 | grep "Tool-result"
```

No `outcome=classifier_error` should appear, and the turn should not abort with the safety-inspection message.

## Directory Structure

```txt
okd/openshift-lightspeed/
├── base/
│   ├── alerts-adapter-config.yaml    # Alerts adapter config ConfigMap
│   ├── external-secret-llm.yaml      # External secret for LLM credentials
│   ├── installplan-approver.yaml     # OLM install plan approver
│   ├── kustomization.yaml            # Base kustomization
│   ├── namespace.yaml                # Namespace definition
│   ├── olsconfig.yaml                # OLSConfig CR (main app config)
│   ├── operatorgroup.yaml            # OperatorGroup for OLS operator
│   ├── subscription.yaml             # OLM Subscription
│   └── vpa/                          # VerticalPodAutoscaler configs
├── components/
│   └── agentic/                      # LLMProvider, Agent, ApprovalPolicy, RBAC
├── overlays/
│   └── okd/
│       └── kustomization.yaml        # OKD overlay
└── README.md                         # This file
```

## Components

The tree above says what each file is. Notes that are not obvious from the names:

- **olsconfig.yaml**: controls the OLS app, LLM provider, MCP servers, guardrails and deployment resources. The operator renders it into the `olsconfig` ConfigMap; never hand-edit that ConfigMap, the operator reverts it. Everything configurable lives in this CR (and what the CRD cannot express lives in cluster config, see [OIDC Auth Fix](#oidc-auth-fix)).
- **operatorgroup.yaml + subscription.yaml**: install the lightspeed operator (v2.0.2). `installplan-approver.yaml` approves its OLM install plans.
- **agenticrun-alert-tools.yaml** (in `components/agentic/`): MutatingAdmissionPolicy that injects MCP servers into alert-triggered AgenticRuns (see [Alert-triggered runs](#alert-triggered-runs)).

## ArgoCD

Deployed by the `openshift-lightspeed` ArgoCD Application, registered in `kubernetes/argocd/components/applications/okd/openshift-lightspeed.yaml`. The `agentic.openshift.io` kinds this app declares (`Agent`, `ApprovalPolicy`, `LLMProvider`) must be listed in `spec.resourceInclusions` of `kubernetes/argocd/components/argocd/argocd.yaml`, otherwise ArgoCD will not manage them. Add any new CRD kind the app starts declaring there too.

## Agentic (Tech Preview)

Agentic runs are provided by the `lightspeed-agentic-operator` (v2.0.2) and configured by the `components/agentic` Kustomize component:

- `LLMProvider` `litellm` points at `http://litellm-svc.llm.svc:4000` (model `qwen4-35b-a3b-agentic`, a LiteLLM alias of `qwen4-35b-a3b`; see [issue 5](#5-model-never-calls-tools-backend-bugs-workaround)).
- `Agent` `default` and `ApprovalPolicy` `cluster` (Analysis: Auto, Execution: Manual, Verification: Auto).
- `ServiceAccount` `lightspeed-agent` bound to the built-in `cluster-reader` ClusterRole via `cluster-reader-binding`. Without it, the sandbox claim is rejected.
- Each stage runs in an ephemeral, label-less sandbox pod (`ls-analysis-<uid>`). The `llm` namespace NetworkPolicy (`kubernetes/llm/base/network-policy.yaml`) has a rule allowing any pod from `openshift-lightspeed` to reach LiteLLM on port 4000, because these pods cannot be selected by label.

### Giving agentic runs tools (MCP)

`Agent` has no tools field. Tools are set per run in `AgenticRun.spec.tools` and are immutable after creation. The `mcpServers` entry in `OLSConfig` only serves the classic OLS chat. Without `spec.tools`, the agent has no cluster access, so it cannot inspect anything. The console's run form does not set tools.

Working example (verified to connect; see issues 5 and 11 for what the agent then does with the tools):

```yaml
apiVersion: agentic.openshift.io/v1alpha1
kind: AgenticRun
metadata:
  generateName: ag-
  namespace: openshift-lightspeed
spec:
  analysis:
    agent: default
  request: <your request>
  tools:
    mcpServers:
      - name: openshift
        url: https://openshift-mcp-server.openshift-lightspeed.svc:8443/mcp
        timeoutSeconds: 60
        headers:
          - name: Authorization
            valueFrom:
              type: ServiceAccountToken
```

### Chat tools (MCP)

The console plugin proxies your token to the app server via `authorization: UserToken`. The app server validates it with the `k8s` auth module (real TokenReview, working again thanks to the [OIDC Auth Fix](#oidc-auth-fix)) and passes it through to MCP servers, which gives chat queries cluster access as your identity.

Verify it's working:

1. Open the Lightspeed console plugin
2. Ask: _"list pods in openshift-lightspeed"_
3. The AI should now be able to see and list the pods using MCP tools

If the chat loses tools, check the app server logs for `MCP server openshift requires kubernetes token but none available`. That means the app server is not receiving the user token (for example if someone re-enabled `disable_auth`).

### Agent Sandbox (evaluated, not used)

The Red Hat build of Agent Sandbox (`agent-sandbox-operator`, channel `preview-0.9`) was installed and removed again. It provides the `Sandbox`, `SandboxClaim`, `SandboxTemplate` and `SandboxWarmPool` CRDs, and the agentic operator can use them instead of bare pods via `OLSConfig.spec.agenticOLS.sandboxMode: sandbox-claim` (default `bare-pod`).

- It is aimed at isolating untrusted agent code (gVisor or Kata `RuntimeClass`, warm pools, persistent sandboxes). This cluster only has the `selinux` `RuntimeClass`, and the agent is read-only (`cluster-reader`), so there is nothing to gain.
- It changes neither pod lifetime nor tool calling. The operator still creates and deletes a `SandboxTemplate`, `SandboxWarmPool` and `SandboxClaim` per run, and the pod is gone about 6 seconds later (see [issue 8](#8-sandbox-pod-and-logs-deleted-immediately-open)). The model still fabricated results without calling MCP tools.
- It needs an extra Role. The OLM-generated ClusterRole for the agentic operator grants `sandboxclaims` and `sandboxtemplates` but not `sandboxwarmpools`, so a run fails with `claim sandbox: create SandboxWarmPool for analysis: ... cannot create resource "sandboxwarmpools"`. If you retry it, bind a Role in `openshift-lightspeed` granting `create, delete, get, list, patch, update, watch` on `extensions.agents.x-k8s.io/sandboxwarmpools` to the `lightspeed-agentic-operator-controller-manager` ServiceAccount.
- The agentic operator detects the CRDs only at startup (`Sandbox CRDs detected, sandbox-claim mode available`), so restart it after installing or removing them.

### Alert-triggered runs

The `lightspeed-agentic-alerts-adapter` polls AlertManager every 30s and creates `AgenticRun` CRs when alerts fire. It is configured through three pieces:

- **AlertManager route** in `okd/openshift-monitoring/overlays/okd/alertmanager.yaml`. Critical and warning alerts (excluding `Watchdog` and `InfoInhibitor`) are routed to a dedicated `lightspeed` receiver. The `continue: true` flag ensures they still reach Discord too.
- **Adapter config** in `base/alerts-adapter-config.yaml`. The `filtering.allowedReceivers` list gates which alerts produce runs. Set to `[lightspeed]`. The `agent.default` and `tools.skills` settings apply to every run. The alert route excludes `Watchdog`, `InfoInhibitor`, `ArgoCDSyncAlert` and `InstallPlanStepAppliedWithWarnings`; the latter fires during operator upgrades and is almost always noise.
- **agenticrun-alert-tools.yaml** (in `components/agentic/`): MutatingAdmissionPolicy that matches AgenticRuns created by the adapter (label `agentic.openshift.io/source=alertmanager`) and merges `spec.tools.mcpServers` with the existing skills. Without it, alert runs would get skills only and the agent would have no cluster access — the same symptom as issue 4.

Approval policy stays the same: Analysis and Verification are automatic, Execution is manual. Only investigations start without your sign-off.

To verify, after syncing:

```bash
# Check adapter is processing alerts (not skipping them all)
kubectl logs -l app.kubernetes.io/name=lightspeed-agentic-alerts-adapter -n openshift-lightspeed --tail=20 | grep 'poll cycle'

# Check alert-triggered runs exist
kubectl get agenticruns -l agentic.openshift.io/source=alertmanager -n openshift-lightspeed
```

## Known Issues

Findings from bringing up agentic runs on OKD 5.0 (tech preview). Each entry says whether it was verified or is an inference.

| #   | Issue                                               | Status             | Where it is fixed                                                                              |
| --- | --------------------------------------------------- | ------------------ | ---------------------------------------------------------------------------------------------- |
| 1   | Sandbox claim rejected: no `lightspeed-agent` RBAC  | Fixed              | `components/agentic/{serviceaccount,rbac}.yaml`                                                |
| 2   | Sandbox pods cannot reach LiteLLM                   | Fixed              | `kubernetes/llm/base/network-policy.yaml`                                                      |
| 3   | MCP session 404 with 2 MCP replicas                 | Fixed (inferred)   | `base/olsconfig.yaml` (`mcpServer.replicas: 1`)                                                |
| 4   | Chat has no tools unless `spec.tools` is set        | Workaround         | See [Chat tools](#chat-tools-mcp)                                                              |
| 5   | Model never calls tools (backend bugs)              | Workaround         | `kubernetes/llm/components/litellm/strip_agentic_params.py`                                    |
| 6   | Run fails: `result CR missing options`              | Open               | None                                                                                           |
| 7   | `tokenUsage` always 0                               | Open               | None                                                                                           |
| 8   | Sandbox pod and logs deleted immediately            | Open               | None                                                                                           |
| 9   | Console "Loading logs..." never finishes            | Open (upstream)    | None                                                                                           |
| 10  | `disable_auth` patch lost on OLS operator reconcile | Fixed              | uid claim mapping workaround, since reverted upstream (see [OIDC Auth Fix](#oidc-auth-fix))    |
| 11  | MCP tools `helm_install` and `pods_run` filtered    | Open, not analyzed | None                                                                                           |
| 12  | Chat tool result fails the safety inspection        | Fixed              | xe-serve backend; `base/olsconfig.yaml` (`guardrails.toolResultInspection.enabled: true`)      |
| 13  | Chat aborts: tool result token budget exceeded      | Fixed              | `base/olsconfig.yaml` (`contextWindowSize: 262144`)                                            |
| 14  | Runs fail: LangGraph recursion limit at 40          | Fixed              | `components/agentic/agent.yaml` (`maxTurns: 120`) + hook (issue 5)                             |
| 15  | Runs stopped: "A possible security issue..."        | Fixed              | `base/olsconfig.yaml` (`toolResultInspection.enabled: false`) + `components/agentic/rbac.yaml` |
| 16  | Guided shaping stalls with zero output tokens       | Fixed              | LiteLLM hook (`json_object` shaping) + request-timeout budget                                  |
| 17  | Final JSON misses harness-required fields           | Fixed              | LiteLLM hook (required-field backfill + RBAC derivation)                                       |

### 1. Missing `lightspeed-agent` RBAC (fixed)

The sandbox claim failed with `no ClusterRoleBinding found with subject openshift-lightspeed/lightspeed-agent — ensure reader RBAC is configured`. The component now creates the `lightspeed-agent` ServiceAccount and binds it to the built-in `cluster-reader` ClusterRole.

### 2. Sandbox pods cannot reach LiteLLM (fixed)

Sandbox pods (`ls-analysis-<uid>`) carry no labels, so they cannot be matched by a podSelector. The first run failed with `Request timed out`. The `llm` namespace NetworkPolicy now allows any pod from the `openshift-lightspeed` namespace to reach port 4000.

### 3. MCP session 404 with multiple replicas (fixed, inferred)

With 2 `openshift-mcp-server` replicas and `sessionAffinity: None` on the operator-managed Service, the sandbox logged `MCP server admission failed` after the MCP server answered `404 Not Found` to the follow-up requests of a session. Only one pod logged the session. After reducing to 1 replica, the same request produced clean sessions (`200`, `202`, `204`). The replica count is the only thing that changed, but the pod-affinity explanation was not confirmed directly.

The Service belongs to the operator, so affinity cannot be set from this repo. Keep `deployment.mcpServer.replicas: 1` in `base/olsconfig.yaml`. The classic OLS chat uses the same MCP server and may also have been affected by this.

### 4. Chat has no tools by default (workaround)

See [Giving chat tools](#chat-tools-mcp). Symptom: the model answers "No available MCP tools or `oc`/`kubectl` commands were provided", and `AgenticRun.spec.tools` is empty (`kubectl get agenticruns -o custom-columns=NAME:.metadata.name,TOOLS:.spec.tools`).

### 5. Model never calls tools (backend bugs, workaround)

Symptom: runs have a working MCP connection but the MCP server logs no tool calls, and the model answers confidently with fabricated results (for example InstallPlans in namespaces that do not exist) or "No cluster inspection needed". Always cross-check results against the cluster.

Root cause, verified by capturing the sandbox request in LiteLLM and replaying it against `qwen3.6-35b-a3b` and `qwen3.8-27b` (vLLM `0.32.0+xpu`, `--enable-auto-tool-choice --tool-call-parser qwen3_coder`). Every turn carries 34 tools, no `tool_choice`, and `response_format` of type `json_schema` (`final_output`):

1. **`response_format` suppresses tool calls.** vLLM constrains decoding to the schema from the first token, so the model cannot emit a tool call and writes the final JSON immediately. Upstream: [vllm#39929](https://github.com/vllm-project/vllm/issues/39929). vLLM can compose tools with a schema, but only through xgrammar. The `final_output` schema is rejected by xgrammar (`pattern` combined with `maxLength` on `rbac.namespaceScoped[].namespace`), so vLLM keeps the schema and drops the tools.
2. **`strict: true` tools return HTTP 500.** The sandbox's built-in tools (`read_file`, `write_file`, `list_directory`, `apply_patch`) are sent with `strict: true`. Without `response_format`, vLLM builds a structural tag that the guidance backend rejects: `KeyError: 'triggers'` in `backend_guidance.py` (`serialize_guidance_grammar`). Upstream: [vllm#55152](https://github.com/vllm-project/vllm/issues/55152).

Replay results (same captured request, LiteLLM cache disabled):

| `response_format` | `tools[].function.strict` | Result              |
| ----------------- | ------------------------- | ------------------- |
| kept              | kept                      | No tool calls       |
| kept              | removed                   | No tool calls       |
| removed           | kept                      | HTTP 500            |
| removed           | removed                   | Tool calls (5 of 5) |

No vLLM flag fixes this (forcing the xgrammar backend would reject the schema outright), and this is not a model problem.

Workaround: the `qwen4-35b-a3b-agentic` model alias in LiteLLM (same backend as `qwen4-35b-a3b`) and the hook `kubernetes/llm/components/litellm/strip_agentic_params.py`. `Agent.spec.model` points at the alias. The hook only acts on model names ending in `-agentic`: requests carrying tools get everything below; tool-free json_schema requests only get their schema sanitized for the backend (see [issue 14](#14-runs-fail-recursion-limit-of-40-reached-fixed)). Other models and clients are untouched.

1. **Pre-call:** drops `response_format` and `tools[].function.strict`, so the model can call tools. It also truncates each tool result to 20,000 characters with a note telling the model to narrow its query. The sandbox does not limit tool output: one `execute_instant_query` returned about 1.8 MB and overflowed the 262,144-token context (`ContextWindowExceededError`, 4 of 4 runs).
2. **Post-call:** buffers the streamed turn. A turn with tool calls is passed through unchanged. A turn without tool calls is the final answer: the hook makes a second, non-streamed call with the original schema and no tools, asking the model to convert its answer, and replays the stream with the JSON in place of the answer text. If that call fails, the original answer is returned.
3. **Context budget:** the sandbox resends the whole history every turn. xe-serve serves 262,144 tokens, but measured runs (288 calls, 9 runs) peaked at 31K-148K with a median call of 32K and a fixed floor of about 17K (prompt plus 34 tool definitions). When the estimate (characters / 4) passes 75K tokens, the hook replaces the oldest tool results with a short note until it is under 50K. The newest 4 tool results are always kept, and results are elided in blocks of 4 so the engine's prefix cache is invalidated rarely. The limits are constants at the top of the hook. **Not yet observed live:** no test run has reached 75K since this was added, so it is only unit-tested.
4. **CRD alignment:** for the conversion call only, the hook patches the sandbox schema so it matches the `AnalysisResult` CRD. The sandbox schema is looser and each gap failed a run with `422 Unprocessable Entity`:

- `remediationPlan.actions` `minItems: 1` (the sandbox allows empty, but the CRD requires at least one action). Fixed `remediationPlan.actions: Required value`.
- `remediationPlan.risk` enum (`Low`/`Medium`/`High`/`Critical`) and `diagnosis.confidence` enum (`Low`/`Medium`/`High`), which the sandbox schema omits entirely. Without them the model invented values like `"Low-Medium"`. Fixed `risk: Unsupported value: "Low-Medium"`.
- `additionalProperties: false` on `remediationPlan` and `diagnosis` so the model cannot produce fields the CRD rejects.
- `maxItems: 10` on `options` and `maxItems: 50` on actions, to keep the CRD happy.
  The sandbox's own schema is untouched; the patch only applies to the conversion call's schema copy.
- `options[].rbac` must have at least one property (the CRD says to omit it for advisory-only options), but the model returns `rbac: {}`, `clusterScoped: []`, or invents keys such as `clusterRoles`, `policyRules` and `policies`. The API server prunes the unknown keys and then rejects the empty object with `422 ... rbac should have at least 1 properties`. Rules missing `apiGroups` (`status.options[0].rbac.clusterScoped[1].apiGroups: Required value`) fail the same way. The hook pins `rbac` to `namespaceScoped` and `clusterScoped` with `additionalProperties: false` in the conversion schema, then drops unknown keys, rules without all of `apiGroups`/`resources`/`verbs`/`justification`, and empty `rbac` objects. The core API group `[""]` is kept. A run that previously failed with this 422 now succeeds.

What did not work, for the record:

- Moving the schema into the system prompt and appending a "reply with only JSON" reminder to the last message. The sandbox prompts ask for a natural-language final message, and 7 of 7 runs ended with a markdown report (`Invalid JSON in structured output`).
- Removing `response_format` without a replacement: tool calls work, but the run fails on the prose final answer.

Test results with the two-phase hook (request "Check if there are any operators with pending InstallPlans"):

- **minItems-only fix** (risk/confidence not yet added): 1 of 2 runs succeeded. The other failed with `risk: Unsupported value: "Low-Medium"`.
- **full CRD alignment** (risk/confidence, additionalProperties, maxItems): **5 of 5 runs succeeded**. Every run found all 7 pending InstallPlans on the cluster and proposed `oc patch installplan ... approved:true` plans.

With the context budget and `analysisSeconds: 360`, 3 of 3 sequential runs succeeded in 90-120 seconds, each finding 7/7 InstallPlans with 3 options.

Timeouts: `Agent.spec.timeouts.analysisSeconds` is 900 (it was 180, then 360, then 600). Five runs started at the same moment all failed with `AgentTimeout` ("Agent exceeded its configured execution budget") at about 3 minutes, while the same request run one at a time takes 90-120 seconds. The likely cause is the runs queueing on the single vLLM instance, but that was not measured. Alert-triggered runs need more turns than that request, so they take longer.

- **Shell tool name:** the harness's shell tool is `execute` (argument `command`); it was `exec_command` (argument `cmd`) before v2.0.2, see [issue 14](#14-runs-fail-recursion-limit-of-40-reached-fixed). The skill instructions tell the model to run `bash` commands, so the model calls a tool named `bash`, or puts the whole command line in the name (`bash -c "..."`, `oc get pdb -n argocd -o yaml` with stray `</parameter>` markup, or a script name like `get_events.sh`), and the run fails with an unknown-tool error. The post-call hook rewrites those calls (streamed or not) to `execute` with `{"command": ...}`, and logs `rewrote shell tool call '...' to execute`. Calls to `execute` or the harness's other built-ins (`ls`, `grep`, `read_file`, ...) are untouched.
- **Turn steering:** alert runs investigate by calling many skill scripts and often did not conclude, so they failed with `Agent error: Max turns (N) exceeded` at 10, 20 and 30 turns. Raising `maxTurns` alone only delayed this. The pre-call hook counts earlier tool-calling turns: from 12 it appends a note asking the model to wrap up, and from 15 it removes `tools` and asks for the final analysis, so the normal JSON conversion runs. The thresholds are `NUDGE_AFTER_TURNS` and `FORCE_FINISH_AFTER_TURNS` at the top of the hook (tightened from 20/25 to 12/15 on 2026-12-29 to cut per-run load on the shared xe-serve engine). `Agent.spec.maxTurns` is 120 LangGraph super-steps (~60 tool turns; the unit changed in v2.0.2, see [issue 14](#14-runs-fail-recursion-limit-of-40-reached-fixed)), so the hook acts first either way. The hook logs `agentic run at N tool turns` when it steps in.
- **Generation limits:** every agentic request is capped at 8192 completion tokens (16384 for Qwen4, whose reasoning counts against the budget). For Qwen4 the hook defaults `chat_template_kwargs.reasoning_effort` to `low` — thinking stays on, because Qwen4 rejects `enable_thinking=false` combined with an effort other than `off`; other models get `enable_thinking=false`. The tool-free shaping/conversion calls get `reasoning_effort: off` instead (`SHAPING_REASONING_EFFORT`): they only re-serialize an analysis already reasoned out in the tool-calling turns, and under `response_format: json_schema` the default high effort makes them spend the whole completion budget thinking and emit zero content (see [issue 16](#16-guided-shaping-stalls-with-zero-output-tokens-fixed)). LiteLLM passes `chat_template_kwargs` through (`allowed_openai_params` in `litellm.yaml`), and xe-serve parses them natively.

Alert-triggered test (3 runs: `probefailure-argocd`, `probefailure-blackbox-exporter`, `poddisruptionbudgetlimit-argocd`), with all of the above: 3 of 3 `Succeeded`. Before turn steering the two ProbeFailure runs failed 3 times in a row with `Max turns`. One run sat in a single LLM call at turn 18 for about 14 minutes with vLLM idle (0 running, 0 waiting) and LiteLLM logging nothing, then completed. The cause was not found. The nudge was observed live (turns 15-17); the forced finish (turn 25) is unit-tested only.

Observed quality issues with `qwen3.6-35b-a3b`:

- One run misspelled an InstallPlan name (`install-j8cb7` instead of `install-j8cv7`).
- One run repeated the same 3 options 3×, producing 9 total options.
- Some runs suggested deleting InstallPlans. Execution approval is `Manual`, so review every plan before approving.

The LiteLLM key in `lightspeed-llm-credentials` has a model allowlist stored in LiteLLM's database (not in git). The alias must be added to it once, otherwise runs fail with `403 key_model_access_denied`: `POST /key/update` with the master key and `{"key": "<apitoken>", "models": ["qwen4-35b-a3b", "qwen4-35b-a3b-agentic"]}`.

The console cannot add MCP tools (issue 4), so console-started runs still have no MCP tools even with this workaround.

#### 2026-12-22 revalidation: xe-serve cutover

`qwen4-35b-a3b` moved from llama-swap/vLLM to the standalone xe-serve engine (v0.18.0) on 2026-12-22. The vLLM failure modes above no longer exist there, but the sandbox's request shape breaks differently. Probed against the serving build:

1. **`tools` + `response_format` is a hard HTTP 400** ("structured response_format cannot be combined with tools or stop strings") instead of vLLM's silent tool-call suppression. The hook's pre-call `response_format` pop is therefore more load-bearing than before: without it, every turn fails outright.
2. **`strict: true` tools are accepted** (no vllm#55152 equivalent); the hook keeps stripping it as a safety net.
3. **`response_format` schemas accept only a subset of JSON Schema.** The engine rejects `pattern`, `maxLength`, `minLength`, `minItems`, `maxItems`, `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum`, `multipleOf`, `minProperties`, `maxProperties`, `uniqueItems`, `patternProperties`, `dependencies`, `format`, `nullable`, `prefixItems`, `allOf`, `not`, `if`/`then`/`else` and tuple `items` — each even when it appears alone (`unsupported keyword <name>`). It accepts `type`, `properties`, `required`, `items` (object form), `enum`, `anyOf`, `oneOf`, `const`, `default`, `additionalProperties`, `$ref`/`$defs` and `title`/`description`. The AnalysisResult CRD is full of the rejected keywords, so every agentic run after the cutover died on the final tool-free shaping call with `400 ... unsupported keyword maxLength` (9 of 9 runs; the tool-calling phase itself worked — the last failing run had used 891K input tokens).

The hook's schema relaxation (which only dropped `maxLength`/`minLength` from strings that also carried a `pattern` — a vLLM/xgrammar workaround) was replaced by `_sanitize_schema`, which strips the full rejected set from every schema-bearing tool-free request (the harness's shaping calls and the hook's own conversion call; the AnalysisResult CRD still enforces the dropped constraints server-side). `_match_crd`'s injected `minItems`/`maxItems` are stripped too — they remain documented intent, `CONVERT_INSTRUCTION` still tells the model to list actions, and the CRD rejects empty action lists server-side.

### 6. `result CR missing options` (open)

The run status is `Failed` with reason `SandboxFailed` and message `result CR missing options` when the model returns `{"actionRequired": "True", "options": []}`. The operator rejects `actionRequired=True` with no options. It usually follows issue 4 or 5: the model cannot gather data, then marks action as required without proposing any. The sandbox step itself reports success, so the failure is only visible on the run, not in the sandbox logs.

### 7. `tokenUsage` always 0 (open)

Both `AgenticRun.status.tokenUsage` and `AnalysisResult.status.tokenUsage` are 0 on every run, including runs that clearly called the LLM. The sandbox itself logs `result: tokens=0`, so the operator and console are only passing on what the sandbox reports. A plausible cause is that the sandbox does not read usage from the LiteLLM response (for example when streaming without `stream_options.include_usage`), but this was not confirmed. Check LiteLLM's own spend logs or the `litellm_input_tokens` Prometheus metric for the real numbers.

### 8. Sandbox pod and logs deleted immediately (open)

The operator deletes the `ls-analysis-<uid>` pod the moment a step finishes (`Released bare pod`). Runs typically last 5 to 30 seconds. There is no setting to keep the pod, and `agenticOLS.sandboxMode: sandbox-claim` does not change that: per run the operator creates a `SandboxTemplate`, `SandboxWarmPool` and `SandboxClaim`, then logs `Released SandboxClaim, SandboxWarmPool, and SandboxTemplate` and deletes all of them about 6 seconds later. `terminalTTL` only controls how long the `AgenticRun` and result CRs are kept (14 days by default). The `agentic.openshift.io/templog-cleanup` finalizer suggests a temp-log mechanism, but no evidence of it working was found.

To read logs, tail the pod while it exists:

```bash
kubectl get pod -n openshift-lightspeed -w   # in one terminal
kubectl logs -f -n openshift-lightspeed ls-analysis-<uid>   # as soon as it appears
```

The agentic operator also logs the full result payload (`audit.analysis.completed`) on every run.

### 9. Console "Loading logs..." never finishes (open, upstream)

See [Troubleshooting](#console-shows-loading-logs-forever-for-an-agenticrun). A consequence of issue 8: the console plugin tries to tail a pod that no longer exists.

### 10. `disable_auth` patch lost on reconcile (fixed)

Resolved properly by the uid claim mapping in the Authentication CR (see [OIDC Auth Fix](#oidc-auth-fix)). The OLS app server now runs the stock `k8s` auth module against real TokenReviews, so no `olsconfig` ConfigMap hand-patches are needed and the operator runs at its normal replica count again. The `noop-with-token` stopgap is retired: it also dropped the user token (`NO_USER_TOKEN`), which had broken MCP cluster access. The uid mapping workaround itself was later reverted once the upstream user-ID validation fix shipped in operator v2.0.3.

### 11. MCP tools filtered (open, not analyzed)

The sandbox logs `Filtered MCP tool server=openshift tool=helm_install ... reason=missing_rbac_metadata` (also `pods_run`). The full list of tools that survive the filter was not captured, so it is not known whether `resources_list` (the tool the model mentions) is available to the agent.

### 12. Chat tool result fails the safety inspection (fixed)

See [Tool-Result Inspection Guardrail](#tool-result-inspection-guardrail). Symptom (vLLM era): a chat query that triggers an MCP tool ends with "Lightspeed stopped the operation because a tool result failed the safety inspection." The classifier's structured output request (`response_format: json_schema`, plain `qwen4-35b-a3b`) failed on vLLM, so every tool result was rejected. Workaround at the time: `spec.ols.guardrails.toolResultInspection.enabled: false` in `base/olsconfig.yaml`, which the operator renders into the ConfigMap. Fixed 2026-12-23: the xe-serve backend accepts the classifier's schema, and the flag is back to `true`.

### 13. Chat aborts: "Tool results exceeded the remaining token budget" (fixed)

Symptom: a multi-round chat query ends with "Tool results exceeded the remaining token budget. Please ask a more specific question." The app server logs show the tool loop running out of budget: `outcome=tool_result_budget_exceeded ... tool_remaining=4/64000 tools_exec_budget=0`.

Root cause: OLS budgets tool results at `toolBudgetRatio × contextWindowSize`. The model entry set `toolBudgetRatio: 0.5` but not `contextWindowSize`, so OLS used its 128k default and capped tool results at 64,000 tokens. The backend serves far more: xe-serve runs `qwen4-35b-a3b` with `--max-seq 262144` (see `kubernetes/llm/components/xe-serve/deployment.yaml`; on the retired vLLM backend this was `--max-model-len 229376`). A query accumulating ~57K tokens of tool results across 18 rounds exhausted the 64K budget and OLS aborted the turn.

Fix: `contextWindowSize: 262144` on the model in `base/olsconfig.yaml`, matching the engine's context. The tool budget rises to 0.5 × 262,144 = 131,072 tokens. `toolBudgetRatio` is already at its CRD maximum (0.5), so `contextWindowSize` is the only lever. Keep the two in lockstep: if the engine's `--max-seq` changes, update `contextWindowSize` too (higher risks `ContextWindowExceededError` from the backend; lower needlessly truncates turns).

Verify: after sync, run a query that previously failed and check the app server logs:

```bash
kubectl logs -l app.kubernetes.io/name=lightspeed-service-api -n openshift-lightspeed --tail=200 | grep "Token budget"
```

The budget line should read `.../<new total>` (e.g. `total_used=.../262144`) and no `tool_result_budget_exceeded` outcome should appear.

### 14. Runs fail: "Recursion limit of 40 reached" (fixed)

Since the lightspeed operator v2.0.2 upgrade (rolled out 2026-12-11), every agentic run failed the analysis step with `Agent error: Recursion limit of 40 reached without hitting a stop condition` (LangGraph `GRAPH_RECURSION_LIMIT`). 17 of 17 retained AnalysisResults failed; no run reached a final answer.

Root cause, verified against the sandbox's `lightspeed-agent-base` v0.1.2 source: the new sandbox image consolidates all runs onto one DeepAgents/LangGraph harness (upstream decision `0003-single-deepagents-harness`), and `Agent.spec.maxTurns` is passed 1:1 as LangGraph's `recursion_limit`, which counts _super-steps_: ~2 per tool-calling turn (model node + tools node), plus extra nodes for `write_todos` planning and `task` subagent calls. So 40 was really ~15-20 turns, half the old budget — the runs did not need more than 40 turns, the budget's unit changed. Three harness changes compounded it:

- The turn-steering hook ([issue 5](#5-model-never-calls-tools-backend-bugs-workaround)) could no longer fire in time: the graph died at ~turn 20, before the force-finish at 25. Zero `agentic run at N tool turns` log lines in the 24h before the fix.
- The shell tool was renamed from `exec_command` (argument `cmd`) to `execute` (argument `command`), and `ls`/`grep` became legitimate built-in tools (`ls`, `read_file`, `write_file`, `edit_file`, `delete`, `glob`, `grep`, `execute`, `write_todos`, `task`). The hook rewrote valid `ls` calls to the nonexistent `exec_command` (`rewrote shell tool call 'ls' to exec_command` in the LiteLLM logs), burning steps on unknown-tool errors.
- The harness ends runs with tool-free "shaping" calls that preserve the output schema verbatim, and vLLM's xgrammar rejects a `pattern` combined with `maxLength`/`minLength` on the same string (HTTP 400 `No compatible structured output backend was found...`). One run (`nodebondingdegraded-openshift-monitoring-4da36398`) died directly from that 400 instead of the recursion limit. Probes against the serving vLLM confirmed the failure matrix: pattern alone OK, length alone OK, enum OK, `json_object` OK; pattern + `maxLength` and pattern + `minLength` fail at any nesting depth.

Fixes (all in this repo):

- `components/agentic/agent.yaml`: `maxTurns: 40 → 120` (the sandbox validates 1-500). ~60 tool turns of headroom; the hook's nudge (20) and force-finish (25) still fire first, so the hook remains the effective cap, as before.
- `kubernetes/llm/components/litellm/strip_agentic_params.py`:
  - Shell-style calls are rewritten to `execute` with `{"command": ...}`; calls that already use a built-in tool are left alone; `ls`/`grep` dropped from the CLI-command rewrite list.
  - Tool-free json_schema calls get their schema sanitized in place: originally `maxLength`/`minLength` were dropped from strings that also carried a `pattern`; since the 2026-12-22 xe-serve cutover the hook drops every JSON Schema keyword the engine rejects (the full list and probe results are in the [issue 5](#5-model-never-calls-tools-backend-bugs-workaround) revalidation). The AnalysisResult CRD still enforces the dropped constraints server-side, and its patterns are on operator-written fields only, so nothing is lost.

Upstream mismatch worth reporting: the Agent CRD documents `maxTurns` as "the maximum number of tool-use turns", but the DeepAgents harness uses it as LangGraph's `recursion_limit` in super-steps.

### 15. Runs stopped: "A possible security issue was detected in the tool output" (fixed)

Recurring `ToolResultSafetyInspectionFailed` condition (the run is stopped for "safety") with no actual detection. The condition has three distinct paths, all confirmed against preserved sandbox logs (`agentic.openshift.io/preserve-sandbox: "true"` keeps the pod for diagnosis):

1. **A 403 error string read as an attack.** The `openshift-mcp-server` `get_alerts` tool authenticates with the sandbox's own token and calls the Alertmanager API. Sandbox service accounts (`ls-anl-*`) had no such permission, so the tool result was literally `failed to get alerts: ... (status 403): {}`. The classifier read that as `category: "data_exfiltration"`, `outcome: malicious` and stopped the run. Fixed in `components/agentic/rbac.yaml` by binding the namespace service-account group to the operator-owned `monitoring-alertmanager-view` Role; `get_alerts` then returns real alerts (`alertCount: 14+`).
2. **Classifier output outside its own enum.** The classifier emitted `category: "data_exfiltration"` while its schema declared an uppercase member, the harness rejected all three attempts and failed closed. Fixed in the LiteLLM hook (`_canonical_enum`, case-insensitive match onto the declared enum; unknown values are never coerced).
3. **The classifier call itself erroring** (`inspection.outcome=classifier_error`) — the harness treats a classifier failure as a detection and stops the run, regardless of whether anything was flagged.

Because of path 3, the guardrail is disabled in `base/olsconfig.yaml` (`spec.ols.guardrails.toolResultInspection.enabled: false`). With the guardrail on, a false positive is indistinguishable from a real detection — the run just stops. With it off, analysis completes; the RBAC fix removed the false-positive trigger that mattered in practice. Re-enable once the classifier produces schema-valid verdicts end-to-end.

### 16. Guided shaping stalls with zero output tokens (fixed)

Alert-triggered runs completed the tool-calling phase but never persisted a result. Replaying the shaping request first exposed a reasoning-budget problem: with the model's default `reasoning_effort: high`, a `json_schema` call used its entire completion budget for reasoning and emitted no content. Setting `SHAPING_REASONING_EFFORT = "off"` made that replay return JSON in about 12 seconds, but did not eliminate the live stalls.

In `verify09`, three identical guided-decoding calls each had `prompt_tokens=4194`, `completion_tokens=0`, and ran for the full 150-second timeout; healthy tool-calling turns on the same backend were decoding at 100-270 tokens/second. Guided `json_schema` decoding also failed to enforce the schema in `verify08`, so it imposed the stall risk without guaranteeing valid output.

The harness's tool-free shaping calls and the hook's own conversion call now use `response_format: {"type": "json_object"}`. The CRD-aligned schema and an explicit required-field checklist move into the prompt, while the hook retains the aligned schema for response cleanup. Generic JSON mode still guarantees parseable JSON; `_clean_crd_json` restores the AnalysisResult contract instead of relying on guided decoding.

The agentic model's LiteLLM timeout is 150 seconds with `num_retries: 0` because the sandbox's OpenAI client already retries. `Agent.spec.timeouts.analysisSeconds` is 1800: successful investigation work approaches the former 900-second budget before adding any stall time.

### 17. Final JSON misses harness-required fields (fixed)

The analysis can finish and return parseable JSON yet still fail with `SandboxFailed: Structured output does not match configured schema`. `verify08` omitted `remediationPlan.description` and action `description`/`type`; `verify10` omitted `options[].rbac`. The harness's current output schema requires top-level `actionRequired` and `options`, plus `title`, `diagnosis`, `remediationPlan`, `rbac`, and `verification` on every option. Plans require `description`, `actions`, and `reversible`; actions require `command`, `type`, and `description`.

RBAC has a second constraint: the CRD requires a non-empty object and at least one rule per declared scope. Advisory options whose actions edit a Git repository, resize hardware externally, or only read cluster state therefore cannot pass with `rbac: null` or `{}`. The harness also requires `namespace` on every `namespaceScoped` rule even though the CRD does not.

Response cleanup is now authoritative for the contract: it prunes unknown and null fields, canonicalizes declared enum values, and backfills missing required scalars and diagnosis/verification objects. `_ensure_rbac` derives complete rules from each option's own `oc`/`kubectl` commands when the model leaves RBAC empty. Read rules are the fallback for read-only or external options because execution remains human-approved. Rules without a concrete namespace become `clusterScoped`, which is valid for namespaced resources through a ClusterRole and satisfies both schemas.

The real `verify08` and `verify10` model outputs, plus a degenerate missing-fields fixture, pass both the harness output schema and the live AnalysisResult CRD status schema after cleanup.

**End-to-end verification:** `verify11` finished with `Analyzed=True`, reason `Succeeded`, and persisted `highoverallcontrolplanecpu-openshift-kube-apiserver-verify11-an`. Its status has `actionRequired: True` and three options, each with `High` confidence, a populated verification plan, concrete actions, and non-empty RBAC. The recommended control-plane taint option derived `nodes/patch` for `server-1`, `server-2`, and `server-3`; the external hardware-scale-up option correctly retained a `nodes/get` verification rule. LiteLLM logged `agentic shaping call rewritten to json_object`, and the shaping call completed without a timeout. Execution remains manual; no remediation was applied.

## Troubleshooting

### Console shows "Loading logs..." forever for an AgenticRun

The console plugin (`lightspeed-agentic-console-rhel9`) tries to tail logs from the sandbox pod. The operator releases that pod when the stage finishes, so the request fails with `pods "ls-analysis-<uid>" not found`. This looks like an upstream console plugin bug and cannot be fixed in this repo.

The results are not lost. Read them from the CRs instead:

```bash
kubectl get analysisresults -n openshift-lightspeed
kubectl get analysisresult <name> -n openshift-lightspeed -o yaml
```

### `ValueError: Invalid user ID`

Properly fixed upstream: lightspeed-service accepts bounded opaque user IDs since PR #3186, bundled in lightspeed-operator v2.0.3+ (see [OIDC Auth Fix](#oidc-auth-fix)). The uid claim mapping workaround was reverted on 2026-12-20. If the error returns, check the operator version (`kubectl get csv -n openshift-lightspeed` — must be ≥ 2.0.3) and confirm the Authentication CR does _not_ carry a `uid` claim mapping; the mapping is gone by design.

### Operator reverting ConfigMap changes

The `olsconfig` ConfigMap is operator-managed: the operator rebuilds it from `base/olsconfig.yaml` on every reconciliation, so hand edits are always lost. Do not scale the operator down to keep them. Put the setting in the CR instead, and if the CRD has no field for it, the fix belongs outside OLS (that is what the [OIDC Auth Fix](#oidc-auth-fix) does).

### No User/Identity objects created

OKD 5.x `type: OIDC` does not create OpenShift User/Identity objects. The upstream OIDC `sub` flows directly through the TokenReview, which is why the UUID check fails.

### "A tool result failed the safety inspection"

See [issue 15](#15-runs-stopped-a-possible-security-issue-was-detected-in-the-tool-output-fixed) and the [Tool-Result Inspection Guardrail](#tool-result-inspection-guardrail) section. The guardrail is currently **disabled** in `base/olsconfig.yaml`. If you re-enable it and the condition returns, check in this order: whether `get_alerts` (or any other MCP tool) is returning an error string — a 403/4xx body is the most common false-positive trigger — and whether the classifier span's `inspection.outcome` is `malicious`, `classifier_error`, or the attempts were simply rejected.
