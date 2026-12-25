import asyncio
import logging
import math
from collections.abc import Callable, Sequence
from contextlib import closing
from time import time

from app.config import Settings
from app.llm.embedding import Embedder, create_embedder
from app.memory.context import MemoryBudget
from app.memory.decay import decay_memory
from app.memory.keywords import content_terms
from app.memory.store import Memory, MemoryStore

logger = logging.getLogger(__name__)
CANDIDATE_LIMIT = 32
MMR_RELEVANCE_WEIGHT = 0.7
DUPLICATE_SIMILARITY = 0.9


def _normalize(scores: dict[int, float]) -> dict[int, float]:
    peak = max(scores.values(), default=0)
    return {memory_id: score / peak for memory_id, score in scores.items()} if peak > 0 else {}


def _similarity(left: set[str], right: set[str], a: Sequence[float], b: Sequence[float]) -> float:
    union = left | right
    lexical = len(left & right) / len(union) if union else 0.0
    semantic = math.fsum(x * y for x, y in zip(a, b))
    return max(lexical, semantic)


def _mmr(
    ranked: list[tuple[Memory, float]], vectors: dict[int, tuple[float, ...]],
) -> list[Memory]:
    terms = {memory.id: content_terms(memory.text) for memory, _ in ranked}
    unit_vectors = {}
    for memory_id, vector in vectors.items():
        norm = math.hypot(*vector)
        if norm:
            unit_vectors[memory_id] = tuple(component / norm for component in vector)

    selected: list[Memory] = []
    similarity: dict[int, float] = dict.fromkeys(terms, 0.0)
    while ranked:
        chosen, _ = max(ranked, key=lambda item: (
            MMR_RELEVANCE_WEIGHT * item[1] - (1 - MMR_RELEVANCE_WEIGHT) * similarity[item[0].id],
            -item[0].id,
        ))
        selected.append(chosen)
        remaining = []
        for memory, score in ranked:
            if memory.id == chosen.id or memory.text == chosen.text:
                continue
            pair_similarity = _similarity(
                terms[memory.id], terms[chosen.id], unit_vectors.get(memory.id, ()), unit_vectors.get(chosen.id, ()),
            )
            similarity[memory.id] = max(similarity[memory.id], pair_similarity)
            if similarity[memory.id] < DUPLICATE_SIMILARITY:
                remaining.append((memory, score))
        ranked = remaining
    return selected


