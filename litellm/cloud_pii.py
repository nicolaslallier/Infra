"""cloud-pii: mask personal information on requests to non-local models only.

One pre-call callback (`litellm_settings.callbacks: [cloud_pii.gate]` in config.yaml), mounted
next to pii_policy.py. It is a callback and not a guardrail on purpose: LiteLLM hands a
guardrail only the text its per-endpoint handler finds (nothing for a request without text,
no `system` or `tool_use` on /v1/messages) and rewrites `tools` on the way back, whereas a
callback always runs, sees the whole request and receives the authenticated key itself.

The policy (pii_policy.yaml) lists the local aliases; everything else is masked, so an alias
added in the admin UI under a free name is masked, not leaked. Fails closed.

It also decides who may call which MCP tool (`call_mcp_tool`) and which A2A agent
(`asend_message`, and never as model "a2a/<name>"), from mcp_policy.yaml and the key's team.
Design: docs/superpowers/specs/2026-11-14-litellm-cloud-pii-design.md
"""
import asyncio
import hashlib
import os
import re
from collections import OrderedDict
from typing import Any

from fastapi import HTTPException
from litellm.integrations.custom_logger import CustomLogger
from litellm.proxy.guardrails.guardrail_hooks.presidio import _OPTIONAL_PresidioPIIMasking

import mcp_policy
from pii_policy import chunk_text, decide, deployments_all_local, entities_for, load_policy

TEXT_TYPES = {"text", "input_text", "output_text"}  # content blocks Presidio can read
# Endpoints whose request body this module knows how to read and mask. Anything else, toward a
# non-local model, is refused rather than guessed at (moderations, files, batches, images,
# Gemini-native generateContent, provider pass-through...).
ALLOWED_CALL_TYPES = {
    "completion", "acompletion", "text_completion", "atext_completion",
    "embedding", "aembedding", "responses", "aresponses", "anthropic_messages",
}
# The message fields this module reads. Any other field, toward a non-local model, is refused
# rather than guessed at: it could carry free text that would leave unscanned. Free text is masked;
# tool names and call ids are identifiers, checked against these patterns and never masked
# (a `<PERSON>` would break the provider's pattern, and the names are sent in clear in `tools`).
TOOL_NAME = re.compile(r"[a-zA-Z0-9_-]{1,128}")
# LiteLLM carries Gemini's thought signature in the id: call_<uuid>__thought__<base64>
CALL_ID = re.compile(r"[a-zA-Z0-9_-]{1,256}(__thought__[A-Za-z0-9+/=_-]{1,16384})?")
MESSAGE_KEYS = {
    "role", "content", "name", "tool_calls", "tool_call_id", "function_call",
    "thinking_blocks", "reasoning_content", "refusal", "cache_control",
}
ROLES = {"system", "user", "assistant", "tool", "function", "developer"}
CACHE_TTLS = {"5m", "1h"}
FALLBACK_KEYS = ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks")


def _refuse(detail: str) -> HTTPException:
    return HTTPException(status_code=400, detail=f"cloud-pii: {detail}")


def _add(slots: list, container: Any, key: Any) -> None:
    if isinstance(container[key], str):
        slots.append((container, key))


def _items(node: Any):
    return node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()


KEY = "key"  # slot marker: a dict key to check, not a value to mask


def _string_leaves(node: Any, slots: list) -> None:
    """Every string value of a JSON-like tree is masked; every dict key is checked."""
    for k, v in list(_items(node)):
        if isinstance(node, dict) and isinstance(k, str):
            slots.append((node, k, KEY))
        if isinstance(v, str):
            slots.append((node, k))
        else:
            _string_leaves(v, slots)


def _descriptions(node: Any, slots: list) -> None:
    """Tool definitions are sent to the provider too: their `description` strings, at any depth."""
    for k, v in list(_items(node)):
        if k == "description" and isinstance(v, str):
            slots.append((node, k))
        else:
            _descriptions(v, slots)


def _strict_leaves(node: Any, slots: list) -> None:
    """Every string of a JSON-like tree, scanned and refused if flagged, never masked."""
    for k, v in list(_items(node)):
        if isinstance(node, dict) and isinstance(k, str):
            slots.append((node, k, KEY))  # nested keys too
        if isinstance(v, str):
            slots.append((node, k, True))
        else:
            _strict_leaves(v, slots)


