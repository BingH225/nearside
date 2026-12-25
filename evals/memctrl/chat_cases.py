"""Run Chinese memory-control cases through the two private chat paths."""

import argparse
import asyncio
import json
import shutil
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import yaml

from app.config import load_settings
from app.core.messages import Message
from app.inner.conversation import Conversation, PrivateReplies, load_prompt
from app.inner.memory_turn import ChatMemory
from .adapter import CARD_ID, ROOT, Nearside
from .clients import Usage
from .run import deepseek, make_writer, write_json
from .zh_cases import prepare_case, score

PATHS = ("batch", "async")


class OfflineChat:
    async def complete(self, messages, *, json_mode=False):
        if json_mode:
            return json.dumps({"action": "keep", "gate": "open", "lines": ["离线回复"]})
        return "离线回复"


async def chat_case(system: Nearside, case: dict, path: str, llm) -> dict:
    cfg = system.settings
    chat = Conversation(
        cfg, load_prompt(cfg, ROOT / "evals/fixtures/test_card.json"), llm,
        archive=system.archive, card_id=CARD_ID, retriever=system.retriever, clock=lambda: system.now,
    )
    chat.memory = ChatMemory(system.control, system.decider)
    platform = "web" if path == "async" else "qq"
    message = Message("inner", platform, "private", cfg.owner_id, "s1-m0", case["message"], system.now, False)
    replies = []

    def archived(item):
        if item.is_self:
            replies.append((monotonic() - start, item.text))

    chat.on_archived = archived
    if path == "batch":
        start = monotonic()
        await chat.respond_batch([message])
    else:
        errors = []
        stream = PrivateReplies(chat, lambda _: None, lambda: errors.append("异步回复失败"))
        stream.live.duration = lambda *args, **kwargs: 0
        start = monotonic()
        try:
            stream.receive(message)
            while stream.live.busy:
                await asyncio.gather(*list(stream.live.tasks), return_exceptions=True)
            if errors:
                raise RuntimeError(errors[0])
        finally:
            await stream.live.close()
    calls = await chat.memory.tail
    await system.control.wait_cleanups()
    return {"path": path, "calls": calls, "replies": [text for _, text in replies],
            "first_reply_seconds": round(replies[0][0], 3) if replies else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path)
    parser.add_argument("--path", choices=(*PATHS, "both"), default="both")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--fake", action="store_true")
    args = parser.parse_args()
    cases = yaml.safe_load(args.cases.read_text(encoding="utf-8"))
    dest = args.out / "fake" if args.fake else args.out
    rows, totals = [], {}
    with TemporaryDirectory(prefix="chat-cases-") as tmp:
        shutil.copyfile(ROOT / "config.example.yaml", Path(tmp) / "config.yaml")
        cfg = load_settings(Path(tmp))
        for path in PATHS if args.path == "both" else [args.path]:
            usage = Usage(totals, path)
            llm = OfflineChat() if args.fake else deepseek(cfg, usage, "answer", False)
            with closing(make_writer(cfg, "nearside-control", usage, args.fake)) as system:
                system.query_embedder = system.embedder
                for case in cases:
                    before = prepare_case(system, case)
                    event = asyncio.run(chat_case(system, case, path, llm))
                    row = score(system, case, before, event)
                    rows.append(row)
                    print(json.dumps(row, ensure_ascii=False), flush=True)
    write_json(dest / "chat_cases.json", {"rows": rows, "usage": totals})


if __name__ == "__main__":
    main()
