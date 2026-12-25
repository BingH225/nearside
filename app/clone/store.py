import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.clone.config import assistant_db_path

SCHEMA = """
CREATE TABLE IF NOT EXISTS draft_style (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    revision INTEGER NOT NULL,
    deltas TEXT NOT NULL
);
INSERT OR IGNORE INTO draft_style VALUES(1, 0, '[]');
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY,
    content TEXT NOT NULL,
    first_due REAL NOT NULL,
    repeat TEXT NOT NULL,
    canceled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS occurrences (
    reminder_id INTEGER NOT NULL REFERENCES reminders(id),
    due REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'sent', 'missed', 'uncertain', 'canceled')),
    reported INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (reminder_id, due)
);
CREATE INDEX IF NOT EXISTS occurrence_due ON occurrences(state, due);
CREATE TABLE IF NOT EXISTS daily_summaries (
    day TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('uncertain', 'sent', 'empty'))
);
CREATE TABLE IF NOT EXISTS notifications_to_archive (
    message_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    sent_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS web_notifications_to_archive (
    message_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    sent_at INTEGER NOT NULL
);
"""

REPEAT_NAMES = {"none": "不重复", "daily": "每天", "weekdays": "工作日", "weekly": "每周"}


@contextmanager
def assistant_connection(root: Path) -> Iterator[sqlite3.Connection]:
    db = sqlite3.connect(assistant_db_path(root))
    try:
        with db:
            yield db
    finally:
        db.close()


@dataclass(frozen=True)
class Occurrence:
    reminder_id: int
    content: str
    due: float
    repeat: str
    first_due: float
    state: str

    def as_data(self, zone: ZoneInfo) -> dict:
        return {
            "id": self.reminder_id, "content": self.content,
            "time": datetime.fromtimestamp(self.due, zone).isoformat(),
            "repeat": REPEAT_NAMES[self.repeat], "state": self.state,
        }

    def next_due(self, zone: ZoneInfo) -> float | None:
        if self.repeat == "none":
            return None
        anchor = datetime.fromtimestamp(self.first_due, zone)
        current_day = datetime.fromtimestamp(self.due, zone).date()
        step = 7 if self.repeat == "weekly" else 1
        try:
            next_day = current_day + timedelta(days=step)
            if self.repeat == "weekdays" and next_day.weekday() >= 5:
                next_day += timedelta(days=7 - next_day.weekday())
            return datetime.combine(next_day, anchor.timetz()).timestamp()
        except (OverflowError, ValueError, OSError):
            return None


@dataclass(frozen=True)
class SentNotification:
    message_id: str
    kind: str
    body: str
    sent_at: int
    platform: str = "qq"

    def enqueue(self, db: sqlite3.Connection) -> None:
        table = "web_notifications_to_archive" if self.platform == "web" else "notifications_to_archive"
        db.execute(f"INSERT INTO {table} VALUES (?, ?, ?, ?)", (
            self.message_id, self.kind, self.body, self.sent_at,
        ))


