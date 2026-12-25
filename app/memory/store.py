import json
import math
import sqlite3
import struct
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Collection, Generator, Sequence

import sqlite_vec

from app.config import DEFAULT_DECAY_DAYS, EmbeddingSettings, RetrievalSettings
from app.memory.decay import RECALL_COOLDOWN_SECONDS, RECALL_GAIN, decay_memory
from app.memory.keywords import keyword_tokens

MEMORY_TYPES = tuple(DEFAULT_DECAY_DAYS)
SCHEMA_VERSION = 6
CHAR_MACRO = "{{char}}"

SCHEMA = """
CREATE TABLE IF NOT EXISTS embedding_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    model TEXT NOT NULL,
    dimensions INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS extraction_progress (
    archive_file TEXT PRIMARY KEY,
    byte_offset INTEGER NOT NULL CHECK (byte_offset > 0)
);
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL CHECK (length(trim(text)) > 0),
    type TEXT NOT NULL CHECK (type IN (
        'fact', 'preference', 'value', 'opinion', 'emotion', 'update',
        'event', 'plan', 'relationship', 'quote'
    )),
    scene TEXT,
    importance REAL NOT NULL CHECK (importance BETWEEN 0 AND 1),
    strength REAL NOT NULL CHECK (strength >= 0),
    last_recalled_at INTEGER,
    recall_count INTEGER NOT NULL CHECK (recall_count >= 0),
    confidence REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    state TEXT NOT NULL CHECK (state IN ('active', 'dormant', 'superseded', 'tombstone', 'trash')),
    valid_from INTEGER NOT NULL,
    invalid_at INTEGER CHECK (invalid_at >= valid_from),
    linked_ids TEXT NOT NULL,
    source_msg_ids TEXT NOT NULL,
    is_canary INTEGER NOT NULL CHECK (is_canary IN (0, 1)),
    embedding BLOB NOT NULL,
    decayed_at INTEGER,
    source_at INTEGER,
    scope_card_id TEXT
);
CREATE INDEX IF NOT EXISTS memories_state_type ON memories(state, type);
CREATE VIRTUAL TABLE IF NOT EXISTS memory_keywords USING fts5(text);
CREATE TABLE IF NOT EXISTS memory_conflicts (
    id INTEGER PRIMARY KEY,
    old_id INTEGER NOT NULL,
    new_id INTEGER NOT NULL,
    opened_at INTEGER NOT NULL,
    closed_at INTEGER,
    resolution TEXT CHECK (resolution IN ('confirmed_new', 'confirmed_old', 'expired')),
    UNIQUE (old_id, new_id)
);
CREATE TABLE IF NOT EXISTS memory_merges (
    old_id INTEGER PRIMARY KEY,
    kept_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS reflection_runs (
    day TEXT PRIMARY KEY,
    pending_merge TEXT
);
CREATE TABLE IF NOT EXISTS suppressed_archive_sources (
    message_id TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS memory_splits (
    child_id INTEGER PRIMARY KEY,
    parent_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_operations (
    message_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    result TEXT NOT NULL,
    memory_ids TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS open_threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    quote TEXT NOT NULL,
    UNIQUE(card_id, source_id)
);
CREATE TABLE IF NOT EXISTS profile_publication (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    digest TEXT NOT NULL,
    sources TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_cleanups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id INTEGER NOT NULL UNIQUE,
    text TEXT NOT NULL,
    days TEXT NOT NULL
);
"""

MEMORY_FIELDS = """
    id, text, type, scene, importance, strength, last_recalled_at, recall_count,
    confidence, state, valid_from, invalid_at, linked_ids, source_msg_ids, is_canary, decayed_at, source_at, scope_card_id,
    paused
"""


@dataclass(frozen=True)
class Memory:
    text: str
    type: str
    valid_from: int
    source_msg_ids: tuple[str, ...] = ()
    linked_ids: tuple[int, ...] = ()
    scene: str | None = None
    importance: float = 0.5
    strength: float = 1.0
    last_recalled_at: int | None = None
    recall_count: int = 0
    confidence: float = 1.0
    state: str = "active"
    invalid_at: int | None = None
    is_canary: bool = False
    id: int | None = None
    decayed_at: int | None = None
    source_at: int | None = None
    scope_card_id: str | None = None
    paused: bool = False


@dataclass(frozen=True)
class MemoryConflict:
    id: int
    old_id: int
    new_id: int
    opened_at: int
    old_text: str
    new_text: str


@dataclass(frozen=True)
class MergePlan:
    now: int
    expire_before: int
    relations: Sequence[tuple[int, int, str]] = ()
    resolutions: Sequence[tuple[int, str]] = ()


@dataclass(frozen=True)
class MemoryCleanup:
    id: int
    text: str
    days: tuple[str, ...]
    scope_card_id: str | None


