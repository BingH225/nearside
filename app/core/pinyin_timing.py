"""Deterministic mobile Pinyin timing estimates shared by both sides of the lab."""
import re

from pypinyin import lazy_pinyin

SPEEDS = (45, 65, 90)
DEFAULT_CPM = 65
REPLY_CPM = 45
_HAN_CHAR = r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]"
HAN = re.compile(_HAN_CHAR + "+")


def typing_seconds(text: str, cpm: int = DEFAULT_CPM) -> float:
    """Approximate composition through Send. CPM includes choosing candidates."""
    if cpm not in SPEEDS:
        raise ValueError("unknown typing speed")
    units = 0.0
    for match in HAN.finditer(text):
        word = match.group()
        letters = sum(map(len, lazy_pinyin(word)))
        # Blend full spelling with a typical three-key syllable to allow for prediction.
        units += (len(word) + letters / 3) / 2
    for ch in HAN.sub("", text):
        if ch not in ("\ufe0f", "\u200d"):
            units += 1/3 if ch.isascii() or ch in "，。？！：、…“”" else 1
    return round(max(1.2, 0.35 + units * 60 / cpm), 3)


# Display batches approximate IME conversions, independent of API token boundaries.
_BATCH = re.compile(_HAN_CHAR + r"{1,2}|[a-zA-Z0-9]{1,3}|.", re.DOTALL)


def reply_plan(text: str, cpm: int = REPLY_CPM, *, followup=False) -> list[tuple[float, int]]:
    """Seconds after the draft becomes available and the corresponding text offset."""
    if not text:
        return []
    # Read / switch from the previous bubble, then compose. Include a short
    # hesitation at clause boundaries, but never split punctuation from its word.
    elapsed = 0.45 if followup else 0.8
    typing = typing_seconds(text, cpm)
    batches = []
    for match in _BATCH.finditer(text):
        piece = match.group()
        elapsed += typing * len(piece) / len(text)
        if batches and (piece.isspace() or piece in "，。！？、：；…,.!?:;"):
            batches[-1] = (round(elapsed, 3), match.end())
            if not piece.isspace() and match.end() < len(text):
                elapsed += 0.55
        else:
            batches.append((round(elapsed, 3), match.end()))
    return batches


def reply_seconds(text: str, cpm: int = REPLY_CPM, *, followup=False) -> float:
    return reply_plan(text, cpm, followup=followup)[-1][0]
