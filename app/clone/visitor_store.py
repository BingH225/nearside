import base64
import hashlib
import json
import re
import secrets
import sqlite3
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from math import ceil
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.clone.config import VisitorSettings, local_path
from app.clone.store import assistant_connection
from app.core.redact import redact_archive_text

SCHEMA = """
CREATE TABLE IF NOT EXISTS visitor_sessions (
    visitor_id TEXT PRIMARY KEY NOT NULL,
    cookie_hash TEXT UNIQUE NOT NULL,
    created_day TEXT NOT NULL,
    ip_bucket TEXT NOT NULL,
    challenge_hash TEXT UNIQUE,
    last_active REAL NOT NULL,
    last_sent REAL,
    sent_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS visitor_sessions_ip ON visitor_sessions(created_day, ip_bucket);
CREATE TABLE IF NOT EXISTS visitor_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    visitor_id TEXT NOT NULL REFERENCES visitor_sessions(visitor_id),
    client_id TEXT NOT NULL,
    day TEXT NOT NULL,
    user_text TEXT NOT NULL,
    user_ts REAL NOT NULL,
    bot_text TEXT,
    bot_ts REAL,
    UNIQUE (visitor_id, client_id)
);
CREATE TABLE IF NOT EXISTS visitor_followups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    turn_id INTEGER NOT NULL REFERENCES visitor_turns(id),
    text TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS visitor_followups_turn ON visitor_followups(turn_id, id);
CREATE INDEX IF NOT EXISTS visitor_turns_day ON visitor_turns(day, id);
CREATE TABLE IF NOT EXISTS visitor_recipient (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    modulus TEXT NOT NULL,
    active INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS visitor_letters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    visitor_id TEXT NOT NULL UNIQUE REFERENCES visitor_sessions(visitor_id),
    day TEXT NOT NULL,
    sent_at REAL NOT NULL,
    envelope TEXT,
    withdrawn INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS visitor_letters_day ON visitor_letters(day);
CREATE INDEX IF NOT EXISTS visitor_letters_live ON visitor_letters(sent_at) WHERE envelope IS NOT NULL;
CREATE INDEX IF NOT EXISTS visitor_turns_session ON visitor_turns(visitor_id, id);
CREATE TABLE IF NOT EXISTS visitor_archive_days (
    day TEXT PRIMARY KEY NOT NULL,
    revision INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS visitor_summary_cursor (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    through_id INTEGER NOT NULL
);
INSERT OR IGNORE INTO visitor_summary_cursor VALUES (1, 0);
"""

TURN_FIELDS = """id, visitor_id, client_id, user_text, user_ts, bot_text, bot_ts,
    (SELECT json_group_array(json_array(text, ts)) FROM (
        SELECT text, ts FROM visitor_followups WHERE turn_id = visitor_turns.id ORDER BY id
    ))"""

VISITOR_ARCHIVE = Path("archive/visitors")
COOKIE_FORMAT = re.compile(r"[a-f0-9]{64}")
SUMMARY_SAMPLE_TURNS = 20
SUMMARY_EXCERPT_CHARS = 160
LETTER_LIFETIME = 7 * 86400
EXPIRE_LETTERS = "UPDATE visitor_letters SET envelope=NULL WHERE envelope IS NOT NULL AND sent_at<=?"


def _url64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def valid_modulus(n: object) -> bool:
    if not isinstance(n, str) or not re.fullmatch(r"[A-Za-z0-9_-]{512}", n):
        return False
    raw = base64.urlsafe_b64decode(n)
    return raw[0] >= 128 and raw[-1] % 2 == 1


def valid_envelope(n: str, envelope: str) -> bool:
    """Check this inbox's fixed JWE framing. Only its recipient can authenticate the content."""
    jwk = json.dumps({"e": "AQAB", "kty": "RSA", "n": n}, separators=(",", ":"))
    kid = _url64(hashlib.sha256(jwk.encode()).digest())
    header = json.dumps({"alg": "RSA-OAEP-256", "enc": "A256GCM", "kid": kid}, separators=(",", ":"))
    parts = envelope.split(".")
    if len(parts) != 5 or parts[0] != _url64(header.encode()):
        return False
    for part, size in zip(parts[1:], (384, 12, 2048, 16), strict=True):
        if len(part) != (size*4 + 2)//3 or not re.fullmatch(r"[A-Za-z0-9_-]+", part):
            return False
        if _url64(base64.urlsafe_b64decode(part + "==")) != part:
            return False
    return True


