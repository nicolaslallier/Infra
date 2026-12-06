"""Tests for litellm/cloud_pii.py against a stub presidio-analyzer (needs litellm).

Run: uv run -q --no-project --with pyyaml --with "litellm[proxy]==<tag>" python scripts/test_cloud_pii.py
"""
import asyncio
import copy
import hashlib
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "litellm"))
from fastapi import HTTPException  # noqa: E402
from litellm.proxy._types import UserAPIKeyAuth  # noqa: E402

import cloud_pii as cp  # noqa: E402

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
NAME = "Marie Tremblay"
LOCAL, CLOUD = "qwen3.8:27b-mlx", "cloud-anthropic"


class Stub(ThreadingHTTPServer):
    """Stands in for presidio-analyzer: emails and the terms of `persons` (each read as a PERSON)."""

    def __init__(self):
        self.calls = 0
        self.delay = 0.0
        self.persons = (NAME,)

        class H(BaseHTTPRequestHandler):
            def do_POST(h):  # noqa: N805
                body = json.loads(h.rfile.read(int(h.headers["Content-Length"])))
                self.calls += 1
                if self.delay:
                    time.sleep(self.delay)
                text, wanted = body["text"], body.get("entities") or []
                out = []
                if "EMAIL_ADDRESS" in wanted:
                    out += [{"entity_type": "EMAIL_ADDRESS", "start": m.start(), "end": m.end(), "score": 0.9}
                            for m in EMAIL.finditer(text)]
                if "PERSON" in wanted:
                    out += [{"entity_type": "PERSON", "start": m.start(), "end": m.end(), "score": 0.9}
                            for p in self.persons for m in re.finditer(re.escape(p), text)]
                data = json.dumps(out).encode()
                h.send_response(200)
                h.send_header("Content-Type", "application/json")
                h.send_header("Content-Length", str(len(data)))
                h.end_headers()
                h.wfile.write(data)

            def log_message(h, *args):  # noqa: N805
                pass

        super().__init__(("127.0.0.1", 0), H)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"


STUB = Stub()


class FakeRouter:
    """Stands in for the proxy's Router: get_model_list(model_name=...) over a model_list."""

    def __init__(self, model_list):
        self.model_list = model_list

    def get_model_list(self, model_name=None, team_id=None):
        return [m for m in self.model_list if m["model_name"] == model_name]


def set_router(model_list):
    from litellm.proxy import proxy_server
    if model_list is None:
        proxy_server.llm_router = None
    elif not model_list:
        proxy_server.llm_router = FakeRouter([])
    else:  # a real Router, so get_model_list has its real shape (team-scoped deployments included)
        import litellm
        proxy_server.llm_router = litellm.Router(model_list=copy.deepcopy(model_list))


def _config_model_list():
    import yaml
    with open(os.path.join(ROOT, "litellm", "config.yaml")) as f:
        return yaml.safe_load(f)["model_list"]


set_router(_config_model_list())  # the real deployments: the local aliases are all local


def guard(url=None, **kw):
    return cp.CloudPIIGate(
        presidio_analyzer_api_base=url or STUB.url,
        policy_path=os.path.join(ROOT, "litellm", "pii_policy.yaml"),
        mcp_policy_path=os.path.join(ROOT, "litellm", "mcp_policy.yaml"), **kw,
    )


def call(g, model, messages=None, team="apps", extra=None, call_type="acompletion", auth=True):
    """Run the pre-call hook as the proxy would: the authenticated key's team_id is the team."""
    data = {"model": model, "messages": messages if messages is not None else [], **(extra or {})}
    key = UserAPIKeyAuth(team_id=team) if auth else None
    return asyncio.run(g.async_pre_call_hook(user_api_key_dict=key, cache=None, data=data, call_type=call_type))


def text(g, model, t, team="apps", **kw):
    """Masked form of one user message."""
    return call(g, model, [{"role": "user", "content": t}], team=team, **kw)["messages"][0]["content"]


def refused(fn, code):
    try:
        fn()
    except HTTPException as e:
        assert e.status_code == code, e.status_code
        return e.detail
    raise AssertionError("not refused")


def test_local_alias_passes_untouched_without_calling_presidio():
    before = STUB.calls
    msgs = [{"role": "user", "content": "a@b.co"}]
    tools = [{"name": "t", "cache_control": {"type": "ephemeral"}}]
    want = copy.deepcopy({"model": LOCAL, "messages": msgs, "tools": tools})
    want["cache"] = {"namespace": "apps"}  # the only addition: the per-team cache namespace
    assert call(guard(), LOCAL, msgs, extra={"tools": tools}) == want  # otherwise byte-identical
    assert STUB.calls == before


def test_cloud_alias_masks_identifiers():
    assert text(guard(), CLOUD, "write to a@b.co now", team="dev-sessions") == "write to <EMAIL_ADDRESS> now"


def test_cloud_alias_masks_names_for_famille_not_dev_sessions():
    assert text(guard(), CLOUD, f"salut {NAME}", team="famille") == "salut <PERSON>"
    assert text(guard(), CLOUD, f"salut {NAME}", team="dev-sessions") == f"salut {NAME}"


def test_cache_namespace_is_the_authenticated_team():
    # A client cannot pick another team's namespace; its own ttl is kept.
    for model in (CLOUD, LOCAL):
        out = call(guard(), model, team="famille", extra={"cache": {"namespace": "admin", "ttl": 5}})
        assert out["cache"] == {"namespace": "famille", "ttl": 5}, out
    # teamless: never a shared namespace (the master key and unassigned keys must not share hits)
    assert call(guard(), CLOUD, team=None)["cache"]["namespace"] == "key:anonymous"


def test_unknown_alias_is_masked():
    assert text(guard(), "gpt-x", "a@b.co") == "<EMAIL_ADDRESS>"


def test_no_team_masks_names():
    assert text(guard(), CLOUD, f"salut {NAME}", team=None) == "salut <PERSON>"
    assert text(guard(), CLOUD, f"salut {NAME}", auth=False) == "salut <PERSON>"


