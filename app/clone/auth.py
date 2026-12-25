import logging
from dataclasses import replace
from enum import StrEnum

from app.clone.config import CloneSettings
from app.clone.tools import ToolSpec, tool_specs
from app.core.messages import Message

logger = logging.getLogger(__name__)


class Role(StrEnum):
    OWNER = "owner"
    FRIEND = "friend"
    STRANGER = "stranger"
    VISITOR = "visitor"


_TOOLS = tool_specs(Role.OWNER)
TOOLS_BY_ROLE = {role: tuple(tool for tool in _TOOLS if role in tool.roles) for role in Role}


def role_for(message: Message, settings: CloneSettings) -> Role | None:
    if message.bot != "clone" or message.is_self:
        return None
    if message.platform == "visitor" and message.chat_type == "private":
        return Role.VISITOR
    if message.platform not in ("qq", "cli", "web"):
        return None
    if message.sender_id == settings.owner_id:
        return Role.OWNER
    if message.sender_id in settings.friend_ids:
        return Role.FRIEND
    return Role.STRANGER


def owner_private(role: Role | None, message: Message) -> bool:
    return role is Role.OWNER and message.chat_type == "private"


def accepts(message: Message, settings: CloneSettings) -> bool:
    role = role_for(message, settings)
    if owner_private(role, message) and message.text.strip():
        return True
    logger.info("分身忽略消息（role=%s, chat_type=%s）", role or "ignored", message.chat_type)
    return False


def tools_for(
    role: Role | None, message: Message, *, owner_name: str, calendar_enabled: bool = False,
) -> tuple[ToolSpec, ...]:
    if not owner_private(role, message):
        return ()
    return tuple(
        replace(tool, description=tool.description.replace("{owner}", owner_name))
        for tool in TOOLS_BY_ROLE[Role.OWNER]
        if role in tool.roles and (calendar_enabled or tool.name != "list_events")
    )
