"""Translation between the Anthropic Messages protocol and the OpenAI flow.

Route-level behavior (auth, billing, errors) lives in
tests/routes/test_api_anthropic.py; this file covers the pure translation.
"""
import json
import re
from pathlib import Path

import pytest

from lumen.services.anthropic_protocol import (
    AnthropicError,
    StreamTranslator,
    check_headers,
    count_tokens,
    stop_reason,
    translate_request,
    translate_response,
)


@pytest.fixture
def claude_code_request():
    """Claude Code 2.1.280 with the documented gateway settings; text redacted."""
    with open(Path(__file__).parent.parent / "fixtures" / "claude_code_request.json") as fh:
        return json.load(fh)


def _events(raw):
    """Parse rendered SSE strings into (event name, data dict) pairs."""
    out = []
    for chunk in raw:
        lines = chunk.strip().split("\n")
        out.append((lines[0].removeprefix("event: "), json.loads(lines[1].removeprefix("data: "))))
    return out


# ---------------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------------

def test_known_version_accepted():
    check_headers({"anthropic-version": "2023-06-01"})


def test_missing_version_accepted():
    check_headers({})


def test_newer_version_accepted():
    check_headers({"anthropic-version": "2099-01-01"})


def test_unknown_beta_is_refused():
    check_headers({"anthropic-beta": "claude-code-20250219,interleaved-thinking-2025-05-14"})
    with pytest.raises(AnthropicError, match="anthropic-beta"):
        check_headers({"anthropic-beta": "made-up-beta-2099-01-01"})


# ---------------------------------------------------------------------------
# Request translation
# ---------------------------------------------------------------------------

def _req(**overrides):
    base = {"model": "m", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
    base.update(overrides)
    return base


def test_minimal_request():
    model, messages, stream, kwargs, extra = translate_request(_req())
    assert model == "m"
    assert messages == [{"role": "user", "content": "hi"}]
    assert stream is False
    assert kwargs["max_tokens"] == 16
    assert extra == {}


def test_max_tokens_is_required():
    with pytest.raises(AnthropicError):
        translate_request({"model": "m", "messages": [{"role": "user", "content": "hi"}]})


def test_max_tokens_must_be_a_positive_int():
    for bad in (0, -1, "16", True):
        with pytest.raises(AnthropicError):
            translate_request(_req(max_tokens=bad))


def test_model_and_messages_are_required():
    with pytest.raises(AnthropicError):
        translate_request({"max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]})
    with pytest.raises(AnthropicError):
        translate_request({"model": "m", "max_tokens": 1, "messages": []})


def test_system_string_becomes_the_first_message():
    _, messages, _, _, _ = translate_request(_req(system="be brief"))
    assert messages[0] == {"role": "system", "content": "be brief"}


def test_system_blocks_are_joined():
    _, messages, _, _, _ = translate_request(_req(system=[
        {"type": "text", "text": "a"},
        {"type": "text", "text": "b", "cache_control": {"type": "ephemeral"}},
    ]))
    assert messages[0]["content"] == "a\n\nb"


def test_system_role_inside_messages_stays_in_place_as_a_reminder():
    """Claude Code's mid-conversation-system beta puts system turns in messages.
    Qwen-family chat templates raise on a system message that is not first, and
    folding the turn into the leading system message would change that message
    every turn and defeat the backend's prefix cache."""
    _, messages, _, _, _ = translate_request(_req(system="base", messages=[
        {"role": "user", "content": "hi"},
        {"role": "system", "content": [{"type": "text", "text": "new rules"}]},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "next"},
    ]))
    # Appended to the user turn before it: some templates require roles to alternate.
    assert messages == [
        {"role": "system", "content": "base"},
        {"role": "user", "content": "hi\n\n<system-reminder>\nnew rules\n</system-reminder>"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "next"},
    ]


def test_a_growing_conversation_keeps_its_prefix():
    """Each request must extend the previous one, or prefix caching never hits."""
    turn = [{"role": "user", "content": "hi"}, {"role": "system", "content": "budget 10"}]
    longer = turn + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "more"},
                     {"role": "system", "content": "budget 9"}]
    _, first, _, _, _ = translate_request(_req(system="base", messages=turn))
    _, second, _, _, _ = translate_request(_req(system="base", messages=longer))
    assert second[:len(first)] == first


def test_multi_turn_roles_are_preserved():
    _, messages, _, _, _ = translate_request(_req(messages=[
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "two"},
        {"role": "user", "content": "three"},
    ]))
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]


def test_consecutive_user_turns_are_combined():
    """Anthropic combines them; templates that require alternating roles reject
    two user messages in a row."""
    _, messages, _, _, _ = translate_request(_req(messages=[
        {"role": "user", "content": "one"},
        {"role": "user", "content": [{"type": "text", "text": "two"},
                                     {"type": "image", "source": {"type": "url", "url": "https://x/i.png"}}]},
    ]))
    assert messages == [{"role": "user", "content": [
        {"type": "text", "text": "one"},
        {"type": "text", "text": "two"},
        {"type": "image_url", "image_url": {"url": "https://x/i.png"}},
    ]}]


