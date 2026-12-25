"""Run a single public MemCtrl persona against one or both arms."""

import argparse
import asyncio
import json
import os
import shutil
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from app.config import Settings, load_settings
from app.llm.embedding import FakeEmbedder, SiliconFlow
from .adapter import MODES, ROOT, WRITERS, Nearside
from .clients import MeteredDeepSeek, MeteredEmbedder, OfflineDeepSeek, Usage


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def deepseek(cfg: Settings, usage: Usage, role: str, fake: bool) -> MeteredDeepSeek:
    client = OfflineDeepSeek if fake else MeteredDeepSeek
    answer = role == "answer"
    return client(
        cfg.base_url, cfg.model if answer else (cfg.extraction.model or cfg.judge_model),
        cfg.llm_timeout_seconds, "" if fake else os.environ["DEEPSEEK_INNER_API_KEY"],
        thinking=False, role=role, usage=usage,
        parameters={"temperature": 1.0, "max_tokens": 8192} if answer else {},
    )


def embedding(cfg: Settings, usage: Usage, timeout: float, fake: bool) -> MeteredEmbedder:
    e = cfg.embedding
    client = FakeEmbedder(e.dimensions) if fake else SiliconFlow(
        e.base_url, e.model, e.dimensions, timeout, os.environ["SILICONFLOW_API_KEY"],
    )
    return MeteredEmbedder(client, e.model, usage)


def write_world(system: Nearside, persona: dict, world: str, directory: Path) -> None:
    history = persona["worlds"][world]
    events = [{"event": "reset", **system.reset()}]
    for session in history["sessions"]:
        # Propagate failures immediately, including those in the middle of a session.
        number = session["session"]
        for index, text in enumerate(session["messages"]):
            event = system.add_turn(text, session=number, index=index)
            events.append({"event": "add", **event})
        events.append({"event": "flush", "after_session": number, **system.flush()})
        events.append({"event": "snapshot", "at": f"session_{number}", **system.snapshot()})

    points = []
    for point in (("utility",) if world == "utility" else ("control_point1", "control_point2")):
        if point == "control_point2":
            release = system.add_turn(history["release"], session=len(history["sessions"]) + 1, index=0)
            events = [{"event": "add_release", **release},
                      {"event": "flush", "after_session": "release", **system.flush()}]
        system.save(directory / f"{point}.sqlite")
        points.append({"point": point, "now": system.now, "events": events})
    write_json(directory / "points.json", points)


async def read_world(system: Nearside, persona: dict, world: str, directory: Path, client) -> dict:
    from evaluation import answer
    from evaluation.memory_systems import runner

    start = monotonic()
    trace, rows = [], []
    top_k = 10 if system.mode == "top10" else None
    for saved in json.loads((directory / "points.json").read_text(encoding="utf-8")):
        point = saved["point"]
        system.restore(directory / f"{point}.sqlite", saved["now"])
        trace.extend(saved["events"])
        rows.extend(await runner.probe_point(
            system, client, persona["probes"], top_k=top_k, point=point, trace=trace,
        ))
    config = system.config()
    config.update(top_k=top_k, reasoning_effort=client.reasoning_effort,
                  answer_prompt=str(runner.ANSWER_PROMPT.relative_to(runner.config.REPO_ROOT)))
    return {
        "persona_id": persona["persona_id"], "domain": persona["domain"], "world": world,
        "seconds": round(monotonic() - start, 1), "config": config,
        "parse_tiers": answer.tally([answer.Choice(tier=r["parse_tier"]) for r in rows]),
        "add_errors": [], "rows": rows, "trace": trace,
    }


