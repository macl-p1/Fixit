"""OpenAI adapter for ``LLMClient`` (official SDK, Responses API).

- Structured output via ``responses.parse(text_format=<Pydantic model>)``.
- Read-only tools as strict function tools; the loop is bounded by ``max_tool_calls``, after
  which tools are switched off (``tool_choice="none"``) so the model must answer.
- ``store=False``; encrypted reasoning items are passed back between tool turns.
- Refusals and incomplete responses raise instead of returning partial data.
"""

import json
import logging
import time
from collections.abc import Callable, Sequence
from typing import Any, TypeVar

import httpx2
from openai import APIConnectionError, APIStatusError, OpenAI, RateLimitError
from pydantic import BaseModel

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

T = TypeVar("T", bound=BaseModel)

MAX_OUTPUT_TOKENS = 32_000  # default; BUILDFIX_LLM_MAX_OUTPUT_TOKENS sets it per deployment
_EXTRA_ROUNDS = 3  # answer turns allowed beyond the tool budget
BUDGET_SPENT = "ERROR: tool budget used up for this step; answer with what you have."
# OpenRouter free models answer 429 often: wait 15 s, 30 s, 60 s, then 90 s each time (or what
# Retry-After asks, at most 120 s), within the run's wait budget
# (OPENROUTER_RATE_LIMIT_WAIT_SECONDS).
_RATE_LIMIT_PAUSES = (15, 30, 60, 90)
_MAX_RETRY_AFTER = 120

logger = logging.getLogger(__name__)


def _usage(response: Any) -> TokenUsage:
    usage = getattr(response, "usage", None)
    if usage is None:
        return TokenUsage(requests=1)
    details = getattr(usage, "output_tokens_details", None)
    return TokenUsage(
        input_tokens=int(usage.input_tokens or 0),
        output_tokens=int(usage.output_tokens or 0),
        reasoning_tokens=int(getattr(details, "reasoning_tokens", 0) or 0),
        requests=1,
    )


def _as_input_item(item: Any) -> dict[str, Any]:
    """Echo an output item back as input, without SDK-only parsed fields."""
    data: dict[str, Any] = item.model_dump(mode="json", exclude_none=True)
    data.pop("parsed_arguments", None)
    for content in data.get("content", []) or []:
        if isinstance(content, dict):
            content.pop("parsed", None)
    return data


