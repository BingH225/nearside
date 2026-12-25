import asyncio
import json
import math
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from app.config import Settings, load_environment


class Embedder(Protocol):
    async def embed(self, text: str) -> list[float]: ...


class EmbeddingError(RuntimeError):
    pass


@dataclass
class FakeEmbedder:
    dimensions: int

    async def embed(self, text: str) -> list[float]:
        slot = int.from_bytes(sha256(text.encode("utf-8")).digest(), "big") % self.dimensions
        vector = [0.0] * self.dimensions
        vector[slot] = 1.0
        return vector


@dataclass
class SiliconFlow:
    base_url: str
    model: str
    dimensions: int
    timeout_seconds: float
    api_key: str = field(repr=False)

    async def embed(self, text: str) -> list[float]:
        if not text.strip():
            raise ValueError("嵌入文本不能为空")
        return await asyncio.to_thread(self._request, text)

    def _request(self, text: str) -> list[float]:
        request = Request(
            self.base_url.rstrip("/") + "/embeddings",
            data=json.dumps({"model": self.model, "input": text}).encode("utf-8"),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                vector = json.load(response)["data"][0]["embedding"]
        except HTTPError as exc:
            raise EmbeddingError(f"硅基流动 HTTP {exc.code}") from None
        except (URLError, TimeoutError, OSError):
            raise EmbeddingError("硅基流动嵌入请求失败") from None
        except (ValueError, TypeError, KeyError, IndexError):
            raise EmbeddingError("硅基流动嵌入返回格式异常") from None
        if not isinstance(vector, list) or len(vector) != self.dimensions or not all(
            type(value) in (int, float) and math.isfinite(value) for value in vector
        ):
            raise EmbeddingError("硅基流动返回了无效向量，请核对嵌入维度")
        return [float(value) for value in vector]


def create_embedder(settings: Settings, *, timeout_seconds: float | None = None) -> Embedder:
    key = load_environment(settings.data_dir, "SILICONFLOW_API_KEY")["SILICONFLOW_API_KEY"]
    if not key:
        raise ValueError("缺少 SILICONFLOW_API_KEY")
    config = settings.embedding
    timeout = config.timeout_seconds if timeout_seconds is None else timeout_seconds
    return SiliconFlow(config.base_url, config.model, config.dimensions, timeout, key)