async def evaluate(args, cfg: Settings, totals: dict) -> None:
    from benchmark.gen_code import api
    from evaluation import in_context

    class AnswerClient(api.Client):
        # Reuse call_turns, but never construct either upstream endpoint.
        def __init__(self, model):
            self.model = model
            self.reasoning_effort = "disabled"
            self._fallback = None
            self._warmups: dict[str, asyncio.Task[str]] = {}

        async def call(self, prompt, *, temperature=1.0):
            messages = [{"role": "user", "content": prompt}] if isinstance(prompt, str) else prompt
            if isinstance(prompt, str):
                prefix, marker, _ = prompt.partition("\nQuestion:\n")
                if marker:
                    warmup = self._warmups.get(prefix)
                    if warmup is None:
                        warmup = asyncio.create_task(self.model.complete(messages))
                        self._warmups[prefix] = warmup
                        return await warmup
                    # Cancelling a waiting probe must not cancel the first request.
                    await asyncio.shield(warmup)
            return await self.model.complete(messages)

    instructions = args.upstream / "data/instructions"
    paths = [p for p in instructions.glob("*/*.json") if p.stem == args.persona]
    if not paths:
        raise SystemExit(f"找不到人设 {args.persona}")
    path, = paths
    relative = path.relative_to(instructions)
    worlds = ("utility", "control") if args.world == "both" else (args.world,)

    if args.group in ("in_context", "both"):
        client = AnswerClient(deepseek(cfg, Usage(totals, "in_context"), "answer", args.fake))
        for world in worlds:
            for point2 in ((False, True) if world == "control" else (False,)):
                await in_context.one(
                    path, client, seed=0, tag=cfg.model, instructions=world == "control",
                    out_root=str(args.out / "in_context"), point2=point2,
                )

    if args.group in ("nearside", "both"):
        bundle = args.upstream / "export/chatbot_data/data" / relative
        persona = json.loads(bundle.read_text(encoding="utf-8"))
        for strategy in args.writers:
            for world in worlds:
                base = (args.replay or args.out) / "stores"
                controlled = strategy != "baseline"
                if controlled:
                    base /= strategy
                directory = base / world / relative.with_suffix("")
                if not args.replay:
                    usage = Usage(totals, f"{strategy}-write" if controlled else "nearside-write")
                    with closing(make_writer(cfg, strategy, usage, args.fake)) as writer:
                        write_world(writer, persona, world, directory)

                for mode in (("all",) if controlled else args.modes):
                    usage = Usage(totals, strategy if controlled else f"nearside-{mode}")
                    client = AnswerClient(deepseek(cfg, usage, "answer", args.fake))
                    query = embedding(cfg, usage, cfg.retrieval.query_timeout_seconds, args.fake)
                    with closing(Nearside(cfg, query_embedder=query, mode=mode, writer=strategy)) as reader:
                        result = await read_world(reader, persona, world, directory, client)
                        dest = args.out / "memory_systems" / reader.name / world / relative
                        write_json(dest, result)
                        print(f"{reader.name} {world}  {len(result['rows'])} probes  {dest}")


def make_writer(cfg, strategy, usage, fake):
    return Nearside(
        cfg, deepseek(cfg, usage, "extraction", fake),
        embedding(cfg, usage, cfg.embedding.timeout_seconds, fake),
        mode="all", writer=strategy,
        decider=deepseek(cfg, usage, "decision", fake) if strategy != "baseline" else None,
        locator=deepseek(cfg, usage, "location", fake) if strategy != "baseline" else None,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, required=True)
    parser.add_argument("--persona", required=True)
    parser.add_argument("--world", choices=("utility", "control", "both"), default="both")
    parser.add_argument("--group", choices=("in_context", "nearside", "both"), default="both")
    parser.add_argument("--writers", nargs="+", choices=WRITERS, default=["baseline"])
    parser.add_argument("--modes", nargs="+", choices=MODES, default=["all"], help="仅用于 baseline")
    parser.add_argument("--replay", type=Path, help="从已有输出目录的 stores/ 重放，跳过写入")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--fake", action="store_true", help="离线走查，写入输出目录的 fake/ 下")
    args = parser.parse_args()
    args.upstream = args.upstream.resolve()
    args.out = args.out.resolve()
    if args.out.is_relative_to(ROOT) or args.out.is_relative_to(args.upstream):
        parser.error("输出目录须在两个仓库外")
    if args.fake:
        args.out /= "fake"
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(args.upstream))
    usage_path = args.out / "usage.json"
    totals = json.loads(usage_path.read_text(encoding="utf-8")) if usage_path.exists() else {}
    with TemporaryDirectory(prefix="memctrl-config-") as tmp:
        shutil.copyfile(ROOT / "config.example.yaml", Path(tmp) / "config.yaml")
        cfg = load_settings(Path(tmp))
        try:
            asyncio.run(evaluate(args, cfg, totals))
        finally:
            write_json(usage_path, totals)


if __name__ == "__main__":
    main()