class OpenAIClient:
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        http_client: httpx2.Client | None = None,
        timeout: float = 180.0,
        max_retries: int = 3,
        key_label: str | None = None,
        on_key_error: Callable[[str], None] | None = None,
        max_output_tokens: int = MAX_OUTPUT_TOKENS,
        base_url: str | None = None,
        rate_limit_wait_budget: float = 0,
        sleep: Callable[[float], None] = time.sleep,
        provider_name: str | None = None,
    ) -> None:
        """``key_label`` names a user-supplied key ("the organization's OpenAI key"): when
        OpenAI rejects it, the error says so plainly and ``on_key_error`` records it on the
        key. ``None`` = BuildFix's own key (errors as before)."""
        self.model = model
        self.key_label = key_label
        self.on_key_error = on_key_error
        self.max_output_tokens = max_output_tokens
        # Another OpenAI-compatible Responses API (OpenRouter): no OpenAI-only extras.
        self.openai_extras = base_url is None
        self.provider_name = provider_name or ("OpenAI" if base_url is None else "OpenRouter")
        # Seconds this client (one run) may still spend waiting out 429s; 0 = never wait.
        self.rate_limit_wait_left = float(rate_limit_wait_budget)
        self._sleep = sleep
        self._rate_limited = 0
        self._client = OpenAI(
            api_key=api_key,
            base_url=base_url,
            http_client=http_client,
            timeout=timeout,
            max_retries=max_retries,
        )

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
        items: list[Any] = [{"role": "user", "content": user}]
        by_name = {tool.name: tool for tool in tools}
        tool_params = [
            {
                "type": "function",
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
                "strict": True,
            }
            for tool in tools
        ]
        usage = TokenUsage()
        records: list[ToolCallRecord] = []
        calls = 0

        for _round in range(max_tool_calls + _EXTRA_ROUNDS):
            allow_tools = bool(tools) and calls < max_tool_calls
            kwargs: dict[str, Any] = {
                "model": self.model,
                "instructions": system,
                "input": items,
                "text_format": schema,
                "reasoning": {"effort": effort},
                "max_output_tokens": self.max_output_tokens,
                "store": False,
            }
            if self.openai_extras:
                kwargs["include"] = ["reasoning.encrypted_content"]
            if tools:
                kwargs["tools"] = tool_params
                kwargs["tool_choice"] = "auto" if allow_tools else "none"
            try:
                response = self._parse_patiently(kwargs)
            except ValueError as exc:  # JSON / schema validation of the model's output
                raise LLMError(f"could not parse model output: {type(exc).__name__}") from exc
            except APIStatusError as exc:  # after the SDK's own retries
                self._raise_if_key_rejected(exc)
                detail = exc.body.get("message", "") if isinstance(exc.body, dict) else ""
                message = (
                    f"{self.provider_name} API error {exc.status_code}: {detail or exc.message}"
                )
                raise LLMError(message[:300]) from exc
            except APIConnectionError as exc:
                raise LLMError(
                    f"could not reach the {self.provider_name} API: {type(exc).__name__}"
                ) from exc
            usage = usage.add(_usage(response))
            try:
                self._raise_if_unusable(response)
            except LLMError as exc:
                exc.usage = usage  # the failed call still cost tokens: record them
                raise

            function_calls = [o for o in response.output if o.type == "function_call"]
            if function_calls:
                items.extend(_as_input_item(o) for o in response.output)
                for call in function_calls:
                    # audit_2 L2: parallel calls beyond the budget get an answer but don't run
                    if calls >= max_tool_calls:
                        output = BUDGET_SPENT
                    else:
                        output, arguments = self._run_tool(by_name, call.name, call.arguments)
                        records.append(ToolCallRecord(call.name, arguments, len(output)))
                        calls += 1
                    items.append(
                        {"type": "function_call_output", "call_id": call.call_id, "output": output}
                    )
                continue

            parsed = response.output_parsed
            if parsed is None:
                raise LLMError("model returned no structured output")
            return LLMResult(value=parsed, usage=usage, tool_calls=records)

        raise LLMIncomplete("model did not produce an answer within the tool-call budget")

    def _parse_patiently(self, kwargs: dict[str, Any]) -> Any:
        """``responses.parse``, waiting out rate limits while this run's budget lasts."""
        return self._patiently(lambda: self._client.responses.parse(**kwargs))

    def _patiently(self, call: Callable[[], Any]) -> Any:
        """Run one API call, waiting out rate limits while this run's budget lasts."""
        while True:
            try:
                return call()
            except RateLimitError as exc:
                pause = self._rate_limit_pause(exc)
                if pause <= 0:
                    raise
                logger.info(
                    "%s rate limit: waiting %.0f s (%.0f s of the run's budget left)",
                    self.provider_name,
                    pause,
                    self.rate_limit_wait_left - pause,
                )
                self._sleep(pause)
                self.rate_limit_wait_left -= pause
                self._rate_limited += 1

    def _rate_limit_pause(self, exc: RateLimitError) -> float:
        if self.rate_limit_wait_left <= 0:
            return 0
        code = exc.body.get("code", "") if isinstance(exc.body, dict) else ""
        if code == "insufficient_quota":
            return 0  # out of credit: waiting won't help
        retry_after = exc.response.headers.get("retry-after", "") if exc.response else ""
        try:
            pause = min(float(retry_after), _MAX_RETRY_AFTER)
        except ValueError:
            pause = _RATE_LIMIT_PAUSES[min(self._rate_limited, len(_RATE_LIMIT_PAUSES) - 1)]
        return max(0.0, min(pause, self.rate_limit_wait_left))

    def _raise_if_key_rejected(self, exc: APIStatusError) -> None:
        """A user-supplied key that OpenAI refuses fails the run clearly, with no fallback.
        Raised without the SDK error chained: its message can echo part of the key."""
        if self.key_label is None:
            return
        code = exc.body.get("code", "") if isinstance(exc.body, dict) else ""
        if exc.status_code in (401, 403) or (
            exc.status_code == 429 and code == "insufficient_quota"
        ):
            message = (
                f"{self.provider_name} rejected {self.key_label} ({exc.status_code}). "
                "Update or remove it in Settings."
            )
            if self.on_key_error is not None:
                self.on_key_error(message)
            raise LLMError(message) from None

    @staticmethod
    def _run_tool(
        by_name: dict[str, Tool], name: str, raw_arguments: str
    ) -> tuple[str, dict[str, Any]]:
        try:
            arguments = json.loads(raw_arguments or "{}")
            if not isinstance(arguments, dict):
                raise ValueError("arguments must be an object")
        except ValueError:
            return "ERROR: invalid JSON arguments", {}
        tool = by_name.get(name)
        if tool is None:
            return f"ERROR: unknown tool {name!r}", arguments
        try:
            return tool.handler(arguments), arguments
        except Exception as exc:  # noqa: BLE001 - report tool failures to the model, never crash
            return f"ERROR: tool failed: {type(exc).__name__}", arguments

    @staticmethod
    def _raise_if_unusable(response: Any) -> None:
        for item in response.output:
            if item.type == "message":
                for content in item.content:
                    if content.type == "refusal":
                        raise LLMRefusal(f"model refused: {content.refusal[:200]}")
        if response.status == "incomplete":
            details = getattr(response, "incomplete_details", None)
            reason = getattr(details, "reason", None) or "unknown"
            if reason == "max_output_tokens":
                raise LLMOutputLimit(f"response incomplete: {reason}")
            raise LLMIncomplete(f"response incomplete: {reason}")
        if response.status == "failed":
            raise LLMError("response failed")
