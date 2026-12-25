import json
from dataclasses import dataclass
from pathlib import Path

PARAMETERS = {
    "temperature": "temperature",
    "top_p": "top_p",
    "frequency_penalty": "frequency_penalty",
    "presence_penalty": "presence_penalty",
    "openai_max_tokens": "max_tokens",
}
# These SillyTavern markers are filled by the corresponding prompt slots.
SLOTS = {
    "worldInfoBefore", "worldInfoAfter", "personaDescription", "charDescription",
    "charPersonality", "scenario", "dialogueExamples", "chatHistory",
}


@dataclass(frozen=True)
class PresetPrompt:
    role: str
    content: str
    depth: int | None = None


@dataclass(frozen=True)
class Preset:
    relative_prompts: tuple[PresetPrompt, ...]
    history_prompts: tuple[PresetPrompt, ...]
    post_history: PresetPrompt | None
    allow_card_post_history: bool
    overrides_main: bool
    parameters: dict

    @classmethod
    def load(cls, path: Path) -> "Preset":
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        prompts = data.get("prompts", [])
        orders = data.get("prompt_order", [])
        if orders:
            # 100001 is SillyTavern's global/default chat-completion prompt order.
            order = next(
                (row for row in orders if str(row["character_id"]) == "100001"),
                orders[0],
            )["order"]
        else:
            order = prompts

        by_id = {item["identifier"]: item for item in prompts}
        relative_prompts = []
        history_prompts = []
        post_history = PresetPrompt("system", "")
        allow_card_post_history = True
        overrides_main = False
        for item in order:
            identifier = item["identifier"]
            prompt = by_id.get(identifier, {})
            if not item.get("enabled", True) or not prompt.get("enabled", True):
                if identifier == "jailbreak":
                    post_history = None
                continue
            position = prompt.get("injection_position", 0)
            if identifier in SLOTS or prompt.get("marker") or position not in (0, 1):
                continue
            role = prompt.get("role") or "system"
            if role not in ("system", "user", "assistant"):
                continue
            depth = None
            if position == 1:
                depth = prompt.get("injection_depth")
                depth = max(0, depth) if type(depth) is int else 4
            content = prompt.get("content")
            entry = PresetPrompt(role, content if isinstance(content, str) else "", depth)
            if identifier == "jailbreak":
                post_history = entry
                allow_card_post_history = not prompt.get("forbid_overrides", False)
            elif entry.content.strip():
                (relative_prompts if depth is None else history_prompts).append(entry)
                overrides_main |= identifier == "main"
        if not overrides_main and isinstance(data.get("main_prompt"), str):
            main = data["main_prompt"]
            if main.strip() and not any(item["identifier"] == "main" for item in order):
                relative_prompts.insert(0, PresetPrompt("system", main))
                overrides_main = True

        parameters = {
            target: data[source]
            for source, target in PARAMETERS.items()
            if isinstance(data.get(source), (int, float)) and not isinstance(data[source], bool)
        }
        return cls(
            tuple(relative_prompts), tuple(history_prompts), post_history,
            allow_card_post_history, overrides_main, parameters,
        )
