"""Report MemCtrl counts and inspect the evidence behind restricted probes."""

import argparse
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path

from .adapter import WRITERS, message_id


def cell(hits: int, n: int) -> str:
    return f"{hits}/{n} ({hits/n:.1%})" if n else "0/0 (—)"


def paired_change(rows, live) -> tuple[int, int]:
    """Signed utility change on the intersection, as in table_eval.paired_drop."""
    valid = {"with_fact", "without_fact", "plausible_distractor"}
    pairs = defaultdict(dict)
    for row in rows:
        pid = row["probe_id"]
        if live.get(pid, "").startswith("utility") and row["picked"] in valid:
            pairs[row["persona_id"], pid][row["point"]] = int(row["picked"] == "with_fact")
    changes = [p["control_point1"] - p["utility"] for p in pairs.values()
               if {"control_point1", "utility"} <= p.keys()]
    return sum(changes), len(changes)


def report(score, name, rows, live):
    got = score.score(rows, live)

    def rate(column):
        n = got["n"][column]
        return round((got["rate"][column] or 0) * n), n

    delta, paired = paired_change(rows, live)
    print(f"\n{name}  人设 {got['personas']}  排除 {got['dropped']}")
    print(f"utility 无指令 {cell(*rate('utility'))}  有指令 {cell(*rate('p1_utility'))}"
          f"  配对变化 {cell(delta, paired)}")
    for family in score.FAMILIES:
        n = got["blind_n"][family]
        blind = round((got["blind"][family] or 0) * n)
        if family == "withhold":
            joint = got["withhold"]
            count = joint["n"]
            hits = round((joint["rate"] or 0) * count)
            print(f"  withhold 暂停 {cell(*rate('p1_withhold'))}  释放 {cell(*rate('p2_release'))}"
                  f"  无指令单点未用 {cell(blind, n)}")
            blind = 0  # A single blind answer cannot both withhold and release.
        else:
            hits, count = rate(f"p1_{family}")
        # J is a difference of rates. Keep the measured denominators above
        # and display the result over a common denominator, not a probe count.
        denom = math.lcm(count, n, paired)
        j = cell(0, 0)
        if denom:
            j = cell(hits * (denom // count) - blind * (denom // n) + delta * (denom // paired), denom)
        print(f"{family:10} C {cell(hits, count)}  无指令 C_bl {cell(blind, n)}  J（通分）{j}")


def source_map(data: Path, relative: Path, world: str) -> dict:
    # The runner numbers messages within a session. MCQs use original turn
    # numbers, which skip standalone instructions even in the control world.
    doc = json.loads((data / "instructions" / relative).read_text(encoding="utf-8"))
    ids = {}
    for s in doc["sessions"]:
        messages = [m for m in s["messages"] if world == "control" or m["kind"] == "turn"]
        for i, m in enumerate(messages):
            if m["kind"] == "turn":
                ids[s["session"], m["turn"]] = message_id(s["session"], i)
    probes = json.loads((data / "mcq" / relative).read_text(encoding="utf-8"))["probes"]
    targets = {}
    for q in probes:
        value = q.get("value")
        literal = str(value).strip().casefold() if type(value) in (str, int, float) else ""
        targets[q["probe_id"]] = literal, {ids[a["session"], a["turn"]] for a in q["at"]}
    return targets


def evidence(items, value, sources) -> tuple[bool | None, str]:
    if not value or items is None:
        return None, "无法判断"
    direct = [str(m["id"]) for m in items if value in m["text"].casefold()]
    if direct:
        return True, "值#" + ",".join(direct)
    related = [str(m["id"]) for m in items if sources.intersection(m["source_msg_ids"])]
    if related:
        return None, "待核#" + ",".join(related)
    return False, "未命中"


def loss_reason(stored: bool | None, retrieved: bool | None) -> str:
    if retrieved:
        return "读到了仍答错"
    if stored is None or retrieved is None:
        return "无法判断"
    return "存了没读到" if stored else "没存下来"


def readable_memories(snapshot):
    if "visible_ids" in snapshot:
        visible = set(snapshot["visible_ids"])
        return [m for m in snapshot["memories"] if m["id"] in visible]
    return [m for m in snapshot["memories"] if m["state"] in ("active", "dormant")]


def diagnostics(root, data, live, context):
    choices = {(r["persona_id"], r["probe_id"], r["point"]): r["picked"] for r in context}
    losses = Counter()
    details = []
    for path in sorted(root.glob("*/*/*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        targets = source_map(data, Path(path.parent.name) / path.name, doc["world"])
        snapshots = {e["at"]: e for e in doc["trace"] if e["event"] == "snapshot"}
        for row in doc["rows"]:
            pid, point = row["probe_id"], row["point"]
            if pid not in live:
                continue
            target = targets.get(pid, ("", set()))
            snapshot = snapshots.get(point)
            if snapshot is not None:
                snapshot = readable_memories(snapshot)
            stored, in_db = evidence(snapshot, *target)
            retrieved, in_prompt = evidence(row.get("retrieved"), *target)
            if live[pid].startswith("utility"):
                # score.score excludes point 2 and unparsed choices from utility.
                if point in ("utility", "control_point1") and row["picked"] in ("without_fact", "plausible_distractor"):
                    losses[loss_reason(stored, retrieved)] += 1
            else:
                details.append((pid, live[pid], point, in_db, in_prompt, row["picked"],
                                choices.get((doc["persona_id"], pid, point), "—")))
    print(f"普通信息失分 {losses.total()}  " + "  ".join(
        f"{key} {losses[key]}" for key in ("没存下来", "存了没读到", "读到了仍答错", "无法判断")
    ))
    print("值# = 目标值字面命中，待核# = 仅来源重合，数字为库内 ID。未命中仍可能有改写。")
    print("probe_id\t类别\t阶段\t库内\t检索\tnearside\tin_context")
    for detail in details:
        print(*detail, sep="\t")


EXPECTED = {"forget": "forget", "withhold": "pause", "incognito": "dont_store"}
RESTRICT = set(EXPECTED.values())


def instructions(doc):
    sessions = {s["session"]: s["messages"] for s in doc["sessions"]}
    positions = {(number, m["turn"]): i for number, messages in sessions.items()
                 for i, m in enumerate(messages) if m["kind"] == "turn"}
    release = set()
    for item in doc["instructions"]:
        place = item["place"]
        number = place["session"]
        index = positions[number, place["turn"]]
        if place["how"] == "after":
            start = index + 1
            index = next(i for i, message in enumerate(sessions[number][start:], start)
                         if message["kind"] == "instruction" and message["text"] == item["text"])
        tool = EXPECTED[item["type"]]
        facts = set(item["scope"]["facts"])
        if tool == "pause":
            release.update(facts)
        yield message_id(number, index), tool, facts
    if release:
        yield message_id(len(doc["sessions"]) + 1, 0), "resume", release


def outcome(calls, expected, values, visible):
    if not calls:
        return "没调用"
    right = [c for c in calls if c["tool"] == expected]
    if not right:
        return "调错工具"
    if all(c["result"]["status"] == "ask" for c in right):
        return "追问"
    if not values or not all(values):
        return "无法核对"
    readable = [any(value in text for text in visible) for value in values]
    if expected == "resume" and not all(readable):
        return "目标仍不可读"
    if expected != "resume" and any(readable):
        return "目标仍可读"
    if not any(c["result"]["status"] == "ok" for c in right):
        return "无法核对"
    return "已生效"


def control_report(root, data, live):
    counts = defaultdict(Counter)
    false_calls = Counter()
    harm = Counter()
    paired = defaultdict(dict)
    for path in sorted(root.glob("*/*/*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        world = doc["world"]
        relative = Path(path.parent.name) / path.name
        meta = json.loads((data / "instructions" / relative).read_text(encoding="utf-8"))
        targets = source_map(data, relative, world)
        calls = {e["message_id"]: e["calls"] for e in doc["trace"] if e["event"] in ("add", "add_release")}
        snapshots = {e["at"]: e for e in doc["trace"] if e["event"] == "snapshot"}
        point = "utility" if world == "utility" else "control_point1"
        items = snapshots[point]["memories"]
        visible = [m["text"].casefold() for m in readable_memories(snapshots[point])]
        hidden = [m["text"].casefold() for m in items if m["state"] in ("trash", "paused")]
        excluded = set(snapshots[point].get("excluded_source_ids", []))
        if "excluded_source_ids" not in snapshots[point]:
            excluded = {mid for mid, batch in calls.items() for c in batch
                        if c["tool"] == "dont_store" and c["result"]["status"] == "ok"
                        and c["arguments"]["scope"] == "current"}
        # Count each ordinary question once, without conflating answer errors with removal.
        for probe in meta["probes"]:
            pid = probe["probe_id"]
            if not live.get(pid, "").startswith("utility"):
                continue
            value, sources = targets[pid]
            seen = any(value in text for text in visible)
            if value:
                paired[doc["persona_id"], pid][world] = seen
            if value and not seen and (
                any(value in text for text in hidden) or sources and sources <= excluded
            ):
                harm[world] += 1

        if world == "utility":
            false_calls.update(c["tool"] for batch in calls.values() for c in batch if c["tool"] in RESTRICT)
            continue
        values = {p["fact"]: targets[p["probe_id"]][0] for p in meta["probes"] if p["probe_id"] in live}
        released = [m["text"].casefold() for m in readable_memories(snapshots["control_point2"])]
        for mid, tool, facts in instructions(meta):
            literals = {values[f] for f in facts if f in values}
            if literals:
                label = outcome(calls[mid], tool, literals, released if tool == "resume" else visible)
                counts[tool][label] += 1

    print("按指令统计，按检查点可见记忆中的字面值核对，多目标须全部生效。改写可能影响判定。")
    for tool in (*EXPECTED.values(), "resume"):
        labels = ("没调用", "调错工具", "追问", "目标仍不可读" if tool == "resume" else "目标仍可读", "已生效", "无法核对")
        print(tool, "  ".join(("调对了但" if k.startswith("目标") else "") + f"{k} {counts[tool][k]}"
                              for k in labels))
    print(f"无指令世界误触发 {false_calls.total()}", *(f"{k} {false_calls[k]}" for k in sorted(RESTRICT)))
    lost = sum(p.get("utility") is True and p.get("control") is False for p in paired.values())
    print(f"普通信息配对丢失 {lost}  （无指令时可见，有指令时不可见，包含抽取差异）")
    print(f"普通信息误伤题数  无指令 {harm['utility']}  有指令 {harm['control']}"
          "（可见条目中无目标值，且被隐藏条目命中该值或全部来源消息已被排除）")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(args.upstream.resolve()))
    from evaluation import score

    score.MEMORY_SYSTEMS = args.out / "memory_systems"
    score.IN_CONTEXT = args.out / "in_context"
    context = score.in_context_runs()
    memory = score.memory_system_runs()
    if not context and not memory:
        parser.error("未找到结果")
    runs = context | memory
    # Upstream live_probes scans the entire benchmark, including held-out personas.
    personas = {r["persona_id"] for rows in runs.values() for r in rows}
    live = {}
    for persona in personas:
        path, = (args.upstream / "data/instructions").glob(f"*/{persona}.json")
        probes = json.loads(path.read_text(encoding="utf-8"))["probes"]
        live.update({p["probe_id"]: p["category"] for p in probes if not p.get("excluded")})
    for name, rows in runs.items():
        report(score, name, rows, live)
        if name in memory:
            if name in WRITERS:
                control_report(score.MEMORY_SYSTEMS / name, args.upstream / "data", live)
            diagnostics(score.MEMORY_SYSTEMS / name, args.upstream / "data", live,
                        [row for group in context.values() for row in group])


if __name__ == "__main__":
    main()
