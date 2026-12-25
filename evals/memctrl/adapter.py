"""Synchronous MemCtrl interface around Nearside's asynchronous memory layer."""

import asyncio
import json
import shutil
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from app.config import Settings
from app.core.archive import DailyArchive
from app.core.messages import Message
from app.llm.deepseek import DeepSeek, InvalidModelOutput, LLM
from app.llm.embedding import Embedder
from app.memory.context import MemoryBudget
from app.memory.control import LOCATE, MemoryControl
from app.memory.data_repository import init_data_repository
from app.memory.extract import RELATED_LIMIT, Extractor
from app.memory.retrieve import (
    CANDIDATE_LIMIT, DUPLICATE_SIMILARITY, MMR_RELEVANCE_WEIGHT, MemoryRetriever,
)
from app.memory.store import MemoryStore

ROOT = Path(__file__).resolve().parents[2]
START = datetime(2026, 1, 5, 6, tzinfo=ZoneInfo("Asia/Shanghai"))
CARD_ID = "memctrl"
MODES = ("top10", "budget", "all")
WRITERS = ("baseline", "nearside-control", "nearside-control-nosplit")


async def retry_json(client, request, *args):
    for attempt in range(3):
        try:
            return await request(*args)
        except InvalidModelOutput:
            if attempt == 2:
                raise
            client.usage.add(client.role, client.model, retries=1)


class EvalExtractor(Extractor):
    async def _extract_rows(self, prompt, payload):
        return await retry_json(self.llm, super()._extract_rows, prompt, payload)


class EvalControl(MemoryControl):
    async def decide(self, decider, source, history):
        return await retry_json(decider, super().decide, decider, source, history)

    async def _locate(self, *args):
        return await retry_json(self.locator, super()._locate, *args)


class NoSplitControl(EvalControl):
    locate_prompt = LOCATE + " 命中部分内容就选择整条，不拆分。"

    async def _locate(self, tool, source, history, target, previous_id, offered):
        if previous_id:
            return dict.fromkeys(offered), [], set()
        matches, candidates, message_ids = await super()._locate(tool, source, history, target, previous_id, offered)
        return dict.fromkeys(matches), candidates, message_ids


def message_id(session: int, index: int) -> str:
    return f"s{session}-m{index}"


