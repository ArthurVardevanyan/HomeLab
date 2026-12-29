"""LiteLLM hook: make OpenShift Lightspeed agentic runs work on xe-serve.

The Lightspeed agentic sandbox sends every turn with both `tools` and
`response_format` (json_schema), and marks its built-in tools `strict: true`.
The backend is xe-serve (native Level-Zero engine, components/xe-serve/),
which breaks the sandbox's request shape in two ways (probed against the
serving v0.18.0 build on 2026-12-22):

1. `response_format` combined with `tools` is rejected outright with HTTP 400
   "structured response_format cannot be combined with tools or stop strings"
   — every turn would fail. (The retired vLLM backend instead silently
   suppressed tool calls, vllm-project/vllm#39929.)
2. `response_format` schemas are accepted only for a subset of JSON Schema
   keywords. The engine rejects `pattern`, `maxLength`, `minLength`,
   `minItems`, `maxItems`, `minimum`, `maximum`, `exclusiveMinimum`,
   `exclusiveMaximum`, `multipleOf`, `minProperties`, `maxProperties`,
   `uniqueItems`, `patternProperties`, `dependencies`, `format`, `nullable`,
   `prefixItems`, `allOf`, `not`, `if`/`then`/`else` and tuple `items`, each
   even when it appears alone, with HTTP 400 "unsupported keyword <name>".
   The sandbox's `final_output` schema (derived from the AnalysisResult CRD)
   is full of them.

`tools[].function.strict` is accepted by xe-serve (no vllm#55152 equivalent);
the hook still strips it as a safety net.

Only model names ending in `-agentic` are touched, and only requests that carry
tools. Every other model alias and client is untouched.

Phase 1 (pre-call): drop `response_format` and `tools[].function.strict`, so
the model can call tools freely. Tool results are capped at
MAX_TOOL_RESULT_CHARS because the sandbox does not limit them (one Prometheus
query returned ~1.8 MB and overflowed the 262k-token context). The whole
history is then compacted to a token budget by `_compact_history`.

Phase 2 (post-call): if the model's turn contains tool calls, it is passed
through unchanged. If it has no tool calls, it is the final answer. Prompt
instructions alone did not make the model answer in JSON, so the hook makes a
second call with the original `response_format` (sanitized for the backend,
see below) and no tools, asking the model to convert its answer, and returns
that JSON instead.

Since sandbox v2.0.2 the runs use the DeepAgents/LangGraph harness, which
changes three things the hook adapts to:

- `Agent.spec.maxTurns` maps 1:1 to LangGraph's `recursion_limit`, counted in
  super-steps (~2 per tool-calling turn), so the old budget of 40 was really
  ~15-20 turns and every run died with GRAPH_RECURSION_LIMIT before the turn
  steering below could fire. The Agent CR raises it to 120; the steering stays
  the effective cap, as before.
- The shell tool is `execute` with a `command` argument (built-ins: `ls`,
  `read_file`, `write_file`, `edit_file`, `delete`, `glob`, `grep`, `execute`,
  `write_todos`, `task`), not `exec_command` with `cmd`. Shell-style calls are
  rewritten to `execute`, and calls that already use a built-in are left alone.
- The harness ends runs with tool-free "shaping" calls that carry the output
  schema as `response_format=json_schema` (guided decoding). xe-serve's guided
  decoding is a liability here: it intermittently hangs compiling the grammar
  for the large AnalysisResult schema, producing zero tokens for the whole
  request timeout (verify06/07 stalls, verify09's 408 `SandboxFailed`), and it
  does not actually enforce the schema either (verify08 emitted schema-
  violating JSON through that path). So shaping calls are aligned with the CRD
  (`_match_crd`) and then rewritten to `json_object` with the schema moved into
  the prompt (`_use_json_object_shaping`): `json_object` uses a trivial
  generic-JSON grammar (no hang) and still guarantees parseable JSON. Their
  output is cleaned (`_clean_crd_json`) — pruned to the schema, enums
  canonicalized, nulls dropped, and CRD-required fields backfilled — because
  the sandbox schema is looser than the CRD and shaping output that violated it
  (`confidence: "high"`, `rbac: {}`, missing `description`/`type`) failed the
  run with HTTP 422 or a schema-validation `SandboxFailed`. Both the hook's own
  conversion call and the harness's shaping calls go through the same path.
  (`_sanitize_response_format` is retained for reference: it documents the
  schema keywords xe-serve's guided decoding rejects, and is needed again only
  if guided decoding is ever re-enabled.)
"""

import copy
import json
import re
import shlex
from typing import Any

from litellm._logging import verbose_proxy_logger as logger
from litellm.integrations.custom_logger import CustomLogger

AGENTIC_SUFFIX = "-agentic"
METADATA_KEY = "agentic_response_format"
# Where the CRD-aligned shaping schema is stashed when a tool-free shaping call
# is rewritten from json_schema (guided decoding) to json_object. Kept separate
# from METADATA_KEY so the post-call hooks clean the answer in place instead of
# re-invoking `_convert_to_json`.
SHAPING_SCHEMA_KEY = "agentic_shaping_schema"

MAX_TOOL_RESULT_CHARS = 20000
TRUNCATION_NOTE = (
    "\n\n[TRUNCATED: output was {total} characters, only the first {kept} are "
    "shown. Narrow the query (filters, label selectors, limit, specific "
    "namespace) and try again.]"
)

# Context budget. xe-serve serves 262,144 tokens, but real runs peak at 30-150K
# (median call 32K, fixed floor ~17K for the prompt and 34 tool definitions).
CHARS_PER_TOKEN = 4
CONTEXT_TRIGGER_TOKENS = 75000
CONTEXT_TARGET_TOKENS = 50000
KEEP_RECENT_TOOL_RESULTS = 4
ELIDE_BLOCK = 4
ELIDED_NOTE = (
    "[Older tool result removed to keep the context small. Re-run the tool "
    "if you still need this data.]"
)

# A single turn (reasoning + tool call) is normally well under 4K tokens. With no
# cap and a 262K context, one degenerate generation can run for many minutes and
# hold the whole run until AgentTimeout, so cap every agentic request.
MAX_COMPLETION_TOKENS = 8192

# Qwen4 thinks by default, so agentic runs set reasoning_effort=low instead of
# disabling thinking. Reasoning counts against the completion budget, so give
# those turns more room to finish thinking and still emit the tool call.
QWEN4_MARKER = "qwen4"
QWEN4_MAX_COMPLETION_TOKENS = 16384
QWEN4_DEFAULT_EFFORT = "low"

# The tool-free shaping/conversion calls — which only re-serialize an analysis
# already reasoned out in the tool-calling turns — get reasoning OFF entirely,
# not low. Under response_format json_schema the default high effort makes them
# spend the whole completion budget thinking and emit zero content before any
# JSON (observed 4095/4096 tokens reasoning, 0 content -> silent AgentTimeout;
# probed against the serving v0.19.0 build 2026-12-25). With it off they emit
# valid JSON directly (~1.5k tokens, finish=stop, seconds).
SHAPING_REASONING_EFFORT = "off"

# Turn steering. The sandbox's own budget just fails the run (in the DeepAgents
# harness it is LangGraph's recursion_limit, ~2 super-steps per tool-calling
# turn), and the model tends to keep calling skill scripts instead of
# concluding. Count the tool-calling turns so far, ask the model to wrap up,
# and past a point remove the tools so it has to answer (the JSON conversion
# then runs as usual). With Agent.spec.maxTurns at 120 (~60 tool turns of
# headroom) these fire well before the recursion limit. Tightened 2026-12-29
# (20/25 -> 12/15): agentic runs are the lowest-priority traffic on the
# shared xe-serve engine, so shorter runs mean fewer LLM calls and less
# GPU occupancy per run; alert runs investigated with many skill scripts
# and rarely needed more than a dozen turns to conclude.
NUDGE_AFTER_TURNS = 12
FORCE_FINISH_AFTER_TURNS = 15
NUDGE_NOTE = (
    "[Investigation budget: you have used {turns} tool-calling steps. Wrap up "
    "soon. Only run another command if it is essential to the diagnosis, then "
    "write your final analysis.]"
)
FORCE_NOTE = (
    "[Investigation budget exhausted after {turns} steps. Tools are no longer "
    "available. Write your final analysis now from the evidence gathered so far, "
    "and state clearly anything you could not verify.]"
)

