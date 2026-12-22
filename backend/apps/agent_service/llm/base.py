"""Provider-neutral LLM interface used by agent nodes (CLAUDE.md: nodes never import openai)."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)
Effort = Literal["minimal", "low", "medium", "high"]


@dataclass(frozen=True)
class Tool:
    """A read-only function the model may call. ``handler`` gets parsed JSON arguments."""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any]], str]


@dataclass
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    requests: int = 0

    def add(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.reasoning_tokens + other.reasoning_tokens,
            self.requests + other.requests,
        )

    def as_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "requests": self.requests,
        }


@dataclass
class ToolCallRecord:
    name: str
    arguments: dict[str, Any]
    output_chars: int


@dataclass
class LLMResult[T]:
    value: T
    usage: TokenUsage
    tool_calls: list[ToolCallRecord] = field(default_factory=list)


class LLMError(Exception):
    """The model call failed in a way retrying won't fix (after SDK retries). ``usage`` holds
    what the failed call(s) cost, so it is recorded like any other usage."""

    usage: "TokenUsage | None" = None


class LLMRefusal(LLMError):
    pass


class LLMIncomplete(LLMError):
    pass


class LLMOutputLimit(LLMIncomplete):
    """The response stopped at max_output_tokens: the same request will stop there again."""


class LLMClient(Protocol):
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
        """Return ``schema`` parsed from the model's final answer, running tool calls first."""
        ...
