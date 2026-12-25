from dataclasses import dataclass


@dataclass(frozen=True)
class Message:
    bot: str
    platform: str
    chat_type: str
    sender_id: str
    message_id: str
    text: str
    ts: int
    is_self: bool
    card_id: str | None = None
    card_name: str | None = None
    command: str | None = None  # "receipt" for program exchanges, "dialogue" for /你怎么看我
    reply_to: list[str] | None = None  # Inbound message IDs for an archived dialogue reply.


def is_authorized(message: Message, owner_id: str, *, bot: str = "inner") -> bool:
    return (
        message.bot == bot
        and message.chat_type == "private"
        and message.sender_id == owner_id
        and not message.is_self
    )


def is_qq_system_message(message: Message, exact_texts: tuple[str, ...]) -> bool:
    return message.platform == "qq" and message.chat_type == "private" and message.text in exact_texts
