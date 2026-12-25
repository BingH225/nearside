import asyncio
import shutil
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from pathlib import Path

import pytest

from app.alerts.service import AlertService
from app.config import load_settings
from app.memory.retrieve import MemoryRetriever

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def settings(tmp_path):
    shutil.copyfile(ROOT / "config.example.yaml", tmp_path / "config.yaml")
    config = load_settings(tmp_path)
    return replace(config, onebot_enabled=True, web=replace(config.web, enabled=False, secure_cookie=True))


@pytest.fixture
def ranked_retrieval(monkeypatch):
    async def ranked(self, text, *, card_id=None, render=None, has_diary=False):
        return await self.retrieve_ranked(text, card_id=card_id)

    monkeypatch.setattr(MemoryRetriever, "retrieve", ranked)


@pytest.fixture
def running_alerts(settings):
    @asynccontextmanager
    async def start(*, send=None, **overrides):
        loop = asyncio.get_running_loop()
        messages = asyncio.Queue()

        class Mailer:
            def send(self, subject, body):
                loop.call_soon_threadsafe(messages.put_nowait, (subject, body))
                if send is not None:
                    send()

        service = AlertService(replace(settings, alerts=replace(settings.alerts, **overrides)), Mailer())
        worker = asyncio.create_task(service.run())
        try:
            async with asyncio.timeout(5):
                yield service, messages
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker

    return start


@pytest.fixture
def card_document():
    return {
        "spec": "chara_card_v2",
        "spec_version": "2.0",
        "root_extra": {"test": [1, "某字段"]},
        "data": {
            "name": "小雨",
            "description": "{{char}} 和 {{user}} 是朋友。",
            "personality": "性格从容。",
            "scenario": "两人在书房里。",
            "system_prompt": "来自卡的系统提示。",
            "mes_example": "<START>\n{{user}}: 早上好。\n{{char}}: 早，{{user}}。",
            "post_history_instructions": "继续当前场景。",
            "first_mes": "测试时不应加入开场白。",
            "extensions": {"other_app": {"opaque": True}},
            "extra_card_field": ["{{random}}", 12],
        },
    }
