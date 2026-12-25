import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from itertools import zip_longest

from app.config import RetrievalSettings, TimeAwarenessSettings
from app.llm.deepseek import ChatMessage
from app.memory.context import SEPARATOR, MemoryBudget
from app.memory.store import Memory, MemoryConflict
from app.persona.card import TIME_MACRO, Card
from app.persona.lorebook import Lorebook, select_lore
from app.persona.preset import Preset, PresetPrompt

Turn = tuple[ChatMessage, ChatMessage]
WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
DAY_PERIODS = (
    (5, "凌晨"), (8, "早上"), (11, "上午"), (13, "中午"),
    (17, "下午"), (19, "傍晚"), (23, "晚上"), (24, "深夜"),
)


@dataclass(frozen=True)
class TimedTurn:
    messages: Turn
    user_ts: int
    reply_ts: int


def day_period(now: datetime) -> str:
    return next(label for end, label in DAY_PERIODS if now.hour < end)


def idle_duration(seconds: float | None) -> str:
    if seconds is None:
        return "很久"
    for unit, size in (("天", 86400), ("小时", 3600), ("分钟", 60)):
        if seconds >= size:
            return f"约 {int(seconds / size + 0.5)} {unit}"
    return "片刻"


def dialogue_examples(
    text: str, *, render: Callable[[str], str], char: str, user: str, budget: int
) -> list[ChatMessage]:
    speakers = {"{{char}}": "assistant", "{{user}}": "user"}
    if char != user:
        speakers.update({char: "assistant", user: "user"})
    labels = "|".join(re.escape(name) for name in speakers if name)
    speaker = re.compile(rf"^[ \t]*({labels})[ \t]*[:：][ \t]*", re.MULTILINE)

    messages: list[ChatMessage] = []
    for block in re.split(r"(?im)^[ \t]*<START>[ \t]*\r?$", text):
        marks = list(speaker.finditer(block))
        prefix = render(block[: marks[0].start()] if marks else block).strip()
        if prefix:
            messages.append({"role": "system", "content": prefix})
        for index, mark in enumerate(marks):
            end = marks[index + 1].start() if index + 1 < len(marks) else len(block)
            content = render(block[mark.end() : end]).strip()
            if content:
                messages.append({"role": speakers[mark[1]], "content": content})

    result = []
    for message in messages:
        if not budget:
            break
        content = message["content"][:budget].rstrip()
        if content:
            result.append({"role": message["role"], "content": content})
        budget -= min(len(message["content"]), budget)
    return result