def test_consecutive_assistant_turns_are_combined_keeping_tool_calls():
    _, messages, _, _, _ = translate_request(_req(messages=[
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [
            {"type": "text", "text": "first"},
            {"type": "tool_use", "id": "t1", "name": "a", "input": {}}]},
        {"role": "assistant", "content": [
            {"type": "text", "text": "second"},
            {"type": "tool_use", "id": "t2", "name": "b", "input": {}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "r1"},
            {"type": "tool_result", "tool_use_id": "t2", "content": "r2"}]},
    ]))
    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "tool"]
    assert messages[1]["content"] == "first\nsecond"
    assert [c["id"] for c in messages[1]["tool_calls"]] == ["t1", "t2"]
    assert [m["tool_call_id"] for m in messages[2:]] == ["t1", "t2"]


def test_user_text_after_tool_results_follows_them():
    _, messages, _, _, _ = translate_request(_req(messages=[
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "a", "input": {}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "r1"},
            {"type": "text", "text": "and"}]},
        {"role": "user", "content": "more"},
    ]))
    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "user"]
    assert messages[3]["content"] == [{"type": "text", "text": "and"}, {"type": "text", "text": "more"}]


def test_a_final_assistant_message_is_refused():
    """A prefill: the backend might start a new turn after it instead of continuing it."""
    with pytest.raises(AnthropicError, match="prefill"):
        translate_request(_req(messages=[
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "{\"answer\":"},
        ]))


def test_token_counting_accepts_a_final_assistant_message():
    _, messages, _, _, _ = translate_request({"model": "m", "messages": [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "answer"},
    ]}, require_max_tokens=False)
    assert [m["role"] for m in messages] == ["user", "assistant"]


def test_a_final_thinking_only_assistant_message_is_not_a_prefill():
    _, messages, _, _, _ = translate_request(_req(messages=[
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "hmm", "signature": ""}]},
    ]))
    assert messages == [{"role": "user", "content": "hi"}]


def test_a_run_of_turns_translates_as_the_one_turn_anthropic_makes_of_it():
    split = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "a", "input": {}},
            {"type": "tool_use", "id": "t2", "name": "b", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}}]}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t2", "content": "r2"}]},
    ]
    combined = split[:2] + [{"role": "user", "content": split[2]["content"] + split[3]["content"]}]
    _, from_split, _, _, _ = translate_request(_req(messages=split))
    _, from_combined, _, _, _ = translate_request(_req(messages=combined))
    assert from_split == from_combined
    # Parallel tool results split over two user messages stay contiguous after
    # the tool calls, with the image after both.
    assert [m["role"] for m in from_split] == ["user", "assistant", "tool", "tool", "user"]


def test_a_dropped_thinking_turn_leaves_alternating_roles():
    """A reasoning-only max_tokens reply comes back as history with nothing left
    once thinking is dropped."""
    _, messages, _, _, _ = translate_request(_req(messages=[
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "hmm", "signature": ""}]},
        {"role": "user", "content": "two"},
    ]))
    assert messages == [{"role": "user", "content": "one\n\ntwo"}]


def test_unknown_role_is_refused():
    with pytest.raises(AnthropicError):
        translate_request(_req(messages=[{"role": "tool", "content": "x"}]))


def test_text_blocks_collapse_to_a_string():
    _, messages, _, _, _ = translate_request(_req(messages=[
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
    ]))
    assert messages[0]["content"] == "hi"


def test_image_block_becomes_a_data_url():
    _, messages, _, _, _ = translate_request(_req(messages=[
        {"role": "user", "content": [
            {"type": "text", "text": "what is this"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"}},
        ]},
    ]))
    parts = messages[0]["content"]
    assert parts[1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}}


def test_image_url_source():
    _, messages, _, _, _ = translate_request(_req(messages=[
        {"role": "user", "content": [
            {"type": "text", "text": "x"},
            {"type": "image", "source": {"type": "url", "url": "https://example.test/a.png"}},
        ]},
    ]))
    assert messages[0]["content"][1]["image_url"]["url"] == "https://example.test/a.png"


@pytest.mark.parametrize("url", ["http://images.internal/a.png", "https://example.test/a.png", "HTTPS://Example.test/a.png"])
def test_http_and_https_image_urls_pass(url):
    _, messages, _, _, _ = translate_request(_req(messages=[
        {"role": "user", "content": [{"type": "image", "source": {"type": "url", "url": url}}]},
    ]))
    assert messages[0]["content"][0]["image_url"]["url"] == url


_REFUSED_IMAGE_URLS = ["file:///etc/passwd", "javascript:alert(1)", "data:image/png;base64,QUJD",
                       "ftp://example.test/a.png", "//example.test/a.png"]


