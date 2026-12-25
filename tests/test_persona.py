import base64
import json
import zlib

import pytest

from app.persona import png
from app.persona.card import Card


def embed(keyword, doc, kind=b"tEXt"):
    encoded = base64.b64encode(json.dumps(doc, ensure_ascii=False).encode("utf-8"))
    if kind == b"zTXt":
        encoded = b"\0" + zlib.compress(encoded)
    elif kind == b"iTXt":
        encoded = b"\0\0\0\0" + encoded
    return png.make_chunk(kind, keyword + b"\0" + encoded)


def with_metadata(*metadata):
    image = png.blank_png()
    return image[:-12] + b"".join(metadata) + image[-12:]


@pytest.mark.parametrize("version,keyword", [(2, b"chara"), (3, b"ccv3")])
@pytest.mark.parametrize("source_type", ["json", "png"])
def test_card_import_export_roundtrip(tmp_path, card_document, version, keyword, source_type):
    card_document.update(spec=f"chara_card_v{version}", spec_version=f"{version}.0")
    if version == 3:
        card_document["data"]["assets"] = [{"uri": "ccdefault:", "type": "icon"}]
    source = tmp_path / f"source.{source_type}"
    if source_type == "json":
        source.write_text(json.dumps(card_document), encoding="utf-8")
    else:
        source.write_bytes(with_metadata(embed(keyword, card_document)))

    card = Card.load(source)
    assert card.document == card_document
    for target_type in ("json", "png"):
        target = tmp_path / f"export.{target_type}"
        card.export(target)
        assert Card.load(target).document == card_document


@pytest.mark.parametrize("kind", [b"tEXt", b"zTXt", b"iTXt"])
def test_embedding_prefers_v3_and_preserves_other_chunks(tmp_path, card_document, kind):
    newer = card_document | {"spec": "chara_card_v3", "spec_version": "3.0"}
    asset = b"chara-ext-asset_:test\0ZGF0YQ=="
    source = tmp_path / "source.png"
    source.write_bytes(with_metadata(
        embed(b"chara", card_document), embed(b"ccv3", newer, kind),
        png.make_chunk(b"tEXt", asset),
    ))
    card = Card.load(source)
    assert card.document == newer

    target = tmp_path / "result.png"
    card.export(target, self_text="仅写入扩展。")
    imported = Card.load(target)
    assert imported.data["description"] == newer["data"]["description"]
    assert imported.data["extensions"] == {
        "other_app": {"opaque": True},
        "personal_agent_self_md": "仅写入扩展。",
    }
    assert imported.data["extra_card_field"] == ["{{random}}", 12]
    assert "personal_agent_self_md" not in card.data["extensions"]
    assert (b"tEXt", asset) in list(png.chunks(target.read_bytes()))


def test_macros_only_substitute_char_and_user(card_document):
    card = Card(card_document)
    assert card.render("{{char}}、{{user}}、{{time}}、{{random:a,b}}", "阿友") == (
        "小雨、阿友、{{time}}、{{random:a,b}}"
    )
    assert card.render("{{user}}", "{{char}}") == "{{char}}"
    assert card.data["description"] == "{{char}} 和 {{user}} 是朋友。"