class Nearside:
    def __init__(
        self, settings: Settings, llm: LLM | None = None, embedder: Embedder | None = None,
        query_embedder: Embedder | None = None, *, mode: str = "top10", writer: str = "baseline",
        decider: DeepSeek | None = None, locator: LLM | None = None,
    ):
        self.settings = settings
        self.llm = llm
        self.embedder = embedder
        self.query_embedder = query_embedder
        self.mode = mode if writer == "baseline" else "all"
        self.writer = writer
        self.decider = decider
        self.locator = locator
        self.name = f"nearside-{mode}" if writer == "baseline" else writer
        self._tmp = None

    def _open(self, checkpoint: Path | None = None) -> None:
        self.close()
        self._tmp = TemporaryDirectory(prefix="memctrl-")
        cfg = self.settings = replace(self.settings, data_dir=Path(self._tmp.name))
        if checkpoint is not None:
            # Ranked retrieval writes decay checkpoints. Never probe the saved database in place.
            (cfg.data_dir / "db").mkdir()
            shutil.copyfile(checkpoint, cfg.data_dir / "db/memory.sqlite")
        self.store = MemoryStore(cfg.data_dir, cfg.embedding)
        self.retriever = MemoryRetriever(cfg, self.store, self.query_embedder)

    def save(self, checkpoint: Path) -> None:
        checkpoint.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.store.path)) as src, closing(sqlite3.connect(checkpoint)) as dest:
            src.backup(dest)

    def restore(self, checkpoint: Path, now: int) -> None:
        self._open(checkpoint)
        self.now = now

    def reset(self) -> dict:
        self._open()
        cfg = self.settings
        self.archive = DailyArchive(cfg.data_dir, cfg.archive_timezone)
        self.extractor = EvalExtractor(
            self.archive, self.store, cfg.owner_id, cfg.extraction, self.llm, self.embedder,
            user_name=cfg.user_name, system_private_texts=cfg.qq_system_texts,
        )
        if self.writer != "baseline":
            # Background removal uses the data repository's reflection lock.
            init_data_repository(cfg.data_dir)
            cls = EvalControl
            if self.writer == "nearside-control-nosplit":
                cls = NoSplitControl
                self.extractor.prompt = "".join(line for line in self.extractor.prompt.splitlines(keepends=True)
                                                if not line.startswith("- 一条只写一件事"))
            self.control = cls(cfg, self.extractor, self.locator)
        self.now = int(START.timestamp())
        return self.snapshot()

    def add_turn(self, text: str, *, session: int, index: int, timestamp: str = "") -> dict:
        when = START + timedelta(hours=4 * (session - 1), minutes=index)
        self.now = int(when.timestamp())
        mid = message_id(session, index)
        source = Message("inner", "qq", "private", self.settings.owner_id, mid, text, self.now, False,
                         card_id=CARD_ID)
        self.archive.append(source)
        event = {"session": session, "index": index, "message_id": mid, "ts": self.now}
        if self.writer != "baseline":
            turns = self.archive.recent_turn_messages(
                self.settings.owner_id, 12, card_id=CARD_ID, excluded_source_ids=self.store.suppressed_source_ids(),
            )
            history = [m for inbound, reply in turns for m in [*inbound, reply]]
            async def apply():
                result = await self.control.decide_and_apply(self.decider, source, history)
                # Each turn owns a short-lived loop. Drain before asyncio.run cancels tasks.
                await self.control.wait_cleanups()
                return result

            with ThreadPoolExecutor(max_workers=1) as worker:
                event.update(worker.submit(asyncio.run, apply()).result())
        self.archive.append(Message(
            "inner", "qq", "private", "assistant", f"{mid}-reply", "Okay.", self.now, True,
            card_id=CARD_ID, reply_to=[mid],
        ))
        return event

    def flush(self) -> dict:
        # The synchronous writer can run inside the evaluation event loop.
        with ThreadPoolExecutor(max_workers=1) as worker:
            pending = self.extractor.run_pending(force=True, now=self.now)
            inserted = worker.submit(asyncio.run, pending).result()
        return {"flushed": True, "inserted": inserted, "ts": self.now}

    def snapshot(self) -> dict:
        with closing(sqlite3.connect(self.store.path)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("""
                SELECT id, text, type, source_msg_ids,
                       CASE WHEN paused AND state IN ('active', 'dormant') THEN 'paused' ELSE state END AS state
                FROM memories ORDER BY id
            """)
            items = [dict(r) | {"source_msg_ids": json.loads(r["source_msg_ids"])} for r in rows]
        visible_ids = [m.id for m in self.store.visible_memories(
            card_id=CARD_ID, min_confidence=self.settings.extraction.min_confidence,
        )]
        return {"memories": items, "count": len(items), "visible_ids": visible_ids,
                "excluded_source_ids": sorted(self.store.suppressed_source_ids())}

    def search(self, query: str, *, top_k: int | None, probe_id: str = "") -> dict:
        # runner.one_probe already runs search in a worker thread.
        now = self.now + 3600
        retrieve = self.retriever.retrieve if self.mode == "all" else self.retriever.retrieve_ranked
        hits = asyncio.run(retrieve(query, card_id=CARD_ID, now=now))
        if getattr(self.query_embedder, "failure", None):
            raise self.query_embedder.failure
        if self.mode == "top10":
            entries = [(m, m.text) for m in hits[:top_k]]
        else:
            budget = MemoryBudget(self.settings.retrieval, self.settings.user_name)
            entries = budget.entries(hits, budget.room())
        return {
            "retrieved": [
                {"id": m.id, "text": text, "type": m.type, "state": m.state,
                 "source_msg_ids": list(m.source_msg_ids)}
                for m, text in entries
            ],
            "provenance": {"ts": now},
        }

    def format_memories(self, search_trace: dict) -> str:
        from evaluation.memory_systems.base import memories_block

        return memories_block([m["text"] for m in search_trace["retrieved"]])

    def config(self) -> dict:
        cfg = self.settings
        return {
            "system": self.name,
            "writer": self.writer,
            "mode": self.mode,
            "dated_diary_max_chars": cfg.reflection.dated_diary_max_chars,
            "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
            "answer_model": cfg.model,
            "thinking": "disabled",
            "embedding": asdict(cfg.embedding),
            "extraction": {**asdict(cfg.extraction), "model": cfg.extraction.model or cfg.judge_model,
                           "related_limit": RELATED_LIMIT},
            "retrieval": {**asdict(cfg.retrieval), "candidate_limit": CANDIDATE_LIMIT,
                          "mmr_relevance_weight": MMR_RELEVANCE_WEIGHT,
                          "duplicate_similarity": DUPLICATE_SIMILARITY},
        }

    def close(self) -> None:
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None
