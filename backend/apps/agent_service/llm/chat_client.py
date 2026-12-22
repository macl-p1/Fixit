"""Chat Completions adapter for providers without the Responses API (NVIDIA's hosted
integrate.api.nvidia.com, 2026-12-22). Same contract as ``OpenAIClient``: read-only tools run
in a loop, the final answer is parsed into the Pydantic ``schema``, usage is counted, and errors,
rejected keys and rate limits are handled by the shared ``OpenAIClient`` code.

The answer is requested with ``response_format`` (JSON schema) when no tools are on offer. With
tools, a forced JSON format is not sent (providers often refuse the two together): the system
prompt asks for JSON, and an answer that doesn't parse gets one repair request with the format
forced and no tools.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any, TypeVar

from openai import APIConnectionError, APIStatusError
from pydantic import BaseModel, ValidationError

from .base import (
    Effort,
    LLMError,
    LLMIncomplete,
    LLMOutputLimit,
    LLMRefusal,
    LLMResult,
    TokenUsage,
    Tool,
    ToolCallRecord,
)
from .openai_client import _EXTRA_ROUNDS, BUDGET_SPENT, OpenAIClient

T = TypeVar("T", bound=BaseModel)

_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.S)
_JSON_INSTRUCTION = (
    "\n\nWhen you give your final answer, reply with one JSON object only (no prose, no code "
    "fence) that matches this JSON schema:\n"
)


def _usage(response: Any) -> TokenUsage:
    usage = getattr(response, "usage", None)
    if usage is None:
        return TokenUsage(requests=1)
    details = getattr(usage, "completion_tokens_details", None)
    return TokenUsage(
        input_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
        output_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
        reasoning_tokens=int(getattr(details, "reasoning_tokens", 0) or 0) if details else 0,
        requests=1,
    )


def _parse[M: BaseModel](text: str, schema: type[M]) -> M | None:
    raw = text.strip()
    fenced = _FENCE.match(raw)
    if fenced:
        raw = fenced.group(1)
    if not raw.startswith("{"):
        start, end = raw.find("{"), raw.rfind("}")
        if start == -1 or end <= start:
            return None
        raw = raw[start : end + 1]
    try:
        return schema.model_validate_json(raw)
    except (ValidationError, ValueError):
        return None


class ChatCompletionsClient(OpenAIClient):
    def structured(
        self,
        *,
        system: str,
        user: str,
        schema: type[T],
        effort: Effort,
        tools: Sequence[Tool] = (),
        max_tool_calls: int = 0,
    ) -> LLMResult[T]:
        json_schema = schema.model_json_schema()
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system + _JSON_INSTRUCTION + json.dumps(json_schema)},
            {"role": "user", "content": user},
        ]
        by_name = {tool.name: tool for tool in tools}
        tool_params = [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            }
            for tool in tools
        ]
        response_format = {
            "type": "json_schema",
            "json_schema": {"name": schema.__name__, "schema": json_schema},
        }
        usage = TokenUsage()
        records: list[ToolCallRecord] = []
        calls = 0
        repaired = False

        for _round in range(max_tool_calls + _EXTRA_ROUNDS):
            allow_tools = bool(tools) and calls < max_tool_calls
            kwargs: dict[str, Any] = {
                "model": self.model,
                "messages": messages,
                "max_tokens": self.max_output_tokens,
            }
            if allow_tools:
                kwargs["tools"] = tool_params
                kwargs["tool_choice"] = "auto"
            else:
                kwargs["response_format"] = response_format
            response = self._send(kwargs, usage)
            usage = usage.add(_usage(response))
            if not getattr(response, "choices", None):  # audit_2 L3
                error = LLMError(f"{self.provider_name} returned no choices")
                error.usage = usage
                raise error
            choice = response.choices[0]
            message = choice.message
            try:
                self._raise_if_unusable_choice(choice)
            except LLMError as exc:
                exc.usage = usage
                raise

            tool_calls = list(getattr(message, "tool_calls", None) or [])
            if tool_calls and allow_tools:
                messages.append(
                    {
                        "role": "assistant",
                        "content": message.content or "",
                        "tool_calls": [
                            {
                                "id": call.id,
                                "type": "function",
                                "function": {
                                    "name": call.function.name,
                                    "arguments": call.function.arguments,
                                },
                            }
                            for call in tool_calls
                        ],
                    }
                )
                for call in tool_calls:
                    # audit_2 L2: parallel calls beyond the budget get an answer but don't run
                    if calls >= max_tool_calls:
                        output = BUDGET_SPENT
                    else:
                        output, arguments = self._run_tool(
                            by_name, call.function.name, call.function.arguments
                        )
                        records.append(ToolCallRecord(call.function.name, arguments, len(output)))
                        calls += 1
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": output})
                continue

            value = _parse(message.content or "", schema)
            if value is not None:
                return LLMResult(value=value, usage=usage, tool_calls=records)
            if repaired:
                error = LLMError("model returned no usable structured output")
                error.usage = usage
                raise error
            # One repair request: no tools, JSON format forced, the bad answer shown back.
            repaired = True
            calls = max_tool_calls
            messages.append({"role": "assistant", "content": message.content or ""})
            messages.append(
                {
                    "role": "user",
                    "content": "That answer wasn't the required JSON. Reply with the JSON "
                    "object only, matching the schema.",
                }
            )

        error = LLMIncomplete("model did not produce an answer within the tool-call budget")
        error.usage = usage
        raise error

    def _send(self, kwargs: dict[str, Any], usage: TokenUsage) -> Any:
        try:
            return self._patiently(lambda: self._client.chat.completions.create(**kwargs))
        except APIStatusError as exc:  # after the SDK's own retries and our waits
            self._raise_if_key_rejected(exc)
            detail = ""
            if isinstance(exc.body, dict):
                inner = exc.body.get("error", exc.body)
                detail = str(inner.get("message", "")) if isinstance(inner, dict) else ""
            message = f"{self.provider_name} API error {exc.status_code}: {detail or exc.message}"
            error = LLMError(message[:300])
            error.usage = usage
            raise error from exc
        except APIConnectionError as exc:
            error = LLMError(f"could not reach the {self.provider_name} API: {type(exc).__name__}")
            error.usage = usage
            raise error from exc

    @staticmethod
    def _raise_if_unusable_choice(choice: Any) -> None:
        message = choice.message
        refusal = getattr(message, "refusal", None)
        if refusal:
            raise LLMRefusal(f"model refused: {str(refusal)[:200]}")
        if choice.finish_reason == "content_filter":
            raise LLMRefusal("model output was filtered")
        if choice.finish_reason == "length":
            raise LLMOutputLimit("response incomplete: max_output_tokens")