@pytest.mark.parametrize("url", _REFUSED_IMAGE_URLS)
def test_image_url_with_other_scheme_is_refused(url):
    with pytest.raises(AnthropicError, match="http:// or https://"):
        translate_request(_req(messages=[
            {"role": "user", "content": [{"type": "image", "source": {"type": "url", "url": url}}]},
        ]))


@pytest.mark.parametrize("url", _REFUSED_IMAGE_URLS)
def test_image_url_with_other_scheme_inside_tool_result_is_refused(url):
    with pytest.raises(AnthropicError, match="http:// or https://"):
        translate_request(_req(messages=[
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t",
                 "content": [{"type": "image", "source": {"type": "url", "url": url}}]},
            ]},
        ]))


def test_unsupported_image_source_is_refused():
    with pytest.raises(AnthropicError):
        translate_request(_req(messages=[
            {"role": "user", "content": [{"type": "image", "source": {"type": "file", "file_id": "f"}}]},
        ]))


def test_tool_use_and_tool_result_round_trip():
    _, messages, _, _, _ = translate_request(_req(messages=[
        {"role": "user", "content": "run it"},
        {"role": "assistant", "content": [
            {"type": "text", "text": "sure"},
            {"type": "tool_use", "id": "toolu_1", "name": "bash", "input": {"cmd": "ls"}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "a.txt"},
        ]},
    ]))
    assistant = messages[1]
    assert assistant["content"] == "sure"
    assert assistant["tool_calls"] == [{
        "id": "toolu_1", "type": "function",
        "function": {"name": "bash", "arguments": json.dumps({"cmd": "ls"})},
    }]
    assert messages[2] == {"role": "tool", "tool_call_id": "toolu_1", "content": "a.txt"}


def test_tool_result_blocks_are_joined_and_precede_user_text():
    _, messages, _, _, _ = translate_request(_req(messages=[
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_1",
             "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]},
            {"type": "text", "text": "now what"},
        ]},
    ]))
    assert messages[0] == {"role": "tool", "tool_call_id": "toolu_1", "content": "a\nb"}
    assert messages[1] == {"role": "user", "content": "now what"}


def test_image_inside_a_tool_result_moves_to_the_next_user_message():
    """OpenAI tool messages carry text only; the picture must still reach the model."""
    _, messages, _, _, _ = translate_request(_req(messages=[
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t",
             "content": [{"type": "text", "text": "read shapes.png"},
                         {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "x"}}]},
            {"type": "text", "text": "describe it"},
        ]},
    ]))
    assert messages[0]["role"] == "tool"
    assert messages[0]["content"].startswith("read shapes.png\n[1 image(s)")
    assert messages[1] == {"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,x"}},
        {"type": "text", "text": "describe it"},
    ]}


def test_unknown_block_inside_a_tool_result_is_refused():
    with pytest.raises(AnthropicError):
        translate_request(_req(messages=[
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t", "content": [{"type": "document", "source": {}}]},
            ]},
        ]))


_MISSING = object()


@pytest.mark.parametrize("tool_use_id", [
    pytest.param(_MISSING, id="missing"),
    pytest.param(None, id="none"),
    pytest.param("", id="empty-string"),
    pytest.param(123, id="int"),
    pytest.param(True, id="bool"),
    pytest.param(["t"], id="non-empty-list"),
    pytest.param({"id": "t"}, id="dict"),
    pytest.param([], id="empty-list"),
])
def test_tool_result_requires_a_non_empty_string_tool_use_id(tool_use_id):
    """A non-string id would otherwise be forwarded as the upstream tool_call_id."""
    block = {"type": "tool_result", "content": "a.txt"}
    if tool_use_id is not _MISSING:
        block["tool_use_id"] = tool_use_id
    with pytest.raises(AnthropicError, match="tool_use_id"):
        translate_request(_req(messages=[{"role": "user", "content": [block]}]))


def test_thinking_blocks_are_dropped():
    _, messages, _, _, _ = translate_request(_req(messages=[
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "hmm", "signature": "sig"},
            {"type": "text", "text": "answer"},
        ]},
        {"role": "user", "content": "go on"},
    ]))
    assert messages[0] == {"role": "assistant", "content": "answer"}


def test_unknown_content_block_is_refused():
    with pytest.raises(AnthropicError):
        translate_request(_req(messages=[
            {"role": "user", "content": [{"type": "document", "source": {}}]},
        ]))


def test_tools_translate_to_openai_functions():
    _, _, _, kwargs, _ = translate_request(_req(tools=[
        {"name": "bash", "description": "run", "input_schema": {"type": "object", "properties": {}}},
    ]))
    assert kwargs["tools"] == [{
        "type": "function",
        "function": {"name": "bash", "parameters": {"type": "object", "properties": {}}, "description": "run"},
    }]


