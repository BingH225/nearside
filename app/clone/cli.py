import argparse
import asyncio
import json
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from app.adapters.onebot import OneBot
from app.clone.config import DEFAULT_DATA_DIR, init_data, load_settings
from app.clone.conversation import CloneConversation, create_llm
from app.clone.scheduler import AssistantScheduler
from app.clone.turnstile import create_turnstile_verifier
from app.clone.web import CloneWeb
from app.config import configure_logging, load_environment, serve_fake
from app.llm.deepseek import Completion, FakeLLM, LLMError, ToolCall


def add_commands(commands: argparse._SubParsersAction) -> None:
    clone = commands.add_parser("clone", help="对外分身")
    subcommands = clone.add_subparsers(dest="clone_command", required=True)
    for name, help_text in (
        ("init", "初始化分身数据目录"),
        ("serve", "启动已启用的分身通道"),
        ("chat", "在终端和分身聊天"),
    ):
        command = subcommands.add_parser(name, help=help_text)
        command.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
        if name == "serve":
            command.add_argument("--host", help="覆盖网页监听地址")
        if name != "init":
            command.add_argument("--fake", action="store_true", help="用假 LLM 回复")


def fake_tool(text: str) -> tuple[str, dict] | None:
    command, _, rest = text.partition(" ")
    if command == "/remind":
        due, _, content = rest.strip().partition(" ")
        arguments = {"time": due, "content": content}
        if content.startswith("--repeat "):
            repeat, _, content = content.removeprefix("--repeat ").partition(" ")
            arguments.update(repeat=repeat, content=content)
        return "create_reminder", arguments
    if command == "/reminders":
        return "list_reminders", {}
    if command == "/cancel":
        try:
            reminder_id = int(rest.strip())
        except ValueError:
            raise ValueError("用法：/cancel <提醒 ID>") from None
        return "cancel_reminder", {"id": reminder_id}
    if command == "/events":
        dates = rest.split()
        if len(dates) > 2:
            raise ValueError("用法：/events [开始时间] [结束时间]")
        return "list_events", dict(zip(("start", "end"), dates))
    return None


async def chat(conversation: CloneConversation) -> None:
    while True:
        try:
            text = input("你> ")
        except EOFError:
            print()
            return
        if text.strip():
            try:
                if text.strip() == "/digest":
                    preview = AssistantScheduler(conversation).preview()
                    print(preview or "今天没有需要发送的摘要。")
                    continue
                if isinstance(conversation.llm, FakeLLM):
                    scripted = fake_tool(text.strip())
                    if scripted is not None:
                        name, arguments = scripted
                        conversation.llm.script.append(Completion(tool_calls=(
                            ToolCall(uuid4().hex, name, json.dumps(arguments, ensure_ascii=False)),
                        )))
                reply = await conversation.local_reply(text)
                print(f"{conversation.card.text('name')}> {reply}")
            except (LLMError, ValueError) as exc:
                print(exc)


async def serve(conversation: CloneConversation) -> None:
    settings = conversation.settings
    verifier = create_turnstile_verifier(settings)
    web = CloneWeb.from_conversation(conversation, verify_turnstile=verifier) if settings.web.enabled else None
    adapter = None
    if settings.onebot_enabled:
        env = load_environment(settings.data_dir, "ONEBOT_CLONE_ACCESS_TOKEN")
        adapter = OneBot(
            settings.onebot_url, conversation, token=env["ONEBOT_CLONE_ACCESS_TOKEN"],
            reconnect_seconds=settings.reconnect_seconds, action_timeout_seconds=settings.action_timeout_seconds,
            seen_limit=settings.seen_limit, catchup=settings.catchup, bot="clone",
            account_id=settings.account_id, accept=conversation.accepts,
            proactive_ids=conversation.archive.proactive_ids,
        )
    if web is None and adapter is None:
        raise ValueError("请至少启用一个分身通道：web.enabled 或 onebot.enabled")
    async with AsyncExitStack() as stack:
        if web is not None:
            await stack.enter_async_context(web.listen())
        tasks = await stack.enter_async_context(asyncio.TaskGroup())
        if adapter is not None:
            tasks.create_task(adapter.run())
        tasks.create_task(conversation.visitors.retry_archive())
        tasks.create_task(AssistantScheduler(conversation).run(adapter, web=web))


def run(args: argparse.Namespace) -> None:
    if args.clone_command == "init":
        print(init_data(args.data_dir))
        return
    settings = load_settings(args.data_dir)
    configure_logging(settings.log_level)
    serving = args.clone_command == "serve"
    if serving:
        if args.host:
            settings = replace(settings, web=replace(settings.web, host=args.host))
        args.fake = serve_fake(settings.data_dir, args.fake)
    conversation = CloneConversation(settings, create_llm(settings, fake=args.fake), restore_history=serving)
    if not serving:
        asyncio.run(chat(conversation))
        return
    asyncio.run(serve(conversation))