# JSON-Schema's own closed vocabulary: skipped (as keys, and `type` values) so a large tool schema is
# not hundreds of analyzer calls. Property names and every other value are still scanned.
SCHEMA_KEYWORDS = frozenset({
    "type", "properties", "required", "items", "enum", "additionalProperties", "$schema", "$ref", "$defs",
    "definitions", "anyOf", "oneOf", "allOf", "not", "const", "default", "examples", "title", "description",
    "format", "pattern", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "minLength", "maxLength",
    "minItems", "maxItems", "uniqueItems", "minProperties", "maxProperties", "multipleOf", "nullable",
})
SCHEMA_TYPES = frozenset({"object", "string", "number", "integer", "boolean", "array", "null"})


def _schema_strings(obj: Any, slots: list, skip_description: bool = False) -> None:
    """A JSON schema reaches the provider (and the model) whole, and any keyword may carry text
    (`pattern`, `$comment`, `x-...`, `format`...), so no keyword list is trusted: EVERY string of the
    tree is a strict slot (scanned, request refused if flagged, never masked: altering a schema
    changes the contract), and so is every dict key (a property name). `skip_description` leaves
    `description` strings to `_descriptions`, which masks them (tool parameters)."""
    if isinstance(obj, list):
        for i, v in enumerate(obj):
            if isinstance(v, str):
                slots.append((obj, i, True))
            else:
                _schema_strings(v, slots, skip_description)
        return
    if not isinstance(obj, dict):
        return
    for k, v in list(obj.items()):
        if isinstance(k, str) and k not in SCHEMA_KEYWORDS:
            slots.append((obj, k, KEY))
        if k == "type" and (v in SCHEMA_TYPES if isinstance(v, str) else
                            isinstance(v, list) and all(isinstance(x, str) and x in SCHEMA_TYPES for x in v)):
            continue
        if isinstance(v, str):
            if not (k == "description" and skip_description):
                slots.append((obj, k, True))
        else:
            _schema_strings(v, slots, skip_description)


TOOL_KNOWN = {"name", "description", "parameters", "input_schema", "type", "function", "cache_control"}
TOOL_TYPE = re.compile(r"[a-z0-9_.-]{1,64}")  # function, custom, mcp, web_search_20250305...
FUNCTION_KNOWN = {"name", "description", "parameters", "input_schema", "type"}


def _strict_unknown(node: dict, known: set, slots: list) -> None:
    """Whatever a definition carries beyond the fields we know: every key and string, strict."""
    for k, v in list(node.items()):
        if k in known:
            continue
        slots.append((node, k, KEY))
        if isinstance(v, str):
            slots.append((node, k, True))
        else:
            _strict_leaves(v, slots)


def _known_types(t: dict, what: str) -> None:
    """The fields we skip as known are only skipped if they have the shape the scanners expect."""
    for k in ("description",):
        if t.get(k) is not None and not isinstance(t[k], str):
            raise _refuse(f"a {what} {k} that is not a string cannot be scanned")
    for k in ("parameters", "input_schema", "function"):
        if t.get(k) is not None and not isinstance(t[k], dict):
            raise _refuse(f"a {what} {k} that is not an object cannot be scanned")


def _tool_defs(tools: Any, slots: list, what: str) -> None:
    """Tool (or legacy function) definitions are sent to the provider: a non-list or non-dict entry is
    refused, a name must be an identifier, and any field we do not know is scanned strictly."""
    if tools is None:
        return
    if not isinstance(tools, list):
        raise _refuse(f"{what} must be a list")
    for t in tools:
        if not isinstance(t, dict):
            raise _refuse(f"a {what} entry cannot be scanned")
        _ident(t, "name", TOOL_NAME, "a tool name")
        _ident(t, "type", TOOL_TYPE, "a tool type")
        _check_cache_control(t)
        _known_types(t, what)
        fn = t.get("function")
        if fn is not None:
            if not isinstance(fn, dict):
                raise _refuse(f"a {what} entry's function cannot be scanned")
            _ident(fn, "name", TOOL_NAME, "a tool name")
            _ident(fn, "type", TOOL_TYPE, "a tool type")
            _known_types(fn, what)
            _strict_unknown(fn, FUNCTION_KNOWN, slots)
        _strict_unknown(t, TOOL_KNOWN, slots)


