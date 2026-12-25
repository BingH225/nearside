import asyncio
import logging
import unicodedata
from dataclasses import dataclass, replace
from time import monotonic, time

from app.config import Settings
from app.core.archive import DailyArchive
from app.core.messages import Message
from app.llm.deepseek import LLM, LLMError
from app.llm.embedding import Embedder
from app.memory.data_repository import (
    UnsafeReflectionRollback, list_cards, reflection_lock, rollback_card_reflection, switch_card,
)
from app.memory.manual import REWRITE as REWRITE, manual_memory
from app.memory.retrieve import MemoryRetriever
from app.memory.store import Memory
from app.persona.card import Card
from app.reflection.cleanup import clean_removed, cleanup_days
from app.reflection.profile import retract_profile
from app.reflection.prompts import complete_object

logger = logging.getLogger(__name__)
CONFIRM_SECONDS = 10 * 60
VIEW = "你怎么看我"
HELP = {
    "记住": ("内容", "写入一条记忆"),
    "忘掉": ("内容", "确认后遗忘匹配的记忆，并清理相关句子"),
    "删除": ("内容", "确认后把匹配的记忆放入回收站，并清理相关句子"),
    "恢复": ("内容", "从回收站恢复一条记忆"),
    "不对": ("纠正", "确认后用新的记忆纠正一条旧记忆"),
    VIEW: ("", "请当前角色说说怎么看你"),
    "回滚": ("", "将当前卡的自我认识和关系退回最近一次相关反思前"),
    "切换": ("ID 或卡名", "切换启用的角色卡"),
    "角色": ("", "查看角色卡和启用状态"),
    "未完": ("", "查看本角色还在等下文的约定"),
    "放下": ("编号", "结束一件未完的事"),
    "帮助": ("", "查看可用指令"),
}
MATCH_STATES = {"忘掉": None, "删除": None, "恢复": "trash", "不对": "active"}


@dataclass(frozen=True)
class PendingConfirmation:
    name: str
    argument: str
    source: Message
    candidates: list[Memory]
    expires: float
    offered_at: int


@dataclass(frozen=True)
class Command:
    name: str
    argument: str = ""
    pending: PendingConfirmation | None = None
    choice: int | None = None

    @property
    def dialogue(self) -> bool:
        return self.name == VIEW and not self.argument


@dataclass(frozen=True)
class Receipt:
    text: str
    switched: bool = False
    pending: PendingConfirmation | None = None


