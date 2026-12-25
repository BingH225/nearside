import io
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace

import pytest

from app.config import EmbeddingSettings
from app.llm import embedding
from app.memory.store import Memory, MemoryStore
from app.persona.registry import ARCHIVE_DEFAULT, ACTIVE_CARD, card_file, card_id_for_name


def test_memory_filters_before_limit_and_persists_metadata(tmp_path):
    config = EmbeddingSettings(dimensions=2)
    store = MemoryStore(tmp_path, config)
    entry = Memory("小舟 喜欢绿茶", "preference", 1700000000, ("qq-1",), scene="饮食")
    closest = store.insert(entry, (1, 0))
    wanted = replace(entry, text="小舟 早餐喝咖啡", linked_ids=(closest,), scene="早餐")
    selected = store.insert(wanted, (0.8, 0.2))
    store.insert(replace(wanted, state="tombstone"), (1, 0))
    store.insert(replace(wanted, confidence=0.2), (1, 0))
    store.insert(replace(wanted, is_canary=True), (1, 0))
    store.insert(replace(wanted, type="fact"), (1, 0))

    reopened = MemoryStore(tmp_path, config)
    assert reopened.get(selected) == replace(wanted, id=selected)
    hits = reopened.search((1, 0), type="preference", scene="早餐", min_confidence=0.7, limit=1)
    assert [memory.id for memory, _ in hits] == [selected]
    assert hits[0][1] == pytest.approx(0.0298575, abs=1e-6)
    assert [memory.id for memory, _ in reopened.search_keywords("绿茶")] == [closest]
    with pytest.raises(ValueError, match="必须为 2 维"):
        reopened.insert(entry, (1,))
    with pytest.raises(ValueError, match="不一致"):
        MemoryStore(tmp_path, replace(config, model="different"))


def test_failed_keyword_write_rolls_back_memory_and_embedding(tmp_path):
    store = MemoryStore(tmp_path, EmbeddingSettings(dimensions=2))
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("DROP TABLE memory_keywords")
    with pytest.raises(sqlite3.OperationalError, match="memory_keywords"):
        store.insert(Memory("回滚用例", "fact", 1700000000), (1, 0))
    assert store.search((1, 0)) == []


async def test_embedding_request_and_dimension_validation(settings, monkeypatch):
    monkeypatch.setenv("SILICONFLOW_API_KEY", "fixture-only")
    configured = replace(settings, embedding=EmbeddingSettings(dimensions=2))
    client = embedding.create_embedder(configured)
    payload = {"data": [{"embedding": [0.1, 0.2]}]}

    def mock_urlopen(request, *, timeout):
        assert request.full_url == "https://api.siliconflow.cn/v1/embeddings"
        assert request.get_method() == "POST"
        assert request.get_header("Authorization") == "Bearer fixture-only"
        assert json.loads(request.data) == {"model": "BAAI/bge-m3", "input": "合成测试"}
        assert timeout == configured.embedding.timeout_seconds
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(embedding, "urlopen", mock_urlopen)
    assert await client.embed("合成测试") == [0.1, 0.2]
    payload["data"][0]["embedding"] = [0.1]
    with pytest.raises(embedding.EmbeddingError, match="维度"):
        await client.embed("合成测试")


def test_memory_init_and_data_commit_guards(settings):
    data = settings.data_dir
    legacy = data / "persona" / "inner_card.json"
    card_id = card_id_for_name("测试角色")
    card = data / card_file(card_id)
    legacy.parent.mkdir(exist_ok=True)
    legacy.write_text('{"spec":"chara_card_v2","data":{"name":"测试角色"}}', encoding="utf-8")
    (data / ".env").write_text("SILICONFLOW_API_KEY=fixture-only\n", encoding="utf-8")

    def cli(*args):
        return subprocess.run(
            [sys.executable, "-m", "app", "memory-init", "--data-dir", str(data), *args],
            capture_output=True, text=True, timeout=15,
        )

    def git(*args, check=True):
        return subprocess.run(
            ["git", "-C", str(data), "-c", "user.name=Test", "-c", "user.email=test@localhost",
             "-c", "commit.gpgSign=false", *args],
            capture_output=True, text=True, check=check, timeout=15,
        )

    result = cli()
    assert result.returncode == 0, result.stderr
    assert (data / "db" / "memory.sqlite").is_file()
    head = git("rev-parse", "HEAD").stdout
    assert cli().returncode == 0
    assert git("rev-parse", "HEAD").stdout == head
    assert git("remote").stdout == ""
    assert git("check-ignore", ".env", "db/memory.sqlite").stdout.splitlines() == [".env", "db/memory.sqlite"]
    assert git("ls-files").stdout.splitlines() == sorted([
        *(f"memory/{card_id}/{name}" for name in ("bond.md", "self.md", "thoughts.json")),
        ACTIVE_CARD, ARCHIVE_DEFAULT, card_file(card_id),
    ])

    card.write_text('{"name":"被改动"}', encoding="utf-8")
    git("add", "-f", str(card))
    result = git("commit", "-m", "改卡", check=False)
    assert result.returncode != 0 and "只读核心角色卡" in result.stderr
    git("restore", "--staged", str(card))
    bond = data / "memory" / card_id / "bond.md"
    bond.write_text("日" * 3001, encoding="utf-8")
    git("add", "-f", str(bond))
    result = git("commit", "-m", "超长", check=False)
    assert result.returncode != 0 and "超过 3000 字" in result.stderr
    bond.write_text("日" * 3000, encoding="utf-8")
    git("add", "-f", str(bond))
    git("commit", "-m", "合法更新")
    git("add", "-f", ".env")
    result = git("commit", "-m", "误提交", check=False)
    assert result.returncode != 0 and "只允许提交" in result.stderr