def _tool_schemas(tools: Any, slots: list) -> None:
    """Parameter schemas of tools and legacy functions (OpenAI nested or flat, Anthropic input_schema)."""
    for t in tools if isinstance(tools, list) else ():
        if not isinstance(t, dict):
            continue
        for holder in (t, t.get("function")):
            if isinstance(holder, dict):
                for field in ("parameters", "input_schema"):
                    _schema_strings(holder.get(field), slots, skip_description=True)


def _check_cache_control(node: dict) -> None:
    """cache_control is a control field, not free text: only its known shape may pass."""
    v = node.get("cache_control")
    if v is not None and not (
        isinstance(v, dict) and set(v) <= {"type", "ttl"} and v.get("type") == "ephemeral" and v.get("ttl", "5m") in CACHE_TTLS
    ):
        raise _refuse("an unexpected cache_control cannot be scanned")


def _str(node: dict, key: str, slots: list, strict: bool = False) -> None:
    """A string field: scanned (masked, or, if strict, refused when flagged); any other type is refused."""
    v = node.get(key)
    if v is None:
        return
    if not isinstance(v, str):
        raise _refuse(f"'{key}' is not a string and cannot be scanned")
    slots.append((node, key, True) if strict else (node, key))


def _ident(node: dict, key: str, pattern: re.Pattern, what: str) -> None:
    """A tool name or call id: never scanned nor masked, it must match `pattern` (the value is
    never put in the error)."""
    v = node.get(key)
    if v is None:
        return
    if not isinstance(v, str) or not pattern.fullmatch(v):
        raise _refuse(f"{what} is not an identifier and cannot be sent to a non-local model")


def _rest(node: dict, known: set, slots: list) -> None:
    """Whatever a block carries beyond the fields we know (citations, ...): scan every string."""
    for k, v in list(node.items()):
        if k in known:
            continue
        slots.append((node, k, KEY))
        if isinstance(v, str):
            slots.append((node, k))
        else:
            _string_leaves(v, slots)


def _blocks(content: Any, slots: list) -> None:
    """Text-bearing spots of a content list; a block Presidio cannot read is refused."""
    for i, b in enumerate(content):
        if isinstance(b, str):
            slots.append((content, i))
            continue
        if not isinstance(b, dict):
            raise _refuse("unreadable content block")
        _check_cache_control(b)
        t = b.get("type")
        if t in TEXT_TYPES:
            _str(b, "text", slots)
            _rest(b, {"type", "text", "cache_control"}, slots)
        elif t == "tool_use":
            _ident(b, "id", CALL_ID, "a tool_use id")
            _ident(b, "name", TOOL_NAME, "a tool name")
            _string_leaves(b.get("input"), slots)
            _rest(b, {"type", "id", "name", "input", "cache_control"}, slots)
        elif t == "tool_result":
            _ident(b, "tool_use_id", CALL_ID, "a tool_use_id")
            c = b.get("content")
            if isinstance(c, str):
                slots.append((b, "content"))
            elif isinstance(c, list):
                _blocks(c, slots)
            elif c is not None:
                raise _refuse("a tool_result whose content is not text or blocks cannot be scanned")
            if "is_error" in b and not isinstance(b["is_error"], bool):
                raise _refuse("is_error must be a boolean")
            _rest(b, {"type", "tool_use_id", "content", "cache_control", "is_error"}, slots)
        elif t in ("thinking", "redacted_thinking"):
            # Signed: altering a field breaks the signature, so each is scanned and the request
            # refused if it carries personal information (strict slots), never masked.
            if set(b) - {"type", "thinking", "signature", "data", "cache_control"}:
                raise _refuse("a thinking block with unexpected fields cannot be scanned")
            for field in ("thinking", "data", "signature"):
                _str(b, field, slots, strict=True)
        else:
            raise _refuse(f"'{t}' content is not sent to a non-local model (it cannot be scanned)")