CONVERT_INSTRUCTION = (
    "Convert your final answer above into the required JSON structure. Keep "
    "every finding, diagnosis, and remediation action. Every remediation plan "
    "must list its concrete actions. Return only the JSON object."
)


def _truncate(text: str) -> str:
    if len(text) <= MAX_TOOL_RESULT_CHARS:
        return text
    note = TRUNCATION_NOTE.format(total=len(text), kept=MAX_TOOL_RESULT_CHARS)
    return text[:MAX_TOOL_RESULT_CHARS] + note


# Shell tool names models invent. The DeepAgents harness registers the shell
# capability as `execute` with a `command` argument, and an unknown tool name
# is fatal. The `investigate-alert` skill tells the model to run
# `bash scripts/query-alert.sh ...`, so Qwen calls a tool named `bash` (or even
# a tool whose *name* is the whole command line).
SHELL_TOOL_NAMES = frozenset(
    ("bash", "shell", "sh", "zsh", "fish", "run_shell", "exec_command", "execute_command", "run_command")
)
# Built-in tools of the DeepAgents harness (FilesystemMiddleware, todos and
# subagents). A call that uses one of these names as-is is valid and must not
# be rewritten. Note `ls` and `grep` are built-ins now; they used to be
# CLI-command names the hook rewrote to the shell tool.
BUILTIN_TOOL_NAMES = frozenset(
    (
        "ls",
        "read_file",
        "write_file",
        "edit_file",
        "delete",
        "glob",
        "grep",
        "execute",
        "write_todos",
        "task",
    )
)
# Qwen sometimes puts the whole command line in the tool name, with its own
# tool-call markup leaking in (`oc get pdb -n argocd -o yaml\n</parameter>`).
CLI_COMMANDS = frozenset(
    ("oc", "kubectl", "jq", "find", "cat", "curl", "head", "tail", "echo", "awk", "sed")
)
MARKUP_RE = re.compile(r"</?(?:parameter|function|tool_call|invoke)[^>]*>")
SHELL_TOOL_TARGET = "execute"
# Argument keys that may carry the command in the model's call; all are
# renamed to the target tool's `command` argument.
SHELL_CMD_KEYS = ("cmd", "script", "code", "cmd_str", "commandline")


SCRIPT_NAME_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


def _script_call(name: str, arguments: str | None) -> tuple[str, str] | None:
    """The model used a skill script name (get_events.sh) as the tool name.

    Only plain file names are rewritten, and the name and every argument are
    shell-quoted, so model output cannot inject extra shell syntax.
    """
    if not SCRIPT_NAME_RE.match(name):
        return None
    try:
        parsed = json.loads(arguments or "")
    except ValueError:
        parsed = (arguments or "").strip()
    if isinstance(parsed, dict):
        args = [str(v) for v in parsed.values() if isinstance(v, (str, int))]
    elif isinstance(parsed, list):
        args = [str(v) for v in parsed]
    elif isinstance(parsed, str) and parsed:
        args = shlex.split(parsed) if parsed.count('"') % 2 == 0 and parsed.count("'") % 2 == 0 else [parsed]
    else:
        args = []
    quoted_args = " ".join(shlex.quote(a) for a in args)
    if "/" in name:
        cmd = f"bash {shlex.quote(name)} {quoted_args}"
    else:
        finder = f"find / -name {shlex.quote(name)} -path '*skills*' 2>/dev/null | head -1"
        cmd = f'bash "$({finder})" {quoted_args}'
    return SHELL_TOOL_TARGET, json.dumps({"command": cmd.strip()})


def _normalize_shell_call(name: str | None, arguments: str | None) -> tuple[str, str] | None:
    """Return (execute, arguments_json) for a shell-style tool call.

    Returns None when the call is not shell-style, already correct, or is a
    call to one of the harness's built-in tools.
    """
    name = (name or "").strip()
    if not name or name == SHELL_TOOL_TARGET:
        return None
    first = name.split(None, 1)[0].lower()
    if name in BUILTIN_TOOL_NAMES:
        return None
    if first in CLI_COMMANDS or first in BUILTIN_TOOL_NAMES:
        # A built-in name only reaches here with extra text (the model put a
        # whole command line in the tool name), so rewrite it as a shell call.
        cmd = MARKUP_RE.sub("", name).strip()
        return SHELL_TOOL_TARGET, json.dumps({"command": cmd})
    if " " not in name and (name.endswith(".sh") or "/" in name):
        return _script_call(name, arguments)
    if first not in SHELL_TOOL_NAMES:
        return None

    raw = (arguments or "").strip()
    parsed: Any = None
    if raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = raw  # plain text arguments, treat as the command itself

    if " " in name:
        # The model put the whole command line in the tool name.
        args: dict = {"command": name}
        if isinstance(parsed, dict):
            for key, value in parsed.items():
                if key not in SHELL_CMD_KEYS and key != "command":
                    args[key] = value
    elif isinstance(parsed, dict):
        args = dict(parsed)
        for key in SHELL_CMD_KEYS:
            if key in args and "command" not in args:
                args["command"] = args.pop(key)
            else:
                args.pop(key, None)
    elif isinstance(parsed, list):
        args = {"command": " ".join(str(part) for part in parsed)}
    elif isinstance(parsed, str):
        args = {"command": parsed}
    else:
        return None  # nothing to run

    if isinstance(args.get("command"), list):
        args["command"] = " ".join(str(part) for part in args["command"])
    return SHELL_TOOL_TARGET, json.dumps(args)


def _patch_message_tool_calls(message: Any) -> int:
    """Non-streaming: rewrite shell-style tool calls on a response message."""
    patched = 0
    for call in getattr(message, "tool_calls", None) or []:
        function = getattr(call, "function", None)
        if function is None:
            continue
        result = _normalize_shell_call(getattr(function, "name", None), getattr(function, "arguments", None))
        if result:
            logger.warning("rewrote shell tool call %r to %s", (function.name or "")[:80], result[0])
            function.name, function.arguments = result
            patched += 1
    return patched


def _patch_stream_tool_calls(chunks: list) -> int:
    """Streaming: rebuild each tool call from all its chunks, then rewrite it.

    A tool call's name and arguments are split across chunks, so it can only be
    judged once the whole turn is buffered. The corrected name and arguments are
    written into the first chunk of the call and later chunks are blanked.
    """
    calls: dict[int, dict] = {}
    for chunk in chunks:
        choice = _first_choice(chunk)
        delta = getattr(choice, "delta", None) if choice else None
        for call in getattr(delta, "tool_calls", None) or []:
            function = getattr(call, "function", None)
            if function is None:
                continue
            index = getattr(call, "index", 0) or 0
            entry = calls.setdefault(index, {"name": "", "args": "", "first": function, "rest": []})
            if getattr(function, "name", None):
                entry["name"] += function.name
            if getattr(function, "arguments", None):
                entry["args"] += function.arguments
            if function is not entry["first"]:
                entry["rest"].append(function)

    patched = 0
    for entry in calls.values():
        result = _normalize_shell_call(entry["name"], entry["args"])
        if not result:
            continue
        logger.warning("rewrote shell tool call %r to %s", entry["name"][:80], result[0])
        entry["first"].name, entry["first"].arguments = result
        for function in entry["rest"]:
            function.arguments = ""
        patched += 1
    return patched


async def _collect_stream(response: Any) -> tuple[list, bool, list[str]]:
    """Buffer a streamed turn. Returns (chunks, has_tool_calls, answer_parts)."""
    chunks: list[Any] = []
    has_tool_calls = False
    answer_parts: list[str] = []
    async for chunk in response:
        chunks.append(chunk)
        choice = _first_choice(chunk)
        delta = getattr(choice, "delta", None) if choice else None
        if delta is None:
            continue
        if getattr(delta, "tool_calls", None):
            has_tool_calls = True
        if getattr(delta, "content", None):
            answer_parts.append(delta.content)
    return chunks, has_tool_calls, answer_parts