def test_strict_tools_are_refused():
    """Forwarding without `strict` would let the model return arguments that do
    not match the schema the client asked to be enforced."""
    tool = {"name": "bash", "input_schema": {"type": "object"}}
    with pytest.raises(AnthropicError, match="strict"):
        translate_request(_req(tools=[{**tool, "strict": True}]))
    with pytest.raises(AnthropicError, match=re.escape("tool strict must be a boolean")):
        translate_request(_req(tools=[{**tool, "strict": "yes"}]))
    _, _, _, kwargs, _ = translate_request(_req(tools=[{**tool, "strict": False}]))
    assert "strict" not in kwargs["tools"][0]["function"]


def test_a_commonly_refused_beta_explains_what_happens_next():
    """The bare name leaves an operator guessing whether the client recovered."""
    with pytest.raises(AnthropicError) as exc:
        check_headers({"anthropic-beta": "structured-outputs-2025-12-15"})
    assert "structured-outputs-2025-12-15" in str(exc.value)
    assert "retries without it" in str(exc.value)


def test_server_side_tools_are_refused():
    """The tool is otherwise well formed, so only the type check can refuse it."""
    tool = {"type": "web_search_20250305", "name": "web_search", "input_schema": {"type": "object"}}
    with pytest.raises(AnthropicError, match="Unsupported tool type"):
        translate_request(_req(tools=[tool]))


@pytest.mark.parametrize("given,expected", [
    ({"type": "auto"}, "auto"),
    ({"type": "any"}, "required"),
    ({"type": "none"}, "none"),
    ({"type": "tool", "name": "bash"}, {"type": "function", "function": {"name": "bash"}}),
])
def test_tool_choice(given, expected):
    _, _, _, kwargs, _ = translate_request(_req(
        tools=[{"name": "bash", "input_schema": {"type": "object"}}], tool_choice=given))
    assert kwargs["tool_choice"] == expected


def test_an_empty_tool_list_is_dropped():
    """Claude Code's WebFetch summarisation sends `tools: []`, which Anthropic
    accepts and vLLM rejects with a 400."""
    _, _, _, kwargs, _ = translate_request(_req(tools=[]))
    assert "tools" not in kwargs


def test_tool_choice_without_tools_is_dropped_but_still_validated():
    _, _, _, kwargs, _ = translate_request(_req(tools=[], tool_choice={"type": "auto"}))
    assert "tool_choice" not in kwargs
    assert "parallel_tool_calls" not in kwargs
    with pytest.raises(AnthropicError):
        translate_request(_req(tools=[], tool_choice={"type": "magic"}))


def test_unknown_tool_choice_is_refused():
    with pytest.raises(AnthropicError):
        translate_request(_req(tool_choice={"type": "magic"}))


def test_sampling_params():
    _, _, _, kwargs, extra = translate_request(
        _req(temperature=0.5, top_p=0.9, top_k=40, stop_sequences=["END"]))
    assert kwargs["temperature"] == 0.5
    assert kwargs["top_p"] == 0.9
    assert kwargs["stop"] == ["END"]
    # top_k has no OpenAI field, so it rides in extra_body
    assert extra == {"top_k": 40}


@pytest.mark.parametrize("value", [0, 0.0, 1, 1.0])
@pytest.mark.parametrize("field", ["temperature", "top_p"])
def test_sampling_params_accept_bounds(field, value):
    """`temperature: 0` is the usual request for deterministic output, and Anthropic accepts 0 to 1 inclusive."""
    kwargs = translate_request(_req(**{field: value}))[3]
    assert kwargs[field] == value


@pytest.mark.parametrize("value", [-0.01, 1.01, True, float("nan")])
@pytest.mark.parametrize("field", ["temperature", "top_p"])
def test_sampling_params_reject_out_of_range(field, value):
    """The invalid neighbours of the 0 to 1 range, a bool and NaN are still refused."""
    with pytest.raises(AnthropicError, match=f"{field} must be a number between 0 and 1"):
        translate_request(_req(**{field: value}))


def test_stream_flag():
    assert translate_request(_req(stream=True))[2] is True


def test_stream_must_be_a_boolean():
    """A string "false" is truthy; coercing it would stream a request that asked
    not to."""
    with pytest.raises(AnthropicError):
        translate_request(_req(stream="false"))


def test_disable_parallel_tool_use_is_forwarded():
    _, _, _, kwargs, _ = translate_request(_req(
        tools=[{"name": "bash", "input_schema": {"type": "object"}}],
        tool_choice={"type": "auto", "disable_parallel_tool_use": True}))
    assert kwargs["parallel_tool_calls"] is False


def test_a_turn_that_translates_to_nothing_is_refused():
    """An assistant turn of pure thinking, or an empty user turn, would leave the
    upstream with no messages at all; the caller gets a clear 400 instead of an
    opaque backend error."""
    with pytest.raises(AnthropicError):
        translate_request(_req(messages=[{"role": "user", "content": []}]))
    with pytest.raises(AnthropicError):
        translate_request(_req(messages=[
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "hmm", "signature": "s"}]}]))


