"""A one-shot spoken answer without live chat state."""
import json
import re

from app.core.live_dialogue import models
from app.inner.prompt import PromptBuilder
from app.llm.deepseek import LLM, LLMError
from app.persona.card import Card


def valid_text(value: object, limit: int) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= limit and bool(value.strip())
            and not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", value))


async def role_answer(prompt: PromptBuilder, card: Card, llm: LLM, instruction: str, data: dict) -> str:
    role = PromptBuilder(card=card, user=prompt.user, example_budget=prompt.example_budget)
    flash, _ = models(llm)
    output = json.loads(await flash.complete(role.standalone(instruction, data), json_mode=True))
    if not isinstance(output, dict) or not valid_text(output.get("say"), 480):
        raise LLMError("单次回答无效")
    return output["say"].strip()
