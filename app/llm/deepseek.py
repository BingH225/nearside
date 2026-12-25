import asyncio
import json
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import NotRequired, Protocol, TypedDict
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from app.config import Settings, load_environment


class ChatMessage(TypedDict):
    role: str
    content: str | None
    tool_calls: NotRequired[list[dict]]
    tool_call_id: NotRequired[str]
    reasoning_content: NotRequired[str]


Tool = dict[str, object]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str

    def as_message_part(self) -> dict:
        return {
            "id": self.id, "type": "function",
            "function": {"name": self.name, "arguments": self.arguments},
        }

    @classmethod
    def from_message_part(cls, data: dict) -> "ToolCall":
        function = data["function"]
        call = cls(data["id"], function["name"], function["arguments"])
        if data["type"] != "function" or not all(
            isinstance(value, str) for value in (call.id, call.name, call.arguments)
        ) or not call.id or not call.name:
            raise ValueError("工具调用格式异常")
        return call


@dataclass(frozen=True)
class Completion:
    content: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    reasoning_content: str | None = field(default=None, repr=False)


class LLM(Protocol):
    async def complete(
        self, messages: list[ChatMessage], *, json_mode: bool = False
    ) -> str: ...


class LLMError(RuntimeError):
    pass


class InvalidModelOutput(LLMError):
    """The request succeeded but the generated output could not be parsed."""


@dataclass
class DeepSeek:
    base_url: str
    model: str
    timeout_seconds: float
    api_key: str = field(repr=False)
    parameters: dict = field(default_factory=dict)
    thinking: bool = False

    async def complete(
        self, messages: list[ChatMessage], *, json_mode: bool = False, tools: Sequence[Tool] = (),
    ) -> str:
        result = await self._complete(messages, json_mode=json_mode, tools=tools)
        if "content" not in result:
            raise LLMError("DeepSeek 返回格式异常")
        return self._require_text(result["content"])

    async def complete_turn(
        self, messages: list[ChatMessage], *, tools: Sequence[Tool] = (),
    ) -> Completion:
        result = await self._complete(messages, json_mode=False, tools=tools)
        try:
            calls = tuple(ToolCall.from_message_part(item) for item in result.get("tool_calls") or ())
            if len({call.id for call in calls}) != len(calls):
                raise ValueError("工具调用 ID 重复")
        except (TypeError, KeyError, ValueError):
            raise InvalidModelOutput("DeepSeek 工具调用格式异常") from None
        content = result.get("content")
        reasoning_content = result.get("reasoning_content")
        if not isinstance(reasoning_content, str):
            reasoning_content = None
        if calls:
            return Completion(content if isinstance(content, str) else None, calls, reasoning_content)
        return Completion(self._require_text(content), reasoning_content=reasoning_content)

    async def _complete(
        self, messages: list[ChatMessage], *, json_mode: bool, tools: Sequence[Tool],
    ) -> dict:
        payload = {
            **self.parameters,
            "model": self.model,
            "messages": messages,
            "thinking": {"type": "enabled" if self.thinking else "disabled"},
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if tools:
            payload["tools"] = list(tools)
        return await asyncio.to_thread(self._request, payload)

    def _request(self, payload: dict) -> dict:
        request = Request(
            self.base_url.rstrip("/") + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                result = json.load(response)
            message = result["choices"][0]["message"]
            if not isinstance(message, dict):
                raise ValueError
        except HTTPError as exc:
            raise LLMError(f"DeepSeek HTTP {exc.code}") from None
        except (URLError, TimeoutError, OSError):
            raise LLMError("DeepSeek 请求失败") from None
        except (ValueError, TypeError, KeyError, IndexError):
            raise LLMError("DeepSeek 返回格式异常") from None
        return message

    @staticmethod
    def _require_text(text: object) -> str:
        if not isinstance(text, str):
            raise LLMError("DeepSeek 返回了空回复")
        if not text.strip():
            raise InvalidModelOutput("DeepSeek 返回了空回复")
        return text


class FakeLLM:
    script: deque[Completion | Exception] | None = None

    def __init__(self, script: Iterable[Completion | Exception] = ()) -> None:
        self.script = deque(script)

    async def complete_turn(
        self, messages: list[ChatMessage], *, tools: Sequence[Tool] = (),
    ) -> Completion:
        if self.script:
            item = self.script.popleft()
            if isinstance(item, Exception):
                raise item
            return item
        return Completion(await self.complete(messages, tools=tools))

    async def complete(
        self, messages: list[ChatMessage], *, json_mode: bool = False, tools: Sequence[Tool] = (),
    ) -> str:
        if json_mode:
            return '{"passed": true, "reason": "假评判，仅验证运行流程"}'
        return f"假回复：{messages[-1]['content']}"


def create_llm(
    settings: Settings, *, fake: bool, judge: bool = False, parameters: dict | None = None
) -> LLM:
    if fake:
        return FakeLLM()
    enabled = load_environment(settings.data_dir, "PA_LIVE_LLM")
    if enabled["PA_LIVE_LLM"] != "1":
        raise ValueError("需要显式设置 PA_LIVE_LLM=1，或使用 --fake")
    secrets = load_environment(settings.data_dir, "DEEPSEEK_INNER_API_KEY")
    api_key = secrets["DEEPSEEK_INNER_API_KEY"]
    if not api_key:
        raise ValueError("缺少 DEEPSEEK_INNER_API_KEY")
    return DeepSeek(
        base_url=settings.base_url,
        model=settings.judge_model if judge else settings.model,
        timeout_seconds=settings.llm_timeout_seconds,
        api_key=api_key,
        parameters=parameters or {},
    )
