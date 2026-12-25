import argparse
import asyncio
import logging
import os
from contextlib import nullcontext, suppress
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

import yaml

from app.adapters.onebot import OneBot
from app.alerts.service import AlertService, create_alert_service
from app.clone import cli as clone_cli
from app.config import (
    DEFAULT_DATA_DIR, EmbeddingSettings, Settings, configure_logging, load_environment, load_settings, serve_fake,
)
from app.core.dates import last_closed_day
from app.inner.conversation import Conversation, load_conversation, local_message
from app.inner.memory_turn import ChatMemory
from app.llm.deepseek import LLMError
from app.memory.control import MemoryControl
from app.memory.extract import EXTRACTION_ERRORS, Extractor, create_extractor
from app.persona.card import Card
from app.persona.registry import validate_card_id
from app.reflection import profile_review
from app.reflection.profile import create_profile_builder
from app.reflection.service import create_reflector
from app.web.auth import print_password_hash
from app.web.server import listen

logger = logging.getLogger(__name__)


async def enable_memory(settings: Settings, conversation: Conversation, fake: bool) -> Extractor | None:
    try:
        extractor = await asyncio.to_thread(
            create_extractor, settings, fake=fake, card=conversation.prompt.card,
        )
    except ValueError as exc:
        logger.info("批量抽取未启用：%s", exc)
    except EXTRACTION_ERRORS as exc:
        logger.warning("批量抽取未启用：初始化失败（%s）", type(exc).__name__)
    else:
        control = MemoryControl(settings, extractor, conversation.judge)
        conversation.memory = ChatMemory(control, conversation.judge)
        return extractor


async def chat(settings: Settings, conversation: Conversation, *, fake: bool) -> None:
    await enable_memory(settings, conversation, fake)
    try:
        await _chat_loop(conversation)
    finally:
        if conversation.memory:
            await conversation.memory.close()


async def _chat_loop(conversation: Conversation) -> None:
    while True:
        try:
            text = await asyncio.to_thread(input, "你> ")
        except EOFError:
            print()
            return
        if text.strip():
            try:
                reply = await conversation.respond(local_message(conversation.owner_id, text))
                speaker = "系统" if conversation.last_reply_is_receipt else conversation.prompt.card.text("name")
                print(f"{speaker}> {reply}")
            except LLMError as exc:
                print(exc)


async def serve(
    settings: Settings, conversation: Conversation, *, fake: bool,
    adapter: OneBot | None = None, alerts: AlertService | None = None,
) -> None:
    if adapter is None and not settings.web.enabled:
        raise ValueError("请在配置中启用 onebot 或 web")
    workers = [asyncio.create_task(alerts.run())] if alerts is not None else []
    try:
        extractor = await enable_memory(settings, conversation, fake)
        if extractor is not None:
            workers.append(asyncio.create_task(extractor.run(alerts=alerts)))
            logger.info("已启用后台批量抽取")
        if not fake:
            workers.append(asyncio.create_task(run_reflection_schedule(settings, extractor)))
        web_service = listen(settings, conversation) if settings.web.enabled else nullcontext()
        async with web_service:
            if adapter is None:
                await asyncio.Future()
            else:
                await adapter.run()
    finally:
        for worker in reversed(workers):
            worker.cancel()
        if conversation.memory:
            await conversation.memory.close()
        for worker in reversed(workers):
            with suppress(asyncio.CancelledError):
                await worker


async def run_reflection_schedule(settings: Settings, extractor: Extractor | None) -> None:
    try:
        reflector = await asyncio.to_thread(create_reflector, settings, extractor=extractor)
        await reflector.run()
    except Exception as exc:
        logger.warning("夜间反思任务不可用（%s）", type(exc).__name__)


async def reflect(settings: Settings, day: date) -> str:
    extractor = None
    try:
        extractor = await asyncio.to_thread(create_extractor, settings)
    except EXTRACTION_ERRORS as exc:
        logger.info("手动反思沿用已抽取的记忆（%s）", type(exc).__name__)
    try:
        reflector = await asyncio.to_thread(create_reflector, settings, extractor=extractor)
    except Exception as exc:
        logger.warning("手动反思初始化失败（%s）", type(exc).__name__)
        return "failed"
    return await reflector.run_day(day)