@dataclass(frozen=True)
class PromptBuilder:
    card: Card
    user: str
    books: tuple[Lorebook, ...] = ()
    preset: Preset | None = None
    example_budget: int = 2000
    lore_budget: int = 2000
    lore_scan_depth: int = 4
    retrieval: RetrievalSettings = field(default_factory=RetrievalSettings)
    _examples: list[ChatMessage] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        render = partial(self.card.render, user=self.user)
        object.__setattr__(self, "_examples", self._render_examples(render))

    def _render_examples(self, render: Callable[[str], str]) -> list[ChatMessage]:
        return dialogue_examples(
            self.card.text("mes_example"),
            render=render,
            char=self.card.text("name"),
            user=self.user,
            budget=self.example_budget,
        )

    def prepare_memories(
        self, memories: Sequence[Memory], *, diaries: Sequence[tuple[str, str]] = (), diary_budget: int = 0,
        total_budget: int | None = None,
    ) -> tuple[str, list[tuple[int, str]]]:
        title = self.retrieval.title.strip()
        budget = MemoryBudget(self.retrieval, self.user, partial(self.card.render, user=self.user))
        remaining = budget.room(total_budget)
        diary_room = budget.diary_room(remaining, diary_budget, bool(memories))
        blocks = []
        for label, diary in diaries:
            prefix = f"\n\n日记资料（{label}）\n"
            if diary_room <= len(prefix):
                break
            text = self.card.render(diary, user=self.user).strip()[:diary_room - len(prefix)].rstrip()
            if text:
                blocks.append(prefix + text)
                diary_room -= len(prefix) + len(text)
                remaining -= len(prefix) + len(text)
        snippets = [(m.id, text) for m, text in budget.entries(memories, remaining)]
        blocks.extend(SEPARATOR + text for _, text in snippets)
        context = title + "".join(blocks) if blocks else ""
        return context, snippets

    def prepare_thoughts(
        self, thoughts: Sequence[str], conflicts: Sequence[MemoryConflict], *, max_items: int, max_chars: int,
    ) -> str:
        render = partial(self.card.render, user=self.user)
        title = render("想对 {{user}} 说的话")
        remaining = max_chars - len(title)
        count = min(max_items, len(thoughts) + len(conflicts))
        lines = []
        for thought, conflict in zip_longest(thoughts, conflicts):
            if conflict is not None and len(lines) < count:
                prefix = "\n- 待确认："
                separator = " / "
                budget = remaining // (count - len(lines))
                room = (budget - len(prefix) - len(separator)) // 2
                if room > 0:
                    old = render(conflict.old_text).strip()[:room].rstrip()
                    new = render(conflict.new_text).strip()[:room].rstrip()
                    line = prefix + old + separator + new
                    lines.append(line)
                    remaining -= len(line)
            if thought is not None and len(lines) < count and remaining > 3:
                budget = remaining // (count - len(lines))
                text = render(thought).strip()[:max(0, budget - 3)].rstrip()
                if text:
                    lines.append("\n- " + text)
                    remaining -= 3 + len(text)
            if len(lines) >= count or remaining <= 3:
                break
        return title + "".join(lines) if lines else ""

    def standalone(self, instruction: str, data: dict) -> list[ChatMessage]:
        """An isolated task keeps the role but has no past turns or personal background."""
        return [
            *(message for message in self.build([], "") if message["content"]),
            {"role": "system", "content": instruction},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False, separators=(",", ":"))},
        ]

    def build(
        self, history: Sequence[Turn | TimedTurn], current: str, *, memory_context: str = "",
        self_context: str = "", bond_context: str = "", thoughts_context: str = "",
        now: datetime | None = None, time_awareness: TimeAwarenessSettings = TimeAwarenessSettings(),
    ) -> list[ChatMessage]:
        time_macros = None
        time_hint = ""
        separators: dict[int, ChatMessage] = {}
        if now is not None:
            now_ts = now.timestamp()
            previous = history[-1] if history else None
            idle = now_ts - previous.reply_ts if isinstance(previous, TimedTurn) else None
            time_macros = {
                "time": now.strftime("%H:%M"),
                "date": now.date().isoformat(),
                "weekday": WEEKDAYS[now.weekday()],
                "idle_duration": idle_duration(idle),
            }
            if time_awareness.enabled:
                gap = time_awareness.gap_minutes * 60
                time_hint = (
                    f"现在是 {time_macros['date']} {time_macros['weekday']} "
                    f"{day_period(now)} {time_macros['time']}。"
                )
                start = 0
                if idle is not None and idle > time_awareness.stale_hours * 3600:
                    start = max(0, len(history) - time_awareness.stale_keep_turns)
                previous = history[start - 1] if start else None
                history = history[start:]
                if idle is not None and idle > gap:
                    older = "上文是那时聊的，" if history else ""
                    time_hint += f"距离上次聊天已过了{time_macros['idle_duration']}。{older}先接住对方现在的话。"
                for index, turn in enumerate(history):
                    if isinstance(turn, TimedTurn) and (
                        (index == 0 and now_ts - turn.user_ts > gap)
                        or (isinstance(previous, TimedTurn) and turn.user_ts - previous.reply_ts > gap)
                    ):
                        local = datetime.fromtimestamp(turn.user_ts, now.tzinfo)
                        separators[index * 2] = {
                            "role": "system",
                            "content": f"（{local.month} 月 {local.day} 日 {day_period(local)} {local:%H:%M}）",
                        }
                    previous = turn
        render = partial(self.card.render, user=self.user, time_macros=time_macros)
        messages: list[ChatMessage] = []

        def system(text: str, renderer: Callable[[str], str] = render) -> None:
            if text.strip():
                messages.append({"role": "system", "content": renderer(text)})

        # 1. System prompt and optional preset.
        if self.preset is None or not self.preset.overrides_main:
            system(self.card.text("system_prompt"))
        if self.preset:
            for prompt in self.preset.relative_prompts:
                messages.append({"role": prompt.role, "content": render(prompt.content)})

        # 2–3. Character definition, self and bond.
        for name in ("description", "personality", "scenario"):
            system(self.card.text(name))
        render_background = partial(self.card.render, user=self.user)
        if self_context.strip():
            system("自我认识\n" + self_context.strip(), render_background)
        if bond_context.strip():
            system("我和 {{user}} 之间\n" + bond_context.strip(), render_background)

        recent = [message for turn in history for message in (turn.messages if isinstance(turn, TimedTurn) else turn)]
        current_message: ChatMessage = {"role": "user", "content": current}
        lore = select_lore(
            self.books,
            [*recent, current_message],
            render,
            scan_depth=self.lore_scan_depth,
            budget=self.lore_budget,
        )
        # 4. Post-character lore.
        for entry, content in lore:
            if entry.depth is None:
                messages.append({"role": "system", "content": content})
        # 5. Temporary memory context has already been rendered and budgeted.
        if memory_context:
            messages.append({"role": "system", "content": memory_context})
        # 6–7. Fixed examples and temporary thoughts.
        examples = self._examples
        if time_macros and TIME_MACRO.search(self.card.text("mes_example")):
            examples = self._render_examples(render)
        messages.extend(examples)
        if thoughts_context:
            messages.append({"role": "system", "content": thoughts_context})

        # 8. Preset depths count back from the end of chat, including the current message.
        chat = [*recent, current_message]
        insertions: dict[int, list[ChatMessage]] = {}

        def insert_at_depth(depth: int, role: str, content: str) -> None:
            index = max(0, len(chat) - depth)
            insertions.setdefault(index, []).append({"role": role, "content": content})

        for entry, content in lore:
            if entry.depth is not None:
                # World-book depths in this project exclude the current message.
                insert_at_depth(entry.depth + 1, entry.role, content)
        if self.preset:
            for prompt in self.preset.history_prompts:
                if prompt.depth is not None:
                    insert_at_depth(prompt.depth, prompt.role, render(prompt.content))

        # 9. The relative post-history slot precedes the current message.
        time_index = len(recent)
        post_history_message = None
        post_history = self.preset.post_history if self.preset else PresetPrompt("system", "")
        if post_history is not None:
            content = post_history.content
            card_post_history = self.card.text("post_history_instructions")
            if card_post_history.strip() and (self.preset is None or self.preset.allow_card_post_history):
                content = card_post_history.replace("{{original}}", content)
            if content.strip():
                depth = post_history.depth if post_history.depth is not None else 1
                time_index = min(time_index, max(0, len(chat) - depth))
                post_history_message = (depth, post_history.role, render(content))
        if time_hint:
            insertions.setdefault(time_index, []).append({"role": "system", "content": time_hint})
        if post_history_message is not None:
            insert_at_depth(*post_history_message)

        # 10. Include the current message at the end of chat history.
        for index, message in enumerate(chat):
            messages.extend(insertions.get(index, []))
            if index in separators:
                messages.append(separators[index])
            messages.append(message)
        messages.extend(insertions.get(len(chat), []))
        return messages
