"""Bind to one private AstrBot window, following its selected conversation."""

import asyncio
import json
from dataclasses import dataclass

from astrbot.api.platform import MessageType
from astrbot.core.db.po import Conversation
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.utils.session_lock import session_lock_manager


class BindingError(Exception):
    """Only use fixed diagnostics here. Do not log UMO or private context."""


def parse_target(config):
    raw = config.get("target_umo", "").strip()
    if not raw:
        return None
    try:
        target = MessageSession.from_str(raw)
    except ValueError:
        raise BindingError("invalid target_umo, copy the UMO from /sid") from None
    if (
        target.message_type != MessageType.FRIEND_MESSAGE
        or not target.platform_id.strip()
        or not target.session_id.strip()
        or not raw.isprintable()
    ):
        raise BindingError("expected a private FriendMessage UMO")
    return target


def recent_text(records, limit, *, examples=False):
    """Keep only conversational text, without tool calls, media or checkpoints."""
    if not isinstance(records, list) or not 0 <= limit <= 100:
        raise BindingError("invalid history or history_limit")
    result = []
    remaining = 12000
    for row in reversed(records):
        if len(result) >= limit or remaining <= 0:
            break
        if not isinstance(row, dict) or row.get("role") not in ("user", "assistant"):
            continue
        if row.get("tool_calls") or (row.get("_no_save") and not examples):
            continue
        content = row.get("content")
        if isinstance(content, list):
            content = "\n".join(
                part["text"]
                for part in content
                if isinstance(part, dict)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
            )
        if not isinstance(content, str) or not content.strip():
            continue
        text = content[:remaining]
        remaining -= len(text)
        result.append({"role": row["role"], "content": text})
    return result[::-1]


async def current(context, umo):
    manager = context.conversation_manager
    cid = await manager.get_curr_conversation_id(umo)
    if not cid:
        raise BindingError("no active conversation, chat with the bot first")
    conv = await manager.get_conversation(umo, cid, create_if_not_exists=False)
    # AstrBot 4.25.5 looks up a conversation by CID alone.
    if not conv or conv.cid != cid or conv.user_id != umo:
        raise BindingError("conversation missing or owner mismatch")
    return conv


async def persona_for(context, umo, conv, platform):
    settings = context.get_config(umo).get("provider_settings", {})
    _, persona, _, chatui = await context.persona_manager.resolve_selected_persona(
        umo=umo,
        conversation_persona_id=conv.persona_id,
        platform_name=platform.meta().name,
        provider_settings=settings,
    )
    if persona:
        return persona.get("prompt") or "", recent_text(
            persona.get("_begin_dialogs_processed") or [], 100, examples=True
        )
    if chatui:
        from astrbot.core.astr_main_agent_resources import (
            CHATUI_SPECIAL_DEFAULT_PERSONA_PROMPT,
        )

        return CHATUI_SPECIAL_DEFAULT_PERSONA_PROMPT, []
    return "", []


@dataclass
class BoundTurn:
    target: MessageSession
    conversation: Conversation
    persona: str
    contexts: list[dict]
    provider: str

    @classmethod
    async def load(cls, context, config, target):
        umo = str(target)
        platform = context.get_platform_inst(target.platform_id)
        if not platform:
            raise BindingError("target adapter unavailable")
        async with session_lock_manager.acquire_lock(umo):
            conv = await current(context, umo)
            persona, examples = config["persona"], []
            if config.get("follow_persona", True):
                persona, examples = await persona_for(context, umo, conv, platform)
            history = []
            limit = int(config.get("history_limit", 30))
            if limit:
                history = recent_text(json.loads(conv.history or "[]"), limit)
            provider = config["provider_id"].strip()
            if config.get("follow_model", True) or not provider:
                provider = await context.get_current_chat_provider_id(umo)
            return cls(target, conv, persona, examples + history, provider)

    async def verify_locked(self, context):
        """Caller holds the same per-UMO lock used by the main agent."""
        if not context.get_platform_inst(self.target.platform_id):
            raise BindingError("target adapter unavailable")
        conv = await current(context, str(self.target))
        before = self.conversation
        if (conv.cid, conv.history, conv.persona_id) != (
            before.cid,
            before.history,
            before.persona_id,
        ):
            raise BindingError("conversation changed, skipping stale result")

    async def recheck(self, context, *, delivered_text=None, channels=None, observation=None,
                      skipped=False):
        """Recheck after inference or I/O under the built-in chat agent's lock."""
        async with asyncio.timeout(10):
            async with session_lock_manager.acquire_lock(str(self.target)):
                await self.verify_locked(context)
                if observation and skipped:
                    await context.conversation_manager.add_message_pair(
                        self.conversation.cid,
                        {"role": "user", "content": f"【Presence 自动事件，非用户发言】{observation}。"},
                        {"role": "assistant", "content": "【Presence 内部记录】我返回了 SKIP，未发送问候。"},
                    )
                elif channels and delivered_text and observation:
                    await context.conversation_manager.add_message_pair(
                        self.conversation.cid,
                        {
                            "role": "user",
                            "content": (
                                f"【Presence 自动事件，非用户发言】{observation}。"
                                f"以下是主动问候（{channels}）。"
                            ),
                        },
                        {"role": "assistant", "content": delivered_text},
                    )
