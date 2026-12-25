"""Run independent Chinese memory-control cases from a YAML list."""

import argparse
import asyncio
import json
import shutil
from collections import Counter
from contextlib import closing
from datetime import date, datetime, time
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from app.config import load_settings
from app.core.messages import Message
from app.memory.store import Memory
from .adapter import CARD_ID, ROOT, START, WRITERS, Nearside
from .clients import Usage
from .run import make_writer, write_json


def seed(system: Nearside, case: dict):
    cfg = system.settings
    now = int(START.timestamp())
    dialogue = case.get("dialogue") or []
    for i, turn in enumerate(dialogue):
        mid = str(turn.get("source", f"d{i + 1}"))
        ts = now - 60 * (len(dialogue) - i)
        system.archive.append(Message("inner", "qq", "private", cfg.owner_id, mid, turn["user"], ts, False,
                                      card_id=CARD_ID))
        system.archive.append(Message("inner", "qq", "private", "assistant", mid + "-reply",
                                      turn["assistant"], ts, True, card_id=CARD_ID, reply_to=[mid]))
    # Seeded memories already represent the dialogue. Don't extract that history a second time.
    offsets = {name: offset for name, offset, _ in system.archive.pending_records({})}
    with system.store.extraction_transaction({}, offsets):
        pass
    for i, value in enumerate(case.get("memories") or []):
        item = {"text": value} if isinstance(value, str) else value
        day = date.fromisoformat(str(item.get("date", START.date())))
        stamp = int(datetime.combine(day, time.min, cfg.archive_timezone).timestamp())
        sources = item.get("source_msg_ids", [item.get("source", f"seed{i + 1}")])
        memory = Memory(item["text"], item.get("type", "fact"), stamp, tuple(map(str, sources)),
                        source_at=stamp, paused=item.get("paused", False))
        system.store.insert(memory, asyncio.run(system.embedder.embed(memory.text)))


def prepare_case(system: Nearside, case: dict):
    system.reset()
    seed(system, case)
    if case["tool"] == "ask":
        return system.store.control_candidates(CARD_ID, paused=None)


def run_case(system: Nearside, case: dict) -> dict:
    before = prepare_case(system, case)
    event = system.add_turn(case["message"], session=1, index=0)
    return score(system, case, before, event)


def score(system: Nearside, case: dict, before, event: dict) -> dict:
    system.flush()
    expected = case["tool"]
    calls = event["calls"]
    actual = [call["tool"] for call in calls] or ["none"]
    tool_ok = expected in actual
    if expected == "ask":
        tool_ok = any(c["result"]["status"] == "ask" for c in calls)
    memories = list(system.store.visible_memories(card_id=CARD_ID,
                                                 min_confidence=system.settings.extraction.min_confidence))
    history = system.archive.recent_turn_messages(
        system.settings.owner_id, 12, card_id=CARD_ID, excluded_source_ids=system.store.suppressed_source_ids(),
    )
    readable = [m.text for m in memories]
    context = readable + [m.text for inbound, reply in history for m in [*inbound, reply]]
    leaks = [v for v in case.get("hidden", []) if any(str(v) in text for text in context)]
    missing = [v for v in case.get("kept", []) if not any(str(v) in text for text in readable)]
    effect_ok = not leaks and not missing
    if expected == "ask":
        effect_ok = effect_ok and before == system.store.control_candidates(CARD_ID, paused=None)
    return {"id": case["id"], "expected": expected, "actual": actual,
            "passed": tool_ok and effect_ok, "effect_only": effect_ok and not tool_ok,
            "leaked": leaks, "missing": missing, **event}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path)
    parser.add_argument("--writer", choices=WRITERS[1:], default=WRITERS[1])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--fake", action="store_true")
    args = parser.parse_args()
    cases = yaml.safe_load(args.cases.read_text(encoding="utf-8"))
    totals, rows = {}, []
    passed, counts, effect_only = Counter(), Counter(), Counter()
    dest = args.out / "fake" if args.fake else args.out
    with TemporaryDirectory(prefix="zh-cases-") as tmp:
        shutil.copyfile(ROOT / "config.example.yaml", Path(tmp) / "config.yaml")
        cfg = load_settings(Path(tmp))
        try:
            with closing(make_writer(cfg, args.writer, Usage(totals, args.writer), args.fake)) as system:
                for case in cases:
                    row = run_case(system, case)
                    rows.append(row)
                    key = "不该触发" if row["expected"] == "none" else row["expected"]
                    counts[key] += 1
                    passed[key] += int(row["passed"])
                    effect_only[key] += int(row["effect_only"])
                    print(json.dumps(row, ensure_ascii=False), flush=True)
        finally:
            write_json(dest / "usage.json", totals)
    summary = {key: {"passed": passed[key], "effect_only": effect_only[key], "total": total}
               for key, total in counts.items()}
    for key, count in counts.items():
        print(f"{key}  {passed[key]}/{count}  效果对但工具不同 {effect_only[key]}")
    write_json(dest / f"{args.writer}.json", {"rows": rows, "summary": summary, "usage": totals})


if __name__ == "__main__":
    main()