class ChatCommands:
    def __init__(
        self, settings: Settings, archive: DailyArchive | None, retriever: MemoryRetriever | None,
        judge: LLM | None = None, embedder: Embedder | None = None,
    ) -> None:
        self.settings = settings
        self.archive = archive
        self.retriever = retriever
        self.store = retriever.store if retriever else None
        self.judge = judge
        self.embedder = embedder
        self.pending: dict[str, PendingConfirmation] = {}

    def take(self, message: Message, *, recovered: bool, card_id: str | None) -> Command | None:
        command, clear_pending = self._classify(message, recovered=recovered, card_id=card_id)
        if clear_pending:
            self.pending.pop(message.platform)
        return command

    def is_immediate(self, message: Message, *, card_id: str | None) -> bool:
        command, _ = self._classify(message, recovered=False, card_id=card_id)
        return command is not None

    def _classify(
        self, message: Message, *, recovered: bool, card_id: str | None,
    ) -> tuple[Command | None, bool]:
        pending = None if recovered else self.pending.get(message.platform)
        clear_pending = False
        if pending is not None:
            valid = monotonic() < pending.expires and pending.source.card_id == card_id
            clear_pending = not valid or message.ts >= pending.offered_at
            if not valid or not clear_pending:
                pending = None
        return self._parse(message.text, pending), clear_pending

    @staticmethod
    def _parse(text: str, pending: PendingConfirmation | None) -> Command | None:
        if pending is not None:
            answer = unicodedata.normalize("NFKC", text.strip())
            if answer in ("取消", "不"):
                return Command(pending.name, pending=pending, argument="取消")
            if answer in ("确认", "是", "好"):
                return Command(pending.name, pending=pending, choice=1)
            if answer.isdecimal():
                for index in range(1, len(pending.candidates) + 1):
                    if answer == str(index):
                        return Command(pending.name, pending=pending, choice=index)
                return Command(pending.name, pending=pending)
        if not text.startswith(("/", "／")):
            return None
        command, *argument = text.split(maxsplit=1)
        name = command[1:]
        return Command(name, argument[0].strip() if argument else "") if name in HELP else None

    async def _remember(
        self, argument: str, source: Message, card: Card, *, linked_ids: tuple[int, ...] = (),
    ) -> tuple[Memory, list[float]]:
        if self.embedder is None or self.archive is None:
            raise LLMError("写入记忆需要嵌入客户端和归档")
        name = card.text("name")
        return await manual_memory(
            self.settings, self.judge, self.embedder, argument, source, name,
            linked_ids=linked_ids, rewrite=complete_object, fallback=True,
        )

    async def _retract_profile(self) -> str:
        try:
            await asyncio.to_thread(retract_profile, self.settings, self.store)
        except Exception as exc:
            logger.warning("共享画像撤回未完成（%s）", type(exc).__name__)
            return "分身共享画像可能仍有旧内容，请检查并重建画像。"
        return ""

    async def _confirm(self, command: Command, card: Card) -> str:
        pending = command.pending
        if command.argument == "取消":
            return "已取消。"
        if command.choice is None:
            return "编号无效。请重新发送指令。"
        memory = pending.candidates[command.choice - 1]
        now = int(time())
        if pending.name == "恢复":
            if await asyncio.to_thread(self.store.restore_memory, memory.id, now):
                return "已恢复记忆。"
        elif pending.name == "不对":
            replacement, vector = await self._remember(pending.argument, pending.source, card, linked_ids=(memory.id,))
            if await asyncio.to_thread(self.store.correct_memory, memory.id, replacement, vector, now):
                warning = await self._retract_profile()
                response = "已纠正：" + card.render(replacement.text, user=self.settings.user_name)
                return response + ("\n" + warning if warning else "")
        else:
            days = await asyncio.to_thread(cleanup_days, self.settings, self.archive, memory)
            forget = pending.name == "忘掉"
            cleanup_id = await asyncio.to_thread(
                self.store.remove_memory, memory.id, "tombstone" if forget else "trash", now, days,
            )
            if cleanup_id is not None:
                response = "已忘掉这条记忆。" if forget else "已移入回收站。"
                response += await self._retract_profile()
                if await clean_removed(self.settings, self.store, self.judge, cleanup_id, now):
                    return response
                return response + "相关文件将在夜间重试清理。"
        return "这条记忆的状态已改变。请重新发送指令。"

    async def _cards(self, command: Command) -> Receipt:
        data_dir = self.settings.data_dir
        cards = await asyncio.to_thread(list_cards, data_dir) if (data_dir / ".git").is_dir() else []
        if command.name == "角色":
            rows = [f"{card_id} · {name} · {'启用' if active else '未启用'}" for card_id, name, active in cards]
            return Receipt("\n".join(rows) or "没有已安装的角色卡。")
        target = command.argument
        matches = (
            [item for item in cards if target == item[1]]
            or [item for item in cards if target == item[0]]
            or [item for item in cards if target in item[1]]
        )
        if len(matches) > 1:
            return Receipt("匹配到多张卡，请指定 ID：\n" + "\n".join(f"{key} · {name}" for key, name, _ in matches))
        if not matches:
            return Receipt("找不到匹配的角色卡。")
        card_id, name, _ = matches[0]
        changed = await asyncio.to_thread(switch_card, data_dir, card_id)
        return Receipt(f"{'已切换到' if changed else '已启用'} {name}（{card_id}）。", switched=True)

    async def execute(self, command: Command, message: Message, card: Card, managed_id: str | None) -> Receipt:
        name, argument = command.name, command.argument
        try:
            if command.pending is not None:
                return Receipt(await self._confirm(command, card))
            parameter, _ = HELP[name]
            if bool(argument) != bool(parameter):
                return Receipt(f"用法：/{name} <{parameter}>" if parameter else f"用法：/{name}")
            if name == "帮助":
                return Receipt("\n".join(
                    f"/{key}{f' <{parameter}>' if parameter else ''} · {tip}"
                    for key, (parameter, tip) in HELP.items()
                ))
            if name in ("角色", "切换"):
                return await self._cards(command)
            if name == "回滚":
                if managed_id is not None:
                    with reflection_lock(self.settings.data_dir) as acquired:
                        if not acquired:
                            return Receipt("夜间反思正在运行，请稍后重试。")
                        rollback = asyncio.create_task(asyncio.to_thread(
                            rollback_card_reflection, self.settings.data_dir, managed_id,
                        ))
                        try:
                            changed = await asyncio.shield(rollback)
                        except asyncio.CancelledError:
                            await rollback
                            raise
                    if changed:
                        return Receipt("已回滚当前卡的自我认识和关系。")
                return Receipt("当前卡没有可回滚的反思改动。")
            if self.store is None:
                return Receipt("记忆库不可用，请检查初始化和日志。")
            if name == "未完":
                topics = await asyncio.to_thread(self.store.open_threads, message.card_id)
                return Receipt("\n".join(f"{key}. {value}" for key, value in topics.items()) or "没有未完的事。")
            if name == "放下":
                if argument.isdecimal() and len(argument) <= 19 and 0 < int(argument) < 2**63:
                    if await asyncio.to_thread(self.store.close_thread, message.card_id, int(argument)):
                        return Receipt("已放下这件事。")
                return Receipt("没有这件事。可以用 /未完 查看编号。")
            if name in ("记住", "不对") and self.embedder is None:
                return Receipt("嵌入客户端不可用，请检查配置。")
            if name == "记住":
                memory, vector = await self._remember(argument, message, card)
                await asyncio.to_thread(self.store.insert, memory, vector)
                return Receipt("已记住：" + card.render(memory.text, user=self.settings.user_name))
            matches = await self.retriever.command_matches(argument, state=MATCH_STATES[name], card_id=message.card_id)
            if not matches:
                return Receipt("没有找到匹配的记忆。")
            pending = PendingConfirmation(name, argument, message, matches, 0, 0)
            lines = [
                f"{index}. {' '.join(card.render(memory.text, user=self.settings.user_name).split())}"
                for index, memory in enumerate(matches, start=1)
            ]
            offer = f"请选择要{name}的记忆。回复编号，或回复「确认」选择第 1 条。"
            return Receipt("\n".join([offer, *lines]), pending=pending)
        except UnsafeReflectionRollback:
            return Receipt("无法确认旧反思版本可安全恢复，已保留当前资料。")
        except Exception as exc:
            logger.warning("聊天指令处理失败（%s，%s）", name, type(exc).__name__)
            return Receipt("指令执行失败，请查看日志后重试。")

    def open_confirmation(self, pending: PendingConfirmation, offered_at: int) -> None:
        self.pending[pending.source.platform] = replace(
            pending, expires=monotonic() + CONFIRM_SECONDS, offered_at=max(offered_at, pending.source.ts),
        )
