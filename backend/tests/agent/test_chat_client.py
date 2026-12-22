"""Chat Completions adapter (for providers without the Responses API, e.g. NVIDIA's hosted
endpoint), exercised through the real OpenAI SDK against a mock HTTP transport."""

import json
from typing import Any

import httpx2
import pytest
from pydantic import BaseModel

from apps.agent_service.llm.base import LLMError, LLMOutputLimit, LLMRefusal, Tool
from apps.agent_service.llm.chat_client import ChatCompletionsClient

NVIDIA = "https://integrate.api.nvidia.com/v1"


class Answer(BaseModel):
    error_type: str
    confidence: float


ANSWER = {"error_type": "ImportError", "confidence": 0.9}


def _completion(
    content: str | None = None,
    *,
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str = "stop",
    refusal: str | None = None,
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    if refusal:
        message["refusal"] = refusal
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 0,
        "model": "nvidia/nemotron-3-ultra-550b-a55b",
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    }


def _call(name: str, args: dict[str, Any], call_id: str = "c1") -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def make_client(
    replies: list[tuple[int, dict[str, Any]] | dict[str, Any]], **kwargs: Any
) -> tuple[ChatCompletionsClient, list[dict[str, Any]], list[float]]:
    sent: list[dict[str, Any]] = []
    slept: list[float] = []
    queue = list(replies)

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append({"url": str(request.url), "body": json.loads(request.content)})
        reply = queue.pop(0)
        status, body = reply if isinstance(reply, tuple) else (200, reply)
        return httpx2.Response(status, json=body)

    http = httpx2.Client(transport=httpx2.MockTransport(handler))
    client = ChatCompletionsClient(
        api_key="nvapi-test",
        model="nvidia/nemotron-3-ultra-550b-a55b",
        http_client=http,
        base_url=NVIDIA,
        provider_name="NVIDIA",
        max_retries=0,
        sleep=slept.append,
        **kwargs,
    )
    return client, sent, slept


def test_structured_answer_and_usage() -> None:
    client, sent, _ = make_client([_completion(json.dumps(ANSWER))])
    result = client.structured(system="SYS", user="USER", schema=Answer, effort="high")
    assert result.value == Answer(**ANSWER)
    assert result.usage.as_dict() == {
        "input_tokens": 100,
        "output_tokens": 20,
        "reasoning_tokens": 0,
        "requests": 1,
    }
    req = sent[0]
    assert req["url"] == f"{NVIDIA}/chat/completions"
    body = req["body"]
    assert body["model"] == "nvidia/nemotron-3-ultra-550b-a55b"
    assert body["messages"][0]["role"] == "system" and "SYS" in body["messages"][0]["content"]
    assert body["messages"][1] == {"role": "user", "content": "USER"}
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"]["properties"].keys() == {
        "error_type",
        "confidence",
    }


def test_json_in_a_code_fence_is_accepted() -> None:
    client, _, _ = make_client([_completion("```json\n" + json.dumps(ANSWER) + "\n```")])
    result = client.structured(system="S", user="U", schema=Answer, effort="low")
    assert result.value.confidence == 0.9


def test_tool_calls_run_then_the_answer_is_read() -> None:
    seen: list[dict[str, Any]] = []
    tool = Tool(
        name="read_file",
        description="Read a file",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        handler=lambda args: (seen.append(args), "line 1: import x")[1],
    )
    client, sent, _ = make_client(
        [
            _completion(
                None, tool_calls=[_call("read_file", {"path": "a.py"})], finish_reason="tool_calls"
            ),
            _completion(json.dumps(ANSWER)),
        ]
    )
    result = client.structured(
        system="S", user="U", schema=Answer, effort="low", tools=[tool], max_tool_calls=5
    )
    assert seen == [{"path": "a.py"}]
    assert result.value == Answer(**ANSWER)
    assert [c.name for c in result.tool_calls] == ["read_file"]
    assert result.usage.requests == 2
    first, second = sent[0]["body"], sent[1]["body"]
    assert first["tools"][0]["function"]["name"] == "read_file"
    assert "response_format" not in first  # tools and a forced JSON format don't mix
    tool_msg = second["messages"][-1]
    assert tool_msg == {"role": "tool", "tool_call_id": "c1", "content": "line 1: import x"}


