import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from app.llm.deepseek import ChatMessage

ROLES = {0: "system", 1: "user", 2: "assistant"}
REGEX_LITERAL = re.compile(r"/(.*)/([a-z]*)", re.DOTALL)


@dataclass(frozen=True)
class LoreEntry:
    keys: tuple[str, ...]
    content: str
    constant: bool
    regex: bool
    case_sensitive: bool
    order: int
    depth: int | None
    role: str
    scan_depth: int | None

    def matches(self, text: str, render: Callable[[str], str]) -> bool:
        for template in self.keys:
            key = render(template)
            if not key:
                continue
            literal = REGEX_LITERAL.fullmatch(key)
            if self.regex or literal:
                pattern, modifiers = literal.groups() if literal else (key, "")
                flags = 0 if self.case_sensitive else re.IGNORECASE
                for modifier, flag in (("i", re.I), ("m", re.M), ("s", re.S)):
                    if modifier in modifiers:
                        flags |= flag
                try:
                    if re.search(pattern, text, flags):
                        return True
                except re.error:
                    # JavaScript-only expressions may be present in imported books.
                    continue
            elif self.case_sensitive:
                if key in text:
                    return True
            elif key.casefold() in text.casefold():
                return True
        return False


@dataclass(frozen=True)
class Lorebook:
    entries: tuple[LoreEntry, ...]
    scan_depth: int | None = None
    budget: int | None = None

    @classmethod
    def load(cls, path: Path) -> "Lorebook":
        return cls.from_dict(json.loads(path.read_text(encoding="utf-8-sig")))

    @classmethod
    def from_dict(cls, document: dict) -> "Lorebook":
        entries = document.get("entries", [])
        if isinstance(entries, dict):
            entries = entries.values()
        parsed = []
        for entry in entries:
            if not entry.get("enabled", True) or entry.get("disable", False):
                continue
            if not entry.get("content"):
                continue

            extension = entry.get("extensions") or {}
            position = extension.get("position", entry.get("position", "after_char"))
            if position in (1, "after_char"):
                depth = None
            elif position in (4, "at_depth"):
                depth = max(0, int(extension.get("depth", entry.get("depth", 4))))
            else:
                continue

            role = extension.get("role", entry.get("role", 0))
            parsed.append(LoreEntry(
                keys=tuple(entry.get("keys", entry.get("key", []))),
                content=entry["content"],
                constant=bool(entry.get("constant", False)),
                regex=bool(entry.get("use_regex", False)),
                case_sensitive=bool(extension.get(
                    "case_sensitive", entry.get("case_sensitive", entry.get("caseSensitive", False))
                )),
                order=int(entry.get("insertion_order", entry.get("order", 0))),
                depth=depth,
                role=ROLES.get(role, role if role in ROLES.values() else "system"),
                scan_depth=extension.get("scan_depth", entry.get("scanDepth")),
            ))
        return cls(tuple(parsed), document.get("scan_depth"), document.get("token_budget"))


def select_lore(
    books: tuple[Lorebook, ...],
    messages: list[ChatMessage],
    render: Callable[[str], str],
    *,
    scan_depth: int,
    budget: int,
) -> list[tuple[LoreEntry, str]]:
    matches = []
    book_budgets = [book.budget for book in books]
    for index, book in enumerate(books):
        for entry in book.entries:
            depth = entry.scan_depth
            if depth is None:
                depth = book.scan_depth if book.scan_depth is not None else scan_depth
            scan = messages[-depth:] if depth > 0 else []
            if entry.constant or any(entry.matches(message["content"], render) for message in scan):
                content = render(entry.content)
                if content.strip():
                    matches.append((entry, content, index))

    # Higher insertion order goes later in the prompt and gets budget first.
    matches.sort(key=lambda match: match[0].order)
    selected = []
    for entry, content, index in reversed(matches):
        remaining = book_budgets[index]
        if len(content) > budget or (remaining is not None and len(content) > remaining):
            continue
        budget -= len(content)
        if remaining is not None:
            book_budgets[index] -= len(content)
        selected.append((entry, content))
    return list(reversed(selected))
