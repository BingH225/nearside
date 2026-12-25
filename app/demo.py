"""Disposable loopback preview of both real Web services with synthetic roles and replies."""
import asyncio
import json
import secrets
import shutil
import subprocess
import webbrowser
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import patch
from zoneinfo import ZoneInfo

from aiohttp import web

from app.clone.config import CloneSettings, VisitorSettings
from app.clone.conversation import CloneConversation
from app.clone.web import CloneWeb
from app.config import CatchupSettings, EmbeddingSettings, Settings
from app.inner.conversation import load_conversation
from app.llm.deepseek import FakeLLM
from app.memory.data_repository import init_data_repository, update_card
from app.memory.store import Memory, MemoryStore
from app.persona.card import Card
from app.web.auth import WebAuth
from app.web.config import MergeWindowSettings, WebSettings
from app.web.server import STATIC_ROOT, create_app


class PreviewModel(FakeLLM):
    """Scripted fixtures, with no client, provider credentials or tools."""
    async def complete(self, messages, *, json_mode=False, tools=()):
        await asyncio.sleep(.12)
        try:
            data = json.loads(messages[-1]["content"])
        except (ValueError, TypeError):
            data = None
        if not json_mode:
            if isinstance(data, dict) and "来信" in data:
                return "得先问过照片里的人。" if "上题示范" in data else "先给我看看再决定吧。"
            return "这是本机演示。你可以试试侧栏里的功能。"
        if not isinstance(data, dict):
            return await super().complete(messages, json_mode=True)
        if "本人想说" in data:
            text = data["本人想说"].strip("。！!?？… \n")[:286] or "我再想想"
            forms = [text, text + "。", text + "！", text + "～"]
            return json.dumps({"replies": forms})
        if "references" in data:
            facts = "".join(data["references"])
            if "桌游" in facts:
                line = "给她挑有包间的大桌吧，能铺开桌游，聊得尽兴。"
            elif "安静" in facts:
                line = "选靠窗的角落吧，离音箱远一点。"
            else:
                line = "先问大家想吃什么，再选一家都好到的店。"
        else:
            return await super().complete(messages, json_mode=True)
        return json.dumps({"say": line})


def role(name, path):
    Card({"spec": "chara_card_v2", "spec_version": "2.0", "data": {
        "name": name, "description": "仅供本机试用的虚构角色",
    }}).export(path)
    return path


@web.middleware
async def preview_only(request, handler):
    if request.host.split(":")[0] != "127.0.0.1":
        raise web.HTTPForbidden()
    if request.path in ("/", "/index.html") and request.method in ("GET", "HEAD"):
        html = (STATIC_ROOT / "index.html").read_text(encoding="utf-8")
        html = (html.replace("<title>Nearside</title>", "<title>Nearside · 本机演示</title>")
                .replace("</head>", '<style>.head-sub::after {content:" · 演示"}</style></head>')
                .replace("仅限本人使用", "本机演示 · 预设回复 · 请只用虚构内容"))
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})
    return await handler(request)


@contextmanager
def preview():
    # Never resolve a user-supplied data path. No OneBot, job runners or production environment.
    with TemporaryDirectory(prefix="nearside-preview-") as temp:
        root = Path(temp).resolve()
        inner, twin = root / "inner", root / "clone"
        inner.mkdir()
        twin.mkdir()
        common = dict(owner_id="preview", onebot_enabled=False, onebot_url="", reconnect_seconds=1,
                      action_timeout_seconds=5, base_url="", model="fake", llm_timeout_seconds=10,
                      history_turns=12, archive_timezone=ZoneInfo("Asia/Shanghai"), log_level="WARNING",
                      web=WebSettings(enabled=True, secure_cookie=False, merge_window=MergeWindowSettings(enabled=False)))
        init_data_repository(inner)
        for key, name in (("alpha", "小雨"), ("beta", "雾"), ("gamma", "青")):
            update_card(inner, role(name, inner / f"{key}.json"), key)
        settings = Settings(data_dir=inner, user_name="我", judge_model="fake", example_budget_chars=256,
                            lore_budget_chars=256, lore_scan_depth=2, card=inner / "alpha.json",
                            lorebook=None, preset=None, embedding=EmbeddingSettings(dimensions=2), **common)
        store = MemoryStore(inner, settings.embedding)
        for text in ("我喜欢在安静的餐厅靠窗坐。", "朋友喜欢热闹的餐厅，会带桌游。", "山上的茶馆只在清晨开。"):
            store.insert(Memory(text, "preference", int(time())), [1, 0])
        store.keep_thread("alpha", "preview-1", "等天放晴，我们去看海。")
        chat = load_conversation(settings, fake=True)
        chat.llm = PreviewModel()
        clone = CloneConversation(CloneSettings(
            data_dir=twin, owner_name="我", friend_ids=frozenset(), card=role("分身", twin / "synthetic.json"),
            shared_dir=None, account_id=None, seen_limit=64, catchup=CatchupSettings(),
            visitors=VisitorSettings(enabled=True, min_interval_seconds=1), **common), PreviewModel(),
            restore_history=False)
        credentials = {"WEB_SESSION_SECRET": secrets.token_hex(32)}
        with patch("app.web.server.load_file_environment", return_value=credentials):
            site = create_app(settings, chat)
        site.middlewares.insert(0, preview_only)
        other = CloneWeb(clone, WebAuth("", secrets.token_hex(32)))
        site.add_subapp("/clone", other.create_app())
        yield site, chat, clone


async def serve(port, launch):
    with preview() as (app, _, _):
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", port).start()
            url = f"http://127.0.0.1:{runner.addresses[0][1]}/"
            print("Nearside 本机演示，使用虚构角色和预设回复。请勿输入个人信息。")
            print("私聊", url + "#/chat", "   分身", url + "#/clone", "   访客", url + "#/talk", flush=True)
            print("打开上方地址即可聊天，无需密码。按 Ctrl+C 退出并清理临时目录。", flush=True)
            if launch:
                browser = shutil.which("explorer.exe")
                try:
                    if browser:
                        await asyncio.to_thread(subprocess.run, [browser, url + "#/chat"], check=False, timeout=15)
                    else:
                        await asyncio.to_thread(webbrowser.open, url + "#/chat")
                except (OSError, subprocess.TimeoutExpired):
                    print("请从上方地址打开演示。")
            await asyncio.Event().wait()
        finally:
            await runner.cleanup()
