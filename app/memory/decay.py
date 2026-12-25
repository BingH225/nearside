import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.config import RetrievalSettings

if TYPE_CHECKING:
    from app.memory.store import Memory


DAY_SECONDS = 86_400
RECALL_COOLDOWN_SECONDS = 60 * 60
RECALL_GAIN = 0.05


@dataclass(frozen=True)
class Decay:
    strength: float
    checkpoint_strength: float
    checkpoint_at: int | None
    recall_count: int


def decay_memory(memory: "Memory", now: int, config: RetrievalSettings) -> Decay:
    anchor = max(t for t in (memory.valid_from, memory.last_recalled_at, memory.decayed_at) if t is not None)
    # Plans use valid_from as the start proxy until an actual plan date is stored separately.
    base_days = config.decay_days[memory.type] * (1 + max(0, 2 * memory.importance - 1))
    threshold = config.dormant_threshold
    count = memory.recall_count
    checkpoint_strength = memory.strength

    def factor(seconds: int, recalls: int) -> float:
        duration = base_days * (1 + 0.5 * math.log2(1 + recalls))
        return threshold ** (seconds / DAY_SECONDS / duration)

    # Keep the daily cadence anchored to valid_from, even when strength was just reinforced.
    first_day = (anchor - memory.valid_from) // DAY_SECONDS
    last_day = (now - memory.valid_from) // DAY_SECONDS
    days = max(0, last_day - first_day)
    checkpoint_at = memory.valid_from + last_day * DAY_SECONDS if days else None
    for day in range(first_day + 1, first_day + 1 + min(days, count.bit_length())):
        next_checkpoint = memory.valid_from + day * DAY_SECONDS
        checkpoint_strength *= factor(next_checkpoint - anchor, count)
        count //= 2
        anchor = next_checkpoint
    if checkpoint_at is not None and checkpoint_at > anchor:
        checkpoint_strength *= factor(checkpoint_at - anchor, count)
        anchor = checkpoint_at
    strength = checkpoint_strength * factor(max(0, now - anchor), count)
    return Decay(strength, checkpoint_strength, checkpoint_at, count)