def _slots(data: dict) -> list:
    """Every string in the request that can carry text, as (container, key)."""
    slots: list = []
    for field in ("system", "prompt", "input", "instructions", "user"):
        v = data.get(field)
        if isinstance(v, str):
            slots.append((data, field))
        elif isinstance(v, dict) and field == "prompt":  # Responses API prompt template
            _string_leaves(v.get("variables"), slots)
        elif isinstance(v, list):
            for i, item in enumerate(v):
                if isinstance(item, str):
                    slots.append((v, i))
                elif isinstance(item, (int, list)):
                    raise _refuse("token arrays cannot be scanned")
                elif isinstance(item, dict) and "content" in item:
                    _str(item, "name", slots, strict=True)  # a Responses item's participant name
                    if isinstance(item["content"], str):
                        slots.append((item, "content"))
                    elif isinstance(item["content"], list):
                        _blocks(item["content"], slots)
                elif isinstance(item, dict):
                    _blocks([item], slots)
    prediction = data.get("prediction")
    if isinstance(prediction, dict):
        if isinstance(prediction.get("content"), str):
            slots.append((prediction, "content"))
        elif isinstance(prediction.get("content"), list):
            _blocks(prediction["content"], slots)
    _descriptions(data.get("tools"), slots)
    _descriptions(data.get("functions"), slots)  # legacy `functions`: sent to the provider too
    fns = data.get("functions")
    _tool_defs(data.get("tools"), slots, "tools")
    _tool_defs(fns, slots, "functions")
    _tool_schemas(data.get("tools"), slots)
    _tool_schemas(fns, slots)
    for field in ("response_format", "text", "output_format", "output_config"):  # structured-output schemas
        _schema_strings(data.get(field), slots)
    for field in ("stop", "stop_sequences"):
        stop = data.get(field)
        if isinstance(stop, str):
            slots.append((data, field, True))
        elif isinstance(stop, list) and all(isinstance(x, str) for x in stop):
            _strict_leaves(stop, slots)
        elif stop is not None:
            raise _refuse(f"'{field}' must be a string or a list of strings to be scanned")
    # LiteLLM adds its own keys to `metadata` before this hook (user_api_key_*, headers...): only
    # `user_id`, which Anthropic forwards, is the client's to write and ours to scan.
    md = data.get("metadata")
    if isinstance(md, dict) and isinstance(md.get("user_id"), str):
        slots.append((md, "user_id", True))
    for m in data.get("messages") or []:
        unknown = set(m) - MESSAGE_KEYS
        if unknown:
            raise _refuse(f"message field '{sorted(unknown)[0]}' is not sent to a non-local model (it cannot be scanned)")
        if m.get("role") not in ROLES:
            raise _refuse("an unknown message role cannot be scanned")
        _check_cache_control(m)
        tb = m.get("thinking_blocks")
        if isinstance(tb, list):
            _blocks(tb, slots)
        elif tb is not None:
            raise _refuse("thinking_blocks must be a list")
        for field in ("reasoning_content", "refusal"):
            _str(m, field, slots)
        _ident(m, "tool_call_id", CALL_ID, "a tool_call_id")
        if m["role"] in ("tool", "function"):
            _ident(m, "name", TOOL_NAME, "a tool name")
        else:  # a participant's name: an identifier too, scanned and refused if flagged, never masked
            _ident(m, "name", TOOL_NAME, "a participant name")
            _str(m, "name", slots, strict=True)
        fc = m.get("function_call")
        if fc is not None:
            if not isinstance(fc, dict) or set(fc) - {"name", "arguments"}:
                raise _refuse("an unexpected function_call cannot be scanned")
            _ident(fc, "name", TOOL_NAME, "a function name")
            _str(fc, "arguments", slots)
        c = m.get("content")
        if isinstance(c, str):
            slots.append((m, "content"))
        elif isinstance(c, list):
            _blocks(c, slots)
        elif c is not None:
            raise _refuse("message content that is not text or blocks cannot be scanned")
        tcs = m.get("tool_calls")
        if tcs is not None and not isinstance(tcs, list):
            raise _refuse("tool_calls must be a list")
        for tc in tcs or []:
            fn = tc.get("function") if isinstance(tc, dict) else None
            if (not isinstance(tc, dict) or set(tc) - {"id", "type", "function", "index", "cache_control"}
                    or tc.get("type") not in (None, "function") or not isinstance(fn, dict) or set(fn) - {"name", "arguments"}):
                raise _refuse("an unexpected tool call cannot be scanned")
            _check_cache_control(tc)
            if "index" in tc and (not isinstance(tc["index"], int) or isinstance(tc["index"], bool)):
                raise _refuse("a tool call index must be an integer")
            _ident(tc, "id", CALL_ID, "a tool call id")
            _ident(fn, "name", TOOL_NAME, "a tool name")
            _str(fn, "arguments", slots)
    return slots


