"""AstrBot 4.25.5 private-session turns with a separate, non-user source."""
import asyncio
from importlib import import_module
from types import SimpleNamespace

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.platform import AstrBotMessage, MessageMember, MessageType
from astrbot.api.provider import ProviderRequest
from astrbot.core.agent.message import TextPart
from astrbot.core.message.components import Plain
from astrbot.core.star.session_plugin_manager import SessionPluginManager
from astrbot.core.utils.session_lock import session_lock_manager

from .binding import BindingError, BoundTurn, current

PLUGIN = "astrbot_plugin_presence"
MEMORY = "astrbot_plugin_livingmemory"


def use_native(config):
    # Preserve previous opt-outs and custom limits on upgrade.
    return (config.get("native_session", True) and config.get("follow_model", True)
            and config.get("follow_persona", True) and config.get("history_limit", 30) == 30)


async def enabled(context, umo, name):
    names = context.get_config(umo).get("plugin_set", ["*"])
    return (names == ["*"] or name in names) and (
        await SessionPluginManager.is_plugin_enabled_for_session(umo, name)
    )


class PresenceEvent(AstrMessageEvent):
    """Only the scheduler sees this event. The plugin owns delivery and history."""

    event_kind = "agent_wakeup"

    def __init__(self, key, kind, bound, platform, rule):
        self.key, self.kind, self.bound = key, kind, bound
        self.rule = rule
        self.finished = asyncio.get_running_loop().create_future()
        self.prepared = False
        self.answer = None
        msg = AstrBotMessage()
        msg.type = MessageType.FRIEND_MESSAGE
        msg.message_id = key
        msg.self_id = "presence-bridge"
        msg.session_id = bound.target.session_id
        msg.sender = MessageMember("presence-sensor", "Presence")
        msg.raw_message = {}
        msg.message_str = f"【Presence 自动事件，非用户发言】{rule.fact}。"
        msg.message = [Plain(msg.message_str)]
        super().__init__(msg.message_str, msg, platform.meta(), msg.session_id)
        if self.unified_msg_origin != str(bound.target):
            raise BindingError("adapter does not match bound session")
        self.set_extra("enable_streaming", False)
        self.set_extra("provider_request", ProviderRequest(
            prompt=msg.message_str, conversation=bound.conversation,
        ))

    @property
    def plugins_name(self):
        # 4.25 WakingCheckStage assigns the config again on every event.
        # Reserved core handlers remain enabled by StarHandlerRegistry.
        return [PLUGIN] if self._allowed else []

    @plugins_name.setter
    def plugins_name(self, names):
        self._allowed = names is None or names == ["*"] or PLUGIN in names
        if not self._allowed:
            self.stop_event()

    def set_extra(self, key, value):
        # This is a wakeup, never a reply to a pending user-input waiter.
        super().set_extra(key, [] if key == "activated_handlers" else value)

    async def send(self, *args, **kwargs):
        pass

    async def send_streaming(self, *args, **kwargs):
        pass

    def cleanup_temporary_local_files(self):
        # PipelineScheduler.execute runs this in finally, even on an early stop.
        try:
            super().cleanup_temporary_local_files()
        finally:
            if not self.finished.done():
                self.finished.set_result(self.answer)


async def dispatch(context, target, key, kind, rule):
    umo = str(target)
    platform = context.get_platform_inst(target.platform_id)
    settings = context.get_config(umo)["provider_settings"]
    if not platform or not await enabled(context, umo, PLUGIN):
        raise BindingError("adapter unavailable or plugin disabled for this session")
    if settings.get("agent_runner_type") != "local" or settings.get("tool_schema_mode") == "skills_like":
        raise BindingError("native mode requires local runner and full tool schema")
    async with session_lock_manager.acquire_lock(umo):
        bound = BoundTurn(target, await current(context, umo), "", [], "")
    # The internal agent takes this same lock. Never hold it while waiting.
    event = PresenceEvent(key, kind, bound, platform, rule)
    platform.commit_event(event)
    logger.info("Presence %s native queued %s", key[:8], kind)
    try:
        text = await event.finished
    finally:
        event.stop_event()
    if not text:
        raise BindingError("native pipeline ended without a valid response")
    return bound, text


async def _recall(context, event, req):
    """Use LivingMemory's access policy and search only, never its chat handlers."""
    umo = event.unified_msg_origin
    if event.get_platform_name() != "weixin_oc" or not await enabled(context, umo, MEMORY):
        return "disabled or unsupported adapter"
    star = context.get_registered_star(MEMORY)
    if not star or not star.activated or not star.star_cls:
        return "unavailable"
    lm = star.star_cls
    if not lm.event_handler or not lm.initializer.memory_engine:
        return "not ready"
    cfg = lm.config_manager
    k = min(10, int(cfg.get("recall_engine.top_k", 5)))
    if k <= 0:
        return "disabled"
    package = star.module.__package__
    scope = import_module(f"{package}.core.memory_scope")
    utils = import_module(f"{package}.core.utils")
    # In weixin_oc private messages session_id == from_user_id. Project this
    # identity for scope lookup only. Never commit it to the event bus.
    peer = event.bound.target.session_id
    lookup = SimpleNamespace(
        unified_msg_origin=umo, get_sender_id=lambda: peer, get_sender_name=lambda: peer,
        get_platform_id=event.get_platform_id, get_platform_name=event.get_platform_name,
        get_group_id=event.get_group_id, get_message_type=event.get_message_type,
        is_private_chat=event.is_private_chat, get_session_id=event.get_session_id,
    )
    with scope.adapter_access(cfg, lookup, write=False):
        access = await scope.resolve_event_memory_access(cfg, lm.context, lookup)
        if not access.allowed:
            return "denied"
        hits = await lm.initializer.memory_engine.search_memories(
            query=event.rule.fact, k=k, session_id=access.scope,
            persona_id=access.recall_persona_id, extra_scopes=access.extra_read_scopes or None,
        )
        if hits:
            text = utils.format_memories_for_injection([
                dict(id=getattr(m, "doc_id", None), content=m.content, score=m.final_score,
                     metadata=m.metadata, timestamp=m.metadata.get("create_time"))
                for m in hits[:k]
            ])
            if text:
                req.extra_user_content_parts.append(TextPart(text=text).mark_as_temp())
        return f"hits={len(hits)}"


async def recall(context, event, req):
    try:
        async with asyncio.timeout(5):
            status = await _recall(context, event, req)
    except Exception as exc:
        status = f"unavailable ({type(exc).__name__})"
    logger.info("Presence %s LivingMemory search %s", event.key[:8], status)