@dataclass
class VisitorError(Exception):
    status: int
    code: str
    message: str
    retry_after: int | None = None


@dataclass(frozen=True)
class VisitorSession:
    visitor_id: str
    last_active: float
    last_sent: float | None
    sent_count: int


@dataclass(frozen=True)
class VisitorTurn:
    id: int
    visitor_id: str
    client_id: str
    user_text: str
    user_ts: float
    bot_text: str | None
    bot_ts: float | None
    followups: str = "[]"

    def messages(self) -> list[dict]:
        messages = [{
            "id": f"user:{self.client_id}", "role": "user", "text": self.user_text,
            "ts": int(self.user_ts), "client_id": self.client_id,
        }]
        if self.bot_ts is not None:
            messages.append({
                "id": f"bot:{self.client_id}", "role": "bot", "text": self.bot_text, "ts": int(self.bot_ts),
            })
        for i, (text, ts) in enumerate(json.loads(self.followups), 1):
            messages.append({"id": f"bot:{self.client_id}:{i}", "role": "bot", "text": text, "ts": int(ts)})
        return messages


@dataclass(frozen=True)
class VisitorReport:
    through: int
    visitors: tuple[tuple[str, int, str], ...] = ()
    samples: tuple[dict, ...] = ()
    first_activity_at: float | None = None


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class VisitorStore:
    def __init__(self, root: Path, zone: ZoneInfo, config: VisitorSettings) -> None:
        self.root = root
        self.zone = zone
        self.config = config
        self.archive_lock = Lock()
        with assistant_connection(root) as db:
            db.executescript(SCHEMA)

    def _day(self, now: float) -> str:
        return datetime.fromtimestamp(now, self.zone).date().isoformat()

    def session(self, cookie: str, now: float) -> VisitorSession:
        row = None
        if COOKIE_FORMAT.fullmatch(cookie):
            with assistant_connection(self.root) as db:
                row = db.execute("""
                    SELECT visitor_id, last_active, last_sent, sent_count FROM visitor_sessions WHERE cookie_hash = ?
                """, (digest(cookie),)).fetchone()
        if row is None:
            raise VisitorError(401, "no_session", "需要访客会话")
        session = VisitorSession(*row)
        self._check_expiry(session, now)
        return session

    def _check_expiry(self, session: VisitorSession, now: float) -> None:
        if now - session.last_active >= self.config.idle_timeout_seconds:
            raise VisitorError(401, "session_expired", "访客会话已过期")

    def touch(self, visitor_id: str, now: float) -> None:
        with assistant_connection(self.root) as db:
            db.execute("UPDATE visitor_sessions SET last_active = MAX(last_active, ?) WHERE visitor_id = ?", (
                now, visitor_id,
            ))

    def _check_ip(self, db: sqlite3.Connection, day: str, bucket: str) -> None:
        count, = db.execute(
            "SELECT COUNT(*) FROM visitor_sessions WHERE created_day = ? AND ip_bucket = ?", (day, bucket),
        ).fetchone()
        if count >= self.config.daily_sessions_per_ip:
            raise VisitorError(429, "ip_session_limit", "此来源今天创建的访客会话已达上限")

    def check_ip(self, ip: str, now: float) -> None:
        day = self._day(now)
        with assistant_connection(self.root) as db:
            self._check_ip(db, day, digest(f"{day}:{ip}"))

    def start(self, ip: str, now: float, challenge: str | None) -> tuple[VisitorSession, str]:
        day = self._day(now)
        bucket = digest(f"{day}:{ip}")
        challenge_hash = digest(challenge) if challenge is not None else None
        session = VisitorSession(f"v-{uuid4().hex}", now, None, 0)
        cookie = secrets.token_hex(32)
        with assistant_connection(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            self._check_ip(db, day, bucket)
            if challenge_hash is not None and db.execute(
                "SELECT 1 FROM visitor_sessions WHERE challenge_hash = ?", (challenge_hash,),
            ).fetchone():
                raise VisitorError(403, "turnstile_failed", "访客验证失败，请重新验证")
            db.execute("""
                INSERT INTO visitor_sessions (visitor_id, cookie_hash, created_day, ip_bucket, challenge_hash, last_active)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (session.visitor_id, digest(cookie), day, bucket, challenge_hash, now))
        return session, cookie

    def remaining(self, sent_count: int) -> int:
        return max(0, self.config.max_messages - sent_count)

    def duplicate(self, visitor_id: str, client_id: str) -> VisitorTurn | None:
        with assistant_connection(self.root) as db:
            row = db.execute("""
                SELECT id, visitor_id, client_id, user_text, user_ts, bot_text, bot_ts
                FROM visitor_turns WHERE visitor_id = ? AND client_id = ?
            """, (visitor_id, client_id)).fetchone()
        return VisitorTurn(*row) if row is not None else None

    def turns(self, visitor_id: str, *, before: int | None = None) -> list[VisitorTurn]:
        with assistant_connection(self.root) as db:
            query = f"""
                SELECT {TURN_FIELDS}
                FROM visitor_turns WHERE visitor_id = ?
            """
            if before is None:
                rows = db.execute(query + " ORDER BY id", (visitor_id,))
            else:
                rows = db.execute(query + " AND id < ? ORDER BY id", (visitor_id, before))
            return [VisitorTurn(*row) for row in rows]

    def _charge(self, db: sqlite3.Connection, visitor_id: str, day: str, now: float) -> int:
        """A sealed letter and a chat message spend the same quota, in the caller's transaction."""
        row = db.execute("""
            SELECT visitor_id, last_active, last_sent, sent_count FROM visitor_sessions WHERE visitor_id = ?
        """, (visitor_id,)).fetchone()
        if not row:
            raise VisitorError(401, "no_session", "需要访客会话")
        session = VisitorSession(*row)
        self._check_expiry(session, now)
        if not self.remaining(session.sent_count):
            raise VisitorError(429, "session_limit", "本访客会话的消息条数已用完")
        if session.last_sent is not None:
            wait = ceil(session.last_sent + self.config.min_interval_seconds - now)
            if wait > 0:
                raise VisitorError(429, "rate_limited", "消息发送太快，请稍后再试", wait)
        count, = db.execute("""
            SELECT (SELECT COUNT(*) FROM visitor_turns WHERE day = ?)
                 + (SELECT COUNT(*) FROM visitor_letters WHERE day = ?)
        """, (day, day)).fetchone()
        if count >= self.config.daily_message_budget:
            raise VisitorError(429, "daily_budget_exhausted", "今天的访客聊天预算已用完")
        db.execute("""
            UPDATE visitor_sessions SET last_active = ?, last_sent = ?, sent_count = sent_count + 1
            WHERE visitor_id = ?
        """, (now, now, visitor_id))
        return self.remaining(session.sent_count + 1)

    def reserve(self, visitor_id: str, client_id: str, text: str, now: float) -> tuple[int, int]:
        day = self._day(now)
        with assistant_connection(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            remaining = self._charge(db, visitor_id, day, now)
            turn_id = db.execute("""
                INSERT INTO visitor_turns (visitor_id, client_id, day, user_text, user_ts) VALUES (?, ?, ?, ?, ?)
            """, (visitor_id, client_id, day, redact_archive_text(text), now)).lastrowid
            self._dirty(db, day)
            return turn_id, remaining

    def letter_status(self, visitor_id: str) -> dict:
        """Never reveal whether the owner fetched, opened or deleted the letter."""
        with assistant_connection(self.root) as db:
            row = db.execute("SELECT withdrawn FROM visitor_letters WHERE visitor_id=?", (visitor_id,)).fetchone()
            if row:
                return {"letter": {"state": "withdrawn" if row[0] else "submitted"}}
            key = db.execute("SELECT modulus FROM visitor_recipient WHERE active=1").fetchone()
            return {"letter": {"state": "open", "n": key[0]}} if key else {}

    def letter(self, session: VisitorSession, body: dict, now: float) -> None:
        visitor = session.visitor_id
        if body.get("visitor_id") != visitor:
            raise VisitorError(409, "session_changed", "会话已改变，请重新连接")
        with assistant_connection(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            if body.keys() == {"visitor_id", "withdraw"} and body["withdraw"] is True:
                if not db.execute("""
                    UPDATE visitor_letters SET envelope=NULL, withdrawn=1 WHERE visitor_id=?
                """, (visitor,)).rowcount:
                    raise VisitorError(404, "no_letter", "没有可撤下的信")
                return
            envelope = body.get("envelope")
            if body.keys() != {"visitor_id", "envelope"} or not isinstance(envelope, str):
                raise VisitorError(400, "invalid_letter", "信封格式不正确")
            previous = db.execute("SELECT envelope FROM visitor_letters WHERE visitor_id=?", (visitor,)).fetchone()
            if previous:
                if previous[0] == envelope:
                    return
                raise VisitorError(409, "letter_used", "本次会话已投过信，请刷新查看")
            key = db.execute("SELECT modulus FROM visitor_recipient WHERE active=1").fetchone()
            if not key or not valid_envelope(key[0], envelope):
                raise VisitorError(409, "invalid_letter", "收件设置已变化或信封不完整，请刷新后重试")
            day = self._day(now)
            self._charge(db, visitor, day, now)
            db.execute("""
                INSERT INTO visitor_letters (visitor_id, day, sent_at, envelope) VALUES (?, ?, ?, ?)
            """, (visitor, day, now, envelope))

    def expire_letters(self, now: float) -> None:
        with assistant_connection(self.root) as db:
            db.execute(EXPIRE_LETTERS, (now - LETTER_LIFETIME,))

    def letter_count(self, now: float) -> int:
        with assistant_connection(self.root) as db:
            return db.execute("""
                SELECT COUNT(*) FROM visitor_letters WHERE envelope IS NOT NULL AND sent_at>?
            """, (now - LETTER_LIFETIME,)).fetchone()[0]

    def inbox(self, now: float, change: dict | None = None) -> dict:
        with assistant_connection(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(EXPIRE_LETTERS, (now - LETTER_LIFETIME,))
            modulus, active = db.execute("SELECT modulus, active FROM visitor_recipient").fetchone() or (None, 0)
            if change is not None:
                if change.keys() in ({"read"}, {"remove"}):
                    identifier = next(iter(change.values()))
                    if type(identifier) is not int or not 0 < identifier < 2**63:
                        raise VisitorError(400, "invalid_change", "无效的来信编号")
                    if "read" in change:
                        row = db.execute("SELECT envelope FROM visitor_letters WHERE id=?", (identifier,)).fetchone()
                        if not row or not row[0]:
                            raise VisitorError(410, "letter_gone", "这封信已撤下、已过期或已删除。")
                        return {"envelope": row[0]}
                    db.execute("UPDATE visitor_letters SET envelope=NULL WHERE id=?", (identifier,))
                elif set(change) == {"pause"} and modulus and change["pause"] == modulus:
                    active = 0
                    db.execute("UPDATE visitor_recipient SET active=0")
                elif set(change) == {"enable"} and valid_modulus(change["enable"]):
                    if modulus != change["enable"] and (active or db.execute(
                        "SELECT 1 FROM visitor_letters WHERE envelope IS NOT NULL LIMIT 1"
                    ).fetchone()):
                        raise VisitorError(409, "box_busy", "更换浏览器前，请先停收并处理余下的来信")
                    modulus, active = change["enable"], 1
                    db.execute("INSERT OR REPLACE INTO visitor_recipient VALUES(1,?,1)", (modulus,))
                else:
                    raise VisitorError(400, "invalid_change", "无效的收信操作")
            letters = [{"id": i, "sent_at": stamp} for i, stamp in db.execute("""
                SELECT id, sent_at FROM visitor_letters WHERE envelope IS NOT NULL ORDER BY id DESC
            """)]
        return {"n": modulus, "active": bool(active), "total": len(letters), "letters": letters}

    def finish(self, turn_id: int, text: str, now: float) -> VisitorTurn:
        with assistant_connection(self.root) as db:
            row = db.execute("""
                UPDATE visitor_turns SET bot_text = ?, bot_ts = ? WHERE id = ?
                RETURNING id, visitor_id, client_id, user_text, user_ts, bot_text, bot_ts, day
            """, (redact_archive_text(text), now, turn_id)).fetchone()
            db.execute("UPDATE visitor_sessions SET last_active = MAX(last_active, ?) WHERE visitor_id = ?", (
                now, row[1],
            ))
            self._dirty(db, row[-1])
        return VisitorTurn(*row[:-1])

    def followup(self, turn_id: int, text: str, now: float) -> None:
        with assistant_connection(self.root) as db:
            db.execute("INSERT INTO visitor_followups(turn_id, text, ts) VALUES (?, ?, ?)",
                       (turn_id, redact_archive_text(text), now))
            day, = db.execute("SELECT day FROM visitor_turns WHERE id = ?", (turn_id,)).fetchone()
            self._dirty(db, day)

    def report(self) -> VisitorReport:
        with assistant_connection(self.root) as db:
            db.execute("BEGIN")
            after, = db.execute("SELECT through_id FROM visitor_summary_cursor").fetchone()
            through, first_activity_at = db.execute(
                "SELECT MAX(id), MIN(user_ts) FROM visitor_turns WHERE id > ?", (after,),
            ).fetchone()
            if through is None:
                return VisitorReport(after)
            bounds = (after, through)
            visitors = tuple(db.execute("""
                SELECT first.visitor_id, grouped.total, SUBSTR(first.user_text, 1, 60)
                FROM (
                    SELECT MIN(id) AS first_id, COUNT(*) AS total FROM visitor_turns
                    WHERE id > ? AND id <= ? GROUP BY visitor_id
                ) AS grouped JOIN visitor_turns AS first ON first.id = grouped.first_id
                ORDER BY first.id
            """, bounds))
            # Give every sampled visitor a first excerpt before adding further turns.
            samples = tuple({
                "visitor_id": visitor_id, "user_excerpt": user, "bot_excerpt": bot,
            } for visitor_id, user, bot in db.execute("""
                SELECT visitor_id, SUBSTR(user_text, 1, ?), SUBSTR(bot_text, 1, ?)
                FROM visitor_turns WHERE id > ? AND id <= ?
                ORDER BY ROW_NUMBER() OVER (PARTITION BY visitor_id ORDER BY id), id LIMIT ?
            """, (SUMMARY_EXCERPT_CHARS, SUMMARY_EXCERPT_CHARS, *bounds, SUMMARY_SAMPLE_TURNS)))
        return VisitorReport(through, visitors, samples, first_activity_at)

    @staticmethod
    def _dirty(db: sqlite3.Connection, day: str) -> None:
        db.execute("""
            INSERT INTO visitor_archive_days VALUES (?, 1)
            ON CONFLICT(day) DO UPDATE SET revision = revision + 1
        """, (day,))

    def flush_archive(self) -> None:
        # Export a committed snapshot without holding a SQLite transaction during filesystem writes.
        with self.archive_lock:
            with assistant_connection(self.root) as db:
                days = db.execute("SELECT day, revision FROM visitor_archive_days ORDER BY day").fetchall()
            for day, revision in days:
                with assistant_connection(self.root) as db:
                    rows = db.execute(f"""
                        SELECT {TURN_FIELDS}
                        FROM visitor_turns WHERE day = ? ORDER BY id
                    """, (day,)).fetchall()
                self._write_day(day, rows)
                # A concurrent visitor write may already have marked a newer snapshot for export.
                with assistant_connection(self.root) as db:
                    db.execute("DELETE FROM visitor_archive_days WHERE day = ? AND revision = ?", (day, revision))

    def _write_day(self, day: str, rows: list[tuple]) -> None:
        path = local_path(self.root, VISITOR_ARCHIVE / f"{day}.jsonl")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
                temporary = Path(file.name)
                for row in rows:
                    turn = VisitorTurn(*row)
                    for index, message in enumerate(turn.messages()):
                        role = message["role"]
                        record = {
                            "id": f"{turn.id}:{role}" + (f":{index-1}" if index > 1 else ""),
                            "visitor_id": turn.visitor_id,
                            "role": role, "text": message["text"], "ts": message["ts"],
                        }
                        file.write(json.dumps(record, ensure_ascii=False) + "\n")
            temporary.replace(local_path(self.root, VISITOR_ARCHIVE / path.name))
        finally:
            if temporary is not None:
                with suppress(FileNotFoundError):
                    temporary.unlink()