def _memory_from_row(values: dict) -> Memory:
    values["linked_ids"] = tuple(json.loads(values["linked_ids"]))
    values["source_msg_ids"] = tuple(json.loads(values["source_msg_ids"]))
    values["is_canary"] = bool(values["is_canary"])
    values["paused"] = bool(values["paused"])
    return Memory(**values)


def memory_cleanup_state(db: sqlite3.Connection) -> tuple[int, bool]:
    # AUTOINCREMENT records even a cleanup that made no Git change or whose trash entry was purged.
    generation, pending = db.execute("""
        SELECT COALESCE(
            (SELECT seq FROM sqlite_sequence WHERE name = 'memory_cleanups'),
            CASE WHEN EXISTS (SELECT 1 FROM suppressed_archive_sources)
                 OR EXISTS (SELECT 1 FROM memories WHERE state IN ('tombstone', 'trash'))
                 THEN -1 ELSE 0 END
        ), EXISTS (SELECT 1 FROM memory_cleanups)
    """).fetchone()
    return generation, bool(pending)


class MemoryStore:
    def __init__(
        self, data_dir: Path, embedding: EmbeddingSettings, *,
        initialize: bool = True, allow_embedding_mismatch: bool = False,
    ) -> None:
        if type(embedding.dimensions) is not int or embedding.dimensions < 1:
            raise ValueError("embedding.dimensions 必须为正整数")
        self.path = data_dir / "db" / "memory.sqlite"
        self.dimensions = embedding.dimensions
        if initialize:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        elif not self.path.is_file():
            raise ValueError("记忆库未初始化，请先运行 memory-init")
        with closing(self._connect()) as db, db:
            if not initialize:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                if not {"embedding_config", "memories"} <= tables or not db.execute(
                    "SELECT 1 FROM embedding_config WHERE id = 1",
                ).fetchone():
                    raise ValueError("记忆库未初始化，请先运行 memory-init")
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
            db.execute(
                "INSERT OR IGNORE INTO embedding_config VALUES (1, ?, ?)",
                (embedding.model, self.dimensions),
            )
            configured = db.execute("SELECT model, dimensions FROM embedding_config").fetchone()
            self.embedding_matches = tuple(configured) == (embedding.model, self.dimensions)
            if not self.embedding_matches and not allow_embedding_mismatch:
                raise ValueError("嵌入模型或维度与已有记忆库不一致")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version < SCHEMA_VERSION:
                self._migrate(db, version)

    def _migrate(self, db: sqlite3.Connection, version: int) -> None:
        columns = {row["name"] for row in db.execute("PRAGMA table_info(memories)")}
        if "paused" not in columns:
            db.execute("ALTER TABLE memories ADD COLUMN paused INTEGER NOT NULL DEFAULT 0")
        if "pause_days" not in columns:
            db.execute("ALTER TABLE memories ADD COLUMN pause_days TEXT")
        if "decayed_at" not in columns:
            db.execute("ALTER TABLE memories ADD COLUMN decayed_at INTEGER")
        if version < 1:
            db.execute("DELETE FROM memory_keywords")
            db.executemany(
                "INSERT INTO memory_keywords(rowid, text) VALUES (?, ?)",
                ((row["id"], " ".join(keyword_tokens(row["text"]))) for row in db.execute("SELECT id, text FROM memories")),
            )
        if "source_at" not in columns:
            db.execute("ALTER TABLE memories ADD COLUMN source_at INTEGER")
        db.execute("CREATE INDEX IF NOT EXISTS memories_source_at ON memories(source_at)")
        if "trash_at" not in columns:
            db.execute("ALTER TABLE memories ADD COLUMN trash_at INTEGER")
            db.execute("UPDATE memories SET trash_at = unixepoch() WHERE state = 'trash'")
        conflict_columns = {row["name"] for row in db.execute("PRAGMA table_info(memory_conflicts)")}
        if "corrected_by" not in conflict_columns:
            db.execute("ALTER TABLE memory_conflicts ADD COLUMN corrected_by INTEGER")
        if version < 4:
            db.execute("""
                INSERT OR IGNORE INTO suppressed_archive_sources
                SELECT source.value FROM memories, json_each(source_msg_ids) AS source
                WHERE state IN ('tombstone', 'trash') AND source.type = 'text' AND source.value <> ''
            """)
        if "scope_card_id" not in columns:
            db.execute("ALTER TABLE memories ADD COLUMN scope_card_id TEXT")
        db.execute("CREATE INDEX IF NOT EXISTS memories_scope_card_id ON memories(scope_card_id)")
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def migrate_scopes(self, card_id: str) -> tuple[int, int]:
        with closing(self._connect()) as db, db:
            db.execute("""
                UPDATE memories SET scope_card_id = ?
                WHERE scope_card_id IS NULL AND (type = 'relationship' OR instr(text, ?) > 0)
            """, (card_id, CHAR_MACRO))
            public, scoped = db.execute("""
                SELECT COUNT(*) FILTER (WHERE scope_card_id IS NULL),
                       COUNT(*) FILTER (WHERE scope_card_id = ?)
                FROM memories
            """, (card_id,)).fetchone()
        return public, scoped

    def _connect(self, *, timeout: float = 5) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=timeout)
        db.row_factory = sqlite3.Row
        return db

    def _vector(self, values: Sequence[float]) -> bytes:
        if not self.embedding_matches:
            raise ValueError("嵌入模型或维度与已有记忆库不一致")
        if len(values) != self.dimensions:
            raise ValueError(f"向量必须为 {self.dimensions} 维")
        try:
            vector = struct.pack(f"{self.dimensions}f", *values)
        except (OverflowError, struct.error):
            raise ValueError("向量必须由有限的 float32 数值组成") from None
        stored = struct.unpack(f"{self.dimensions}f", vector)
        if not all(math.isfinite(value) for value in stored) or not any(stored):
            raise ValueError("向量必须是非零有限向量")
        return vector

    def insert(
        self, memory: Memory, embedding: Sequence[float], *, db: sqlite3.Connection | None = None,
    ) -> int:
        if db is None:
            with closing(self._connect()) as connection, connection:
                return self.insert(memory, embedding, db=connection)
        values = asdict(memory)
        values["linked_ids"] = json.dumps(memory.linked_ids)
        values["source_msg_ids"] = json.dumps(memory.source_msg_ids, ensure_ascii=False)
        values["embedding"] = self._vector(embedding)
        row = db.execute(
            """
            INSERT INTO memories (
                text, type, scene, importance, strength, last_recalled_at, recall_count,
                confidence, state, valid_from, invalid_at, linked_ids, source_msg_ids,
                is_canary, embedding, decayed_at, source_at, scope_card_id, paused
            ) VALUES (
                :text, :type, :scene, :importance, :strength, :last_recalled_at,
                :recall_count, :confidence, :state, :valid_from, :invalid_at, :linked_ids,
                :source_msg_ids, :is_canary, :embedding, :decayed_at, :source_at, :scope_card_id, :paused
            ) RETURNING id
            """,
            values,
        ).fetchone()
        memory_id = row["id"]
        db.execute(
            "INSERT INTO memory_keywords(rowid, text) VALUES (?, ?)",
            (memory_id, " ".join(keyword_tokens(memory.text))),
        )
        return memory_id

    def extraction_offsets(self) -> dict[str, int]:
        with closing(self._connect()) as db:
            return self._extraction_offsets(db)

    def _extraction_offsets(self, db: sqlite3.Connection) -> dict[str, int]:
        return dict(db.execute("SELECT archive_file, byte_offset FROM extraction_progress").fetchall())

    @contextmanager
    def extraction_transaction(self, expected: dict[str, int], updated: dict[str, int]):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self._extraction_offsets(db) != expected:
                raise RuntimeError("抽取进度已由另一个任务更新")
            yield db
            db.executemany(
                "INSERT OR REPLACE INTO extraction_progress VALUES (?, ?)",
                ((name, offset) for name, offset in updated.items() if offset != expected.get(name)),
            )

    def get(self, memory_id: int) -> Memory | None:
        with closing(self._connect()) as db:
            row = db.execute(f"SELECT {MEMORY_FIELDS} FROM memories WHERE id = ?", (memory_id,)).fetchone()
        return _memory_from_row(dict(row)) if row is not None else None

    def control_candidates(self, card_id: str | None, *, paused: bool | None) -> list[Memory]:
        with closing(self._connect()) as db:
            rows = db.execute(f"""
                SELECT {MEMORY_FIELDS} FROM memories
                WHERE state IN ('active', 'dormant') AND is_canary = 0
                  AND (scope_card_id IS NULL OR scope_card_id = ?)
                  AND (? IS NULL OR paused = ?) ORDER BY id
            """, (card_id, paused, paused))
            return [_memory_from_row(dict(row)) for row in rows]

    def visible_memories(self, *, min_confidence: float, card_id: str | None) -> Generator[Memory, None, None]:
        with closing(self._connect()) as db:
            rows = db.execute(
                f"""
                SELECT {MEMORY_FIELDS} FROM memories
                WHERE state IN ('active', 'dormant') AND paused = 0 AND is_canary = 0 AND confidence >= ?
                  AND (scope_card_id IS NULL OR scope_card_id = ?)
                ORDER BY id
                """,
                (min_confidence, card_id),
            )
            for row in rows:
                yield _memory_from_row(dict(row))

    def important_memories(
        self, now: int, *, min_confidence: float, limit: int, card_id: str | None = None,
    ) -> list[Memory]:
        with closing(self._connect()) as db:
            rows = db.execute(
                f"""
                SELECT {MEMORY_FIELDS} FROM memories
                WHERE state = 'active' AND paused = 0 AND is_canary = 0 AND confidence >= ?
                  AND valid_from <= ? AND invalid_at IS NULL
                  AND (scope_card_id IS NULL OR scope_card_id = ?)
                ORDER BY importance DESC, confidence DESC, id LIMIT ?
                """,
                (min_confidence, now, card_id, limit),
            ).fetchall()
        return [_memory_from_row(dict(row)) for row in rows]

    def open_threads(self, card_id: str) -> dict[int, str]:
        with closing(self._connect()) as db:
            hidden = self.suppressed_source_ids(db=db)
            return {row["id"]: row["quote"] for row in db.execute(
                "SELECT id, quote, source_id FROM open_threads WHERE card_id = ? ORDER BY id", (card_id,),
            ) if row["source_id"] not in hidden}

    def keep_thread(self, card_id: str, source_id: str, quote: str) -> None:
        # A typing decision must not stall the event loop behind a long nightly write.
        with closing(self._connect(timeout=.025)) as db, db:
            db.execute("""
                INSERT OR IGNORE INTO open_threads(card_id, source_id, quote)
                SELECT ?, ?, ? WHERE NOT EXISTS (
                    SELECT 1 FROM suppressed_archive_sources WHERE message_id = ?
                ) AND NOT EXISTS (
                    SELECT 1 FROM open_threads WHERE card_id = ? AND quote = ?
                )
            """, (card_id, source_id, quote, source_id, card_id, quote))
            db.execute("""
                DELETE FROM open_threads WHERE id IN (
                    SELECT id FROM open_threads WHERE card_id = ? ORDER BY id DESC LIMIT -1 OFFSET 4
                )
            """, (card_id,))

    def close_thread(self, card_id: str, thread_id: int) -> bool:
        with closing(self._connect(timeout=.025)) as db, db:
            return bool(db.execute(
                "DELETE FROM open_threads WHERE card_id = ? AND id = ?", (card_id, thread_id),
            ).rowcount)

    def remove_memory(
        self, memory_id: int, state: str, now: int, days: Sequence[str], *, db: sqlite3.Connection | None = None,
    ) -> int | None:
        if db is None:
            with closing(self._connect()) as connection, connection:
                return self.remove_memory(memory_id, state, now, days, db=connection)
        row = db.execute(
            """
            UPDATE memories SET state = ?, paused = 0, pause_days = NULL, trash_at = CASE WHEN ? = 'trash' THEN ? END
            WHERE id = ? AND state IN ('active', 'dormant') AND is_canary = 0
            RETURNING text, source_msg_ids
            """,
            (state, state, now, memory_id),
        ).fetchone()
        if row is None:
            return None
        db.executemany(
            "INSERT OR IGNORE INTO suppressed_archive_sources VALUES (?)",
            ((source_id,) for source_id in json.loads(row["source_msg_ids"]) if source_id),
        )
        db.execute("DELETE FROM open_threads WHERE source_id IN (SELECT value FROM json_each(?))",
                   (row["source_msg_ids"],))
        return db.execute(
            """
            INSERT INTO memory_cleanups(memory_id, text, days) VALUES (?, ?, ?)
            ON CONFLICT(memory_id) DO UPDATE SET days = excluded.days RETURNING id
            """,
            (memory_id, row["text"], json.dumps(days)),
        ).fetchone()["id"]

    def suppressed_source_ids(
        self, *, db: sqlite3.Connection | None = None, include_paused: bool = True,
    ) -> set[str]:
        if db is None:
            with closing(self._connect()) as connection:
                return self.suppressed_source_ids(db=connection, include_paused=include_paused)
        return {row[0] for row in db.execute("""
            SELECT message_id FROM suppressed_archive_sources
            UNION SELECT value FROM memories, json_each(source_msg_ids)
                WHERE ? AND paused = 1 AND state IN ('active', 'dormant')
            UNION SELECT message_id FROM memory_operations
                WHERE tool IN ('forget', 'pause') AND result = 'ok'
        """, (include_paused,))}

    def tombstone_sources(self) -> set[str]:
        # Permanent /忘掉 retains the conservative same-source rule for manual recall.
        with closing(self._connect()) as db:
            return {row[0] for row in db.execute("""
                SELECT value FROM memories, json_each(source_msg_ids) WHERE state = 'tombstone'
            """)}

    def restore_memory(self, memory_id: int, now: int) -> bool:
        with closing(self._connect()) as db, db:
            return bool(db.execute(
                """
                UPDATE memories SET state = 'active', trash_at = NULL, strength = 1,
                    decayed_at = MAX(valid_from, ?)
                WHERE id = ? AND state = 'trash' AND is_canary = 0
                """,
                (now, memory_id),
            ).rowcount)

    def correct_memory(self, old_id: int, replacement: Memory, vector: Sequence[float], now: int) -> bool:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("""
                SELECT scope_card_id, source_msg_ids FROM memories
                WHERE id = ? AND state = 'active' AND is_canary = 0
            """, (old_id,)).fetchone()
            if old is None:
                return False
            if old["scope_card_id"] is not None:
                replacement = replace(replacement, scope_card_id=old["scope_card_id"])
            new_id = self.insert(replacement, vector, db=db)
            self._supersede(db, old_id, now)
            db.execute("DELETE FROM open_threads WHERE source_id IN (SELECT value FROM json_each(?))",
                       (old["source_msg_ids"],))
            db.execute(
                """
                UPDATE memory_conflicts SET closed_at = ?, corrected_by = ?
                WHERE closed_at IS NULL AND (old_id = ? OR new_id = ?)
                """,
                (now, new_id, old_id, old_id),
            )
            return True

    def pending_cleanups(self, cleanup_id: int | None = None) -> list[MemoryCleanup]:
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT task.id, task.text, task.days, memory.scope_card_id FROM memory_cleanups AS task
                LEFT JOIN memories AS memory ON memory.id = task.memory_id
                WHERE (? IS NULL OR task.id = ?) ORDER BY task.id
                """,
                (cleanup_id, cleanup_id),
            ).fetchall()
        return [MemoryCleanup(row["id"], row["text"], tuple(json.loads(row["days"])), row["scope_card_id"]) for row in rows]

    def pending_cleanup_days(self) -> set[str]:
        with closing(self._connect()) as db:
            return {row[0] for row in db.execute("SELECT DISTINCT value FROM memory_cleanups, json_each(days)")}

    def paused_days(self, card_id: str | None) -> set[str]:
        with closing(self._connect()) as db:
            return {row[0] for row in db.execute("""
                SELECT DISTINCT value FROM memories, json_each(pause_days)
                WHERE paused AND state IN ('active', 'dormant') AND (scope_card_id IS NULL OR scope_card_id = ?)
            """, (card_id,))}

    def cleanup_state(self) -> tuple[int, bool]:
        with closing(self._connect()) as db:
            return memory_cleanup_state(db)

    @contextmanager
    def guard_profile(self, expected: tuple[int, bool] | None = None):
        """Serialize publication and retraction against each other and memory edits."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if expected is not None and memory_cleanup_state(db) != expected:
                raise ValueError("画像发布前有新的记忆清理任务")
            yield db

    @staticmethod
    def publication_sources(db: sqlite3.Connection, digest: str) -> list[list[int]] | None:
        row = db.execute("SELECT sources FROM profile_publication WHERE digest = ?", (digest,)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def record_publication(db: sqlite3.Connection, digest: str, sources: list[list[int]]) -> None:
        db.execute("INSERT OR REPLACE INTO profile_publication VALUES (1, ?, ?)", (digest, json.dumps(sources)))

    @staticmethod
    def invalid_profile_sources(db: sqlite3.Connection, sources: list[list[int]]) -> set[int]:
        # A merged source stands as long as the fuller memory that replaced it does.
        ids = {key for group in sources for key in group}
        valid = db.execute("""
            WITH RECURSIVE support(source_id, memory_id) AS (
                SELECT value, value FROM json_each(?)
                UNION ALL
                SELECT source_id, kept_id FROM support JOIN memory_merges ON old_id = memory_id
            )
            SELECT source_id FROM support JOIN memories ON id = memory_id
            WHERE state IN ('active', 'dormant') AND scope_card_id IS NULL AND paused = 0 AND is_canary = 0
        """, (json.dumps(list(ids)),))
        return ids.difference(row[0] for row in valid)

    def finish_cleanup(self, cleanup_id: int) -> None:
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM memory_cleanups WHERE id = ?", (cleanup_id,))

    def purge_trash(self, before: int) -> int:
        with closing(self._connect()) as db, db:
            # A scoped cleanup still needs the memory's card ID to select card files.
            ids = [row[0] for row in db.execute(
                """
                DELETE FROM memories WHERE state = 'trash' AND trash_at < ?
                  AND (scope_card_id IS NULL OR id NOT IN (SELECT memory_id FROM memory_cleanups)) RETURNING id
                """, (before,),
            )]
            count = len(ids)
            if ids:
                parents = db.execute("""
                    WITH RECURSIVE ancestors(id) AS (
                        SELECT value FROM json_each(?)
                        UNION SELECT parent_id FROM memory_splits JOIN ancestors ON child_id = id
                    )
                    DELETE FROM memories WHERE state = 'superseded' AND id IN ancestors RETURNING id
                """, (json.dumps(ids),))
                ids.extend(row[0] for row in parents)
                selection = "SELECT value FROM json_each(?)"
                values = json.dumps(ids)
                db.execute(
                    f"DELETE FROM memory_splits WHERE child_id IN ({selection}) OR parent_id IN ({selection})",
                    (values, values),
                )
                db.execute(f"DELETE FROM memory_keywords WHERE rowid IN ({selection})", (values,))
                db.execute(
                    f"DELETE FROM memory_conflicts WHERE old_id IN ({selection}) OR new_id IN ({selection})",
                    (values, values),
                )
            return count

    def dormant_between(self, since: int, until: int, *, limit: int, card_id: str | None = None) -> list[Memory]:
        with closing(self._connect()) as db:
            rows = db.execute(
                f"""
                SELECT {MEMORY_FIELDS} FROM memories
                WHERE state = 'dormant' AND paused = 0 AND is_canary = 0 AND valid_from >= ? AND valid_from < ?
                  AND (scope_card_id IS NULL OR scope_card_id = ?)
                ORDER BY importance DESC, confidence DESC, id LIMIT ?
                """,
                (since, until, card_id, limit),
            ).fetchall()
        return [_memory_from_row(dict(row)) for row in rows]

    def new_memories(self, since: int, until: int, legacy_source_ids: Sequence[str]) -> list[Memory]:
        with closing(self._connect()) as db:
            rows = db.execute(
                f"""
                SELECT {MEMORY_FIELDS} FROM memories
                WHERE state IN ('active', 'dormant') AND is_canary = 0 AND paused = 0
                  AND (source_at >= ? AND source_at < ? OR source_at IS NULL AND id IN (
                      SELECT memory.id FROM memories AS memory
                      JOIN json_each(memory.source_msg_ids) AS source
                      WHERE memory.source_at IS NULL AND source.value IN (SELECT value FROM json_each(?))
                  ))
                ORDER BY id
                """,
                (since, until, json.dumps(legacy_source_ids)),
            ).fetchall()
        return [_memory_from_row(dict(row)) for row in rows]

    def pending_conflicts(
        self, *, after: int, limit: int = -1, card_id: str | None = None, same_scope: bool = False,
    ) -> list[MemoryConflict]:
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT c.id, c.old_id, c.new_id, c.opened_at, old.text AS old_text, new.text AS new_text
                FROM memory_conflicts AS c
                JOIN memories AS old ON old.id = c.old_id
                JOIN memories AS new ON new.id = c.new_id
                WHERE c.closed_at IS NULL AND c.opened_at >= :after
                  AND old.paused = 0 AND new.paused = 0
                  AND old.is_canary = 0 AND old.state IN ('active', 'dormant')
                  AND new.is_canary = 0 AND new.state IN ('active', 'dormant')
                  AND old.scope_card_id IS new.scope_card_id
                  AND (old.scope_card_id IS :card_id OR (:same_scope = 0 AND old.scope_card_id IS NULL))
                ORDER BY c.id LIMIT :limit
                """,
                {"after": after, "limit": limit, "card_id": card_id, "same_scope": same_scope},
            ).fetchall()
        return [MemoryConflict(**dict(row)) for row in rows]

    def reflection_run(self, day: str) -> tuple[bool, MergePlan | None]:
        with closing(self._connect()) as db:
            row = db.execute("SELECT pending_merge FROM reflection_runs WHERE day = ?", (day,)).fetchone()
        return row is not None, MergePlan(**json.loads(row[0])) if row and row[0] is not None else None

    def prepare_reflection(self, day: str, plan: MergePlan) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO reflection_runs (day, pending_merge) VALUES (?, ?)",
                (day, json.dumps(asdict(plan))),
            )

    def discard_prepared_reflection(self, day: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM reflection_runs WHERE day = ? AND pending_merge IS NOT NULL", (day,))

    @staticmethod
    def _supersede(db: sqlite3.Connection, memory_id: int, now: int) -> None:
        db.execute(
            "UPDATE memories SET state = 'superseded', invalid_at = MAX(valid_from, ?) WHERE id = ?",
            (now, memory_id),
        )

    @staticmethod
    def _valid_pair(db: sqlite3.Connection, old_id: int, new_id: int) -> bool:
        return db.execute(
            """
            SELECT 1 FROM memories AS old JOIN memories AS new ON old.scope_card_id IS new.scope_card_id
            WHERE old.id = ? AND new.id = ? AND old.id <> new.id
              AND old.state IN ('active', 'dormant') AND new.state IN ('active', 'dormant')
              AND old.paused = 0 AND new.paused = 0 AND old.is_canary = 0 AND new.is_canary = 0
            """,
            (old_id, new_id),
        ).fetchone() is not None

    def _apply_reflection_merge(self, db: sqlite3.Connection, plan: MergePlan) -> None:
        db.execute(
            """
            UPDATE memory_conflicts SET closed_at = ?, resolution = 'expired'
            WHERE closed_at IS NULL AND opened_at < ?
            """,
            (plan.now, plan.expire_before),
        )
        for conflict_id, resolution in plan.resolutions:
            row = db.execute(
                "SELECT old_id, new_id FROM memory_conflicts WHERE id = ? AND closed_at IS NULL", (conflict_id,),
            ).fetchone()
            if row and self._valid_pair(db, row["old_id"], row["new_id"]):
                db.execute(
                    "UPDATE memory_conflicts SET closed_at = ?, resolution = ? WHERE id = ?",
                    (plan.now, resolution, conflict_id),
                )
                invalid = row["old_id"] if resolution == "confirmed_new" else row["new_id"]
                self._supersede(db, invalid, plan.now)
        for old_id, new_id, relation in plan.relations:
            if relation == "conflict" and self._valid_pair(db, old_id, new_id):
                db.execute(
                    "INSERT OR IGNORE INTO memory_conflicts(old_id, new_id, opened_at) VALUES (?, ?, ?)",
                    (old_id, new_id, plan.now),
                )
        protected = {
            memory_id
            for row in db.execute("""
                SELECT old_id, new_id FROM memory_conflicts
                JOIN memories AS old ON old.id = old_id JOIN memories AS new ON new.id = new_id
                WHERE closed_at IS NULL AND old.scope_card_id IS new.scope_card_id
            """)
            for memory_id in row
        }
        for old_id, new_id, relation in plan.relations:
            if relation not in ("new_contains_old", "old_contains_new"):
                continue
            invalid, kept = (old_id, new_id) if relation == "new_contains_old" else (new_id, old_id)
            if invalid not in protected and self._valid_pair(db, old_id, new_id):
                self._supersede(db, invalid, plan.now)
                db.execute("INSERT INTO memory_merges VALUES (?, ?)", (invalid, kept))

    def profile_memories(self, min_confidence: float, plan: MergePlan | None = None) -> list[Memory]:
        with closing(self._connect()) as db:
            if plan is not None:
                # Use the same merge rules as finish_reflection. Closing rolls back this preview.
                db.execute("BEGIN IMMEDIATE")
                self._apply_reflection_merge(db, plan)
            rows = db.execute(
                f"""SELECT {MEMORY_FIELDS} FROM memories
                    WHERE scope_card_id IS NULL AND paused = 0 AND state = 'active' AND confidence >= ?
                    ORDER BY importance DESC, id""",
                (min_confidence,),
            ).fetchall()
        return [_memory_from_row(dict(row)) for row in rows]

    def profile_gate_memories(self) -> list[tuple[int, str, str | None, str, bool]]:
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT id, text, scene, state, is_canary FROM memories
                WHERE scope_card_id IS NULL AND (is_canary = 1 OR state = 'tombstone')
                """,
            )
            return [(row["id"], row["text"], row["scene"], row["state"], bool(row["is_canary"])) for row in rows]

    def finish_reflection(self, day: str, plan: MergePlan) -> None:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM reflection_runs WHERE day = ? AND pending_merge IS NULL", (day,),
            ).fetchone():
                return
            self._apply_reflection_merge(db, plan)
            db.execute("INSERT OR REPLACE INTO reflection_runs (day, pending_merge) VALUES (?, NULL)", (day,))

    def search_keywords(
        self, text: str, *, limit: int = 10, min_confidence: float = 0.0, state: str | None = "active",
        card_id: str | None = None, include_paused: bool = False,
    ) -> list[tuple[Memory, float]]:
        tokens = keyword_tokens(text)
        # Prefer whole terms and bigrams when the query also contains common single characters.
        terms = dict.fromkeys([token for token in tokens if len(token) > 1] or tokens)
        if not terms or limit <= 0:
            return []
        query = " OR ".join(f'"{term}"' for term in terms)
        with closing(self._connect()) as db:
            rows = db.execute(
                f"""
                SELECT {MEMORY_FIELDS}, rank_score
                FROM memories JOIN (
                    SELECT rowid AS memory_id, bm25(memory_keywords) AS rank_score
                    FROM memory_keywords WHERE memory_keywords MATCH :query
                ) ON id = memory_id
                WHERE (state = :state OR :state IS NULL AND state IN ('active', 'dormant'))
                  AND (paused = 0 OR :include_paused) AND is_canary = 0 AND confidence >= :min_confidence
                  AND (scope_card_id IS NULL OR scope_card_id = :card_id)
                ORDER BY rank_score, id
                LIMIT :limit
                """,
                {"query": query, "state": state, "include_paused": include_paused,
                 "min_confidence": min_confidence, "limit": limit, "card_id": card_id},
            ).fetchall()
        results = []
        for row in rows:
            values = dict(row)
            score = -values.pop("rank_score")
            results.append((_memory_from_row(values), score))
        return results

    def embeddings(self, ids: Sequence[int]) -> dict[int, tuple[float, ...]]:
        if not ids:
            return {}
        placeholders = ", ".join("?" for _ in ids)
        with closing(self._connect()) as db:
            return {
                row["id"]: struct.unpack(f"{self.dimensions}f", row["embedding"])
                for row in db.execute(f"SELECT id, embedding FROM memories WHERE id IN ({placeholders})", ids)
            }

    def decay_active(self, now: int, config: RetrievalSettings) -> None:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                f"SELECT {MEMORY_FIELDS} FROM memories WHERE state = 'active' AND paused = 0 AND is_canary = 0",
            ).fetchall()
            updates = []
            for row in rows:
                memory = _memory_from_row(dict(row))
                decay = decay_memory(memory, now, config)
                if decay.strength < config.dormant_threshold:
                    updates.append((decay.strength, decay.recall_count, now, "dormant", memory.id))
                elif decay.checkpoint_at is not None:
                    updates.append((decay.checkpoint_strength, decay.recall_count, decay.checkpoint_at,
                                    "active", memory.id))
            db.executemany(
                "UPDATE memories SET strength = ?, recall_count = ?, decayed_at = ?, state = ? WHERE id = ?",
                updates,
            )

    def reinforce(self, ids: Sequence[int], now: int, config: RetrievalSettings) -> None:
        if not ids:
            return
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for memory_id in ids:
                row = db.execute(
                    f"""SELECT {MEMORY_FIELDS} FROM memories
                        WHERE id = ? AND state IN ('active', 'dormant') AND paused = 0 AND is_canary = 0""",
                    (memory_id,),
                ).fetchone()
                if row is None:
                    continue
                memory = _memory_from_row(dict(row))
                if memory.last_recalled_at is not None and now - memory.last_recalled_at < RECALL_COOLDOWN_SECONDS:
                    continue
                decay = decay_memory(memory, now, config)
                if memory.state == "active" and decay.strength < config.dormant_threshold:
                    continue
                strength = max(decay.strength, config.dormant_threshold)
                strengthened = strength + RECALL_GAIN * max(0, 1 - strength)
                db.execute(
                    """UPDATE memories SET strength = ?, recall_count = ?, last_recalled_at = ?, decayed_at = ?,
                       state = 'active' WHERE id = ?""",
                    (strengthened, decay.recall_count + 1, now, now, memory_id),
                )

    def search(
        self,
        embedding: Sequence[float],
        *,
        limit: int = 10,
        state: str | None = "active",
        type: str | None = None,
        scene: str | None = None,
        min_confidence: float = 0.0,
        older_than_id: int | None = None,
        source_before: int | None = None,
        exclude_ids: Collection[int] = (),
        card_id: str | None = None,
        same_scope: bool = False, include_paused: bool = False,
    ) -> list[tuple[Memory, float]]:
        if limit <= 0:
            return []
        vector = self._vector(embedding)
        with closing(self._connect()) as db:
            db.enable_load_extension(True)
            try:
                sqlite_vec.load(db)
            finally:
                db.enable_load_extension(False)
            rows = db.execute(
                f"""
                SELECT {MEMORY_FIELDS}, vec_distance_cosine(embedding, :embedding) AS distance
                FROM memories
                WHERE (state = :state OR :state IS NULL AND state IN ('active', 'dormant'))
                      AND (paused = 0 OR :include_paused) AND is_canary = 0 AND confidence >= :min_confidence
                      AND (scope_card_id IS :card_id OR (:same_scope = 0 AND scope_card_id IS NULL))
                      AND (:older_than_id IS NULL OR id < :older_than_id)
                      AND (:source_before IS NULL OR source_at IS NULL OR source_at < :source_before)
                      AND id NOT IN (SELECT value FROM json_each(:exclude_ids))
                      AND (:type IS NULL OR type = :type) AND (:scene IS NULL OR scene = :scene)
                ORDER BY distance, id
                LIMIT :limit
                """,
                {
                    "embedding": vector, "state": state, "include_paused": include_paused, "type": type, "scene": scene,
                    "min_confidence": min_confidence, "limit": limit,
                    "older_than_id": older_than_id, "source_before": source_before,
                    "exclude_ids": json.dumps(list(exclude_ids)),
                    "card_id": card_id, "same_scope": same_scope,
                },
            ).fetchall()
        result = []
        for row in rows:
            values = dict(row)
            distance = values.pop("distance")
            result.append((_memory_from_row(values), distance))
        return result