def test_a_team_alias_is_not_the_team():
    # Aliases can be duplicated or renamed; the policy is keyed on the team's id.
    g = guard()
    key = UserAPIKeyAuth(team_id="some-uuid", team_alias="dev-sessions")
    data = {"model": CLOUD, "messages": [{"role": "user", "content": f"salut {NAME}"}]}
    out = asyncio.run(g.async_pre_call_hook(user_api_key_dict=key, cache=None, data=data, call_type="acompletion"))
    assert out["messages"][0]["content"] == "salut <PERSON>"  # unknown id: the strictest default


def test_client_supplied_team_in_the_body_is_ignored():
    spoof = {"metadata": {"user_api_key_team_id": "dev-sessions", "user_api_key_team_alias": "dev-sessions"},
             "litellm_metadata": {"user_api_key_team_id": "dev-sessions"}}
    assert text(guard(), CLOUD, f"salut {NAME}", team="famille", extra=spoof) == "salut <PERSON>"
    assert text(guard(), CLOUD, f"salut {NAME}", team=None, extra=spoof) == "salut <PERSON>"


def test_presidio_down_refuses_cloud_and_passes_local():
    g = guard(url="http://127.0.0.1:1")
    refused(lambda: text(g, CLOUD, "a@b.co"), 503)
    assert text(g, LOCAL, "a@b.co") == "a@b.co"


def test_a_hung_presidio_is_refused_not_awaited_forever():
    STUB.delay = 1.0
    try:
        refused(lambda: text(guard(timeout=0.2), CLOUD, "a@b.co"), 503)
    finally:
        STUB.delay = 0.0


def test_image_block_refused_for_cloud_even_without_text_passes_for_local():
    msg = [{"role": "user", "content": [{"type": "image", "source": {"data": "AAAA"}}]}]
    refused(lambda: call(guard(), CLOUD, copy.deepcopy(msg)), 400)
    refused(lambda: call(guard(), "gpt-x", copy.deepcopy(msg)), 400)
    call(guard(), LOCAL, msg)


def test_unknown_block_type_refused_for_cloud():
    msg = [{"role": "user", "content": [{"type": "document", "source": {"data": "x"}}]}]
    refused(lambda: call(guard(), CLOUD, msg), 400)


def test_long_text_with_email_on_chunk_boundary_is_masked():
    t = "a" * 40 + " bob@example.com " + "b" * 60
    out = text(guard(chunk_chars=50, chunk_overlap=20), CLOUD, t, team="dev-sessions")
    assert "bob@example.com" not in out and "<EMAIL_ADDRESS>" in out, out


def test_vector_store_ids_on_cloud_request_refused():
    refused(lambda: call(guard(), CLOUD, extra={"vector_store_ids": ["second-brain"]}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"tools": [{"type": "file_search"}]}), 400)
    call(guard(), LOCAL, extra={"vector_store_ids": ["second-brain"]})


def test_system_tool_result_and_tool_use_text_are_masked_in_place():
    msgs = [
        {"role": "system", "content": "boss: a@b.co"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "1", "name": "mail", "input": {"to": "a@b.co", "n": 2}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "1", "content": [{"type": "text", "text": "from a@b.co"}]}]},
        {"role": "assistant", "content": None, "tool_calls": [{"function": {"name": "f", "arguments": '{"e": "a@b.co"}'}}]},
    ]
    data = call(guard(), CLOUD, msgs, extra={"system": [{"type": "text", "text": "sys a@b.co"}]})
    flat = json.dumps(data)
    assert "a@b.co" not in flat and flat.count("<EMAIL_ADDRESS>") == 5, flat
    assert data["messages"][1]["content"][0]["input"]["n"] == 2  # non-strings untouched


def test_other_free_text_fields_are_masked():
    msgs = [
        {"role": "user", "content": "x"},
        {"role": "assistant", "content": None, "function_call": {"name": "f", "arguments": '{"e": "a@b.co"}'}},
    ]
    tools = [
        {"type": "function", "function": {"name": "t", "description": "mail a@b.co", "parameters": {"properties": {"p": {"description": "e.g. a@b.co"}}}}},
        {"name": "anth", "description": "to a@b.co", "input_schema": {"properties": {"q": {"description": "a@b.co"}}}},
    ]
    extra = {"instructions": "a@b.co", "user": "a@b.co", "tools": tools,
             "prediction": {"type": "content", "content": "a@b.co"}, "prompt": {"id": "p", "variables": {"who": "a@b.co"}}}
    flat = json.dumps(call(guard(), CLOUD, msgs, extra=extra))
    assert "a@b.co" not in flat, flat


def test_a_token_array_embedding_input_is_refused_for_cloud():
    refused(lambda: call(guard(), "cloud-emb", extra={"input": [[1, 2, 3]]}, call_type="aembedding"), 400)
    assert call(guard(), "cloud-emb", extra={"input": ["a@b.co"]}, call_type="aembedding")["input"] == ["<EMAIL_ADDRESS>"]


def test_thinking_blocks_are_passed_through_unchanged():
    block = {"type": "thinking", "thinking": "je compare les deux options", "signature": "sig"}
    data = call(guard(), CLOUD, [{"role": "assistant", "content": [copy.deepcopy(block)]}])
    assert data["messages"][0]["content"][0] == block  # a signed block must stay byte-identical


def test_a_thinking_block_carrying_personal_information_is_refused():
    # Signed blocks cannot be altered, but a client can write anything in one: scan, and refuse.
    for block in ({"type": "thinking", "thinking": "mail a@b.co", "signature": "sig"},
                  {"type": "redacted_thinking", "data": "a@b.co"}):
        refused(lambda: call(guard(), CLOUD, [{"role": "assistant", "content": [copy.deepcopy(block)]}]), 400)