def test_a_non_json_answer_gets_one_repair_request() -> None:
    client, sent, _ = make_client(
        [_completion("I think it's an ImportError."), _completion(json.dumps(ANSWER))]
    )
    result = client.structured(system="S", user="U", schema=Answer, effort="low")
    assert result.value == Answer(**ANSWER)
    assert len(sent) == 2
    assert sent[1]["body"]["response_format"]["type"] == "json_schema"


def test_two_unusable_answers_fail() -> None:
    client, _, _ = make_client([_completion("nope"), _completion("still nope")])
    with pytest.raises(LLMError, match="structured"):
        client.structured(system="S", user="U", schema=Answer, effort="low")


def test_hitting_the_token_limit_is_an_output_limit() -> None:
    client, _, _ = make_client([_completion('{"error_type": "Imp', finish_reason="length")])
    with pytest.raises(LLMOutputLimit) as excinfo:
        client.structured(system="S", user="U", schema=Answer, effort="high")
    assert excinfo.value.usage is not None and excinfo.value.usage.input_tokens == 100


def test_refusals_and_content_filters_raise() -> None:
    client, _, _ = make_client([_completion(None, refusal="I can't help with that")])
    with pytest.raises(LLMRefusal):
        client.structured(system="S", user="U", schema=Answer, effort="low")
    client, _, _ = make_client([_completion("", finish_reason="content_filter")])
    with pytest.raises(LLMRefusal):
        client.structured(system="S", user="U", schema=Answer, effort="low")


def test_errors_name_the_provider_and_rejected_keys_are_reported() -> None:
    reported: list[str] = []
    client, _, _ = make_client(
        [(401, {"error": {"message": "bad key"}})],
        key_label="your NVIDIA key",
        on_key_error=reported.append,
    )
    with pytest.raises(LLMError, match="NVIDIA rejected your NVIDIA key"):
        client.structured(system="S", user="U", schema=Answer, effort="low")
    assert reported and "nvapi-test" not in reported[0]
    client, _, _ = make_client([(400, {"error": {"message": "bad request"}})])
    with pytest.raises(LLMError, match=r"^NVIDIA API error 400"):
        client.structured(system="S", user="U", schema=Answer, effort="low")


def test_rate_limits_are_waited_out_within_the_budget() -> None:
    limited = (429, {"error": {"message": "slow down"}})
    client, _, slept = make_client(
        [limited, limited, _completion(json.dumps(ANSWER))], rate_limit_wait_budget=300
    )
    assert client.structured(system="S", user="U", schema=Answer, effort="low").value
    assert slept == [15, 30]


def test_parallel_calls_beyond_the_budget_are_not_run() -> None:
    """audit_2 L2: one turn with more calls than the budget runs only what's left."""
    seen: list[dict[str, Any]] = []
    tool = Tool(
        name="read_file",
        description="Read a file",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        handler=lambda args: (seen.append(args), "ok")[1],
    )
    calls = [_call("read_file", {"path": f"{i}.py"}, f"c{i}") for i in range(4)]
    client, sent, _ = make_client(
        [
            _completion(None, tool_calls=calls, finish_reason="tool_calls"),
            _completion(json.dumps(ANSWER)),
        ]
    )
    result = client.structured(
        system="S", user="U", schema=Answer, effort="low", tools=[tool], max_tool_calls=2
    )
    assert len(seen) == 2 and len(result.tool_calls) == 2
    tool_msgs = [m for m in sent[1]["body"]["messages"] if m["role"] == "tool"]
    assert len(tool_msgs) == 4  # every call gets an answer, as the API requires
    assert all("tool budget" in m["content"] for m in tool_msgs[2:])


def test_a_reply_with_no_choices_is_an_llm_error() -> None:
    """audit_2 L3: some providers answer errors with an empty choices list."""
    empty = _completion(json.dumps(ANSWER))
    empty["choices"] = []
    client, _, _ = make_client([empty])
    with pytest.raises(LLMError, match="no choices"):
        client.structured(system="S", user="U", schema=Answer, effort="low")
