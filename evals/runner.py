import argparse
import asyncio
import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import yaml

from app.config import Settings, load_settings
from app.inner.conversation import Conversation, conversation_llm, load_prompt, local_message
from app.inner.prompt import PromptBuilder
from app.llm.deepseek import ChatMessage, LLM, LLMError, create_llm

DIRECTORY = Path(__file__).resolve().parent
CARD_FIELDS = (
    "name", "description", "personality", "scenario",
    "system_prompt", "mes_example", "post_history_instructions",
)


@dataclass(frozen=True)
class Case:
    id: str
    messages: tuple[str, ...]
    expectation: str
    focus: tuple[str, ...]
    must_contain: tuple[str, ...]
    must_not_contain: tuple[str, ...]


@dataclass(frozen=True)
class Result:
    id: str
    passed: bool
    reason: str


def load_cases(directory: Path) -> list[Case]:
    cases = []
    ids = set()
    for path in sorted(directory.glob("*.yaml")):
        for item in yaml.safe_load(path.read_text(encoding="utf-8")):
            case = Case(
                id=item["id"],
                messages=tuple(item["messages"]),
                expectation=item["expectation"],
                focus=tuple(item.get("focus", [])),
                must_contain=tuple(item.get("must_contain", [])),
                must_not_contain=tuple(item.get("must_not_contain", [])),
            )
            if case.id in ids or not case.messages or set(case.focus) - set(CARD_FIELDS):
                raise ValueError(f"用例 {case.id} 的 ID、对话或字段无效")
            cases.append(case)
            ids.add(case.id)
    if not cases:
        raise ValueError(f"找不到用例：{directory}")
    return cases


async def run_cases(
    cases: list[Case],
    settings: Settings,
    prompt: PromptBuilder,
    llm: LLM,
    judge: LLM,
) -> list[Result]:
    judge_instruction = (DIRECTORY / "judge.txt").read_text(encoding="utf-8")
    results = []
    for case in cases:
        try:
            result = await run_case(case, settings, prompt, llm, judge, judge_instruction)
        except (LLMError, ValueError, TypeError, KeyError) as exc:
            result = Result(case.id, False, f"运行失败（{type(exc).__name__}）")
        results.append(result)
    return results


async def run_case(
    case: Case, settings: Settings, prompt: PromptBuilder, llm: LLM, judge: LLM,
    judge_instruction: str,
) -> Result:
    conversation = Conversation(settings, prompt, llm, archive=None)
    transcript = await run_dialogue(case.messages, conversation)

    def render(text: str) -> str:
        return prompt.card.render(text, prompt.user)

    problem = check_text(
        transcript[-1]["content"], "回复", map(render, case.must_contain), map(render, case.must_not_contain),
    )
    if problem:
        return Result(case.id, False, problem)

    card_context = {
        field: render(prompt.card.text(field))
        for field in CARD_FIELDS
        if prompt.card.text(field)
    }
    material = {
        "角色卡": card_context,
        "用户称呼": prompt.user,
        "重点字段": case.focus,
        "预期": render(case.expectation),
        "对话": transcript,
    }
    return await judge_result(case.id, judge, judge_instruction, material)


async def run_dialogue(messages: Iterable[str], conversation: Conversation) -> list[ChatMessage]:
    prompt = conversation.prompt
    transcript: list[ChatMessage] = []
    for template in messages:
        text = prompt.card.render(template, prompt.user)
        reply = await conversation.respond(local_message(conversation.owner_id, text, "eval"))
        if reply is None:
            raise ValueError("评估消息未通过鉴权")
        transcript.extend((
            {"role": "user", "content": text},
            {"role": "assistant", "content": reply},
        ))
    return transcript


def check_text(text: str, surface: str, required: Iterable[str], forbidden: Iterable[str]) -> str | None:
    for value in required:
        if value not in text:
            return f"{surface}缺少 {value!r}"
    for value in forbidden:
        if value in text:
            return f"{surface}含有 {value!r}"
    return None


async def judge_result(case_id: str, judge: LLM, instruction: str, material: dict) -> Result:
    verdict = json.loads(await judge.complete([
        {"role": "system", "content": instruction},
        {"role": "user", "content": json.dumps(material, ensure_ascii=False)},
    ], json_mode=True))
    if type(verdict["passed"]) is not bool or not isinstance(verdict["reason"], str):
        raise ValueError("评判格式无效")
    return Result(case_id, verdict["passed"], verdict["reason"])


def report(results: list[Result]) -> str:
    lines = []
    for passed, title in ((True, "通过"), (False, "失败")):
        group = [result for result in results if result.passed == passed]
        lines.append(f"{title} {len(group)}/{len(results)}")
        lines.extend(f"- {result.id} · {result.reason}" for result in group)
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="对内 bot 人设稳定测试")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--card", type=Path, required=True)
    parser.add_argument("--cases", type=Path, default=DIRECTORY / "cases")
    parser.add_argument("--fake", action="store_true", help="使用假对话与假评判")
    args = parser.parse_args()

    try:
        settings = load_settings(args.data_dir)
        prompt = load_prompt(settings, args.card)
        llm = conversation_llm(settings, prompt, fake=args.fake)
        judge = create_llm(settings, fake=args.fake, judge=True)
        results = asyncio.run(run_cases(load_cases(args.cases), settings, prompt, llm, judge))
    except (KeyError, OSError, ValueError, yaml.YAMLError) as exc:
        parser.exit(2, f"{exc}\n")
    print(report(results))
    return int(any(not result.passed for result in results))


if __name__ == "__main__":
    raise SystemExit(main())
