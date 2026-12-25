from collections.abc import Awaitable, Callable

from aiohttp import ClientSession, ClientTimeout

from app.clone.config import CloneSettings
from app.config import load_environment

TurnstileVerifier = Callable[[str, str], Awaitable[bool]]
SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
MAX_TOKEN_CHARS = 2048


def create_turnstile_verifier(settings: CloneSettings) -> TurnstileVerifier | None:
    config = settings.visitors.turnstile
    if not config.enabled:
        return None
    secret = load_environment(settings.data_dir, "TURNSTILE_SECRET_KEY")["TURNSTILE_SECRET_KEY"].strip()
    if not secret:
        raise ValueError("visitors.turnstile.enabled 已开启，请设置分身 TURNSTILE_SECRET_KEY")
    if not config.site_key:
        raise ValueError("visitors.turnstile.enabled 已开启，请设置 visitors.turnstile.site_key")

    async def verify(token: str, ip: str) -> bool:
        payload = {"secret": secret, "response": token}
        if ip:
            payload["remoteip"] = ip
        async with ClientSession(timeout=ClientTimeout(total=5)) as client:
            async with client.post(SITEVERIFY_URL, json=payload, allow_redirects=False) as response:
                if response.status != 200:
                    return False
                result = await response.json()
        return isinstance(result, dict) and result.get("success") is True

    return verify