def _strings(node: Any):
    """Every string in a JSON-like tree, dict keys included."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from _strings(v)


def check_mcp_tools(data: dict, masked: bool = False) -> None:
    """A chat or Responses request may declare MCP servers or tools. A provider-native connector
    (`mcp_servers`, an `mcp_toolset` tool) makes the PROVIDER contact a URL of the client's choosing;
    a `{"type": "mcp", "server_url": ...}` tool names a foreign URL that the provider or LiteLLM
    would connect to. Both bypass our MCP policy. Only LiteLLM's own gateway (`litellm_proxy...`,
    whose calls go through `call_mcp_tool`) is allowed. Fields can also arrive inside `extra_body`,
    which clients merge into the request: it is checked the same way."""
    if data.get("mcp_servers"):
        raise _refuse("provider-native MCP servers (mcp_servers) are not available; use LiteLLM's gateway")
    for t in data.get("tools") or []:
        kind = str(t.get("type", "")).lower() if isinstance(t, dict) else ""
        if kind.startswith("mcp") and kind != "mcp":
            raise _refuse(f"the '{t.get('type')}' tool type is not available; use LiteLLM's gateway")
        if kind == "mcp":
            url = t.get("server_url")
            if not (isinstance(url, str) and url.startswith("litellm_proxy")):
                raise _refuse("an MCP tool must go through LiteLLM's gateway (server_url 'litellm_proxy...')")
            if masked and t.get("require_approval", "always") != "always":
                # LiteLLM would run the tool and send its result upstream in an internal call that
                # never passes this gate: the note's text would reach the cloud model unmasked.
                raise _refuse("toward a cloud model an MCP tool must keep require_approval 'always' (or unset), "
                              "so its result returns through this gate")
    extra = data.get("extra_body")
    if isinstance(extra, dict):
        check_mcp_tools(extra, masked)


def check_sendable(data: dict) -> list:
    """Refuse what cannot be scanned (400); otherwise return the request's text slots."""
    check_mcp_tools(data, masked=True)
    if data.get("vector_store_ids") or any(
        isinstance(t, dict) and t.get("type") == "file_search" for t in data.get("tools") or []
    ):
        raise _refuse("vector stores are not combined with a non-local model yet")
    return _slots(data)


def _replace(text: str, spans: list[tuple[int, int, str]]) -> str:
    """Replace detected spans by <ENTITY_TYPE> (Presidio's default).

    Overlapping spans are merged into one covering both, so no tail of the longer one survives.
    """
    merged: list[tuple[int, int, str]] = []
    for s, e, t in sorted(spans, key=lambda x: (x[0], -x[1])):
        if merged and s < merged[-1][1]:
            ms, me, mt = merged[-1]
            if e > me:
                merged[-1] = (ms, e, mt)
        else:
            merged.append((s, e, t))
    for s, e, t in reversed(merged):
        text = text[:s] + f"<{t}>" + text[e:]
    return text


def _use_local_token_counting() -> None:
    """Make /v1/messages/count_tokens (and friends) count locally.

    LiteLLM would otherwise post the whole conversation (messages, system, tools) to Anthropic's
    count-tokens API, and that route never runs a pre-call hook. Returning None from the single
    choke point makes it fall through to its local tokenizer.
    """
    try:
        from litellm.proxy import proxy_server
    except Exception:  # noqa: BLE001
        return

    async def _local_only(*args, **kwargs):
        return None

    proxy_server._try_provider_token_count = _local_only


def _team_cache(data, team, key=None):
    """Cache entries are per team, from the authenticated key (never the request body's own
    namespace): a hit must not hand one team's answer to another. A key with no team gets its own
    namespace (its token hash), not a shared one. Keeps the client's ttl/no-cache."""
    c = data.get("cache")
    data["cache"] = {**(c if isinstance(c, dict) else {}), "namespace": team or f"key:{getattr(key, 'token', None) or 'anonymous'}"}
    return data


A2A_PROVIDERS = {"a2a", "a2a_agent"}  # LiteLLM's model prefixes / providers that reach an agent


def _names_an_agent(model: Any, provider: Any, mcp_pol: dict) -> bool:
    """True when a model request would go to an A2A agent: an a2a/ or a2a_agent/ prefix (any case,
    LiteLLM's own routing and provider), that provider named explicitly, or a bare agent name."""
    if isinstance(provider, str) and provider.strip().lower() in A2A_PROVIDERS:
        return True
    if not isinstance(model, str):
        return False
    m = model.strip().lower()
    return ("/" in m and m.split("/", 1)[0] in A2A_PROVIDERS) or m in {n.lower() for n in (mcp_pol.get("agents") or {})}


