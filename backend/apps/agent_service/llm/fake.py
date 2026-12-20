"""Scripted ``LLMClient`` for tests: replays canned answers and runs scripted tool calls
through the real tool handlers, so tool safety is exercised for real."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, TypeVar

from pydantic import BaseModel

from .base import Effort, LLMResult, TokenUsage, Tool, ToolCallRecord

T = TypeVar("T", bound=BaseModel)


@dataclass
class FakeStep:
    response: BaseModel | Exception
    tool_calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)


@dataclass
class FakeCall:
    system: str
    user: str
    schema: type[BaseModel]
    effort: str
    tool_names: list[str]
    tool_outputs: list[str]


class FakeLLMClient:
    def __init__(self, steps: Sequence[FakeStep | BaseModel | Exception] = ()) -> None:
        self.steps: list[FakeStep] = [s if isinstance(s, FakeStep) else FakeStep(s) for s in steps]
        self.calls: list[FakeCall] = []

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
        if not self.steps:
            raise AssertionError(f"FakeLLMClient has no scripted answer for {schema.__name__}")
        step = self.steps.pop(0)
        by_name = {tool.name: tool for tool in tools}
        outputs: list[str] = []
        records: list[ToolCallRecord] = []
        for name, args in step.tool_calls[:max_tool_calls]:
            tool = by_name.get(name)
            output = tool.handler(args) if tool else f"ERROR: unknown tool {name!r}"
            outputs.append(output)
            records.append(ToolCallRecord(name, args, len(output)))
        self.calls.append(FakeCall(system, user, schema, effort, sorted(by_name), outputs))
        if isinstance(step.response, Exception):
            raise step.response
        if not isinstance(step.response, schema):
            raise AssertionError(
                f"scripted {type(step.response).__name__} but node asked for {schema.__name__}"
            )
        usage = TokenUsage(input_tokens=1000, output_tokens=100, reasoning_tokens=10, requests=1)
        return LLMResult(value=step.response, usage=usage, tool_calls=records)