def test_count_tokens_omits_max_tokens():
    """The count_tokens body has no max_tokens field at all."""
    body = _req()
    body.pop("max_tokens")
    _, _, _, kwargs, _ = translate_request(body, require_max_tokens=False)
    assert "max_tokens" not in kwargs


def test_mcp_servers_are_refused():
    with pytest.raises(AnthropicError):
        translate_request(_req(mcp_servers=[{"type": "url", "url": "https://x", "name": "n"}]))


def test_effort_service_tier_and_metadata_are_accepted_and_dropped():
    _, messages, _, kwargs, _ = translate_request(_req(
        thinking={"type": "disabled"}, context_management={"edits": []},
        output_config={"effort": "high"}, service_tier="auto",
        metadata={"user_id": "someone"},
    ))
    assert messages == [{"role": "user", "content": "hi"}]
    assert not {"reasoning_effort", "metadata", "thinking"} & kwargs.keys()


def test_client_cannot_inject_extra_body():
    """Only translated fields reach upstream — no passthrough of raw body keys."""
    _, _, _, kwargs, extra = translate_request(_req(
        extra_body={"cache_salt": "someone-elses"}, vllm_xargs={"x": 1}, stream_options={}))
    assert "extra_body" not in kwargs
    assert extra == {}


_SCHEMA = {"type": "object"}


def _user(*blocks):
    return [{"role": "user", "content": list(blocks)}]


def _image(source):
    return _user({"type": "image", "source": source})


def _tool_result(**fields):
    return _user({"type": "tool_result", **fields})


@pytest.mark.parametrize("overrides,message", [
    pytest.param({"messages": _image("x")},
                 "image block requires a source object", id="image-source-not-object"),
    pytest.param({"messages": _image({"type": "base64", "media_type": "image/png"})},
                 "base64 image source requires media_type and data", id="base64-without-data"),
    pytest.param({"messages": _image({"type": "url"})},
                 "url image source requires a url", id="url-source-without-url"),
    pytest.param({"messages": _tool_result(tool_use_id="t", content=42)},
                 "tool_result content must be a string or a list of content blocks",
                 id="tool-result-content-not-string"),
    pytest.param({"messages": _tool_result(tool_use_id="t", content="ok", is_error="yes")},
                 "tool_result is_error must be a boolean", id="tool-result-is-error-not-bool"),
    pytest.param({"messages": [{"role": "user", "content": ["x"]}]},
                 "content blocks must be objects", id="user-block-not-object"),
    pytest.param({"messages": _tool_result(content="ok")},
                 "tool_result block requires tool_use_id", id="tool-result-without-id"),
    pytest.param({"messages": [{"role": "user", "content": "hi"},
                               {"role": "assistant", "content": ["x"]},
                               {"role": "user", "content": "again"}]},
                 "content blocks must be objects", id="assistant-block-not-object"),
    pytest.param({"tools": [42]}, "tools must be objects", id="tool-not-object"),
    pytest.param({"tools": [{"type": "web_search_20250305", "name": "web_search",
                             "input_schema": _SCHEMA}]},
                 "Unsupported tool type: 'web_search_20250305'", id="server-side-tool"),
    pytest.param({"tools": [{"input_schema": _SCHEMA}]},
                 "each tool requires a name", id="tool-without-name"),
    pytest.param({"tools": [{"name": "bash"}]},
                 "tool input_schema must be an object", id="tool-without-schema"),
    pytest.param({"tools": [{"name": "bash", "input_schema": _SCHEMA, "strict": "yes"}]},
                 "tool strict must be a boolean", id="tool-strict-not-bool"),
    pytest.param({"tool_choice": "auto"}, "tool_choice must be an object", id="tool-choice-not-object"),
    pytest.param({"tool_choice": {"type": "tool"}},
                 "tool_choice of type 'tool' requires a name", id="tool-choice-without-name"),
    pytest.param({"messages": ["x"]}, "each message must be an object", id="message-not-object"),
    pytest.param({"messages": [{"role": "user", "content": 42}]},
                 "message content must be a string or a list of blocks", id="message-content-not-string"),
    pytest.param({"messages": []},
                 "messages is required and must be a non-empty list", id="messages-empty"),
    pytest.param({"messages": "hi"},
                 "messages is required and must be a non-empty list", id="messages-not-list"),
    pytest.param({"messages": _MISSING},
                 "messages is required and must be a non-empty list", id="messages-missing"),
])
def test_malformed_request_is_refused_with_its_own_message(overrides, message):
    """Each input reaches only its own guard. A bare pytest.raises would also
    pass if a later guard refused it, so removing this one would go unnoticed."""
    body = {key: value for key, value in _req(**overrides).items() if value is not _MISSING}
    with pytest.raises(AnthropicError, match=re.escape(message)):
        translate_request(body)


