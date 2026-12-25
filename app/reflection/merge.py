import asyncio
import logging
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import asdict

from app.config import Settings
from app.core.messages import Message
from app.llm.deepseek import LLM, LLMError
from app.memory.decay import DAY_SECONDS
from app.memory.store import Memory, MemoryStore, MergePlan
from app.reflection.prompts import MERGE, RESOLVE, complete_object

logger = logging.getLogger(__name__)
RELATED_LIMIT = 8
BATCH_SIZE = 12
RELATIONS = ("compatible", "conflict", "new_contains_old", "old_contains_new")
RESOLUTIONS = ("confirmed_new", "confirmed_old", "unresolved")


def _fact(memory: Memory) -> dict:
    return {"id": memory.id, "text": memory.text, "type": memory.type, "valid_from": memory.valid_from}


def _batches(items: list) -> Iterable[list]:
    for index in range(0, len(items), BATCH_SIZE):
        yield items[index:index + BATCH_SIZE]


def _choices(result: dict, field: str, id_fields: tuple[str, ...], choice: str, allowed: set, values: tuple) -> dict:
    rows = result.get(field)
    if not isinstance(rows, list):
        raise LLMError(f"反思评判缺少 {field} 数组")
    grouped = defaultdict(set)
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = tuple(row.get(name) for name in id_fields)
        value = row.get(choice)
        if all(type(item) is int for item in key) and key in allowed and value in values:
            grouped[key].add(value)
    return {key: next(iter(options)) for key, options in grouped.items() if len(options) == 1}


class Merger:
    def __init__(self, settings: Settings, store: MemoryStore, judge: LLM) -> None:
        self.settings = settings
        self.store = store
        self.judge = judge

    def _candidates(self, start: int, end: int, owner_messages: list[Message]) -> dict[str | None, list[dict]]:
        new = self.store.new_memories(start, end, [message.message_id for message in owner_messages])
        new_ids = {memory.id for memory in new}
        groups = defaultdict(list)
        for batch in _batches(new):
            vectors = self.store.embeddings([memory.id for memory in batch])
            for memory in batch:
                related = self.store.search(
                    vectors[memory.id], limit=RELATED_LIMIT, state=None,
                    older_than_id=memory.id, source_before=start, exclude_ids=new_ids,
                    card_id=memory.scope_card_id, same_scope=True,
                )
                old = [
                    _fact(other) for other, distance in related
                    if 1 - distance >= self.settings.retrieval.min_vector_similarity
                ]
                if old:
                    groups[memory.scope_card_id].append({"new": _fact(memory), "old_candidates": old})
        return groups

    async def plan(self, start: int, end: int, owner_messages: list[Message], now: int) -> MergePlan:
        expire_before = now - self.settings.reflection.conflict_expiry_days * DAY_SECONDS
        resolutions = []
        messages_by_scope = defaultdict(list)
        if owner_messages:
            messages_by_scope[None] = owner_messages
        for message in owner_messages:
            if message.card_id is not None:
                messages_by_scope[message.card_id].append(message)
        try:
            for card_id, messages in messages_by_scope.items():
                pending = await asyncio.to_thread(
                    self.store.pending_conflicts, after=expire_before, card_id=card_id, same_scope=True,
                )
                for batch in _batches(pending):
                    result = await complete_object(self.judge, RESOLVE.replace("{owner}", self.settings.user_name), {
                        "conflicts": [asdict(conflict) for conflict in batch],
                        "messages": [{"ts": message.ts, "text": message.text} for message in messages],
                    })
                    choices = _choices(result, "resolutions", ("id",), "resolution",
                                       {(conflict.id,) for conflict in batch}, RESOLUTIONS)
                    resolutions.extend((key[0], choice) for key, choice in choices.items() if choice != "unresolved")
        except Exception as exc:
            logger.warning("夜间冲突判定失败（%s）", type(exc).__name__)

        relations = []
        try:
            groups = await asyncio.to_thread(self._candidates, start, end, owner_messages)
            for scoped_groups in groups.values():
                for batch in _batches(scoped_groups):
                    result = await complete_object(
                        self.judge, MERGE.replace("{owner}", self.settings.user_name), {"groups": batch},
                    )
                    choices = _choices(result, "relations", ("old_id", "new_id"), "relation", {
                        (old["id"], group["new"]["id"]) for group in batch for old in group["old_candidates"]
                    }, RELATIONS)
                    relations.extend((old, new, choice) for (old, new), choice in choices.items()
                                     if choice != "compatible")
        except Exception as exc:
            logger.warning("夜间事实记忆合并失败（%s）", type(exc).__name__)

        # Conflicting containment decisions should not cause a whole chain to be discarded.
        winners = {
            new if relation == "new_contains_old" else old
            for old, new, relation in relations if relation != "conflict"
        }
        relations = [
            (old, new, relation) for old, new, relation in relations
            if relation == "conflict" or (old if relation == "new_contains_old" else new) not in winners
        ]
        return MergePlan(now, expire_before, relations, resolutions)
