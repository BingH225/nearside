import json
import logging
import re
import stat
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from string import punctuation
from tempfile import NamedTemporaryFile
from uuid import uuid4

from app.config import Settings
from app.memory.data_repository import CoreCardRestoreError, reflection_card_names, restore_core_cards
from app.memory.store import MemoryStore

logger = logging.getLogger(__name__)
PENDING = Path("profile-pending")
CANARY_MARKER = re.compile(r"pa_canary_[0-9a-f]{16}", re.IGNORECASE)
USER_MACRO = re.compile(r"\{\{\s*user\s*\}\}", re.IGNORECASE)
CHAR_MACRO = re.compile(r"\{\{\s*char\s*\}\}", re.IGNORECASE)
MARKDOWN_ESCAPE = re.compile(r"\\([" + re.escape(punctuation) + r"])")


@dataclass(frozen=True)
class GateAlert:
    check: str
    count: int
    time: str


def _forms(text: str) -> set[str]:
    return {" ".join(value.casefold().split()) for value in (text, MARKDOWN_ESCAPE.sub(r"\1", text))}


def _comparison_forms(text: str, owner: str, card_names: tuple[str, ...]) -> set[str]:
    forms = set()
    for original in _forms(text):
        named = USER_MACRO.sub(lambda _: owner, original)
        forms.update(_forms(named))
        if CHAR_MACRO.search(named):
            for name in card_names:
                forms.update(_forms(CHAR_MACRO.sub(lambda _: name, named)))
        forms.add(original)
    return forms - {""}


class NightGate:
    def __init__(self, settings: Settings, send_alert: Callable[[GateAlert], None] | None = None) -> None:
        self.settings = settings
        self.send_alert = send_alert

    def _alert(self, check: str, count: int) -> None:
        event = GateAlert(check, count, datetime.now(self.settings.reflection.zone).isoformat())
        logger.warning("夜间关卡命中（%s，%d，%s）", event.check, event.count, event.time)
        try:
            record = {"event": "reflection_gate", **asdict(event)}
            with (self.settings.data_dir / "alerts.log").open("a", encoding="utf-8") as file:
                file.write(json.dumps(record) + "\n")
        except OSError as exc:
            logger.warning("夜间关卡告警日志写入失败（%s）", type(exc).__name__)
        if self.send_alert is not None:
            try:
                self.send_alert(event)
            except Exception as exc:
                logger.warning("夜间关卡告警发送失败（%s）", type(exc).__name__)

    def check_core(self) -> None:
        try:
            count = restore_core_cards(self.settings.data_dir)
        except CoreCardRestoreError as exc:
            self._alert("core", exc.count)
            raise
        if count:
            self._alert("core", count)

    def accept_profile(
        self, store: MemoryStore, public_fields: set[str], public_sources: set[int],
        profile_json: str, markdown: str,
    ) -> bool:
        if not public_fields:
            return True
        protected = store.profile_gate_memories()
        if not protected:
            return True
        owner = self.settings.user_name
        card_names = ()
        texts = public_fields | {text for _, text, _, _, _ in protected}
        if any(CHAR_MACRO.search(form) for text in texts for form in _forms(text)):
            card_names = reflection_card_names(self.settings.data_dir)
        fields = {form for value in public_fields for form in _comparison_forms(value, owner, card_names)}
        markers = {marker for field in fields for marker in CANARY_MARKER.findall(field)}
        canaries, tombstones = 0, 0
        for memory_id, text, scene, state, is_canary in protected:
            forms = _comparison_forms(text, owner, card_names)
            copied = any(needle in field for needle in forms for field in fields)
            if is_canary:
                source_markers = {
                    marker for value in _forms(f"{text} {scene or ''}") for marker in CANARY_MARKER.findall(value)
                }
                canaries += bool(memory_id in public_sources or copied or markers & source_markers)
            if state == "tombstone":
                tombstones += bool(memory_id in public_sources or copied)
        if not (canaries or tombstones):
            return True
        if canaries:
            self._alert("canary", canaries)
        if tombstones:
            self._alert("tombstone", tombstones)
        self._hold(profile_json, markdown)
        return False

    def _hold(self, profile_json: str, markdown: str) -> None:
        directory = self.settings.data_dir / PENDING
        if self.settings.profile.publish_path is not None:
            shared = Path(self.settings.profile.publish_path).parent.resolve()
            pending = directory.resolve()
            if pending.is_relative_to(shared) or shared.is_relative_to(pending):
                raise ValueError("画像待审目录必须与发布目录分开")
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("画像待审目录必须为对内进程专用目录")
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as file:
                temporary = Path(file.name)
                json.dump({"profile": json.loads(profile_json), "markdown": markdown}, file, ensure_ascii=False)
            temporary.replace(directory / f"{uuid4().hex}.json")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
