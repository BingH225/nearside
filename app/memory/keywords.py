import re
import unicodedata
import warnings

with warnings.catch_warnings():
    warnings.simplefilter("ignore", SyntaxWarning)
    import jieba

from app.persona.card import MACRO

HAN = r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af]"
HAN_RUN = re.compile(rf"({HAN}+)")
WORD = re.compile(r"[^\W_]+")


def keyword_tokens(text: str) -> list[str]:
    text = MACRO.sub(" ", unicodedata.normalize("NFKC", text).casefold())
    tokens = []
    for index, segment in enumerate(HAN_RUN.split(text)):
        if index % 2:
            tokens.extend(jieba.cut(segment, HMM=False))
            tokens.extend(segment[i : i + 2] for i in range(len(segment) - 1))
        else:
            tokens.extend(WORD.findall(segment))
    return tokens


def content_terms(text: str) -> set[str]:
    return {token for token in keyword_tokens(text) if len(token) > 1}


def matching_turns(query: str, turns: list[str], signals: tuple[str, ...]) -> list[str]:
    """A recall cue by itself is not evidence for a particular topic."""
    for signal in signals:
        query = query.replace(signal, " ")
    hints = content_terms(query)
    if not hints:
        return turns
    return [turn for turn in turns if hints & content_terms(turn)] or turns