def test_non_object_body_is_refused():
    with pytest.raises(AnthropicError):
        translate_request(["not", "a", "dict"])


# ---------------------------------------------------------------------------
# Response translation
# ---------------------------------------------------------------------------

def _completion(**choice):
    base = {"index": 0, "message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}
    base.update(choice)
    return {"id": "chatcmpl-1", "choices": [base],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3}}


def test_response_shape():
    out = translate_response(_completion(), "public-model")
    assert out["id"].startswith("msg_")
    assert out["type"] == "message"
    assert out["role"] == "assistant"
    assert out["model"] == "public-model"
    assert out["content"] == [{"type": "text", "text": "hello"}]
    assert out["stop_reason"] == "end_turn"
    assert out["stop_sequence"] is None
    assert out["usage"] == {"input_tokens": 7, "output_tokens": 3,
                            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}


def test_response_tool_calls_become_tool_use():
    out = translate_response(_completion(
        message={"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function",
             "function": {"name": "bash", "arguments": '{"cmd":"ls"}'}},
        ]},
        finish_reason="tool_calls",
    ), "m")
    assert out["content"] == [{"type": "tool_use", "id": "call_1", "name": "bash", "input": {"cmd": "ls"}}]
    assert out["stop_reason"] == "tool_use"


def test_malformed_tool_arguments_do_not_crash():
    out = translate_response(_completion(
        message={"role": "assistant", "content": None, "tool_calls": [
            {"id": "c", "type": "function", "function": {"name": "b", "arguments": "{oops"}},
        ]},
        finish_reason="tool_calls",
    ), "m")
    assert out["content"][0]["input"] == {"__raw_arguments": "{oops"}


@pytest.mark.parametrize("arguments", ["[]", "null", "42", '"text"'])
def test_non_object_tool_arguments_are_wrapped(arguments):
    """Valid JSON that is not an object fails the SDKs' ToolUseBlock validation
    and is refused when the client replays the turn."""
    out = translate_response(_completion(
        message={"role": "assistant", "content": None, "tool_calls": [
            {"id": "c", "type": "function", "function": {"name": "b", "arguments": arguments}},
        ]},
        finish_reason="tool_calls",
    ), "m")
    assert out["content"][0]["input"] == {"__raw_arguments": arguments}
    # The returned turn can be sent back as history.
    translate_request(_req(messages=[
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": out["content"]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c", "content": "done"}]},
    ]))


def test_response_reasoning_becomes_a_thinking_block():
    out = translate_response(_completion(
        message={"role": "assistant", "content": "answer", "reasoning_content": "thought"}), "m")
    assert out["content"] == [
        {"type": "thinking", "thinking": "thought", "signature": ""},
        {"type": "text", "text": "answer"},
    ]


def test_missing_usage_is_zero():
    payload = _completion()
    payload.pop("usage")
    assert translate_response(payload, "m")["usage"] == {
        "input_tokens": 0, "output_tokens": 0,
        "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
    }


#: OpenAI-style usage with a cached and a written part of a 100-token prompt.
_CACHED_USAGE = {"prompt_tokens": 100, "completion_tokens": 7,
                 "prompt_tokens_details": {"cached_tokens": 60, "cache_write_tokens": 20}}