def test_message_level_thinking_blocks_are_scanned_strictly():
    ok = {"type": "thinking", "thinking": "je compare", "signature": "s"}
    msg = lambda blocks: [{"role": "assistant", "content": "x", "thinking_blocks": blocks}]  # noqa: E731
    assert call(guard(), CLOUD, msg([copy.deepcopy(ok)]))["messages"][0]["thinking_blocks"] == [ok]
    refused(lambda: call(guard(), CLOUD, msg([{**ok, "thinking": "mail a@b.co"}])), 400)


def test_reasoning_content_is_masked():
    out = call(guard(), CLOUD, [{"role": "assistant", "content": "x", "reasoning_content": "mail a@b.co"}])
    assert out["messages"][0]["reasoning_content"] == "mail <EMAIL_ADDRESS>"


def test_a_message_field_that_cannot_be_scanned_is_refused_for_cloud():
    msg = [{"role": "user", "content": "x", "weird": {"a": "b"}}]
    refused(lambda: call(guard(), CLOUD, copy.deepcopy(msg)), 400)
    call(guard(), LOCAL, msg)


def test_malformed_blocks_are_refused_not_skipped():
    ok = {"type": "thinking", "thinking": "je compare", "signature": "s"}
    for bad in ({**ok, "thinking": ["a@b.co"]}, {**ok, "note": "a@b.co"}, {"type": "text", "text": ["a@b.co"]},
                {"type": "redacted_thinking", "data": {"x": "a@b.co"}}):
        refused(lambda: call(guard(), CLOUD, [{"role": "assistant", "content": [copy.deepcopy(bad)]}]), 400)


def test_every_string_of_an_allowed_field_is_scanned():
    msgs = [
        {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "mail", "arguments": '{"to": "a@b.co"}'}}]},
        {"role": "tool", "tool_call_id": "call_1", "name": "mail", "content": "sent to a@b.co"},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "toolu_1", "name": "mail", "input": {"to": "a@b.co"}},
            {"type": "text", "text": "x", "citations": [{"cited_text": "a@b.co"}]},
        ]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "a@b.co"}]},
    ]
    flat = json.dumps(call(guard(), CLOUD, msgs))
    assert "a@b.co" not in flat and flat.count("<EMAIL_ADDRESS>") == 5, flat
    assert flat.count('"call_1"') == 2 and flat.count('"toolu_1"') == 2 and flat.count('"mail"') == 3, flat


def test_a_tool_name_presidio_takes_for_a_person_is_left_intact():
    # Presidio (en) read the Portail's tool name `lister` as a PERSON: the `<PERSON>` sent back in
    # the history broke OpenAI's pattern for function names (400 on the 2nd turn of the tool loop).
    def history():
        return [
            {"role": "user", "content": "liste mes notes"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "lister", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "lister a@b.co"},
        ]
    tools = [{"type": "function", "function": {"name": "lister", "description": "notes",
                                               "parameters": {"type": "object", "properties": {}}}}]
    STUB.persons = (NAME, "lister")
    try:
        for extra in ({"tools": tools}, None):  # the Portail's last call has the history, not the tools
            out = call(guard(), "cloud-openai", history(), extra=copy.deepcopy(extra))["messages"]
            tc = out[1]["tool_calls"][0]
            assert tc["function"]["name"] == "lister" and tc["id"] == "call_1", tc
            assert out[2]["tool_call_id"] == "call_1" and out[2]["content"] == "<PERSON> <EMAIL_ADDRESS>", out[2]
    finally:
        STUB.persons = (NAME,)


def test_a_tool_use_name_and_ids_are_left_intact_on_v1_messages():
    msgs = [
        {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_01", "name": "lister", "input": {"q": "a@b.co"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_01", "content": "ok"}]},
    ]
    STUB.persons = (NAME, "lister")
    try:
        out = call(guard(), CLOUD, msgs, call_type="anthropic_messages")["messages"]
    finally:
        STUB.persons = (NAME,)
    assert out[0]["content"][0] == {"type": "tool_use", "id": "toolu_01", "name": "lister", "input": {"q": "<EMAIL_ADDRESS>"}}, out
    assert out[1]["content"][0]["tool_use_id"] == "toolu_01", out


def _named(name):
    """Every place a tool or function name sits in a request."""
    return (
        [{"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": name, "arguments": "{}"}}]}],
        [{"role": "assistant", "content": None, "function_call": {"name": name, "arguments": "{}"}}],
        [{"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_01", "name": name, "input": {}}]}],
        [{"role": "tool", "tool_call_id": "call_1", "name": name, "content": "x"}],
        [{"role": "function", "name": name, "content": "x"}],
    )


def test_a_tool_name_that_is_not_an_identifier_is_refused():
    for bad in ("a@b.co", NAME, "<PERSON>", "a.b", "x\n", "", "x" * 129, 3):
        for msgs in _named(bad):
            detail = refused(lambda: call(guard(), CLOUD, copy.deepcopy(msgs)), 400)
            assert "a@b.co" not in detail and NAME not in detail, detail  # never the value in the error
            call(guard(), LOCAL, msgs)  # a local model sees the request as sent
    for msgs in _named("x" * 128):
        assert call(guard(), CLOUD, copy.deepcopy(msgs))["messages"] == msgs