def _replay_with_content(chunks: list, content: str):
    """Yield buffered chunks with the answer text replaced by `content`.

    The first content-bearing chunk carries the text; later content chunks are
    blanked. Role, reasoning, finish_reason and usage chunks pass through
    untouched. Used to hand the converted/cleaned JSON back to the harness in
    place of the model's raw answer text.
    """
    injected = False
    for chunk in chunks:
        choice = _first_choice(chunk)
        delta = getattr(choice, "delta", None) if choice else None
        if delta is not None and getattr(delta, "content", None):
            delta.content = "" if injected else content
            injected = True
        elif delta is not None and not injected and getattr(choice, "finish_reason", None):
            delta.content = content
            injected = True
        yield chunk


# --- Streaming path ---
def _truncate_tool_results(messages: list) -> None:
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "tool":
            continue
        content = message.get("content")
        if isinstance(content, str):
            message["content"] = _truncate(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    part["text"] = _truncate(part["text"])


def _estimate_tokens(messages: list, tools: Any) -> int:
    try:
        chars = len(json.dumps(messages, default=str)) + len(json.dumps(tools, default=str))
    except (TypeError, ValueError):
        return 0
    return chars // CHARS_PER_TOKEN


def _tool_result_indexes(messages: list) -> list:
    return [
        i
        for i, m in enumerate(messages)
        if isinstance(m, dict)
        and m.get("role") == "tool"
        and m.get("content") != ELIDED_NOTE
    ]


def _compact_history(messages: list, tools: Any) -> int:
    """Keep the prompt under CONTEXT_TRIGGER_TOKENS by eliding old tool results.

    The sandbox resends the whole history on every turn and has no limit of its
    own. Once the estimate passes CONTEXT_TRIGGER_TOKENS, the oldest tool
    results are replaced with a short note until it is under
    CONTEXT_TARGET_TOKENS. The newest KEEP_RECENT_TOOL_RESULTS are never
    touched, and system, user and assistant messages are kept as they are.
    Elision is rounded up to blocks of ELIDE_BLOCK results, so the prompt
    prefix only changes every few turns and the engine's prefix cache stays useful.
    """
    if _estimate_tokens(messages, tools) <= CONTEXT_TRIGGER_TOKENS:
        return 0
    candidates = _tool_result_indexes(messages)[:-KEEP_RECENT_TOOL_RESULTS]
    elided = 0
    for i in candidates:
        message = messages[i]
        if elided % ELIDE_BLOCK == 0 and _estimate_tokens(messages, tools) <= CONTEXT_TARGET_TOKENS:
            break
        message["content"] = ELIDED_NOTE
        elided += 1
    return elided


def _saved_response_format(request_data: dict) -> Any:
    metadata = request_data.get("metadata")
    if isinstance(metadata, dict):
        return metadata.get(METADATA_KEY)
    return None


def _rbac_rules() -> dict:
    str_list = {"type": "array", "items": {"type": "string"}, "minItems": 1}
    rule = {
        "type": "object",
        "properties": {
            "apiGroups": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "resources": str_list,
            "verbs": str_list,
            "resourceNames": str_list,
            "namespace": {"type": "string"},
            "justification": {"type": "string", "minLength": 1},
        },
        "required": ["apiGroups", "resources", "verbs", "justification"],
        "additionalProperties": False,
    }
    return {"type": "array", "items": rule}


# The CRD only accepts these two keys. The model invented `clusterRoles`, which
# the API server prunes, leaving an empty rbac object and a 422.
RBAC_SCHEMA = {
    "type": "object",
    "properties": {"namespaceScoped": _rbac_rules(), "clusterScoped": _rbac_rules()},
    "additionalProperties": False,
}

RISK = {"type": "string", "enum": ["Low", "Medium", "High", "Critical"]}
CONFIDENCE = {"type": "string", "enum": ["Low", "Medium", "High"]}


def _close_object(obj: dict, extra: dict) -> None:
    """Add CRD-only fields and forbid any other free-form keys."""
    obj.setdefault("properties", {}).update(extra)
    obj["additionalProperties"] = False


def _match_crd(response_format: dict) -> dict:
    """Align the sandbox schema with the AnalysisResult CRD.

    The sandbox schema is looser than the CRD the operator writes to, and each
    gap failed a run with `422 Unprocessable Entity`:

    - `remediationPlan.actions` may be empty, but the CRD requires minItems 1.
      (The schema is sent to the model in the prompt via json_object shaping,
      so the injected bounds stay in the prompt as guidance; the CRD still
      rejects empty actions server-side, and the shaping instruction tells the
      model to list concrete actions.)
    - The CRD has `remediationPlan.risk` and `diagnosis.confidence` enums the
      sandbox schema omits, so the model invented values such as "Low-Medium".
      (The shaping instruction carries these enums, and `_canonical_enum` maps
      case-variants back onto the declared values at cleanup.)
    - The CRD requires `options[].rbac` to have at least one property (it must
      be omitted for advisory-only options), but the model emitted `rbac: {}`.
      That one is fixed after conversion by `_drop_empty_rbac`, because forcing
      a minimum would push the model to invent RBAC for advisory options.
    """
    fixed = copy.deepcopy(response_format)
    try:
        schema = fixed["json_schema"]["schema"]
        options = schema["properties"]["options"]
        options.setdefault("maxItems", 10)
        option = options["items"]["properties"]
        option["rbac"] = copy.deepcopy(RBAC_SCHEMA)
        plan = option["remediationPlan"]
        plan["properties"]["actions"].setdefault("minItems", 1)
        plan["properties"]["actions"].setdefault("maxItems", 50)
        _close_object(plan, {"risk": RISK})
        _close_object(option["diagnosis"], {"confidence": CONFIDENCE})
        if isinstance(schema["properties"].get("diagnosis"), dict):
            _close_object(schema["properties"]["diagnosis"], {"confidence": CONFIDENCE})
    except (KeyError, TypeError) as exc:
        logger.warning("could not align response_format with the CRD (%r); keys: %s", exc,
                       list(((response_format.get("json_schema") or {}).get("schema") or {}).get("properties", {})))
    return fixed


def _shaping_schema_instruction(response_format: dict) -> str:
    """Prompt instruction carrying the shaping schema, used when the call is
    rewritten to `json_object` so the model still knows the target structure."""
    schema = (response_format.get("json_schema") or {}).get("schema")
    if schema is None:
        return CONVERT_INSTRUCTION
    return (
        "Convert your final answer above into a single JSON object that conforms "
        "to the JSON Schema below. Keep every finding, diagnosis, and remediation "
        "action. Use the exact property names and include every required field, "
        "and return only the JSON object with no surrounding prose.\n\n"
        "Required fields (the schema rejects the result without them):\n"
        "- Every option: title, diagnosis, remediationPlan, rbac, verification.\n"
        "- remediationPlan: description, actions, reversible.\n"
        "- Every action: command, type, description.\n"
        "- verification: description.\n"
        "- rbac: must be NON-EMPTY with at least one complete rule (apiGroups, "
        "resources, verbs, justification). Derive rules from the option's "
        "commands using the write-verb mapping. For an option whose actions are "
        "read-only or run outside the cluster (e.g. editing a Git repo, resizing "
        "hardware via BMC), include a read rule for the resources its "
        "diagnostic/verification commands inspect (e.g. nodes, pods) so rbac is "
        "never empty.\n\nJSON Schema:\n" + json.dumps(schema)
    )


def _use_json_object_shaping(data: dict, aligned: dict) -> None:
    """Rewrite a tool-free shaping call from guided decoding to `json_object`.

    xe-serve's guided decoding (`response_format=json_schema`) compiles a grammar
    for the large AnalysisResult schema and intermittently hangs producing ZERO
    tokens for the whole 150s request timeout (verify06/07 stalls, and verify09's
    `SandboxFailed`: three identical prompt=4194 calls each returned 408 after
    150s with completion=0). It also does not actually enforce the schema —
    verify08 emitted schema-violating JSON through this same path. `json_object`
    mode uses a trivial generic-JSON grammar (no expensive compilation, no hang)
    and still guarantees parseable JSON, so the schema moves into the prompt and
    `_clean_crd_json` restores CRD validity (prune, enum canonicalization, null
    pruning, required-field backfill). The aligned schema is stashed under
    SHAPING_SCHEMA_KEY for that cleaning step.
    """
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        data["metadata"] = metadata
    metadata[SHAPING_SCHEMA_KEY] = aligned
    data["response_format"] = {"type": "json_object"}
    messages = data.get("messages")
    if isinstance(messages, list):
        messages.append({"role": "user", "content": _shaping_schema_instruction(aligned)})


def _cleaning_response_format(data: Any) -> Any:
    """The schema to clean shaping output against.

    When a shaping call was rewritten to `json_object`, the CRD-aligned schema
    lives under SHAPING_SCHEMA_KEY; return it so `_prune_to_schema` and enum
    canonicalization still apply. Otherwise fall back to the request's own
    `response_format`.
    """
    if isinstance(data, dict):
        metadata = data.get("metadata")
        if isinstance(metadata, dict):
            saved = metadata.get(SHAPING_SCHEMA_KEY)
            if saved is not None:
                return saved
        return data.get("response_format")
    return None


def _prune_empty(value: Any) -> Any:
    """Recursively drop None and empty lists/dicts; empty-string dict values too.

    Empty strings inside lists are kept: the core API group is `[""]` and the
    CRD accepts it.
    """
    if isinstance(value, dict):
        for key in list(value):
            value[key] = _prune_empty(value[key])
            if value[key] in (None, "", [], {}):
                del value[key]
    elif isinstance(value, list):
        value[:] = [item for item in (_prune_empty(i) for i in value) if item not in (None, [], {})]
    return value


RBAC_REQUIRED = ("apiGroups", "resources", "verbs", "justification")


def _rbac_rule_complete(rule: Any) -> bool:
    """The CRD requires these four fields, each non-empty."""
    if not isinstance(rule, dict):
        return False
    pruned = _prune_empty(dict(rule))
    return all(pruned.get(key) for key in RBAC_REQUIRED)


def _drop_empty_rbac(text: str) -> str:
    """Remove empty/null rbac content from options.

    The CRD requires `options[].rbac` to have at least one property, but the
    model emits `rbac: {}` or `rbac: {"clusterScoped": null}`. The sandbox only
    strips empty values, not nulls, and the API server drops nulls before it
    validates, so an all-null rbac fails with HTTP 422.
    """
    try:
        parsed = json.loads(text)
        options = parsed.get("options") if isinstance(parsed, dict) else None
        if not isinstance(options, list):
            return text
        changed = False
        for option in options:
            if isinstance(option, dict) and "rbac" in option:
                before = json.dumps(option["rbac"], sort_keys=True)
                rbac = option["rbac"]
                if isinstance(rbac, dict):
                    unknown = [k for k in rbac if k not in RBAC_SCHEMA["properties"]]
                    if unknown:
                        logger.warning("dropping rbac keys the CRD does not allow: %s", unknown)
                    for key in unknown:
                        del rbac[key]
                if isinstance(rbac, dict):
                    for scope in ("namespaceScoped", "clusterScoped"):
                        rules = rbac.get(scope)
                        if isinstance(rules, list):
                            rbac[scope] = [r for r in rules if _rbac_rule_complete(r)]
                rbac = _prune_empty(rbac)
                if not rbac:
                    del option["rbac"]
                    changed = True
                elif json.dumps(rbac, sort_keys=True) != before:
                    changed = True
        return json.dumps(parsed) if changed else text
    except (ValueError, AttributeError):
        return text


# resource token -> (apiGroup, plural, scope) for the resources remediation and
# diagnostic commands commonly touch. scope is "cluster" or "ns".
_RESOURCE_MAP = {
    "node": ("", "nodes", "cluster"), "nodes": ("", "nodes", "cluster"), "no": ("", "nodes", "cluster"),
    "namespace": ("", "namespaces", "cluster"), "namespaces": ("", "namespaces", "cluster"), "ns": ("", "namespaces", "cluster"),
    "clusteroperator": ("config.openshift.io", "clusteroperators", "cluster"),
    "clusteroperators": ("config.openshift.io", "clusteroperators", "cluster"), "co": ("config.openshift.io", "clusteroperators", "cluster"),
    "machineconfigpool": ("machineconfiguration.openshift.io", "machineconfigpools", "cluster"),
    "machineconfigpools": ("machineconfiguration.openshift.io", "machineconfigpools", "cluster"), "mcp": ("machineconfiguration.openshift.io", "machineconfigpools", "cluster"),
    "machineconfig": ("machineconfiguration.openshift.io", "machineconfigs", "cluster"),
    "machineconfigs": ("machineconfiguration.openshift.io", "machineconfigs", "cluster"), "mc": ("machineconfiguration.openshift.io", "machineconfigs", "cluster"),
    "pod": ("", "pods", "ns"), "pods": ("", "pods", "ns"), "po": ("", "pods", "ns"),
    "deployment": ("apps", "deployments", "ns"), "deployments": ("apps", "deployments", "ns"), "deploy": ("apps", "deployments", "ns"),
    "statefulset": ("apps", "statefulsets", "ns"), "statefulsets": ("apps", "statefulsets", "ns"), "sts": ("apps", "statefulsets", "ns"),
    "daemonset": ("apps", "daemonsets", "ns"), "daemonsets": ("apps", "daemonsets", "ns"), "ds": ("apps", "daemonsets", "ns"),
    "service": ("", "services", "ns"), "services": ("", "services", "ns"), "svc": ("", "services", "ns"),
    "configmap": ("", "configmaps", "ns"), "configmaps": ("", "configmaps", "ns"), "cm": ("", "configmaps", "ns"),
    "secret": ("", "secrets", "ns"), "secrets": ("", "secrets", "ns"),
    "persistentvolumeclaim": ("", "persistentvolumeclaims", "ns"), "persistentvolumeclaims": ("", "persistentvolumeclaims", "ns"), "pvc": ("", "persistentvolumeclaims", "ns"),
    "machine": ("machine.openshift.io", "machines", "ns"), "machines": ("machine.openshift.io", "machines", "ns"),
    "machineset": ("machine.openshift.io", "machinesets", "ns"), "machinesets": ("machine.openshift.io", "machinesets", "ns"),
    "cronjob": ("batch", "cronjobs", "ns"), "cronjobs": ("batch", "cronjobs", "ns"),
    "job": ("batch", "jobs", "ns"), "jobs": ("batch", "jobs", "ns"),
    "route": ("route.openshift.io", "routes", "ns"), "routes": ("route.openshift.io", "routes", "ns"),
}

_READ_SUBCOMMANDS = frozenset(("get", "describe", "logs", "top", "wait", "explain"))
# subcommand -> verbs to grant on the target resource (write path).
_WRITE_VERBS = {
    "patch": ["patch"], "edit": ["patch"], "label": ["patch"], "annotate": ["patch"],
    "delete": ["delete"], "create": ["create"], "apply": ["create", "patch"],
    "replace": ["update"], "set": ["patch"],
}


def _split_resource(token: str) -> tuple[str, str | None]:
    """`pods` -> ("pods", None); `pod/foo` -> ("pod", "foo")."""
    if "/" in token:
        res, name = token.split("/", 1)
        return res, name or None
    return token, None


def _rules_from_command(command: str) -> tuple[list, list, bool]:
    """Derive (clusterScoped, namespaceScoped, saw_write) RBAC rules from one
    oc/kubectl command line, following the verb mapping the shaping prompt
    documents. Read subcommands yield read rules (a harmless fallback so an
    option's rbac is never empty); write subcommands yield the corresponding
    write rules. Unrecognized or non-cluster commands (Git edits, BMC/hardware
    operations, MCP calls) yield nothing.
    """
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    # Work on the first oc/kubectl invocation only (ignore pipes to jq/grep).
    for sep in ("|", "&&", ";"):
        if sep in tokens:
            tokens = tokens[: tokens.index(sep)]
    start = next((i for i, t in enumerate(tokens) if t in ("oc", "kubectl")), None)
    if start is None:
        return [], [], False
    tokens = tokens[start + 1:]
    if tokens and tokens[0] == "adm":
        tokens = tokens[1:]
    if not tokens:
        return [], [], False
    sub = tokens[0]
    rest = tokens[1:]
    # Compound subcommands.
    if sub == "rollout" and rest:
        action = rest[0]
        rest = rest[1:]
        if action in ("status", "history"):
            sub = "get"
        elif action in ("undo", "restart"):
            sub = "patch"
        else:
            sub = "get"
    elif sub == "set" and rest:
        rest = rest[1:]
        sub = "set"

    # Positional resource/name and flags.
    positional: list[str] = []
    namespace = None
    all_namespaces = False
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok in ("-n", "--namespace"):
            if i + 1 < len(rest):
                namespace = rest[i + 1]
            i += 2
            continue
        if tok.startswith("--namespace="):
            namespace = tok.split("=", 1)[1]
            i += 1
            continue
        if tok in ("-A", "--all-namespaces"):
            all_namespaces = True
            i += 1
            continue
        if tok.startswith("-"):
            # Flag value (best-effort): skip a non-flag value for long flags.
            if not tok.startswith("--") and i + 1 < len(rest) and not rest[i + 1].startswith("-"):
                i += 2
                continue
            i += 1
            continue
        positional.append(tok)
        i += 1
    if not positional:
        return [], [], False
    res_token = positional[0]
    res, name = _split_resource(res_token)
    if name is None and len(positional) > 1 and not positional[1].startswith("-"):
        name = positional[1]
    api_group, plural, scope = _RESOURCE_MAP.get(res, ("", res if res.endswith("s") else res + "s", "ns"))
    justification = _first_line(command, limit=200) or f"{sub} {plural}"

    def make_rule(verbs: list[str], resource: str, names: list[str] | None) -> dict:
        rule = {
            "apiGroups": [api_group],
            "resources": [resource],
            "verbs": verbs,
            "justification": justification,
        }
        if names:
            rule["resourceNames"] = names
        if scope == "ns" and namespace and not all_namespaces:
            rule["namespace"] = namespace
        return rule

    cluster: list = []
    namespaced: list = []

    def emit(rule: dict) -> None:
        # A namespaced rule is only valid with a concrete namespace (the harness
        # requires it). When the namespace is unknown or the command spans all
        # namespaces (-A), grant cluster-wide instead — valid for namespaced
        # resources via a ClusterRole and needs no namespace field.
        if scope == "ns" and rule.get("namespace"):
            namespaced.append(rule)
        else:
            cluster.append(rule)

    if sub in _READ_SUBCOMMANDS:
        verbs = ["get"] if name else ["get", "list"]
        emit(make_rule(verbs, plural, [name] if name else None))
        return cluster, namespaced, False
    if sub == "scale":
        emit(make_rule(["get", "update"], f"{plural}/scale", [name] if name else None))
        return cluster, namespaced, True
    if sub in ("taint", "cordon", "uncordon", "drain"):
        # Node lifecycle operations are patches on nodes.
        node_rule = {
            "apiGroups": [""], "resources": ["nodes"], "verbs": ["patch"],
            "justification": justification,
        }
        if name:
            node_rule["resourceNames"] = [name]
        cluster.append(node_rule)
        return cluster, namespaced, True
    if sub in ("exec", "cp"):
        emit(make_rule(["get"], "pods", [name] if name else None))
        exec_rule = {
            "apiGroups": [""], "resources": ["pods/exec"], "verbs": ["create"],
            "justification": justification,
        }
        if name:
            exec_rule["resourceNames"] = [name]
        if namespace and not all_namespaces:
            exec_rule["namespace"] = namespace
        emit(exec_rule)
        return cluster, namespaced, True
    if sub in _WRITE_VERBS:
        emit(make_rule(_WRITE_VERBS[sub], plural, [name] if name else None))
        return cluster, namespaced, True
    return [], [], False


def _option_commands(option: dict) -> list[str]:
    """Every command string in an option's remediation and verification plans."""
    commands: list[str] = []
    plan = option.get("remediationPlan")
    if isinstance(plan, dict):
        for action in plan.get("actions") or []:
            if isinstance(action, dict) and isinstance(action.get("command"), str):
                commands.append(action["command"])
        rollback = plan.get("rollbackPlan")
        if isinstance(rollback, dict) and isinstance(rollback.get("command"), str):
            commands.append(rollback["command"])
    verification = option.get("verification")
    if isinstance(verification, dict):
        for step in verification.get("steps") or []:
            if isinstance(step, dict) and isinstance(step.get("command"), str):
                commands.append(step["command"])
    return commands


def _option_rbac_valid(option: dict) -> bool:
    """True if the option already carries at least one complete rbac rule."""
    rbac = option.get("rbac")
    if not isinstance(rbac, dict):
        return False
    for scope in ("clusterScoped", "namespaceScoped"):
        rules = rbac.get(scope)
        if isinstance(rules, list) and any(_rbac_rule_complete(r) for r in rules):
            return True
    return False


def _ensure_rbac(parsed: Any) -> bool:
    """Guarantee every remediation option carries a non-empty, valid rbac.

    The harness's `output-schema` (input ConfigMap) requires `options[].rbac`
    to be present, while the AnalysisResult CRD requires it to be non-empty
    (`minProperties: 1`, `minItems: 1` per scope) — so an option can only pass
    both with at least one complete rule. The model often emits advisory or
    external options (resize hardware via BMC, edit a Git repo, `oc get`) with
    `rbac: {}`/`rbac: null` or none, which `_drop_empty_rbac` then dropped and
    the harness rejected (`<option>: 'rbac' is a required property`, verify10).

    When an option has no complete rule, derive rules from its own commands:
    write verbs per the shaping prompt's mapping, and — for options whose
    actions are read-only or run outside the cluster — read rules for the
    resources its diagnostic/verification commands inspect. Read rules are
    harmless (the execution environment already has read access) and a human
    approves the plan before execution. Existing complete rules are left
    untouched. Mutates `parsed`; returns True if anything changed.
    """
    if not isinstance(parsed, dict):
        return False
    options = parsed.get("options")
    if not isinstance(options, list):
        return False
    changed = False
    for option in options:
        if not isinstance(option, dict):
            continue
        # The harness requires `namespace` on every namespaceScoped rule (the CRD
        # does not). A model-emitted namespaceScoped rule without one is invalid,
        # so grant it cluster-wide instead — valid for namespaced resources via a
        # ClusterRole and needs no namespace field.
        rbac = option.get("rbac")
        if isinstance(rbac, dict):
            ns_rules = rbac.get("namespaceScoped")
            if isinstance(ns_rules, list):
                moved = [r for r in ns_rules if isinstance(r, dict) and not r.get("namespace")]
                if moved:
                    rbac["namespaceScoped"] = [r for r in ns_rules if r not in moved]
                    if not rbac["namespaceScoped"]:
                        del rbac["namespaceScoped"]
                    rbac.setdefault("clusterScoped", []).extend(moved)
                    changed = True
        if _option_rbac_valid(option):
            continue
        cluster: list = []
        namespaced: list = []
        for command in _option_commands(option):
            for line in command.splitlines():
                c, n, _wrote = _rules_from_command(line)
                cluster.extend(c)
                namespaced.extend(n)
        rbac: dict = {}
        if cluster:
            rbac["clusterScoped"] = cluster
        if namespaced:
            rbac["namespaceScoped"] = namespaced
        if rbac:
            option["rbac"] = rbac
            changed = True
            logger.info("derived rbac for option %r: %d cluster + %d namespaced rule(s)",
                        str(option.get("title"))[:40], len(cluster), len(namespaced))
    return changed


# Canonical CRD enum casing, derived from the RISK/CONFIDENCE enums above so
# the two cannot drift. The model sometimes emits these lower-case (or mixed),
# which the AnalysisResult CRD rejects on the status write.
ENUM_CANONICAL = {value.lower(): value for value in (*RISK["enum"], *CONFIDENCE["enum"])}

# AnalysisResult fields whose values are CRD enums and must match the enum
# casing exactly. Anywhere in the converted JSON they appear, they are
# normalised on the way out.
ENUM_FIELD_NAMES = frozenset(("confidence", "risk"))


def _normalize_enum_casing(node: Any) -> bool:
    """Title-case confidence/risk values to the CRD enum casing, in place.

    The conversion schema constrains these with enums, but xe-serve's
    constrained decoding is best-effort: a run wrote `confidence: "high"` and
    failed the AnalysisResult status update with HTTP 422 (`Unsupported value:
    "high": supported values: "Low", "Medium", "High"`). Values outside the
    enum are left untouched — the CRD rejects them and the hook will not invent
    a replacement. Returns True if anything changed.
    """
    changed = False
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ENUM_FIELD_NAMES and isinstance(value, str):
                canonical = ENUM_CANONICAL.get(value.strip().lower())
                if canonical is not None and value != canonical:
                    node[key] = canonical
                    changed = True
            elif _normalize_enum_casing(value):
                changed = True
    elif isinstance(node, list):
        for item in node:
            if _normalize_enum_casing(item):
                changed = True
    return changed


def _schema_properties(schema: Any) -> dict | None:
    """The property map a schema node accepts, unioning `anyOf`/`oneOf`
    branch properties. `None` means "no property information to judge by".
    """
    if not isinstance(schema, dict):
        return None
    props = schema.get("properties")
    if isinstance(props, dict):
        return props
    merged: dict = {}
    found = False
    for combinator in ("anyOf", "oneOf"):
        branches = schema.get(combinator)
        if isinstance(branches, list):
            for branch in branches:
                sub = _schema_properties(branch)
                if sub:
                    found = True
                    merged.update(sub)
    return merged if found else None


def _canonical_enum(value: Any, schema: Any) -> Any:
    """Map a model-emitted enum variant onto the declared enum value by a
    case-insensitive match (e.g. `data_exfiltration` -> `DATA_EXFILTRATION`),
    leaving values that match nothing untouched. Unknown values are never
    coerced to a "safe" member on purpose: the model verdict stays authoritative.
    """
    if not isinstance(schema, dict) or not isinstance(value, str):
        return value
    enum = schema.get("enum")
    if not isinstance(enum, list) or not enum or value in enum:
        return value
    for candidate in enum:
        if isinstance(candidate, str) and candidate.lower() == value.lower():
            return candidate
    return value


def _prune_to_schema(data: Any, schema: Any) -> Any:
    """Best-effort repair of shaping output against its `response_format`
    schema: drop keys the schema does not declare, rename a key that is the
    unique prefix of exactly one declared property (the model emitted
    truncated keys like "justificatio"/"expecte"/"descriptio" — observed
    post-`reasoning_effort=off`), and canonicalize enum values
    case-insensitively (`_canonical_enum`). Recurses objects and arrays.
    """
    if isinstance(data, dict):
        props = _schema_properties(schema)
        if props is None:
            # No property information: keep the node as-is rather than guess.
            return _canonical_enum(data, schema) if isinstance(schema, dict) else data
        keep_unknown = schema.get("additionalProperties") is True
        out: dict = {}
        for key, value in data.items():
            if key in props:
                out[key] = _canonical_enum(_prune_to_schema(value, props[key]), props[key])
                continue
            candidates = [name for name in props if name.startswith(key)]
            if len(candidates) == 1:
                target = candidates[0]
                out[target] = _canonical_enum(
                    _prune_to_schema(value, props[target]), props[target]
                )
                continue
            if keep_unknown:
                out[key] = value
            else:
                logger.debug("dropping out-of-schema shaping key %r", key)
        return out
    if isinstance(data, list):
        items = schema.get("items") if isinstance(schema, dict) else None
        if isinstance(items, dict):
            return [_canonical_enum(_prune_to_schema(item, items), items) for item in data]
        return data
    return _canonical_enum(data, schema)


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _first_line(text: Any, limit: int = 200) -> str:
    """First meaningful line of `text`, with any leading ``#`` comment marker
    stripped, whitespace collapsed, and the result truncated to `limit`.

    Used to turn a remediation command — or, better, the shell comment the
    model usually writes above it — into a human-readable description when the
    model omitted the required one.
    """
    if not isinstance(text, str):
        return ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            line = line.lstrip("#").strip()
        line = " ".join(line.split())
        if not line:
            continue
        if len(line) > limit:
            line = line[: limit - 1].rstrip() + "…"
        return line
    return ""


def _fill_diagnosis(diag: Any) -> bool:
    """The CRD requires `diagnosis.rootCause` and `diagnosis.summary`."""
    if not isinstance(diag, dict):
        return False
    root_cause, summary = diag.get("rootCause"), diag.get("summary")
    if not _nonempty(root_cause) and not _nonempty(summary):
        diag["rootCause"] = "See the analysis for the determined root cause."
        diag["summary"] = "See the analysis for a summary of the findings."
        return True
    changed = False
    if not _nonempty(root_cause):
        diag["rootCause"] = _first_line(summary)
        changed = True
    if not _nonempty(summary):
        diag["summary"] = _first_line(root_cause)
        changed = True
    return changed


def _fill_remediation_plan(plan: Any, option: dict) -> bool:
    """Backfill the CRD-required remediation-plan fields.

    The CRD requires `remediationPlan.{actions,description}`, every action's
    `{description,type}`, and `rollbackPlan.description` when a rollback plan
    is present. xe-serve does not enforce `required`, so the model sometimes
    emits only an action's `command` and nothing else. Missing text is derived
    from sibling context — the command (or its leading comment) for an action,
    the option title for the plan — and `type` falls back to "command"/"manual"
    depending on whether a command is present (the CRD leaves `type` a free
    string).
    """
    if not isinstance(plan, dict):
        return False
    changed = False
    actions = plan.get("actions")
    if isinstance(actions, list):
        for action in actions:
            if not isinstance(action, dict):
                continue
            if not _nonempty(action.get("description")):
                action["description"] = _first_line(action.get("command")) or "Apply the remediation step."
                changed = True
            if not _nonempty(action.get("type")):
                action["type"] = "command" if _nonempty(action.get("command")) else "manual"
                changed = True
    if not _nonempty(plan.get("description")):
        desc = _first_line(option.get("title"))
        if not desc and isinstance(actions, list) and actions and isinstance(actions[0], dict):
            desc = _first_line(actions[0].get("command"))
        plan["description"] = desc or "Apply the remediation actions to resolve the alert."
        changed = True
    if not _nonempty(plan.get("reversible")):
        # The harness requires `reversible` (enum Reversible/Irreversible/
        # Partial). Infer it from whether the plan carries a rollback plan.
        plan["reversible"] = "Reversible" if isinstance(plan.get("rollbackPlan"), dict) else "Partial"
        changed = True
    rollback = plan.get("rollbackPlan")
    if isinstance(rollback, dict) and not _nonempty(rollback.get("description")):
        rollback["description"] = _first_line(rollback.get("command")) or (
            "Reverse the remediation actions to restore the previous state."
        )
        changed = True
    return changed


def _fill_verification(verification: Any) -> bool:
    """The CRD requires `verification.description` and each step's `{name,type}`
    whenever a verification object is supplied."""
    if not isinstance(verification, dict):
        return False
    changed = False
    if not _nonempty(verification.get("description")):
        verification["description"] = (
            "Confirm the alert cleared and the affected component returned to a healthy state."
        )
        changed = True
    steps = verification.get("steps")
    if isinstance(steps, list):
        for index, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            if not _nonempty(step.get("name")):
                step["name"] = _first_line(step.get("command")) or f"Verification step {index + 1}"
                changed = True
            if not _nonempty(step.get("type")):
                step["type"] = "command" if _nonempty(step.get("command")) else "manual"
                changed = True
    return changed


def _looks_like_analysis_result(parsed: Any) -> bool:
    """Only run the AnalysisResult scaffold on actual shaping output, never on
    unrelated JSON that merely happens to carry an `options` key."""
    if not isinstance(parsed, dict):
        return False
    if "actionRequired" in parsed or "diagnosis" in parsed:
        return True
    options = parsed.get("options")
    return isinstance(options, list) and bool(options) and isinstance(options[0], dict)


def _fill_required_fields(parsed: Any) -> bool:
    """Backfill AnalysisResult CRD-required fields the model omitted.

    xe-serve accepts but does not enforce the shaping schema's `required`
    list, so the final JSON non-deterministically drops fields the harness's
    output-schema needs — observed: `remediationPlan.description` and
    `actions[].description`/`actions[].type` (verify08) and missing
    `options[].rbac` (verify10), which made the harness's
    `_validate_structured_output` raise "Structured output does not match
    configured schema" and fail the run (`SandboxFailed`) even though the
    analysis itself had completed.

    The harness requires `actionRequired` + `options` at the top level and
    `title`/`diagnosis`/`remediationPlan`/`rbac`/`verification` on every option
    (remediationPlan also needs `reversible`). Missing scalars are derived from
    sibling context, and missing `diagnosis`/`verification` objects are created
    so the result validates; `remediationPlan` itself is never invented (its
    actions cannot be fabricated). rbac is handled separately by `_ensure_rbac`.
    Mutates `parsed` in place and returns True when anything changed.
    """
    if not _looks_like_analysis_result(parsed):
        return False
    changed = False
    options = parsed.get("options")
    if not _nonempty(parsed.get("actionRequired")):
        parsed["actionRequired"] = "True" if options else "False"
        changed = True
    if _fill_diagnosis(parsed.get("diagnosis")):
        changed = True
    if isinstance(options, list):
        for index, option in enumerate(options):
            if not isinstance(option, dict):
                continue
            if not _nonempty(option.get("title")):
                option["title"] = _first_line(option.get("summary")) or f"Remediation option {index + 1}"
                changed = True
            if not isinstance(option.get("diagnosis"), dict):
                option["diagnosis"] = {}
                changed = True
            diag = option["diagnosis"]
            if not _nonempty(diag.get("summary")):
                seed = _first_line(option.get("summary")) or _first_line(option.get("title"))
                if seed:
                    diag["summary"] = seed
                    changed = True
            if _fill_diagnosis(diag):
                changed = True
            if _fill_remediation_plan(option.get("remediationPlan"), option):
                changed = True
            if not isinstance(option.get("verification"), dict):
                option["verification"] = {}
                changed = True
            if _fill_verification(option.get("verification")):
                changed = True
    return changed


def _clean_crd_json(text: str, response_format: Any = None) -> str:
    """Make converted agentic JSON satisfy the AnalysisResult CRD.

    Drops empty/incomplete rbac (`_drop_empty_rbac`), title-cases the
    confidence/risk enums (`_normalize_enum_casing`), and — when the shaping
    `response_format` is passed — drops/renames keys the schema does not
    declare (`_prune_to_schema`). Null/empty values the model emitted for
    declared keys (e.g. `summary: null`, which fails the CRD's `type: string`)
    are then dropped (`_prune_empty`). Finally it backfills any CRD-required
    field the model omitted (`_fill_required_fields`), because xe-serve does
    not enforce `required` and a missing `description`/`type` otherwise fails
    the harness's schema validation. Best-effort: a non-JSON answer is returned
    unchanged so the harness can still surface it. Applied to every path that
    produces the final JSON — the hook's own conversion call and the harness's
    tool-free shaping calls — because each has 422'd the AnalysisResult write
    when the output did not match the CRD.
    """
    cleaned = _drop_empty_rbac(text)
    try:
        parsed = json.loads(cleaned)
    except (ValueError, TypeError):
        return cleaned
    changed = _normalize_enum_casing(parsed)
    if isinstance(response_format, dict):
        schema = (response_format.get("json_schema") or {}).get("schema")
        if isinstance(schema, dict):
            pruned = _prune_to_schema(parsed, schema)
            if pruned != parsed:
                parsed = pruned
                changed = True
    # Drop nulls/empties before backfilling so required fields that came back
    # null are refilled and optional ones (e.g. `summary: null`) are omitted
    # rather than rejected by the CRD's `type: string`.
    before = json.dumps(parsed, sort_keys=True)
    _prune_empty(parsed)
    if json.dumps(parsed, sort_keys=True) != before:
        changed = True
    if _fill_required_fields(parsed):
        changed = True
    # The harness's output-schema requires options[].rbac present and the CRD
    # requires it non-empty, so derive rules from the option's own commands when
    # the model left it empty/missing (see _ensure_rbac).
    if _ensure_rbac(parsed):
        changed = True
    if changed:
        return json.dumps(parsed)
    return cleaned


# JSON Schema keywords xe-serve's structured-output backend rejects, each with
# HTTP 400 "response_format JSON schema: unsupported keyword <name>" even when
# it appears alone (probed against the serving v0.18.0 build, 2026-12-22).
# The sandbox's final_output schema (derived from the AnalysisResult CRD)
# carries most of them. Dropping them loses nothing: the AnalysisResult CRD
# still enforces these constraints server-side, and its patterns are on
# operator-written fields only. The keywords the engine DOES accept — type,
# properties, required, items (object form), enum, anyOf, oneOf, const,
# default, additionalProperties, $ref/$defs, title/description — are kept.
XESERVE_UNSUPPORTED_SCHEMA_KEYS = frozenset(
    (
        "pattern",
        "maxLength",
        "minLength",
        "minItems",
        "maxItems",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minProperties",
        "maxProperties",
        "uniqueItems",
        "patternProperties",
        "dependencies",
        "format",
        "nullable",
        "prefixItems",
        "allOf",
        "not",
        "if",
        "then",
        "else",
    )
)


def _sanitize_schema(node: Any) -> int:
    """Recursively strip JSON Schema keywords xe-serve rejects; return count.

    Tuple-form `items` (a list of subschemas) is also rejected ("each
    subschema must be an object or boolean"), so it collapses to its first
    subschema; an empty tuple drops `items` entirely.
    """
    dropped = 0
    if isinstance(node, dict):
        for key in XESERVE_UNSUPPORTED_SCHEMA_KEYS:
            if key in node:
                del node[key]
                dropped += 1
        items = node.get("items")
        if isinstance(items, list):
            if items:
                node["items"] = items[0]
            else:
                del node["items"]
            dropped += 1
        for value in node.values():
            dropped += _sanitize_schema(value)
    elif isinstance(node, list):
        for item in node:
            dropped += _sanitize_schema(item)
    return dropped


def _sanitize_response_format(response_format: Any) -> int:
    """Sanitize a json_schema `response_format` in place; return drop count."""
    if not isinstance(response_format, dict) or response_format.get("type") != "json_schema":
        return 0
    schema = (response_format.get("json_schema") or {}).get("schema")
    return _sanitize_schema(schema)


def _force_shaping_no_reasoning(data: dict) -> None:
    """Force reasoning off on a tool-free shaping call, in place.

    The shaping call re-serializes the analysis the tool-calling turns already
    produced, so it needs no reasoning (see SHAPING_REASONING_EFFORT). Rides
    extra_body.chat_template_kwargs — the same passthrough the tool-calling
    turns use — so xe-serve's chat template applies it.
    """
    extra_body = data.get("extra_body")
    if not isinstance(extra_body, dict):
        extra_body = {}
        data["extra_body"] = extra_body
    template_kwargs = extra_body.setdefault("chat_template_kwargs", {})
    template_kwargs["reasoning_effort"] = SHAPING_REASONING_EFFORT


async def _convert_to_json(request_data: dict, response_format: dict, answer: str) -> str:
    """Second call: no tools, sanitized schema, convert the final answer."""
    # There is no public API to access the router; this internal import is the
    # only way. The image is pinned by digest via Renovate, so the module
    # path is stable. If the import fails the hook already returns the
    # original answer (the caller wraps this in a try/except).
    from litellm.proxy.proxy_server import llm_router

    if llm_router is None:
        raise RuntimeError("LiteLLM router is not initialised")
    response_format = _match_crd(response_format)
    messages = copy.deepcopy(request_data.get("messages") or [])
    messages.append({"role": "assistant", "content": answer or "(no answer text)"})
    # json_object + schema-in-prompt rather than guided decoding: xe-serve's
    # guided decoding hangs on this large schema and does not enforce it (see
    # _use_json_object_shaping). The instruction also replaces CONVERT_INSTRUCTION.
    # _clean_crd_json below restores CRD validity against the aligned schema.
    messages.append({"role": "user", "content": _shaping_schema_instruction(response_format)})
    response = await llm_router.acompletion(
        model=request_data["model"],
        messages=messages,
        response_format={"type": "json_object"},
        stream=False,
        # Reasoning off for the conversion call: it re-serializes the answer
        # already produced above; default high reasoning starves the content
        # budget under json_schema (see SHAPING_REASONING_EFFORT).
        extra_body={"chat_template_kwargs": {"reasoning_effort": SHAPING_REASONING_EFFORT}},
    )
    raw = response.choices[0].message.content or ""
    cleaned = _clean_crd_json(raw, response_format)
    try:
        options = json.loads(cleaned).get("options") or []
        logger.debug(
            "agentic conversion: %d options, rbac per option (raw -> cleaned): %s -> %s",
            len(options),
            [json.dumps(o.get("rbac"))[:80] for o in json.loads(raw).get("options") or []],
            [json.dumps(o.get("rbac"))[:80] for o in options],
        )
    except (ValueError, AttributeError):
        logger.warning("agentic conversion returned non-JSON (%d chars)", len(raw))
    return cleaned


def _count_tool_turns(messages: list) -> int:
    """Number of assistant turns that made at least one tool call."""
    return sum(
        1
        for m in messages
        if isinstance(m, dict) and m.get("role") == "assistant" and m.get("tool_calls")
    )


def _steer_turns(data: dict) -> None:
    """Nudge the model to wrap up, and past a limit take its tools away."""
    messages = data.get("messages")
    if not isinstance(messages, list):
        return
    turns = _count_tool_turns(messages)
    if turns >= FORCE_FINISH_AFTER_TURNS:
        logger.warning("agentic run at %d tool turns: removing tools to force a final answer", turns)
        data.pop("tools", None)
        data.pop("tool_choice", None)
        data.pop("parallel_tool_calls", None)
        messages.append({"role": "user", "content": FORCE_NOTE.format(turns=turns)})
    elif turns >= NUDGE_AFTER_TURNS:
        logger.warning("agentic run at %d tool turns: asking the model to wrap up", turns)
        messages.append({"role": "user", "content": NUDGE_NOTE.format(turns=turns)})


def _first_choice(chunk: Any) -> Any:
    choices = getattr(chunk, "choices", None)
    return choices[0] if choices else None


class StripAgenticParams(CustomLogger):
    async def async_pre_call_hook(
        self,
        user_api_key_dict: Any,
        cache: Any,
        data: dict,
        call_type: str,
    ) -> dict:
        model = data.get("model") or ""
        if not model.endswith(AGENTIC_SUFFIX):
            return data
        tools = data.get("tools")
        if not tools:
            # Tool-free json_schema call: the harness's structured-output
            # shaping (final-answer conversion, and the step-limit recovery
            # path). Align the schema with the AnalysisResult CRD, then send it
            # as json_object with the schema in the prompt instead of guided
            # decoding: xe-serve's guided decoding intermittently hangs on this
            # large schema producing zero tokens for the whole request timeout,
            # and it does not enforce the schema anyway (see
            # _use_json_object_shaping). The aligned schema is kept for the
            # response-side _clean_crd_json.
            _force_shaping_no_reasoning(data)
            response_format = data.get("response_format")
            if isinstance(response_format, dict) and response_format.get("type") == "json_schema":
                aligned = _match_crd(response_format)
                _use_json_object_shaping(data, aligned)
                logger.warning(
                    "agentic shaping call rewritten to json_object to avoid xe-serve guided-decoding hang"
                )
            return data

        is_qwen4 = QWEN4_MARKER in model
        completion_cap = QWEN4_MAX_COMPLETION_TOKENS if is_qwen4 else MAX_COMPLETION_TOKENS
        for key in ("max_tokens", "max_completion_tokens"):
            value = data.get(key)
            if isinstance(value, int) and value > completion_cap:
                data[key] = completion_cap
        if not data.get("max_tokens") and not data.get("max_completion_tokens"):
            data["max_tokens"] = completion_cap

        extra_body = data.get("extra_body")
        if not isinstance(extra_body, dict):
            extra_body = {}
            data["extra_body"] = extra_body
        template_kwargs = extra_body.setdefault("chat_template_kwargs", {})
        if is_qwen4:
            # Qwen4 rejects enable_thinking=False combined with an effort other
            # than "off", so only default the effort when the client set neither.
            if "enable_thinking" not in template_kwargs and "reasoning_effort" not in template_kwargs:
                template_kwargs["reasoning_effort"] = QWEN4_DEFAULT_EFFORT
            template_kwargs.setdefault("preserve_thinking", True)
        else:
            template_kwargs.setdefault("enable_thinking", False)

        response_format = data.pop("response_format", None)
        if isinstance(response_format, dict) and response_format.get("type") == "json_schema":
            metadata = data.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
                data["metadata"] = metadata
            metadata[METADATA_KEY] = response_format
        if isinstance(data.get("messages"), list):
            _truncate_tool_results(data["messages"])
            elided = _compact_history(data["messages"], tools)
            if elided:
                logger.info("elided %d old tool results to fit the context budget", elided)
        for tool in tools:
            function = tool.get("function") if isinstance(tool, dict) else None
            if isinstance(function, dict):
                function.pop("strict", None)
        _steer_turns(data)
        return data

    async def async_post_call_streaming_iterator_hook(
        self,
        user_api_key_dict: Any,
        response: Any,
        request_data: dict,
    ):
        if not str(request_data.get("model") or "").endswith(AGENTIC_SUFFIX):
            async for chunk in response:
                yield chunk
            return

        # Buffer the turn: shell tool calls are only judgeable once complete, and
        # a turn is the final answer only if it ends without any tool call.
        chunks, has_tool_calls, answer = await _collect_stream(response)
        if has_tool_calls:
            _patch_stream_tool_calls(chunks)

        response_format = _saved_response_format(request_data)
        if has_tool_calls or not response_format:
            # A tool-free request that still carried its own response_format is
            # the harness's shaping call: clean its buffered answer to match the
            # AnalysisResult CRD and replay it in place of the raw text.
            if not has_tool_calls and isinstance(request_data.get("response_format"), dict):
                for chunk in _replay_with_content(
                    chunks, _clean_crd_json("".join(answer), _cleaning_response_format(request_data))
                ):
                    yield chunk
                return
            for chunk in chunks:
                yield chunk
            return

        try:
            final_json = await _convert_to_json(request_data, response_format, "".join(answer))
        except Exception:
            logger.exception("agentic JSON conversion failed, returning original answer")
            for chunk in chunks:
                yield chunk
            return

        # Replay the original chunks (role, reasoning, finish_reason, usage) with
        # the answer text replaced by the converted JSON.
        for chunk in _replay_with_content(chunks, final_json):
            yield chunk

    async def async_post_call_success_hook(
        self,
        data: dict,
        user_api_key_dict: Any,
        response: Any,
    ) -> Any:
        if not str(data.get("model") or "").endswith(AGENTIC_SUFFIX):
            return response
        response_format = _saved_response_format(data)
        choices = getattr(response, "choices", None)
        if not choices:
            return response
        message = getattr(choices[0], "message", None)
        if message is None:
            return response
        if getattr(message, "tool_calls", None):
            _patch_message_tool_calls(message)
            return response
        if not response_format:
            # Tool-free shaping call (the harness's own final-JSON conversion):
            # the request carried its own response_format rather than the
            # metadata-saved one. The output still has to satisfy the
            # AnalysisResult CRD, so clean it the same way as the conversion
            # path (drop empty rbac, title-case confidence/risk enums).
            if isinstance(data.get("response_format"), dict):
                content = getattr(message, "content", None)
                if isinstance(content, str) and content:
                    message.content = _clean_crd_json(content, _cleaning_response_format(data))
            return response
        try:
            message.content = await _convert_to_json(data, response_format, message.content or "")
        except Exception:
            logger.exception("agentic JSON conversion failed, returning original answer")
        return response


proxy_handler_instance = StripAgenticParams()
