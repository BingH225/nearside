import asyncio
import hashlib
import hmac
import secrets
import warnings
from collections import deque
from contextlib import suppress
from getpass import GetPassWarning, getpass
from time import monotonic, time

COOKIE_NAME = "pa_web_session"
SESSION_SECONDS = 7 * 24 * 60 * 60
LOGIN_WINDOW_SECONDS = 5 * 60
MAX_LOGIN_FAILURES = 5
MAX_PASSWORD_BYTES = 1024


def _password_digest(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=2**16, r=8, p=2, dklen=32, maxmem=80 * 1024**2,
    )


def hash_password(password: str) -> str:
    if not 1 <= len(password.encode("utf-8")) <= MAX_PASSWORD_BYTES:
        raise ValueError("密码长度必须在 1 到 1024 个 UTF-8 字节之间")
    salt = secrets.token_bytes(16)
    return f"scrypt-v1:{salt.hex()}:{_password_digest(password, salt).hex()}"


def read_secret(prompt: str) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        try:
            return getpass(prompt)
        except (GetPassWarning, EOFError):
            raise ValueError("请在支持关闭回显的交互式终端中输入") from None


def read_password_hash() -> str:
    password = read_secret("网页密码：")
    if password != read_secret("再输入一次："):
        raise ValueError("两次输入不一致")
    return hash_password(password)


def print_password_hash() -> None:
    print(f"WEB_PASSWORD_HASH={read_password_hash()}")


class WebAuth:
    def __init__(self, password_hash: str, session_secret: str) -> None:
        self.has_password = bool(password_hash)
        if self.has_password:
            try:
                algorithm, salt, digest = password_hash.split(":")
                self.salt, self.digest = bytes.fromhex(salt), bytes.fromhex(digest)
                if algorithm != "scrypt-v1" or len(self.salt) != 16 or len(self.digest) != 32:
                    raise ValueError
            except ValueError:
                raise ValueError("请使用 python -m app web-passwd 设置 WEB_PASSWORD_HASH") from None
        self.secret = session_secret.encode("utf-8")
        if len(self.secret) < 32:
            raise ValueError("WEB_SESSION_SECRET 至少需要 32 字节")
        self.sessions: dict[str, int] = {}
        self.attempts: deque[float] = deque()
        self.hash_lock = asyncio.Lock()

    async def check_password(self, password: str) -> bool | None:
        """Return None while rate-limited. Reserve an attempt before awaiting scrypt."""
        now = monotonic()
        while self.attempts and self.attempts[0] <= now - LOGIN_WINDOW_SECONDS:
            self.attempts.popleft()
        if len(self.attempts) >= MAX_LOGIN_FAILURES:
            return None
        self.attempts.append(now)
        try:
            valid_length = 1 <= len(password.encode("utf-8")) <= MAX_PASSWORD_BYTES
        except UnicodeEncodeError:
            return False
        if not valid_length:
            return False
        async with self.hash_lock:
            digest = await asyncio.to_thread(_password_digest, password, self.salt)
        if not hmac.compare_digest(digest, self.digest):
            return False
        with suppress(ValueError):
            self.attempts.remove(now)
        return True

    def _sign(self, session: str) -> str:
        return hmac.digest(self.secret, session.encode("ascii"), "sha256").hex()

    def issue(self) -> str:
        now = int(time())
        self.sessions = {session: expiry for session, expiry in self.sessions.items() if expiry > now}
        session = secrets.token_hex(32)
        self.sessions[session] = now + SESSION_SECONDS
        return f"{session}.{self._sign(session)}"

    def verify(self, cookie: str) -> str | None:
        session, _, signature = cookie.partition(".")
        if signature.isascii() and self.active(session) and hmac.compare_digest(signature, self._sign(session)):
            return session
        return None

    def active(self, session: str) -> bool:
        return self.sessions.get(session, 0) > time()

    def revoke(self, session: str) -> None:
        self.sessions.pop(session, None)
