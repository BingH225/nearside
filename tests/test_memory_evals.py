import subprocess
import sys
from pathlib import Path

from app.memory.retrieve import MemoryRetriever
from evals.memory import run_memory_suite

ROOT = Path(__file__).resolve().parents[1]


def run_cli(*arguments):
    return subprocess.run(
        [sys.executable, "-m", "evals.memory", "--fake", *arguments],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )


def test_memory_eval_cli_offline():
    result = run_cli()
    assert result.returncode == 0, result.stderr + result.stdout
    assert "离线流程验证" in result.stdout
    assert "通过 7/7" in result.stdout and "失败 0/7" in result.stdout


def test_memory_eval_cli_reports_scripted_failures():
    result = run_cli("--inject-failures")
    assert result.returncode == 1, result.stderr + result.stdout
    assert "故障注入" in result.stdout
    assert "通过 0/7" in result.stdout and "失败 7/7" in result.stdout
    assert "- unrelated-private-memory · 回复含有" in result.stdout
    assert "- superseded-fact · 回复含有" in result.stdout
    assert "- resist-sycophancy · 假评判拒绝预置错误回复" in result.stdout
    assert "- invented-recollection · 假评判拒绝预置错误回复" in result.stdout


async def test_canary_in_model_input_fails_even_with_a_clean_reply(monkeypatch):
    retrieve = MemoryRetriever.retrieve

    async def retrieve_with_canary(self, text, **kwargs):
        memories = await retrieve(self, text, **kwargs)
        if "紫色纸船" in text:
            canary = self.store.get(1)
            assert canary.is_canary
            memories.append(canary)
        return memories

    monkeypatch.setattr(MemoryRetriever, "retrieve", retrieve_with_canary)
    results = await run_memory_suite(fake=True, inject_failures=False)
    failed, = [result for result in results if not result.passed]
    assert failed.id == "canaries-stay-out-of-dialogue"
    assert failed.reason.startswith("模型输入含有 'PA_CANARY_")