class CloudPIIGate(CustomLogger):
    def __init__(
        self,
        presidio_analyzer_api_base: str | None = None,
        policy_path: str | None = None,
        mcp_policy_path: str | None = None,
        chunk_chars: int = 100_000,
        chunk_overlap: int = 200,
        timeout: float = 15.0,
        cache_size: int = 512,
    ):
        super().__init__()
        self._path = policy_path
        self._mcp_path = mcp_policy_path
        self._mcp_policy: dict | None = None  # loaded on first use, like the PII policy
        self._analyzer = presidio_analyzer_api_base
        self._policy: dict | None = None  # loaded on first use: importing must not need the file
        self._helpers: dict[tuple[str, str], _OPTIONAL_PresidioPIIMasking] = {}
        self.chunk_chars, self.chunk_overlap, self.timeout = chunk_chars, chunk_overlap, timeout
        self._cache: OrderedDict = OrderedDict()
        self._cache_size = cache_size
        _use_local_token_counting()

    @property
    def policy(self) -> dict:
        if self._policy is None:
            self._policy = load_policy(self._path or os.environ.get("PII_POLICY_PATH", "/app/pii_policy.yaml"))
        return self._policy

    @property
    def mcp_policy(self) -> dict:
        if self._mcp_policy is None:
            self._mcp_policy = mcp_policy.load_policy(
                self._mcp_path or os.environ.get("MCP_POLICY_PATH", "/app/mcp_policy.yaml"))
        return self._mcp_policy

    @staticmethod
    def _all_local(model: str, team: str | None = None) -> bool:
        """Every router deployment behind `model` is local (pii_policy.deployments_all_local), the
        global ones and those the key's team would be served: a team-scoped deployment (BYOK, added
        in the UI) is indexed apart and `get_model_list(model_name=...)` alone does not see it.
        Fail closed: no router, no deployment, or a lookup that raises, is not local."""
        try:
            from litellm.proxy import proxy_server
            router = proxy_server.llm_router
            if router is None:
                return False
            found = list(router.get_model_list(model_name=model) or [])
            if team:
                found += list(router.get_model_list(model_name=model, team_id=team) or [])
            return deployments_all_local(model, found)
        except Exception:  # noqa: BLE001
            return False

    def _helper(self, group: str, lang: str) -> _OPTIONAL_PresidioPIIMasking:
        # Presidio's entities, language and thresholds are instance state, so one helper per
        # (group, language) rather than mutating a shared one under concurrent requests.
        if (group, lang) not in self._helpers:
            g = self.policy["groups"][group]
            self._helpers[(group, lang)] = _OPTIONAL_PresidioPIIMasking(
                presidio_analyzer_api_base=self._analyzer,
                presidio_anonymizer_api_base=self._analyzer,  # required by the helper, never called
                pii_entities_config={e: "MASK" for e in entities_for(self.policy, (group,))},
                presidio_score_thresholds=g.get("thresholds"),
                presidio_language=lang,
                guardrail_name=f"cloud-pii-{group}-{lang}",
                event_hook="pre_call",
                default_on=False,
            )
        return self._helpers[(group, lang)]

    async def _mask(self, text: str, groups: tuple[str, ...], data: dict) -> str:
        key = (hashlib.sha256(text.encode()).hexdigest(), groups)
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        spans: list[tuple[int, int, str]] = []
        for g in groups:
            for lang in self.policy["groups"][g]["languages"]:
                helper = self._helper(g, lang)
                for start, end in chunk_text(text, self.chunk_chars, self.chunk_overlap):
                    found = await asyncio.wait_for(
                        helper.analyze_text(text=text[start:end], presidio_config=None, request_data=data),
                        timeout=self.timeout,
                    )
                    for r in helper.filter_analyze_results_by_score(found):
                        t = r["entity_type"]
                        spans.append((start + r["start"], start + r["end"], str(getattr(t, "value", t))))
        self._cache[key] = _replace(text, spans)
        if len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)
        return self._cache[key]

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        if call_type == "call_mcp_tool":
            # An MCP tool call has no model and runs on a server we host: it is a matter of who
            # may call what, decided by the authenticated key's team (the PII masking of what
            # comes back to a cloud model is done on the next chat request, as a tool_result).
            for new, old in (("mcp_tool_name", "name"), ("mcp_arguments", "arguments")):
                if new in data and old in data and data[new] != data[old]:
                    raise HTTPException(status_code=403, detail="mcp-policy: ambiguous tool call")
            reason = mcp_policy.refusal(
                self.mcp_policy, getattr(user_api_key_dict, "team_id", None) or None,
                data.get("mcp_tool_name") or data.get("name"),  # /mcp route / REST route bodies
                data.get("mcp_arguments") if "mcp_arguments" in data else data.get("arguments"))
            if reason:
                raise HTTPException(status_code=403, detail=f"mcp-policy: {reason}")
            return data
        if call_type == "asend_message":
            # An A2A call (/a2a/{agent}/...): the proxy sets data["agent_id"] to the registered
            # agent's id itself. Who may call which agent is the key's team (mcp_policy.yaml,
            # `agents:`). The message is not masked: only agents that use local models are listed.
            reason = mcp_policy.agent_refusal(
                self.mcp_policy, getattr(user_api_key_dict, "team_id", None) or None, data.get("agent_id"))
            if reason:
                raise HTTPException(status_code=403, detail=f"agent-policy: {reason}")
            return data
        model = data.get("model")
        if _names_an_agent(model, data.get("custom_llm_provider"), self.mcp_policy):
            # A registered agent is also reachable as model "a2a/<name>" on the chat routes (and the
            # a2a_agent provider takes a caller-chosen api_base), which would skip the agent check
            # above: closed for everyone, agents go through /a2a/.
            raise HTTPException(status_code=403, detail="agent-policy: call agents on /a2a/, not as a model")
        for key in FALLBACK_KEYS:  # the router would retry on a fallback: same rule, local or cloud
            if any(_names_an_agent(n, n, self.mcp_policy) for n in _strings(data.get(key))):
                raise HTTPException(status_code=403, detail="agent-policy: an agent cannot be a fallback")
        if call_type == "pass_through_endpoint":
            # The body's `model` does not decide where a pass-through request goes, so it cannot
            # make the request local.
            raise _refuse("provider pass-through is not available (it is not masked)")
        # The team is the authenticated key's team_id, never anything the request body says; a
        # team alias can be duplicated or renamed, the id cannot. No team: the strictest set.
        team = getattr(user_api_key_dict, "team_id", None) or None
        # An alias listed local is local only if every deployment behind it is: one that reaches a
        # cloud provider makes the request a cloud request (no router, or a failed lookup: cloud).
        local_alias = isinstance(model, str) and model in self.policy["local_models"]
        decision = decide(self.policy, None if local_alias and not self._all_local(model, team) else model, team)

        if not decision.mask:
            check_mcp_tools(data)
            # A local request may carry its own fallbacks: if one names a cloud alias, the router
            # would retry there with the prompt we left unmasked. Every name must be local.
            for key in FALLBACK_KEYS:
                for name in _strings(data.get(key)):
                    if name not in self.policy["local_models"] or not self._all_local(name, team):
                        raise _refuse(f"'{name}' is not a local model; it cannot be a fallback of a local request")
            return _team_cache(data, team, user_api_key_dict)  # local: the data never leaves the Macs

        if call_type not in ALLOWED_CALL_TYPES:
            raise _refuse(f"the '{call_type}' endpoint is not available toward a non-local model (it is not masked)")
        slots = check_sendable(data)  # refuse before touching anything
        try:
            for container, key, *flag in slots:
                if flag == [KEY]:  # a dict key cannot be masked without renaming it: refuse instead
                    if await self._mask(key, decision.groups, data) != key:
                        raise _refuse("a field name contains personal information and cannot be altered")
                    continue
                masked = await self._mask(container[key], decision.groups, data)
                if flag and masked != container[key]:
                    raise _refuse("a field that cannot be altered contains personal information")
                if not flag:
                    container[key] = masked
        except HTTPException:
            raise
        except Exception:
            # Fail closed, and never put the text in the error.
            raise HTTPException(status_code=503, detail="cloud-pii: PII scanning unavailable, request refused") from None
        return _team_cache(data, team, user_api_key_dict)


gate = CloudPIIGate()