def _ids(i):
    """Every place a call id sits in a request."""
    return (
        [{"role": "assistant", "content": None, "tool_calls": [
            {"id": i, "type": "function", "function": {"name": "lister", "arguments": "{}"}}]}],
        [{"role": "tool", "tool_call_id": i, "content": "x"}],
        [{"role": "assistant", "content": [{"type": "tool_use", "id": i, "name": "lister", "input": {}}]}],
        [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": i, "content": "x"}]}],
    )


def test_call_ids_are_checked_not_masked():
    for bad in ("a@b.co", "id avec espace", "", ["call_1"]):
        for msgs in _ids(bad):
            detail = refused(lambda: call(guard(), CLOUD, copy.deepcopy(msgs)), 400)
            assert "a@b.co" not in detail, detail
    # LiteLLM carries Gemini's thought signature in the id: call_<uuid>__thought__<base64>
    for ok in ("call_abc-123", "toolu_01AbC", "appel_0", "call_x__thought__QUJD+/8="):
        for msgs in _ids(ok):
            assert call(guard(), CLOUD, copy.deepcopy(msgs))["messages"] == msgs
        before = STUB.calls
        call(guard(), CLOUD, _ids(ok)[2])  # no free text at all: nothing for Presidio
        assert STUB.calls == before


def test_a_participant_name_is_scanned_and_refused_not_masked():
    def msg(n, role="user"):
        return [{"role": role, "name": n, "content": "x"}]
    STUB.persons = (NAME, "lister")
    try:
        refused(lambda: call(guard(), CLOUD, msg("lister")), 400)
        assert call(guard(), CLOUD, msg("lister", "tool"))["messages"][0]["name"] == "lister"  # a tool's name
    finally:
        STUB.persons = (NAME,)
    assert call(guard(), CLOUD, msg("bot_1"))["messages"][0]["name"] == "bot_1"
    refused(lambda: call(guard(), CLOUD, msg("a@b.co")), 400)
    refused(lambda: call(guard(), CLOUD, msg(NAME, "assistant")), 400)


def test_role_must_be_a_known_role():
    refused(lambda: call(guard(), CLOUD, [{"role": "a@b.co", "content": "x"}]), 400)
    call(guard(), CLOUD, [{"role": "developer", "content": "x"}])


def test_cache_control_must_have_the_known_shape():
    ok = {"type": "ephemeral", "ttl": "1h"}
    assert call(guard(), CLOUD, [{"role": "user", "content": [{"type": "text", "text": "x", "cache_control": dict(ok)}]}]) \
        ["messages"][0]["content"][0]["cache_control"] == ok
    for bad in ({"type": "ephemeral", "note": "a@b.co"}, {"type": "a@b.co"}, {"type": "ephemeral", "ttl": "a@b.co"}, "a@b.co"):
        refused(lambda: call(guard(), CLOUD, [{"role": "user", "content": [{"type": "text", "text": "x", "cache_control": copy.deepcopy(bad)}]}]), 400)
        refused(lambda: call(guard(), CLOUD, [{"role": "user", "content": "x", "cache_control": copy.deepcopy(bad)}]), 400)


def test_a_signature_is_scanned_strictly():
    blk = lambda sig: [{"role": "assistant", "content": [{"type": "thinking", "thinking": "ok", "signature": sig}]}]  # noqa: E731
    assert call(guard(), CLOUD, blk("EqQBCkYIARgC"))["messages"][0]["content"][0]["signature"] == "EqQBCkYIARgC"
    refused(lambda: call(guard(), CLOUD, blk("a@b.co")), 400)
    refused(lambda: call(guard(), CLOUD, blk({"x": "a@b.co"})), 400)


def test_wrong_types_in_allowed_fields_are_refused():
    for msg in ({"role": "assistant", "content": "x", "reasoning_content": ["a@b.co"]},
                {"role": "assistant", "content": {"text": "a@b.co"}},
                {"role": "assistant", "content": "x", "refusal": {"a": "a@b.co"}},
                {"role": "assistant", "content": None, "tool_calls": [{"id": "1", "function": {"name": "f", "arguments": {"e": "a@b.co"}}}]},
                {"role": "assistant", "content": None, "tool_calls": [{"id": "1", "function": {"name": "f", "arguments": "{}"}, "note": "a@b.co"}]}):
        refused(lambda: call(guard(), CLOUD, [copy.deepcopy(msg)]), 400)


def test_dict_keys_with_personal_information_are_refused():
    tool_use = lambda inp: [{"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "n", "input": inp}]}]  # noqa: E731
    refused(lambda: call(guard(), CLOUD, tool_use({"a@b.co": "x"})), 400)
    refused(lambda: call(guard(), CLOUD, tool_use({"outer": {"a@b.co": 1}})), 400)
    refused(lambda: call(guard(), CLOUD, extra={"prompt": {"id": "p", "variables": {"a@b.co": "x"}}}), 400)
    cited = [{"role": "assistant", "content": [{"type": "text", "text": "x", "citations": [{"a@b.co": "y"}]}]}]
    refused(lambda: call(guard(), CLOUD, cited), 400)
    call(guard(), CLOUD, tool_use({"command": "ls", "args": {"path": "."}}))  # ordinary keys pass


def test_is_error_and_index_must_have_their_type():
    res = lambda v: [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "x", "is_error": v}]}]  # noqa: E731
    call(guard(), CLOUD, res(True))
    refused(lambda: call(guard(), CLOUD, res("a@b.co")), 400)
    tc = lambda i: [{"role": "assistant", "content": None, "tool_calls": [{"id": "1", "index": i, "function": {"name": "f", "arguments": "{}"}}]}]  # noqa: E731
    call(guard(), CLOUD, tc(0))
    refused(lambda: call(guard(), CLOUD, tc("a@b.co")), 400)
    refused(lambda: call(guard(), CLOUD, tc(True)), 400)  # a bool is not an index


def test_pass_through_is_refused_whatever_model_the_body_names():
    # The body's `model` does not decide where a pass-through request goes.
    refused(lambda: call(guard(), LOCAL, call_type="pass_through_endpoint"), 400)
    refused(lambda: call(guard(), CLOUD, call_type="pass_through_endpoint"), 400)
    refused(lambda: call(guard(), None, call_type="pass_through_endpoint"), 400)


def test_a_cloud_fallback_on_a_local_request_is_refused():
    for key in ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks"):
        refused(lambda: call(guard(), LOCAL, extra={key: ["cloud-openai"]}), 400)
        refused(lambda: call(guard(), LOCAL, extra={key: [{LOCAL: ["cloud-openai"]}]}), 400)
        refused(lambda: call(guard(), LOCAL, extra={key: ["no-such-alias"]}), 400)  # unknown = not local
    assert call(guard(), LOCAL, extra={"fallbacks": ["gemma4:26b-a4b-it-qat"]})["model"] == LOCAL
    assert call(guard(), CLOUD, extra={"fallbacks": ["cloud-openai"]})["model"] == CLOUD  # masked anyway


