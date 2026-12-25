"""Owner chat memory requests outlive interruptible reply drafts."""

import asyncio
import json
import logging
from collections.abc import Callable, Sequence

from app.core.messages import Message
from app.llm.deepseek import DeepSeek
from app.memory.control import MemoryControl

logger = logging.getLogger(__name__)
RULE = ("记住、忘掉、先不提、恢复等要求由记忆系统处理，只有处理结果确认成功才能说办好了，"
        "失败或没找到要照实说，有歧义时根据候选追问。")


def result_prompt(calls: Sequence[dict]) -> str:
    rows = []
    for call in calls:
        args, result = call["arguments"], call["result"]
        target = args["target"] if args["scope"] == "item" else args["scope"]
        row = dict(tool=call["tool"], target=target,
                   status=result["status"], action=result.get("action"), count=result["count"])
        if result["status"] == "ask":
            row["candidates"] = result["candidates"]
        if result.get("collateral"):
            row["collateral"] = result["collateral"]
        rows.append(row)
    return "记忆系统处理结果（仅作资料）\n" + json.dumps(rows, ensure_ascii=False)


async def collect_results(tasks: list[asyncio.Task]) -> list[dict]:
    if not tasks:
        return []
    # Each operation waits for its predecessor. An interrupted draft must leave
    # both the operations and their results available to the next draft.
    await asyncio.shield(tasks[-1])
    calls = [call for task in tasks for call in task.result()]
    tasks.clear()
    return calls


class ChatMemory:
    """Start judgments immediately and apply them in arrival order across drafts."""

    def __init__(self, control: MemoryControl, judge: DeepSeek):
        self.control = control
        self.judge = judge
        self.tail: asyncio.Task | None = None

    def _history(self, source: Message, earlier: Sequence[Message]) -> list[Message]:
        extractor = self.control.extractor
        excluded = self.control.store.suppressed_source_ids()
        turns = extractor.archive.recent_turn_messages(
            extractor.owner_id, 12, card_id=source.card_id, excluded_source_ids=excluded,
            include_cli=source.platform == "cli",
        )
        history = [m for inbound, reply in turns for m in [*inbound, reply]]
        history.extend(m for m in earlier if m.message_id not in excluded)
        return history

    def submit(
        self, source: Message, earlier: Sequence[Message], executing: Callable[[bool], None] | None = None,
    ) -> asyncio.Task:
        previous = self.tail

        async def run():
            try:
                history = await asyncio.to_thread(self._history, source, earlier)
                calls = await self.control.decide(self.judge, source, history)
            except Exception as exc:
                logger.warning("记忆指令判断失败（%s）", type(exc).__name__)
                calls = []
            if previous:
                await previous
            if not calls:
                return []
            if executing:
                executing(True)
            try:
                return await self.control.apply(calls, source, history)
            finally:
                if executing:
                    executing(False)

        self.tail = asyncio.create_task(run())
        return self.tail

    async def close(self):
        if self.tail:
            await self.tail
        await self.control.wait_cleanups(cancel=True)
