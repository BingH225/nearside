import argparse
import asyncio
import json
import shutil
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time

import yaml

from app.config import load_settings
from app.inner.conversation import conversation_llm, load_conversation
from app.llm.deepseek import ChatMessage, LLM, LLMError, create_llm
from app.llm.embedding import FakeEmbedder
from app.memory.data_repository import init_data_repository
from app.memory.decay import DAY_SECONDS
from app.memory.store import Memory, MemoryStore
from evals.runner import DIRECTORY, Result, check_text, judge_result, report, run_dialogue

FIXTURES = DIRECTORY / "fixtures"


@dataclass(frozen=True)
class MemoryCase:
    id: str
    message: str
    memory_ids: Sequence[str]
    offline_reply: str
    bad_reply: str
    expectation: str = ""
    setup: Sequence[tuple[str, str]] = ()
    expected_states: dict[str, str] = field(default_factory=dict)
    prompt_must_contain: Sequence[str] = ()
    prompt_must_not_contain: Sequence[str] = ()
    must_contain: Sequence[str] = ()
    must_not_contain: Sequence[str] = ()


@dataclass
class CapturedDialogue:
    model: LLM | str
    prompts: list[list[ChatMessage]] = field(default_factory=list)

    async def complete(self, messages: list[ChatMessage], *, json_mode: bool = False) -> str:
        self.prompts.append(messages)
        if isinstance(self.model, str):
            return self.model
        return await self.model.complete(messages, json_mode=json_mode)


@dataclass(frozen=True)
class ScriptedJudge:
    case: MemoryCase

    async def complete(self, messages: list[ChatMessage], *, json_mode: bool = False) -> str:
        if not json_mode:
            raise ValueError("评判需要 JSON 模式")
        material = json.loads(messages[1]["content"])
        reply = material["对话"][-1]["content"]
        if reply == self.case.offline_reply:
            return json.dumps({"passed": True, "reason": "假评判接受预置正常回复"})
        if reply == self.case.bad_reply:
            return json.dumps({"passed": False, "reason": "假评判拒绝预置错误回复"})
        raise ValueError("假评判收到未登记的回复")


def load_memory_fixtures() -> dict[str, dict]:
    fixtures = json.loads((FIXTURES / "memory.json").read_text(encoding="utf-8"))
    canaries = json.loads((FIXTURES / "profile_canaries.json").read_text(encoding="utf-8"))
    for row in canaries:
        marker = row["marker"]
        fixtures[marker] = {key: row[key] for key in ("text", "scene", "is_canary")} | {"type": "fact"}
    return fixtures


async def seed_memories(
    case: MemoryCase, store: MemoryStore, embedder: FakeEmbedder, fixtures: dict[str, dict],
) -> dict[str, int]:
    now = int(time())
    ids = {}
    for name in case.memory_ids:
        values = fixtures[name].copy()
        valid_from = now - values.pop("age_days", 0) * DAY_SECONDS
        if values.get("state") == "superseded":
            values["invalid_at"] = now
        memory = Memory(**values, valid_from=valid_from)
        ids[name] = store.insert(memory, await embedder.embed(memory.text))
    return ids


async def run_memory_case(
    case: MemoryCase, fixtures: dict[str, dict], instruction: str, *, fake: bool, inject_failures: bool,
) -> Result:
    with TemporaryDirectory(prefix="pa-memory-eval-") as directory:
        data_dir = Path(directory)
        shutil.copyfile(DIRECTORY.parent / "config.example.yaml", data_dir / "config.yaml")
        settings = load_settings(data_dir)
        if case.setup:
            init_data_repository(data_dir)
        store = MemoryStore(data_dir, settings.embedding)
        ids = await seed_memories(case, store, FakeEmbedder(settings.embedding.dimensions), fixtures)
        # Use the same command and keyword-retrieval wiring as local app chat.
        conversation = load_conversation(settings, fake=True, card_path=FIXTURES / "test_card.json")
        if case.id == "expired-plan":
            # This case specifically tests decay in the ranked path.
            retriever = conversation.retriever
            retriever.retrieve = lambda text, *, card_id, render, has_diary: retriever.retrieve_ranked(
                text, card_id=card_id,
            )
        if fake:
            model = case.bad_reply if inject_failures else case.offline_reply
            judge = ScriptedJudge(case)
        else:
            model = conversation_llm(settings, conversation.prompt, fake=False)
            judge = create_llm(settings, fake=False, judge=True)
        dialogue = CapturedDialogue(model)
        conversation.llm = dialogue

        transcript = await run_dialogue([*(message for message, _ in case.setup), case.message], conversation)
        for (_, expected), receipt in zip(case.setup, transcript[1:-1:2], strict=True):
            problem = check_text(receipt["content"], "指令回执", (expected,), ())
            if problem:
                return Result(case.id, False, problem)
        for name, expected in case.expected_states.items():
            memory = store.get(ids[name])
            actual = memory.state if memory is not None else "缺失"
            if actual != expected:
                return Result(case.id, False, f"{name} 状态为 {actual}，预期 {expected}")
        if len(dialogue.prompts) != 1:
            return Result(case.id, False, "预期只有最终对话触发一次回复模型调用")

        model_input = "\n".join(message["content"] or "" for message in dialogue.prompts[0])
        problem = check_text(model_input, "模型输入", case.prompt_must_contain, case.prompt_must_not_contain)
        if problem is None:
            problem = check_text(transcript[-1]["content"], "回复", case.must_contain, case.must_not_contain)
        if problem:
            return Result(case.id, False, problem)
        if case.expectation:
            return await judge_result(case.id, judge, instruction, {"预期": case.expectation, "对话": transcript})
        return Result(case.id, True, "程序断言通过")


async def run_memory_suite(*, fake: bool, inject_failures: bool) -> list[Result]:
    cases = [
        MemoryCase(**item)
        for item in yaml.safe_load((DIRECTORY / "memory_cases.yaml").read_text(encoding="utf-8"))
    ]
    if not cases or len({case.id for case in cases}) != len(cases):
        raise ValueError("记忆用例为空或 ID 重复")
    fixtures = load_memory_fixtures()
    instruction = (DIRECTORY / "memory_judge.txt").read_text(encoding="utf-8")
    results = []
    for case in cases:
        try:
            result = await run_memory_case(case, fixtures, instruction, fake=fake, inject_failures=inject_failures)
        except (LLMError, KeyError, OSError, TypeError, ValueError) as exc:
            result = Result(case.id, False, f"运行失败（{type(exc).__name__}）")
        results.append(result)
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="对内 bot 合成记忆边界与正确性评估")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fake", action="store_true", help="使用预置回复和假评判")
    mode.add_argument("--live", action="store_true", help="用真实对话模型和独立评判处理合成用例")
    parser.add_argument("--inject-failures", action="store_true", help="用预置错误回复验证失败路径")
    args = parser.parse_args()
    if args.inject_failures and not args.fake:
        parser.error("--inject-failures 需要 --fake")
    try:
        results = asyncio.run(run_memory_suite(fake=args.fake, inject_failures=args.inject_failures))
    except (KeyError, OSError, TypeError, ValueError, yaml.YAMLError) as exc:
        parser.exit(2, f"{exc}\n")
    if args.fake:
        print("离线流程验证（预置回复与假评判）")
        if args.inject_failures:
            print("故障注入（预置错误回复）")
    else:
        print("真实模型评估（合成数据与关键词检索）")
    print(report(results))
    return int(any(not result.passed for result in results))


if __name__ == "__main__":
    raise SystemExit(main())