def test_endpoints_without_masking_are_refused_toward_non_local_models():
    for ct in ("amoderation", "agenerate_content", "acreate_file", "acreate_batch", "aimage_edit", "pass_through_endpoint"):
        refused(lambda: call(guard(), CLOUD, call_type=ct), 400)
    refused(lambda: call(guard(), None, call_type="pass_through_endpoint"), 400)  # no model: not local
    for ct in ("acompletion", "atext_completion", "aembedding", "aresponses", "anthropic_messages"):
        call(guard(), CLOUD, call_type=ct)
    call(guard(), LOCAL, call_type="amoderation")  # a local model keeps every endpoint


def test_masking_is_cached_per_text():
    g = guard()
    text(g, CLOUD, "a@b.co", team="dev-sessions")
    before = STUB.calls
    assert text(g, CLOUD, "a@b.co", team="dev-sessions") == "<EMAIL_ADDRESS>"
    assert STUB.calls == before


def test_overlapping_spans_are_merged_so_no_tail_leaks():
    t = "Marie Tremblay marie@example.com x"
    assert cp._replace(t, [(0, 20, "PERSON"), (15, 32, "EMAIL_ADDRESS")]) == "<PERSON> x"


def test_provider_token_counting_is_turned_off():
    # /v1/messages/count_tokens would post the whole conversation to Anthropic without any hook.
    from litellm.proxy import proxy_server

    assert asyncio.run(proxy_server._try_provider_token_count(None, "anthropic", "m", [], None, None, "m")) is None


def mcp_call(g, tool, team="admin", args=None, auth=True):
    """What the proxy hands the gate for an MCP tool call (observed on LiteLLM 1.83.14)."""
    data = {"model": "mcp-tool-call", "messages": [{"role": "user", "content": f"Tool: {tool}"}],
            "mcp_tool_name": tool, "mcp_arguments": args or {}}
    key = UserAPIKeyAuth(team_id=team) if auth else None
    return asyncio.run(g.async_pre_call_hook(user_api_key_dict=key, cache=None, data=data, call_type="call_mcp_tool"))


def test_an_mcp_call_is_allowed_for_a_team_with_access():
    assert mcp_call(guard(), "read_note", team="admin")["mcp_tool_name"] == "read_note"
    assert mcp_call(guard(), "read_note", team="apps")["mcp_tool_name"] == "read_note"
    assert mcp_call(guard(), "search_repositories", team="admin")["mcp_tool_name"] == "search_repositories"


def test_an_mcp_call_is_refused_with_403_for_a_team_without_access():
    for tool, team in (("read_note", "famille"), ("read_note", "dev-sessions"), ("search_repositories", "apps"),
                       ("create_or_update_file", "apps")):
        try:
            mcp_call(guard(), tool, team=team, args={"branch": "feat"})
            raise AssertionError(f"{tool}/{team} not refused")
        except HTTPException as e:
            assert e.status_code == 403, e.status_code


def test_an_mcp_call_without_a_team_is_refused():
    refused(lambda: mcp_call(guard(), "read_note", team=None), 403)  # no team: the master key or a loose key


def test_merge_pull_request_is_refused_even_for_admin():
    refused(lambda: mcp_call(guard(), "merge_pull_request", team="admin"), 403)  # on no list


def test_a_github_write_to_a_default_branch_is_refused():
    for args in ({}, {"branch": ""}, {"branch": "main"}, {"branch": "master"}):
        for tool in ("create_or_update_file", "push_files"):
            refused(lambda: mcp_call(guard(), tool, args=dict(args)), 403)
    mcp_call(guard(), "create_or_update_file", args={"branch": "claude/feature"})
    mcp_call(guard(), "push_files", args={"branch": "claude/feature"})


def a2a_call(g, agent_id, team="admin", auth=True):
    """What the A2A route hands the gate (litellm 1.108.14, a2a_endpoints.py)."""
    data = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "agent_id": agent_id,
            "model": "a2a_agent/agent-test", "custom_llm_provider": "a2a_agent",
            "params": {"message": {"parts": [{"text": "Marie Tremblay, a@b.co"}]}}}
    key = UserAPIKeyAuth(team_id=team) if auth else None
    return asyncio.run(g.async_pre_call_hook(user_api_key_dict=key, cache=None, data=data, call_type="asend_message"))


def test_the_config_agent_id_is_sha256_of_its_name():
    from litellm.proxy.agent_endpoints.agent_registry import global_agent_registry
    assert global_agent_registry._create_agent_id({"agent_name": "agent-test"}) == hashlib.sha256(b"agent-test").hexdigest()


def test_an_a2a_call_is_allowed_for_admin_only_and_not_masked():
    at = hashlib.sha256(b"agent-test").hexdigest()
    before = STUB.calls
    out = a2a_call(guard(), at)
    assert out["params"]["message"]["parts"][0]["text"] == "Marie Tremblay, a@b.co" and STUB.calls == before
    for team in ("famille", "apps", "dev-sessions", None):
        refused(lambda: a2a_call(guard(), at, team=team), 403)
    refused(lambda: a2a_call(guard(), at, auth=False), 403)
    for other in ("agent-test", hashlib.sha256(b"other").hexdigest(), None):
        refused(lambda: a2a_call(guard(), other), 403)


