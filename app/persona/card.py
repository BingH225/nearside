import base64
import copy
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from app.persona import png

SPECS = {"chara_card_v2": b"chara", "chara_card_v3": b"ccv3"}
TIME_MACRO = re.compile(r"\{\{(time|date|weekday|idle_duration)\}\}")
MACRO = re.compile(r"\{\{(char|user|time|date|weekday|idle_duration)\}\}")


@dataclass(frozen=True)
class Card:
    document: dict
    portrait: bytes | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.document, dict) or self.document.get("spec") not in SPECS:
            raise ValueError("需要 Character Card V2 或 V3")
        if not isinstance(self.document.get("data"), dict) or not self.text("name").strip():
            raise ValueError("角色卡缺少 data.name")

    @property
    def data(self) -> dict:
        return self.document["data"]

    def text(self, field: str) -> str:
        value = self.data.get(field)
        return value if isinstance(value, str) else ""

    def render(self, template: str, user: str, *, time_macros: Mapping[str, str] | None = None) -> str:
        values = {"char": self.text("name"), "user": user, **(time_macros or {})}
        return MACRO.sub(lambda match: values.get(match[1], match[0]), template)

    @classmethod
    def load(cls, path: Path) -> "Card":
        if path.suffix.lower() == ".json":
            return cls(json.loads(path.read_text(encoding="utf-8-sig")))
        if path.suffix.lower() != ".png":
            raise ValueError("角色卡文件需要 .json 或 .png 后缀")

        portrait = path.read_bytes()
        metadata = {}
        for kind, block in png.chunks(portrait):
            key = block.partition(b"\0")[0]
            if kind in png.TEXT_CHUNKS and key in png.CARD_KEYS:
                metadata[key] = (kind, block)
        for key in (b"ccv3", b"chara"):
            if key in metadata:
                encoded = png.text_value(*metadata[key])
                return cls(json.loads(base64.b64decode(encoded)), portrait)
        raise ValueError("PNG 没有内嵌角色卡")

    def export(
        self, path: Path, *, portrait: Path | None = None, self_text: str | None = None
    ) -> None:
        document = self.document
        if self_text is not None:
            document = copy.deepcopy(document)
            extensions = document["data"].setdefault("extensions", {})
            extensions["personal_agent_self_md"] = self_text

        serialized = json.dumps(document, ensure_ascii=False, indent=2)
        if path.suffix.lower() == ".json":
            path.write_text(serialized + "\n", encoding="utf-8")
            return
        if path.suffix.lower() != ".png":
            raise ValueError("导出文件需要 .json 或 .png 后缀")

        image = portrait.read_bytes() if portrait else self.portrait or png.blank_png()
        key = SPECS[document["spec"]]
        metadata = png.make_chunk(
            b"tEXt", key + b"\0" + base64.b64encode(serialized.encode("utf-8"))
        )
        output = bytearray(png.SIGNATURE)
        for kind, block in png.chunks(image):
            if kind in png.TEXT_CHUNKS and block.partition(b"\0")[0] in png.CARD_KEYS:
                continue
            if kind == b"IEND":
                output.extend(metadata)
            output.extend(png.make_chunk(kind, block))
        path.write_bytes(output)