@pytest.mark.parametrize("usage,expected", [
    pytest.param(_CACHED_USAGE,
                 {"input_tokens": 20, "output_tokens": 7,
                  "cache_read_input_tokens": 60, "cache_creation_input_tokens": 20},
                 id="openai-cached"),
    pytest.param({"prompt_tokens": 100, "completion_tokens": 7},
                 {"input_tokens": 100, "output_tokens": 7,
                  "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                 id="openai-no-cache-details"),
    pytest.param({"input_tokens": 20, "output_tokens": 7,
                  "cache_read_input_tokens": 60, "cache_creation_input_tokens": 20},
                 {"input_tokens": 20, "output_tokens": 7,
                  "cache_read_input_tokens": 60, "cache_creation_input_tokens": 20},
                 id="anthropic-style"),
])
def test_usage_excludes_cached_tokens_from_input_tokens(usage, expected):
    """input_tokens is only the uncached part; both translators agree."""
    payload = _completion()
    payload["usage"] = usage
    assert translate_response(payload, "m")["usage"] == expected

    events = _run(_chunk(content="hi", finish="stop"),
                  {"id": "chatcmpl-1", "choices": [], "usage": usage})
    assert events[-2][0] == "message_delta"
    assert events[-2][1]["usage"] == expected


@pytest.mark.parametrize("finish,expected", [
    ("stop", "end_turn"),
    ("length", "max_tokens"),
    ("tool_calls", "tool_use"),
    ("content_filter", "refusal"),
    ("something_new", "end_turn"),
])
def test_stop_reason_mapping(finish, expected):
    assert stop_reason(finish)[0] == expected


def test_stop_sequence_is_reported_when_the_backend_names_it():
    assert stop_reason("stop", stop_sequence="END") == ("stop_sequence", "END")


def test_stop_reason_prefers_tool_use_when_the_turn_ended_in_a_tool_call():
    assert stop_reason("stop", has_tool_use=True)[0] == "tool_use"


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------

def _chunk(finish=None, **delta):
    return {"id": "chatcmpl-1", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def _tool(index=0, **function):
    return _chunk(tool_calls=[{"index": index, **{k: v for k, v in function.items() if k == "id"},
                               "function": {k: v for k, v in function.items() if k != "id"}}])


def _run(*payloads):
    """Feed chunks through one translator and return the finished event list."""
    translator = StreamTranslator("m")
    raw = [event for payload in payloads for event in translator.chunk(payload)]
    return _events(raw + list(translator.finish()))


def test_stream_event_order_for_text():
    events = _run(
        _chunk(content="he"),
        _chunk(content="llo"),
        _chunk(finish="stop"),
        {"id": "chatcmpl-1", "choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2}},
    )

    assert [name for name, _ in events] == [
        "message_start", "content_block_start", "content_block_delta", "content_block_delta",
        "content_block_stop", "message_delta", "message_stop",
    ]
    assert events[0][1]["message"]["model"] == "m"
    assert [e[1]["delta"]["text"] for e in events[2:4]] == ["he", "llo"]
    assert events[5][1]["delta"] == {"stop_reason": "end_turn", "stop_sequence": None}
    assert events[5][1]["usage"] == {"input_tokens": 5, "output_tokens": 2,
                                     "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}


def test_stream_without_usage_chunk_reports_zero_usage():
    zero = {"input_tokens": 0, "output_tokens": 0,
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    events = _run(_chunk(content="hi", finish="stop"))
    assert events[0][0] == "message_start"
    assert events[0][1]["message"]["usage"] == zero
    assert events[-2][0] == "message_delta"
    assert events[-2][1]["usage"] == zero


def test_stream_tool_use_blocks():
    events = _run(
        _chunk(content="thinking out loud"),
        _tool(id="call_1", name="bash", arguments='{"cmd"'),
        _tool(arguments=':"ls"}'),
        _chunk(finish="tool_calls"),
    )

    assert [n for n, _ in events] == [
        "message_start", "content_block_start", "content_block_delta",
        "content_block_stop", "content_block_start", "content_block_delta",
        "content_block_stop", "message_delta", "message_stop",
    ]
    assert events[4][1]["content_block"] == {"type": "tool_use", "id": "call_1", "name": "bash", "input": {}}
    partial = "".join(e[1]["delta"]["partial_json"] for e in events[5:6])
    assert json.loads(partial) == {"cmd": "ls"}
    assert events[7][1]["delta"]["stop_reason"] == "tool_use"


def test_two_parallel_tool_calls_get_their_own_blocks():
    events = _run(_tool(id="a", name="one", arguments="{}"),
                  _tool(index=1, id="b", name="two", arguments="{}"))
    starts = [d for n, d in events if n == "content_block_start"]
    assert [s["index"] for s in starts] == [0, 1]
    assert [s["content_block"]["name"] for s in starts] == ["one", "two"]


def test_sequential_tool_calls_reusing_index_zero_get_their_own_blocks():
    """Several tool parsers number sequential calls 0 and 0. Keying on position
    alone merged them, so the second call's name and id were never sent and its
    arguments landed in the first call's input."""
    events = _run(_tool(id="a", name="one", arguments='{"x":1}'),
                  _tool(id="b", name="two", arguments='{"y":2}'))
    starts = [d for n, d in events if n == "content_block_start"]
    assert [s["content_block"]["id"] for s in starts] == ["a", "b"]
    assert [s["content_block"]["name"] for s in starts] == ["one", "two"]
    deltas = [d for n, d in events if n == "content_block_delta"]
    assert [d["index"] for d in deltas] == [0, 1]


def test_tool_argument_deltas_carry_no_id_and_continue_the_open_call():
    events = _run(_tool(id="a", name="one", arguments="{"), _tool(arguments='"x":1}'))
    assert len([d for n, d in events if n == "content_block_start"]) == 1
    partial = "".join(d["delta"]["partial_json"] for n, d in events if n == "content_block_delta")
    assert json.loads(partial) == {"x": 1}


def test_no_delta_is_ever_sent_for_a_closed_block():
    """Interleaving text must not split one tool's JSON across content blocks."""
    events = _run(_tool(id="a", name="one", arguments="{"),
                  _chunk(content="interrupting text"),
                  _tool(arguments='"x":1}'))

    open_block, closed = None, set()
    for name, data in events:
        if name == "content_block_start":
            open_block = data["index"]
        elif name == "content_block_stop":
            closed.add(data["index"])
            open_block = None
        elif name == "content_block_delta":
            assert data["index"] == open_block, f"delta for block {data['index']}, which is not open"
            assert data["index"] not in closed


def test_reasoning_content_becomes_a_thinking_block():
    """Reasoning models put the thinking phase in reasoning_content beside the
    answer, and it is billed either way — dropping it charges for text the
    caller never sees."""
    events = _run(_chunk(reasoning_content="let me see"), _chunk(content="the answer"))
    starts = [d["content_block"]["type"] for n, d in events if n == "content_block_start"]
    assert starts == ["thinking", "text"]
    kinds = [d["delta"]["type"] for n, d in events if n == "content_block_delta"]
    assert kinds == ["thinking_delta", "signature_delta", "text_delta"]


def test_stream_with_no_chunks_still_emits_a_complete_message():
    """An upstream that yields nothing must not produce a truncated event stream."""
    events = _events(list(StreamTranslator("m").finish()))
    assert [n for n, _ in events] == ["message_start", "message_delta", "message_stop"]


def test_stream_error_event():
    events = _events(list(StreamTranslator("m").error("boom", "api_error")))
    assert events == [("error", {"type": "error", "error": {"type": "api_error", "message": "boom"}})]


# ---------------------------------------------------------------------------
# Token counting
# ---------------------------------------------------------------------------

def test_count_tokens_estimates_from_characters():
    assert count_tokens([{"role": "user", "content": "x" * 40}]) == 10


def test_count_tokens_reports_a_short_prompt_as_at_least_one_token():
    assert count_tokens([{"role": "user", "content": "hi"}]) == 1
    assert count_tokens([]) == 0


def test_count_tokens_includes_the_tool_catalogue():
    """An agentic client sends its whole tool catalogue on every request, and for
    Claude Code it outweighs the conversation."""
    messages = [{"role": "user", "content": "hi"}]
    tools = [{"type": "function", "function": {"name": "Bash", "description": "d" * 400,
                                               "parameters": {"type": "object"}}}]
    assert count_tokens(messages, tools) > count_tokens(messages) + 50


# ---------------------------------------------------------------------------
# Contract: a real Claude Code request, captured from claude-cli 2.1.280
# ---------------------------------------------------------------------------

def test_a_real_claude_code_request_translates(claude_code_request):
    check_headers({k.lower(): v for k, v in claude_code_request["headers"].items()})
    model, messages, stream, kwargs, _ = translate_request(claude_code_request["body"])
    assert model and stream is True
    assert messages[0]["role"] == "system"
    assert kwargs["tools"] and all(t["type"] == "function" for t in kwargs["tools"])
    assert kwargs["max_tokens"] > 0


def test_tool_error_status_survives_translation():
    _, messages, _, _, _ = translate_request(_req(messages=[{
        "role": "user", "content": [{"type": "tool_result", "tool_use_id": "t",
                                      "content": "permission denied", "is_error": True}],
    }]))
    assert messages[0]["content"] == "[Tool error] permission denied"


def test_thinking_only_stream_closes_with_a_signature():
    events = _run(_chunk(reasoning_content="thought"), _chunk(finish="length"))
    assert [data["delta"]["type"] for name, data in events if name == "content_block_delta"] == [
        "thinking_delta", "signature_delta",
    ]
    assert events[-2][1]["delta"]["stop_reason"] == "max_tokens"


def test_stream_error_keeps_a_caller_error_type():
    """A backend 4xx (context too long, say) must not look like a server fault."""
    [caller] = _events(StreamTranslator("m").error("prompt is too long", "invalid_request_error"))
    [server] = _events(StreamTranslator("m").error("upstream is down", "api_error"))
    assert caller[1]["error"]["type"] == "invalid_request_error"
    assert server[1]["error"]["type"] == "api_error"


@pytest.mark.parametrize("arguments", ["{not json", "[]", "null", "42", '"text"'])
def test_streamed_malformed_or_non_object_tool_arguments_are_wrapped(arguments):
    """Same as the non-streaming path: the SDKs raise on an input_json_delta
    that is invalid JSON or not an object."""
    events = _run(_tool(id="t1", name="Bash", arguments=arguments), _chunk(finish="tool_calls"))
    [delta] = [data["delta"] for name, data in events
               if name == "content_block_delta" and data["delta"]["type"] == "input_json_delta"]
    assert json.loads(delta["partial_json"]) == {"__raw_arguments": arguments}


def test_system_turn_after_structured_user_content_is_appended_as_text():
    _, messages, _, _, _ = translate_request(_req(messages=[
        {"role": "user", "content": [
            {"type": "text", "text": "look"},
            {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}},
        ]},
        {"role": "system", "content": "env"},
    ]))
    assert [m["role"] for m in messages] == ["user"]
    assert messages[0]["content"][-1] == {"type": "text", "text": "<system-reminder>\nenv\n</system-reminder>"}
