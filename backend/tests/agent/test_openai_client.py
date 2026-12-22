"""OpenAI adapter, exercised through the real SDK against a mock HTTP transport."""

import json
from typing import Any

import httpx2
import pytest
from pydantic import BaseModel

from apps.agent_service.llm.base import LLMIncomplete, LLMOutputLimit, LLMRefusal, Tool
from apps.agent_service.llm.openai_client import OpenAIClient


class Answer(BaseModel):
    error_type: str
    confidence: float


def _response(
    output: list[dict[str, Any]], *, status: str = "completed", **extra: Any
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "resp_1",
        "object": "response",
        "created_at": 0,
        "model": "gpt-test",
        "status": status,
        "output": output,
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "error": None,
        "incomplete_details": None,
        "instructions": None,
        "metadata": {},
        "temperature": None,
        "top_p": None,
        "usage": {
            "input_tokens": 100,
            "output_tokens": 20,
            "total_tokens": 120,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 7},
        },
    }
    body.update(extra)
    return body


def _message(text: str) -> dict[str, Any]:
    return {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def _function_call(name: str, args: dict[str, Any], call_id: str = "call_1") -> dict[str, Any]:
    return {
        "type": "function_call",
        "id": f"fc_{call_id}",
        "call_id": call_id,
        "name": name,
        "arguments": json.dumps(args),
        "status": "completed",
    }


def make_client(
    responses: list[dict[str, Any]], **kwargs: Any
) -> tuple[OpenAIClient, list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []
    queue = list(responses)

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        return httpx2.Response(200, json=queue.pop(0))

    http = httpx2.Client(transport=httpx2.MockTransport(handler))
    return OpenAIClient(api_key="sk-test", model="gpt-test", http_client=http, **kwargs), sent


ANSWER = json.dumps({"error_type": "ImportError", "confidence": 0.9})


def test_structured_output_and_usage() -> None:
    client, sent = make_client([_response([_message(ANSWER)])])
    result = client.structured(system="SYS", user="USER", schema=Answer, effort="low")
    assert result.value == Answer(error_type="ImportError", confidence=0.9)
    assert result.usage.as_dict() == {
        "input_tokens": 100,
        "output_tokens": 20,
        "reasoning_tokens": 7,
        "requests": 1,
    }
    request = sent[0]
    assert request["model"] == "gpt-test"
    assert request["instructions"] == "SYS"
    assert request["input"] == [{"role": "user", "content": "USER"}]
    assert request["reasoning"] == {"effort": "low"}
    assert request["store"] is False
    assert request["text"]["format"]["type"] == "json_schema"
    assert "tools" not in request


def test_tool_loop_runs_handlers_and_returns_outputs() -> None:
    seen: list[dict[str, Any]] = []

    def read(args: dict[str, Any]) -> str:
        seen.append(args)
        return "1: import x"

    tool = Tool(
        "read_file",
        "Read",
        {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        read,
    )
    client, sent = make_client(
        [
            _response([_function_call("read_file", {"path": "a.py"})]),
            _response([_message(ANSWER)]),
        ]
    )
    result = client.structured(
        system="S", user="U", schema=Answer, effort="medium", tools=[tool], max_tool_calls=5
    )
    assert result.value.error_type == "ImportError"
    assert seen == [{"path": "a.py"}]
    assert [r.name for r in result.tool_calls] == ["read_file"]
    assert result.usage.requests == 2
    assert sent[0]["tools"][0]["name"] == "read_file" and sent[0]["tools"][0]["strict"] is True
    outputs = [i for i in sent[1]["input"] if i.get("type") == "function_call_output"]
    assert outputs == [
        {"type": "function_call_output", "call_id": "call_1", "output": "1: import x"}
    ]
    # The model's function_call is echoed back without SDK-only fields.
    echoed = [i for i in sent[1]["input"] if i.get("type") == "function_call"]
    assert echoed and "parsed_arguments" not in echoed[0]


def test_tool_budget_switches_tools_off() -> None:
    tool = Tool(
        "t",
        "d",
        {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        lambda a: "ok",
    )
    client, sent = make_client(
        [
            _response([_function_call("t", {}, "c1")]),
            _response([_message(ANSWER)]),
        ]
    )
    client.structured(
        system="S", user="U", schema=Answer, effort="low", tools=[tool], max_tool_calls=1
    )
    assert sent[0]["tool_choice"] == "auto"
    assert sent[1]["tool_choice"] == "none"


def test_bad_tool_arguments_and_handler_errors_become_error_outputs() -> None:
    def boom(args: dict[str, Any]) -> str:
        raise RuntimeError("disk on fire")

    tool = Tool(
        "t",
        "d",
        {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        boom,
    )
    client, sent = make_client(
        [
            _response([_function_call("t", {}, "c2"), _function_call("nope", {}, "c3")]),
            _response([_message(ANSWER)]),
        ]
    )
    client.structured(
        system="S", user="U", schema=Answer, effort="low", tools=[tool], max_tool_calls=5
    )
    outputs = {
        i["call_id"]: i["output"]
        for i in sent[1]["input"]
        if i.get("type") == "function_call_output"
    }
    assert outputs["c2"].startswith("ERROR: tool failed")
    assert "disk on fire" not in outputs["c2"]
    assert outputs["c3"].startswith("ERROR: unknown tool")


def test_incomplete_response_raises() -> None:
    client, _ = make_client(
        [_response([], status="incomplete", incomplete_details={"reason": "max_output_tokens"})]
    )
    with pytest.raises(LLMIncomplete, match="max_output_tokens"):
        client.structured(system="S", user="U", schema=Answer, effort="low")


def test_refusal_raises() -> None:
    refusal = {
        "type": "message",
        "id": "m",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "refusal", "refusal": "I can't help with that."}],
    }
    client, _ = make_client([_response([refusal])])
    with pytest.raises(LLMRefusal):
        client.structured(system="S", user="U", schema=Answer, effort="low")


def test_loop_is_bounded_even_if_the_model_keeps_calling_tools() -> None:
    tool = Tool(
        "t",
        "d",
        {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        lambda a: "ok",
    )
    endless = [_response([_function_call("t", {}, f"c{i}")]) for i in range(20)]
    client, sent = make_client(endless)
    with pytest.raises(LLMIncomplete, match="did not produce"):
        client.structured(
            system="S", user="U", schema=Answer, effort="low", tools=[tool], max_tool_calls=2
        )
    assert len(sent) <= 5


def test_unparseable_model_output_raises_llm_error() -> None:
    from apps.agent_service.llm.base import LLMError

    client, _ = make_client([_response([_message('{"error_type": 5}')])])
    with pytest.raises(LLMError, match="could not parse"):
        client.structured(system="S", user="U", schema=Answer, effort="low")


def test_api_errors_become_readable_llm_errors() -> None:
    from apps.agent_service.llm.base import LLMError

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            404,
            json={
                "error": {
                    "message": "The model `gpt-5` has been deprecated",
                    "type": "invalid_request_error",
                }
            },
        )

    client = OpenAIClient(
        api_key="sk-test",
        model="gpt-5",
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )
    with pytest.raises(LLMError) as excinfo:
        client.structured(system="S", user="U", schema=Answer, effort="low")
    message = str(excinfo.value)
    assert "OpenAI API error 404" in message and "deprecated" in message
    assert "sk-test" not in message


# -- field test, 2026-12-22: output budget ---------------------------------------------------------


def test_running_out_of_output_tokens_is_its_own_error_and_carries_usage() -> None:
    client, _ = make_client(
        [_response([], status="incomplete", incomplete_details={"reason": "max_output_tokens"})]
    )
    with pytest.raises(LLMOutputLimit) as excinfo:
        client.structured(system="S", user="U", schema=Answer, effort="high")
    assert isinstance(excinfo.value, LLMIncomplete)
    assert excinfo.value.usage.input_tokens == 100  # a failed call's cost is still known


def test_output_budget_is_configurable() -> None:
    client, sent = make_client([_response([_message(ANSWER)])], max_output_tokens=48_000)
    client.structured(system="S", user="U", schema=Answer, effort="low")
    assert sent[0]["max_output_tokens"] == 48_000