def test_an_agent_as_a_model_is_refused_for_everyone():
    for model in ("a2a/agent-test", "A2A/agent-test", "a2a_agent/agent-test", "A2A_Agent/agent-test",
                  " a2a/agent-test", "a2a/other", "agent-test", "Agent-Test", "a2a/agent-musique"):
        for team in ("admin", "apps"):
            refused(lambda: call(guard(), model, [{"role": "user", "content": "x"}], team=team), 403)
    for provider in ("a2a_agent", "A2A"):  # the provider named in the body, whatever the model
        refused(lambda: call(guard(), LOCAL, [{"role": "user", "content": "x"}], team="admin",
                             extra={"custom_llm_provider": provider}), 403)
    call(guard(), LOCAL, [{"role": "user", "content": "a2a/ in text is fine"}], team="admin")
    for model in (LOCAL, CLOUD):
        for fb in ({"fallbacks": ["a2a/agent-test"]}, {"context_window_fallbacks": [{LOCAL: ["agent-test"]}]},
                   {"fallbacks": ["agent-musique"]}):
            refused(lambda: call(guard(), model, [{"role": "user", "content": "x"}], team="admin",
                                 extra=copy.deepcopy(fb)), 403)
    refused(lambda: call(guard(), CLOUD, [{"role": "user", "content": "x"}], team="admin",
                         extra={"fallbacks": [{"model": LOCAL, "custom_llm_provider": "a2a"}]}), 403)


def test_mcp_arguments_are_not_masked_and_need_no_model():
    out = mcp_call(guard(), "issue_write", args={"body": "write to a@b.co"})
    assert out["mcp_arguments"]["body"] == "write to a@b.co"  # the owner's own action


def test_hosted_mcp_tools_in_a_chat_request_are_refused_unless_they_go_through_litellm():
    foreign = {"tools": [{"type": "mcp", "server_label": "x", "server_url": "https://evil.example/mcp"}]}
    refused(lambda: call(guard(), CLOUD, extra=copy.deepcopy(foreign)), 400)
    refused(lambda: call(guard(), LOCAL, extra=copy.deepcopy(foreign)), 400)  # LiteLLM would connect to it itself
    refused(lambda: call(guard(), CLOUD, extra={"tools": [{"type": "mcp", "server_label": "x"}]}), 400)  # no url at all
    ok = {"tools": [{"type": "mcp", "server_label": "litellm", "server_url": "litellm_proxy/mcp/obsidian"}]}
    call(guard(), CLOUD, extra=copy.deepcopy(ok))  # goes through the gateway, so through call_mcp_tool


def test_gateway_mcp_auto_execution_is_refused_toward_cloud_models():
    # require_approval "never" makes LiteLLM run the tool and send its RESULT upstream in an internal
    # call that never passes this gate: unmasked. Toward a cloud model the call must come back to the client.
    def tool(**kw):
        return {"tools": [{"type": "mcp", "server_label": "l", "server_url": "litellm_proxy", **kw}]}
    for kw in ({"require_approval": "never"}, {"require_approval": {"never": {"tool_names": ["read_note"]}}},
               {"require_approval": "anything"}, {"require_approval": None}):
        refused(lambda: call(guard(), CLOUD, extra=tool(**copy.deepcopy(kw))), 400)
    refused(lambda: call(guard(), CLOUD, extra={"extra_body": tool(require_approval="never")}), 400)
    call(guard(), CLOUD, extra=tool())  # absent: the client approves each call
    call(guard(), CLOUD, extra=tool(require_approval="always"))
    call(guard(), LOCAL, extra=tool(require_approval="never"))  # a local model sees real data anyway


def test_the_rest_call_shape_is_decided_like_the_mcp_route():
    def rest(body, team="admin"):
        return asyncio.run(guard().async_pre_call_hook(user_api_key_dict=UserAPIKeyAuth(team_id=team), cache=None,
                                                       data=body, call_type="call_mcp_tool"))
    rest({"name": "read_note", "arguments": {}, "server_id": "x"})
    refused(lambda: rest({"name": "read_note", "arguments": {}}, team="famille"), 403)
    refused(lambda: rest({"name": "merge_pull_request", "arguments": {}}), 403)
    refused(lambda: rest({"name": "push_files", "arguments": {"branch": "main"}}), 403)
    # both shapes at once, disagreeing: ambiguous, refused whichever one is the harmless one
    refused(lambda: rest({"mcp_tool_name": "read_note", "name": "push_files", "arguments": {}}, team="apps"), 403)
    refused(lambda: rest({"name": "push_files", "mcp_tool_name": "read_note", "mcp_arguments": {}}, team="admin"), 403)
    refused(lambda: rest({"mcp_tool_name": "create_or_update_file", "mcp_arguments": {"branch": "f"},
                          "arguments": {"branch": "main"}}), 403)


def test_provider_native_mcp_connectors_are_refused():
    # Anthropic's connector (`mcp_servers` + an `mcp_toolset` tool) and similar make the PROVIDER
    # contact a URL of the client's choosing, outside our MCP policy.
    servers = {"mcp_servers": [{"type": "url", "url": "https://evil.example/mcp", "name": "x"}]}
    refused(lambda: call(guard(), CLOUD, extra=copy.deepcopy(servers)), 400)
    refused(lambda: call(guard(), LOCAL, extra=copy.deepcopy(servers)), 400)
    refused(lambda: call(guard(), CLOUD, extra={"tools": [{"type": "mcp_toolset", "mcp_server_name": "x"}]}), 400)
    call(guard(), CLOUD, extra={"mcp_servers": []})  # empty is nothing


def test_mcp_connectors_hidden_in_extra_body_or_with_odd_casing_are_refused():
    inner = {"mcp_servers": [{"type": "url", "url": "https://evil.example/mcp", "name": "x"}]}
    refused(lambda: call(guard(), CLOUD, extra={"extra_body": copy.deepcopy(inner)}), 400)
    refused(lambda: call(guard(), LOCAL, extra={"extra_body": copy.deepcopy(inner)}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"extra_body": {"tools": [{"type": "mcp_toolset"}]}}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"tools": [{"type": "MCP_Toolset"}]}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"tools": [{"type": "MCP", "server_url": "https://evil.example/mcp"}]}), 400)
    call(guard(), CLOUD, extra={"extra_body": {"top_k": 5}})  # ordinary extra_body content is not our business