def main() -> None:
    parser = argparse.ArgumentParser(description="Nearside")
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("setup", help="初始化数据目录、示例卡和网页登录")
    setup.add_argument("--clone", action="store_true", help="准备分身目录")
    setup.add_argument("--data-dir", type=Path)
    demo = commands.add_parser("demo", help="启动本机离线演示")
    demo.add_argument("--open", action="store_true", help="打开浏览器")
    demo.add_argument("--port", type=int, default=0, help="监听端口，默认自动选择")
    for name, description in (("serve", "启动私聊服务"), ("chat", "在终端聊天")):
        command = commands.add_parser(name, help=description)
        command.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
        if name == "serve":
            command.add_argument("--host", help="覆盖网页监听地址")
        command.add_argument("--card", type=Path, help="临时使用这张 JSON 或 PNG 角色卡")
        command.add_argument("--fake", action="store_true", help="用假 LLM 回复")
    commands.add_parser("web-passwd", help="交互生成网页密码哈希")
    export = commands.add_parser("card", help="在 PNG 和 JSON 之间导出角色卡")
    export.add_argument("source", type=Path)
    export.add_argument("target", type=Path)
    export.add_argument("--portrait", type=Path, help="用于 PNG 导出的底图")
    export.add_argument("--self-file", type=Path, help="显式把此文本写入导出卡的扩展")
    card_update = commands.add_parser("card-update", help="校验角色卡并单独提交到数据仓库")
    card_update.add_argument("source", type=Path, help="V2 或 V3 的 JSON 或 PNG 角色卡")
    card_update.add_argument("--id", help="角色卡 ID，省略时按卡名生成")
    card_switch = commands.add_parser("card-switch", help="切换启用的角色卡")
    card_switch.add_argument("id", help="要启用的角色卡 ID")
    card_list = commands.add_parser("card-list", help="列出角色卡 ID、名称和启用状态")
    for command in (card_update, card_switch, card_list):
        command.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    memory_init = commands.add_parser("memory-init", help="初始化 SQLite 记忆库和数据 Git 仓库")
    memory_init.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    memory_extract = commands.add_parser("memory-extract", help="立即抽取尚未整理的原始归档")
    memory_extract.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    scope_migrate = commands.add_parser("memory-scope-migrate", help="把旧角色记忆归属到指定卡")
    scope_migrate.add_argument(
        "--data-dir", type=Path, default=DEFAULT_DATA_DIR, required="PA_DATA_DIR" not in os.environ,
    )
    scope_migrate.add_argument("--card", required=True, help="旧角色记忆所属的卡 ID")
    reflection = commands.add_parser("reflect", help="反思一个已结束的逻辑日")
    reflection.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    reflection.add_argument("--date", help="逻辑日日期 YYYY-MM-DD，省略时使用最近已结束的逻辑日")
    profile_review.add_commands(commands)
    clone_cli.add_commands(commands)
    alert_test = commands.add_parser("alert-test", help="发送一封 SMTP 测试邮件")
    alert_test.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)

    args = parser.parse_args()
    try:
        if args.command == "setup":
            from app.setup import setup_data

            setup_data(args.data_dir, clone=args.clone)
            return
        if args.command == "demo":
            from app.demo import serve as serve_demo

            asyncio.run(serve_demo(args.port, args.open))
            return
        if args.command == "web-passwd":
            print_password_hash()
            return
        if args.command == "clone":
            clone_cli.run(args)
            return
        if args.command == "card":
            card = Card.load(args.source)
            self_text = args.self_file.read_text(encoding="utf-8") if args.self_file else None
            card.export(args.target, portrait=args.portrait, self_text=self_text)
            return
        if args.command == "card-update":
            from app.memory.data_repository import update_card

            card_id, name, committed = update_card(args.data_dir.resolve(), args.source, args.id)
            print(f"已提交角色卡 {name} ({card_id})" if committed else f"角色卡 {name} ({card_id}) 已是当前版本")
            return
        if args.command == "card-switch":
            from app.memory.data_repository import switch_card

            changed = switch_card(args.data_dir.resolve(), args.id)
            print(f"已切换到 {args.id}" if changed else f"角色卡 {args.id} 已启用")
            return
        if args.command == "card-list":
            from app.memory.data_repository import list_cards

            print("ID\t卡名\t状态")
            for card_id, name, active in list_cards(args.data_dir.resolve()):
                print(f"{card_id}\t{name}\t{'启用' if active else '未启用'}")
            return

        if args.command == "profile-review":
            profile_review.review(args)
            return
        if args.command == "memory-scope-migrate":
            from app.memory.store import MemoryStore

            card_id = validate_card_id(args.card)
            store = MemoryStore(args.data_dir, EmbeddingSettings(), initialize=False, allow_embedding_mismatch=True)
            public, scoped = store.migrate_scopes(card_id)
            print(f"公共 {public} 条，归卡 {scoped} 条")
            return

        settings = load_settings(args.data_dir)
        if args.command == "memory-init":
            from app.memory.data_repository import init_data_repository
            from app.memory.store import MemoryStore

            repository = init_data_repository(settings.data_dir)
            store = MemoryStore(settings.data_dir, settings.embedding)
            print(f"数据 Git 仓库 {repository}\n记忆库 {store.path}")
            return
        configure_logging(settings.log_level)
        if args.command == "profile-build":
            try:
                accepted = asyncio.run(create_profile_builder(settings).build())
            except Exception as exc:
                logger.warning("手动画像构建未完成（%s）", type(exc).__name__)
                parser.exit(2, "画像构建未完成，请查看日志。\n")
            if not accepted:
                parser.exit(2, "画像未通过隐私关卡，已留在待审目录。\n")
            print("共享画像构建完成。")
            return
        if args.command == "reflect":
            latest = last_closed_day(datetime.now(timezone.utc), settings.reflection)
            try:
                day = date.fromisoformat(args.date) if args.date is not None else latest
                if args.date is not None and day.isoformat() != args.date:
                    raise ValueError
            except ValueError:
                parser.exit(2, "--date 必须为 YYYY-MM-DD。\n")
            if day > latest:
                parser.exit(2, "只能反思已结束的逻辑日。\n")
            result = asyncio.run(reflect(settings, day))
            if result == "failed":
                parser.exit(2, "反思未完成，请查看日志。\n")
            print(f"{day} 反思{'完成' if result == 'completed' else '已跳过'}")
            return
        if args.command == "alert-test":
            alerts = create_alert_service(settings)
            if alerts is None:
                parser.exit(2, "邮件告警未启用，请检查 SMTP 配置和数据目录 .env。\n")
            if not asyncio.run(alerts.send_test()):
                parser.exit(2, "测试邮件发送失败，请查看告警日志。\n")
            print("SMTP 已接受测试邮件，请检查收件箱。")
            return
        if args.command == "memory-extract":
            try:
                extractor = create_extractor(settings)
            except ValueError as exc:
                parser.exit(2, f"批量抽取未启用：{exc}\n")
            except EXTRACTION_ERRORS as exc:
                parser.exit(2, f"批量抽取初始化失败（{type(exc).__name__}）\n")
            try:
                inserted = asyncio.run(extractor.run_pending(force=True))
            except EXTRACTION_ERRORS as exc:
                parser.exit(2, f"批量抽取失败：未完成的窗口可重试（{type(exc).__name__}）\n")
            print(f"批量抽取完成，写入 {inserted} 条记忆")
            return
        if args.command == "serve":
            if args.host:
                settings = replace(settings, web=replace(settings.web, host=args.host))
            args.fake = serve_fake(settings.data_dir, args.fake)
        conversation = load_conversation(
            settings, fake=args.fake, card_path=args.card, restore_history=args.command == "serve",
        )
        if args.command == "chat":
            asyncio.run(chat(settings, conversation, fake=args.fake))
        else:
            alerts = create_alert_service(settings)
            adapter = None
            if settings.onebot_enabled:
                env = load_environment(settings.data_dir, "ONEBOT_ACCESS_TOKEN")
                adapter = OneBot(
                    settings.onebot_url,
                    conversation,
                    token=env["ONEBOT_ACCESS_TOKEN"],
                    reconnect_seconds=settings.reconnect_seconds,
                    action_timeout_seconds=settings.action_timeout_seconds,
                    seen_limit=settings.seen_limit,
                    catchup=settings.catchup,
                    system_private_texts=settings.qq_system_texts,
                    alerts=alerts,
                )
            asyncio.run(serve(settings, conversation, fake=args.fake, adapter=adapter, alerts=alerts))
    except (KeyError, OSError, ValueError, yaml.YAMLError) as exc:
        parser.exit(2, f"{exc}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