class AssistantStore:
    def __init__(self, root: Path, zone: ZoneInfo) -> None:
        self.root = root
        self.zone = zone
        assistant_db_path(root).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript(SCHEMA)

    def connection(self) -> AbstractContextManager[sqlite3.Connection]:
        return assistant_connection(self.root)

    def draft_style(self, revision: int | None = None, delta: list[float] | None = None) -> dict | None:
        """Read or replace the three most recent explicit contrasts. No draft text."""
        with self.connection() as db:
            if revision is not None:
                db.execute("BEGIN IMMEDIATE")
            current, raw = db.execute("SELECT revision, deltas FROM draft_style WHERE id = 1").fetchone()
            changes = json.loads(raw)
            if revision is not None:
                if current != revision:
                    return None
                changes = [] if delta is None else [*changes[-2:], delta]
                current += 1
                db.execute("UPDATE draft_style SET revision = ?, deltas = ? WHERE id = 1",
                           (current, json.dumps(changes)))
            return {"revision": current, "count": len(changes),
                    "weights": [sum(axis) for axis in zip(*changes, strict=True)]}

    def create(self, content: str, due: datetime, repeat: str) -> Occurrence:
        if repeat == "weekdays" and due.weekday() >= 5:
            due += timedelta(days=7 - due.weekday())
        stamp = due.timestamp()
        with self.connection() as db:
            cursor = db.execute(
                "INSERT INTO reminders (content, first_due, repeat) VALUES (?, ?, ?)", (content, stamp, repeat),
            )
            reminder_id = cursor.lastrowid
            db.execute("INSERT INTO occurrences (reminder_id, due) VALUES (?, ?)", (reminder_id, stamp))
        return Occurrence(reminder_id, content, stamp, repeat, stamp, "pending")

    def cancel(self, reminder_id: int) -> bool:
        with self.connection() as db:
            cursor = db.execute(
                "UPDATE occurrences SET state = 'canceled' WHERE reminder_id = ? AND state = 'pending'",
                (reminder_id,),
            )
            if cursor.rowcount:
                db.execute("UPDATE reminders SET canceled = 1 WHERE id = ?", (reminder_id,))
            return cursor.rowcount > 0

    def _occurrences(self, where: str, args: tuple = (), *, tail: str = "") -> list[Occurrence]:
        with self.connection() as db:
            rows = db.execute(f"""
                SELECT r.id, r.content, o.due, r.repeat, r.first_due, o.state
                FROM occurrences o JOIN reminders r ON r.id = o.reminder_id
                WHERE {where} ORDER BY o.due, r.id {tail}
            """, args)
            return [Occurrence(*row) for row in rows]

    def active(self) -> list[Occurrence]:
        return self._occurrences("""
            o.state = 'pending' AND o.due = (
                SELECT MIN(p.due) FROM occurrences p WHERE p.reminder_id = r.id AND p.state = 'pending'
            )
        """)

    def due(self, now: float) -> Occurrence | None:
        rows = self._occurrences("o.state = 'pending' AND o.due <= ?", (now,), tail="LIMIT 1")
        return rows[0] if rows else None

    def during(self, start: float, end: float) -> list[Occurrence]:
        return self._occurrences("o.due >= ? AND o.due < ? AND o.state IN ('pending', 'sent')", (start, end))

    def missed(self, before: float) -> list[Occurrence]:
        return self._occurrences("o.due <= ? AND o.reported = 0 AND o.state IN ('missed', 'uncertain')", (before,))

    def reserve(
        self, occurrence: Occurrence, *, missed: bool, notification: SentNotification | None = None,
    ) -> bool:
        # An unacknowledged send is ambiguous. Persist the claim before the OneBot request.
        state = "sent" if notification is not None else "missed" if missed else "uncertain"
        with self.connection() as db:
            cursor = db.execute("""
                UPDATE occurrences SET state = ? WHERE reminder_id = ? AND due = ? AND state = 'pending'
            """, (state, occurrence.reminder_id, occurrence.due))
            if not cursor.rowcount:
                return False
            next_due = occurrence.next_due(self.zone)
            if next_due is not None:
                db.execute(
                    "INSERT OR IGNORE INTO occurrences (reminder_id, due) VALUES (?, ?)",
                    (occurrence.reminder_id, next_due),
                )
            if notification is not None:
                notification.enqueue(db)
            return True

    def finish(self, occurrence: Occurrence, notification: SentNotification | None = None) -> None:
        with self.connection() as db:
            db.execute("""
                UPDATE occurrences SET state = CASE
                    WHEN ? THEN 'sent'
                    WHEN (SELECT canceled FROM reminders WHERE id = ?) THEN 'canceled'
                    ELSE 'pending' END
                WHERE reminder_id = ? AND due = ? AND state = 'uncertain'
            """, (notification is not None, occurrence.reminder_id, occurrence.reminder_id, occurrence.due))
            if notification:
                notification.enqueue(db)

    def summary_recorded(self, day: date) -> bool:
        with self.connection() as db:
            return db.execute("SELECT 1 FROM daily_summaries WHERE day = ?", (day.isoformat(),)).fetchone() is not None

    def reserve_summary(
        self, day: date, *, empty: bool = False, notification: SentNotification | None = None,
        missed: tuple[Occurrence, ...] = (), visitor_through: int = 0,
    ) -> bool:
        state = "sent" if notification is not None else "empty" if empty else "uncertain"
        with self.connection() as db:
            cursor = db.execute("INSERT OR IGNORE INTO daily_summaries VALUES (?, ?)", (day.isoformat(), state))
            if not cursor.rowcount:
                return False
            if notification is not None:
                self._mark_reported(db, missed)
                self._advance_visitor_summary(db, visitor_through)
                notification.enqueue(db)
            return True

    def release_summary(self, day: date) -> None:
        with self.connection() as db:
            db.execute("DELETE FROM daily_summaries WHERE day = ? AND state = 'uncertain'", (day.isoformat(),))

    def finish_summary(
        self, day: date, missed: list[Occurrence], notification: SentNotification, *, visitor_through: int = 0,
    ) -> None:
        with self.connection() as db:
            db.execute("UPDATE daily_summaries SET state = 'sent' WHERE day = ?", (day.isoformat(),))
            self._mark_reported(db, missed)
            self._advance_visitor_summary(db, visitor_through)
            notification.enqueue(db)

    @staticmethod
    def _advance_visitor_summary(db: sqlite3.Connection, through: int) -> None:
        if through:
            db.execute("UPDATE visitor_summary_cursor SET through_id = MAX(through_id, ?)", (through,))

    @staticmethod
    def _mark_reported(db: sqlite3.Connection, missed: Iterable[Occurrence]) -> None:
        db.executemany(
            "UPDATE occurrences SET reported = 1 WHERE reminder_id = ? AND due = ?",
            ((item.reminder_id, item.due) for item in missed),
        )

    def pending_web_notifications(self) -> list[SentNotification]:
        with self.connection() as db:
            return [SentNotification(*row, platform="web") for row in db.execute(
                "SELECT message_id, kind, body, sent_at FROM web_notifications_to_archive ORDER BY sent_at, rowid",
            )]

    def archive_notifications(self, append: Callable[[list[SentNotification]], None]) -> None:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                """
                SELECT message_id, kind, body, sent_at, 'qq' AS platform, rowid FROM notifications_to_archive
                UNION ALL
                SELECT message_id, kind, body, sent_at, 'web', rowid FROM web_notifications_to_archive
                ORDER BY sent_at, platform, rowid
                """,
            ).fetchall()
            if rows:
                append([SentNotification(*row[:-1]) for row in rows])
                db.execute("DELETE FROM notifications_to_archive")
                db.execute("DELETE FROM web_notifications_to_archive")
