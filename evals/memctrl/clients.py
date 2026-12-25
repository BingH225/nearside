"""Model clients for MemCtrl. Only aggregate numeric counters leave the meter."""

import asyncio
import json
from dataclasses import dataclass
from threading import Lock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app.llm.deepseek import DeepSeek, LLMError
from app.llm.embedding import Embedder


class Usage:
    def __init__(self, totals: dict, group: str):
        self.group = totals.setdefault(group, {})
        self.lock = Lock()

    def add(self, role: str, model: str, **counts: int) -> None:
        with self.lock:
            row = self.group.setdefault(role, {}).setdefault(model, {})
            for key, value in counts.items():
                row[key] = row.get(key, 0) + value


@dataclass(kw_only=True)
class MeteredDeepSeek(DeepSeek):
    usage: Usage
    role: str

    def _post(self, payload: dict) -> dict:
        request = Request(
            self.base_url.rstrip("/") + "/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                return json.load(response)
        except HTTPError as exc:
            raise LLMError(f"DeepSeek HTTP {exc.code}") from None
        except (OSError, ValueError):
            raise LLMError("DeepSeek 请求失败或响应格式错误") from None

    def _request(self, payload: dict) -> dict:
        if self.role in ("decision", "location", "extraction"):
            self.usage.add(self.role, self.model, retries=0)
        self.usage.add(self.role, self.model, requests=1, input_tokens=0, cache_hit_tokens=0, output_tokens=0)
        response = self._post(payload)
        usage = response.get("usage") or {}
        self.usage.add(
            self.role, self.model,
            input_tokens=usage.get("prompt_tokens", 0),
            cache_hit_tokens=usage.get("prompt_cache_hit_tokens", 0),
            output_tokens=usage.get("completion_tokens", 0),
        )
        try:
            choice = response["choices"][0]
            if choice.get("finish_reason") == "length":
                raise LLMError("DeepSeek 回复被截断")
            return choice["message"]
        except (KeyError, TypeError, IndexError):
            raise LLMError("DeepSeek 返回格式异常") from None


@dataclass
class MeteredEmbedder:
    client: Embedder
    model: str
    usage: Usage
    failure: Exception | None = None

    async def embed(self, text: str) -> list[float]:
        self.usage.add("embedding", self.model, requests=1, characters=len(text))
        try:
            return await self.client.embed(text)
        except asyncio.CancelledError:
            self.failure = TimeoutError("查询嵌入超时")
            raise
        except Exception as exc:
            # Ranked retrieval degrades to keywords in production. A benchmark must abort.
            self.failure = exc
            raise


class OfflineDeepSeek(MeteredDeepSeek):
    """Exercise the real windowing and parser with one synthetic entry per window."""

    def _post(self, payload: dict) -> dict:
        if self.role == "decision":
            # A fixed sequence, independent of user wording, labels and world.
            self.step = getattr(self, "step", 0) + 1
            script = {2: ("pause", {"scope": "previous"}), 3: ("resume", {"scope": "all"}),
                      4: ("dont_store", {"scope": "current"}), 5: ("forget", {"scope": "item", "target": "测试"})}
            decision = {"quote": "", "calls": []}
            if self.step in script:
                name, args = script[self.step]
                decision = {"quote": "固定假指令", "calls": [{"tool": name, **args}]}
            content = json.dumps(decision)
        elif self.role == "location":
            data = json.loads(payload["messages"][-1]["content"])
            users = [m["id"] for m in data["dialogue"] if m["speaker"] == "user"]
            content = json.dumps({"matches": [{"id": m["id"]} for m in data["memories"][:1]],
                                  "message_ids": users[:1]})
        elif self.role == "extraction":
            data = json.loads(payload["messages"][-1]["content"])
            first = data["messages"][0]
            content = json.dumps({"memories": [] if "skip" in data else [{
                "text": first["text"], "type": "fact", "scene": None,
                "valid_from": first["date"], "importance": 0.5, "confidence": 1,
                "source_msg_ids": [first["message_id"]], "linked_ids": [],
            }]})
        else:
            content = "<final_answer>(a)</final_answer>"
        return {"choices": [{"message": {"content": content}}]}