class MemoryRetriever:
    def __init__(self, settings: Settings, store: MemoryStore, embedder: Embedder | None) -> None:
        self.store = store
        self.embedder = embedder
        self.config = settings.retrieval
        self.min_confidence = settings.extraction.min_confidence
        self.user = settings.user_name
        self.diary_budget = settings.reflection.dated_diary_max_chars

    async def command_matches(self, text: str, *, state: str | None, card_id: str | None = None) -> list[Memory]:
        filters = {"limit": CANDIDATE_LIMIT, "state": state, "card_id": card_id, "include_paused": True}
        keyword_hits = []
        try:
            keyword_hits = await asyncio.to_thread(self.store.search_keywords, text, **filters)
        except Exception as exc:
            if self.embedder is None:
                raise
            logger.warning("指令匹配改用向量（%s）", type(exc).__name__)
        vector_hits = []
        if self.embedder is not None:
            try:
                query = await asyncio.wait_for(self.embedder.embed(text), timeout=self.config.query_timeout_seconds)
                hits = await asyncio.to_thread(self.store.search, query, **filters)
                vector_hits = [(memory, 1 - distance) for memory, distance in hits
                               if 1 - distance >= self.config.min_vector_similarity]
            except Exception as exc:
                logger.warning("指令匹配改用关键词（%s）", type(exc).__name__)
        keyword = _normalize({memory.id: score for memory, score in keyword_hits})
        vector = {memory.id: score for memory, score in vector_hits}
        memories = {memory.id: memory for memory, _ in [*keyword_hits, *vector_hits]}
        ranked = sorted(memories, key=lambda key: (-(keyword.get(key, 0) + vector.get(key, 0)), key))
        return [memories[key] for key in ranked[:3]]

    async def retrieve(
        self, text: str, *, card_id: str | None = None, now: int | None = None,
        render: Callable[[str], str] | None = None, has_diary: bool = False,
    ) -> list[Memory]:
        def load_all() -> list[Memory] | None:
            budget = MemoryBudget(self.config, self.user, render)
            with closing(self.store.visible_memories(min_confidence=self.min_confidence, card_id=card_id)) as rows:
                return budget.all_if_fit(rows, self.diary_budget if has_diary else 0)

        memories = await asyncio.to_thread(load_all)
        if memories is not None:
            return memories
        return await self.retrieve_ranked(text, card_id=card_id, now=now)

    async def retrieve_ranked(self, text: str, *, card_id: str | None = None, now: int | None = None) -> list[Memory]:
        if not text.strip():
            return []
        now = int(time()) if now is None else now
        failures = []
        try:
            await asyncio.to_thread(self.store.decay_active, now, self.config)
        except Exception as exc:
            failures.append(f"衰减 {type(exc).__name__}")
        decay_failed = bool(failures)

        filters = {"limit": CANDIDATE_LIMIT, "min_confidence": self.min_confidence, "card_id": card_id}
        keyword_hits = []
        try:
            keyword_hits = await asyncio.to_thread(self.store.search_keywords, text, **filters)
        except Exception as exc:
            failures.append(f"关键词 {type(exc).__name__}")

        vector_hits = []
        if not decay_failed and self.embedder is not None:
            try:
                query = await asyncio.wait_for(self.embedder.embed(text), timeout=self.config.query_timeout_seconds)
                hits = await asyncio.to_thread(self.store.search, query, **filters)
                vector_hits = [(memory, 1 - distance) for memory, distance in hits
                               if 1 - distance >= self.config.min_vector_similarity]
            except Exception as exc:
                failures.append(f"向量 {type(exc).__name__}")

        strength = {memory.id: decay_memory(memory, now, self.config).strength
                    for memory, _ in [*keyword_hits, *vector_hits]}
        keyword = _normalize({memory.id: score for memory, score in keyword_hits
                              if strength[memory.id] >= self.config.dormant_threshold})
        vector = _normalize({memory.id: score for memory, score in vector_hits
                             if strength[memory.id] >= self.config.dormant_threshold})
        vectors = {}
        if vector:
            try:
                vectors = await asyncio.to_thread(self.store.embeddings, sorted(keyword.keys() | vector.keys()))
            except Exception as exc:
                failures.append(f"向量去重 {type(exc).__name__}")
                vector = {}
        memories = {memory.id: memory for memory, _ in [*keyword_hits, *vector_hits]}
        ranked = []
        for memory_id in keyword.keys() | vector.keys():
            memory = memories[memory_id]
            k, v = keyword.get(memory_id, 0), vector.get(memory_id, 0)
            relevance = 0.45 * k + 0.45 * v + 0.1 * (k > 0 and v > 0) if keyword and vector else k + v
            score = 0.5 * relevance + 0.25 * memory.importance + 0.25 * min(1, strength[memory_id])
            ranked.append((memory, score))

        if failures:
            logger.warning("记忆检索降级（%s）", "、".join(failures))
        return _mmr(ranked, vectors)

    async def reinforce(
        self, snippets: Sequence[tuple[int, str]], reply: str, *, names: Sequence[str] = (), now: int | None = None,
    ) -> None:
        if not snippets:
            return
        try:
            name_terms = set().union(*(content_terms(name) for name in names))
            reply_terms = content_terms(reply) - name_terms
            used = []
            for memory_id, text in snippets:
                terms = content_terms(text) - name_terms
                overlap = len(terms & reply_terms)
                if overlap >= 2 or (overlap == 1 and overlap / len(terms) >= 0.25):
                    used.append(memory_id)
            await asyncio.to_thread(self.store.reinforce, used, int(time()) if now is None else now, self.config)
        except Exception as exc:
            logger.warning("记忆强化失败（%s）", type(exc).__name__)


def create_retriever(settings: Settings, *, fake: bool) -> MemoryRetriever | None:
    try:
        store = MemoryStore(settings.data_dir, settings.embedding, initialize=False, allow_embedding_mismatch=True)
    except Exception as exc:
        logger.warning("记忆检索未启用，无法打开记忆库（%s）", type(exc).__name__)
        return None
    embedder = None
    if not fake:
        if not store.embedding_matches:
            logger.warning("记忆检索仅使用关键词，嵌入模型或维度与记忆库不一致")
        else:
            try:
                embedder = create_embedder(settings, timeout_seconds=settings.retrieval.query_timeout_seconds)
            except Exception as exc:
                logger.warning("记忆检索仅使用关键词，嵌入客户端不可用（%s）", type(exc).__name__)
    return MemoryRetriever(settings, store, embedder)