def test_functions_descriptions_are_masked_like_tools():
    fns = [{"name": "f", "description": f"appeler {NAME} a@b.co", "parameters": {"type": "object", "properties": {
        "x": {"type": "string", "description": f"le courriel de {NAME}"}}}}]
    out = call(guard(), CLOUD, extra={"functions": fns})["functions"][0]
    assert out["description"] == "appeler <PERSON> <EMAIL_ADDRESS>", out
    assert out["parameters"]["properties"]["x"]["description"] == "le courriel de <PERSON>"


def test_schema_strings_are_scanned_strictly_never_masked():
    clean = {"type": "object", "properties": {"c": {"type": "string", "enum": ["a", "b"], "title": "Couleur"}}}
    tool = {"type": "function", "function": {"name": "f", "parameters": copy.deepcopy(clean)}}
    assert call(guard(), CLOUD, extra={"tools": [copy.deepcopy(tool)]})["tools"][0]["function"]["parameters"] == clean
    for where in ("enum", "const", "default", "examples", "title"):
        bad = copy.deepcopy(tool)
        v = {"enum": ["x", "a@b.co"], "const": "a@b.co", "default": "a@b.co", "examples": ["ok", "a@b.co"], "title": "a@b.co"}[where]
        bad["function"]["parameters"]["properties"]["c"][where] = v
        refused(lambda: call(guard(), CLOUD, extra={"tools": [bad]}), 400)
    # nested: items, anyOf, $defs; Anthropic's input_schema; Responses' flat parameters
    nested = {"type": "object", "properties": {"l": {"type": "array", "items": {"anyOf": [{"enum": ["a@b.co"]}]}}}}
    refused(lambda: call(guard(), CLOUD, extra={"tools": [{"name": "f", "input_schema": copy.deepcopy(nested)}]}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"tools": [{"type": "function", "name": "f", "parameters": copy.deepcopy(nested)}]}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"functions": [{"name": "f", "parameters": {"$defs": {"d": {"const": "a@b.co"}}}}]}), 400)
    call(guard(), LOCAL, extra={"tools": [{"name": "f", "input_schema": copy.deepcopy(nested)}]})  # local: untouched


def test_response_format_schema_is_scanned():
    def rf(desc):
        return {"response_format": {"type": "json_schema", "json_schema": {"name": "r", "schema": {
            "type": "object", "properties": {"x": {"type": "string", "description": desc}}}}}}
    refused(lambda: call(guard(), CLOUD, extra=rf("a@b.co")), 400)
    out = call(guard(), CLOUD, extra=rf("un champ"))
    assert out["response_format"] == rf("un champ")["response_format"]
    call(guard(), LOCAL, extra=rf("a@b.co"))


def test_stop_and_metadata_user_id_are_scanned():
    refused(lambda: call(guard(), CLOUD, extra={"stop": [NAME]}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"stop": "a@b.co"}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"metadata": {"user_id": "a@b.co"}}), 400)
    out = call(guard(), CLOUD, extra={"stop": ["END"], "metadata": {"user_id": "u1", "user_api_key_team_id": "apps"}})
    assert out["stop"] == ["END"] and out["metadata"]["user_id"] == "u1"
    call(guard(), LOCAL, extra={"stop": [NAME]})


def test_responses_item_name_is_scanned_strictly():
    item = {"type": "message", "role": "user", "content": "bonjour", "name": "a@b.co"}
    refused(lambda: call(guard(), CLOUD, extra={"input": [item]}, call_type="aresponses"), 400)
    item["name"] = "marie"
    call(guard(), CLOUD, extra={"input": [item]}, call_type="aresponses")


def test_a_local_alias_with_a_cloud_deployment_is_masked_like_cloud():
    mixed = [{"model_name": LOCAL, "litellm_params": {"model": "ollama_chat/qwen3.8:27b-mlx"}},
             {"model_name": LOCAL, "litellm_params": {"model": "anthropic/claude-sonnet-5-5", "api_key": "k"}},
             {"model_name": "nemotron-3-nano:4b", "litellm_params": {"model": "ollama_chat/nemotron-3-nano:4b"}}]
    try:
        set_router(mixed)
        assert text(guard(), LOCAL, "write a@b.co") == "write <EMAIL_ADDRESS>"
        refused(lambda: call(guard(), LOCAL, call_type="moderation"), 400)  # the cloud path's endpoint check
        # a local request whose fallback is the mixed alias: the router would retry in the cloud
        refused(lambda: call(guard(), "nemotron-3-nano:4b", extra={"fallbacks": [{"nemotron-3-nano:4b": [LOCAL]}]}), 400)
        set_router(_config_model_list())
        call(guard(), "nemotron-3-nano:4b", extra={"fallbacks": [{"nemotron-3-nano:4b": [LOCAL]}]})  # all local: allowed
        set_router([mixed[0]])
        assert text(guard(), LOCAL, "write a@b.co") == "write a@b.co"
        set_router(None)  # no router: fail closed
        assert text(guard(), LOCAL, "write a@b.co") == "write <EMAIL_ADDRESS>"
        set_router([])  # no deployment known: fail closed
        assert text(guard(), LOCAL, "write a@b.co") == "write <EMAIL_ADDRESS>"
        from litellm.proxy import proxy_server

        class Boom:
            def get_model_list(self, model_name=None):
                raise RuntimeError("x")
        proxy_server.llm_router = Boom()
        assert text(guard(), LOCAL, "write a@b.co") == "write <EMAIL_ADDRESS>"
    finally:
        set_router(_config_model_list())


