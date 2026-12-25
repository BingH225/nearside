"""Character accounting shared by retrieval and the dialogue prompt."""

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass

from app.config import RetrievalSettings
from app.memory.store import Memory

SEPARATOR = "\n- "


@dataclass(frozen=True)
class MemoryBudget:
    config: RetrievalSettings
    user: str
    render: Callable[[str], str] | None = None

    def room(self, total: int | None = None) -> int:
        return (self.config.max_total_chars if total is None else total) - len(self.config.title.strip())

    @staticmethod
    def diary_room(remaining: int, limit: int, has_memories: bool) -> int:
        return min(limit, remaining // 2 if has_memories else remaining)

    def _entry(self, memory: Memory, remaining: int | None = None) -> tuple[str, int]:
        limit = self.config.max_entry_chars
        if remaining is not None:
            limit = min(limit, remaining - len(SEPARATOR))
        if memory.id is None:
            return "", 0
        text = self.render(memory.text) if self.render else memory.text.replace("{{user}}", self.user)
        text = text.strip()
        if memory.type == "quote":
            text = f"{self.user} 的引语记录「{text}」"
            # A truncated quote can lose a qualifier or correction.
            if len(text) > limit:
                return "", 0
        else:
            text = text[:limit].rstrip()
        return text, len(SEPARATOR) + len(text) if text else 0

    def entries(self, memories: Iterable[Memory], remaining: int) -> Iterator[tuple[Memory, str]]:
        for memory in memories:
            if remaining <= len(SEPARATOR):
                break
            text, used = self._entry(memory, remaining)
            if text:
                yield memory, text
                remaining -= used

    def all_if_fit(self, memories: Iterable[Memory], diary_budget: int) -> list[Memory] | None:
        remaining = self.room()
        remaining -= self.diary_room(remaining, diary_budget, has_memories=True)
        result = []
        for memory in memories:
            # Count the full per-entry allowance before total-budget clipping.
            _, used = self._entry(memory)
            remaining -= used
            if remaining < 0:
                return None
            result.append(memory)
        return result