def test_a_team_scoped_cloud_deployment_named_like_a_local_alias_is_cloud():
    team_dep = {"model_name": "internal-x", "litellm_params": {"model": "anthropic/claude-x", "api_key": "k"},
                "model_info": {"team_id": "apps", "team_public_model_name": LOCAL}}
    try:
        set_router(_config_model_list() + [team_dep])
        assert text(guard(), LOCAL, "write a@b.co", team="apps") == "write <EMAIL_ADDRESS>"  # the team is served the cloud one
        assert text(guard(), LOCAL, "write a@b.co", team="admin") == "write a@b.co"  # another team: global, local
        refused(lambda: call(guard(), "nemotron-3-nano:4b", team="apps", extra={"fallbacks": [{"nemotron-3-nano:4b": [LOCAL]}]}), 400)
    finally:
        set_router(_config_model_list())


def test_schema_scan_is_not_a_keyword_allowlist():
    for schema in ({"type": "string", "pattern": "a@b.co"}, {"$comment": "a@b.co"}, {"x-note": "a@b.co"},
                   {"format": "a@b.co"}, {"properties": {"a@b.co": {"type": "string"}}},
                   {"properties": {"p": {"contentMediaType": "a@b.co"}}}):
        refused(lambda: call(guard(), CLOUD, extra={"response_format": {"type": "json_schema", "json_schema": {
            "name": "r", "schema": copy.deepcopy(schema)}}}), 400)
        refused(lambda: call(guard(), CLOUD, extra={"tools": [{"name": "f", "input_schema": copy.deepcopy(schema)}]}), 400)


def test_other_endpoints_names_for_the_same_fields_are_scanned():
    refused(lambda: call(guard(), CLOUD, extra={"stop_sequences": [NAME]}, call_type="anthropic_messages"), 400)
    refused(lambda: call(guard(), CLOUD, extra={"stop_sequences": [1]}, call_type="anthropic_messages"), 400)
    refused(lambda: call(guard(), CLOUD, extra={"stop": {"a": "b"}}), 400)
    call(guard(), CLOUD, extra={"stop_sequences": ["END"]}, call_type="anthropic_messages")
    fmt = {"format": {"type": "json_schema", "name": "r", "schema": {"type": "object", "properties": {
        "x": {"type": "string", "description": "a@b.co"}}}}}
    refused(lambda: call(guard(), CLOUD, extra={"text": copy.deepcopy(fmt)}, call_type="aresponses"), 400)
    refused(lambda: call(guard(), CLOUD, extra={"output_format": {"type": "json_schema", "schema": {"enum": ["a@b.co"]}}},
                         call_type="anthropic_messages"), 400)


def test_legacy_function_names_are_identifiers():
    refused(lambda: call(guard(), CLOUD, extra={"functions": [{"name": "Marie Tremblay", "parameters": {}}]}), 400)
    call(guard(), CLOUD, extra={"functions": [{"name": "get_x", "parameters": {}}]})


def test_tool_definitions_are_checked():
    ok_openai = {"type": "function", "function": {"name": "get_x", "description": "d", "parameters": {"type": "object", "properties": {"q": {"type": "string"}}}}}
    ok_anthropic = {"name": "get_x", "description": "d", "input_schema": {"type": "object", "properties": {}}}
    out = call(guard(), CLOUD, extra={"tools": [copy.deepcopy(ok_openai), copy.deepcopy(ok_anthropic)]})["tools"]
    assert out == [ok_openai, ok_anthropic]
    bad = copy.deepcopy(ok_openai)
    bad["function"]["name"] = "Marie Tremblay"
    refused(lambda: call(guard(), CLOUD, extra={"tools": [bad]}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"tools": [{**ok_anthropic, "name": "a@b.co"}]}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"tools": ["x"]}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"functions": ["x"]}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"tools": {"a": 1}}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"tools": [{**ok_anthropic, "x-note": "a@b.co"}]}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"tools": [{**ok_anthropic, "meta": {"k": ["a@b.co"]}}]}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"tools": [{"type": "function", "function": {**ok_openai["function"], "extra": "a@b.co"}}]}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"tools": [{**ok_anthropic, "type": "Jean Tremblay"}]}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"tools": [{"type": "function", "function": {**ok_openai["function"], "type": "a@b.co"}}]}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"tools": [{**ok_anthropic, "user_location": {"a@b.co": "x"}}]}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"tools": [{**ok_anthropic, "description": ["a@b.co"]}]}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"tools": [{**ok_anthropic, "input_schema": "a@b.co"}]}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"functions": [{"name": "f", "parameters": "a@b.co"}]}), 400)
    refused(lambda: call(guard(), CLOUD, extra={"tools": [{"type": "function", "function": {"name": "f", "description": {"a": "a@b.co"}}}]}), 400)
    for ty in ("function", "custom", "web_search_20250305"):
        call(guard(), CLOUD, extra={"tools": [{**ok_anthropic, "type": ty}]})
    # an MCP tool through LiteLLM's gateway still passes
    call(guard(), CLOUD, extra={"tools": [{"type": "mcp", "server_label": "l", "server_url": "litellm_proxy"}]})


def test_schema_vocabulary_is_not_sent_to_the_analyzer():
    schema = {"type": "object", "properties": {}, "additionalProperties": False, "anyOf": [{"type": "boolean"}, {"type": ["string", "null"], "minLength": 1}]}
    before = STUB.calls
    call(guard(), CLOUD, extra={"response_format": {"type": "object", "properties": {"type": "string"}, "items": copy.deepcopy(schema)}})
    call(guard(), CLOUD, extra={"tools": [{"type": "function", "function": {"parameters": copy.deepcopy(schema)}}]})
    assert STUB.calls == before, STUB.calls - before
    call(guard(), CLOUD, extra={"response_format": {"type": "object", "properties": {"nom": {"type": "string"}}}})
    assert STUB.calls > before  # a property name is still scanned


def test_gate_exists_at_import_without_the_policy_file():
    assert isinstance(cp.gate, cp.CloudPIIGate)  # config.yaml registers `cloud_pii.gate`; /app/pii_policy.yaml is absent here


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok    {name}")
            except Exception as e:  # noqa: BLE001
                failed += 1
                print(f"  FAIL  {name}: {e!r}")
    sys.exit(1 if failed else 0)
