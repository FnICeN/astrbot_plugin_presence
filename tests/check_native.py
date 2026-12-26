"""Offline SDK integration test. Put LivingMemory 2.18.1 on PYTHONPATH as livingmemory."""
import asyncio
import copy
import time
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from astrbot.api.platform import PlatformMetadata
from astrbot.core.config.default import DEFAULT_CONFIG
from astrbot.core.event_bus import EventBus
from astrbot.core.pipeline.context_utils import call_event_hook
from astrbot.api.event import AstrMessageEvent
from astrbot.api.provider import ProviderRequest
from astrbot.core.pipeline.context import PipelineContext
from astrbot.core.pipeline.scheduler import PipelineScheduler
from astrbot.core.platform.platform import Platform
from astrbot.core.provider.func_tool_manager import FunctionToolManager
from astrbot.core.star.star import star_map
from astrbot.core.star.star_handler import EventType, StarHandlerMetadata, star_handlers_registry
from livingmemory.core import memory_scope

from . import check_binding as base
from ..main import PresencePlugin
from ..native import MEMORY, PLUGIN, use_native


async def check(db, provider):
    ctx = object.__new__(base.Context)
    ctx.subagent_orchestrator = None
    ctx.provider_manager = NS(get_using_provider=Mock(return_value=provider),
                              llm_tools=FunctionToolManager())
    queue = asyncio.Queue()
    adapter = NS(meta=lambda: PlatformMetadata("weixin_oc", "demo", "demo"),
                 _event_queue=queue, send_by_session=AsyncMock())
    adapter.commit_event = Mock(side_effect=lambda event: Platform.commit_event(adapter, event))
    ctx.platform_manager = NS(platform_insts=[adapter])
    cm = ctx.conversation_manager = base.ConversationManager(db)
    ctx._config = cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["platform_settings"]["rate_limit"]["count"] = 0
    cfg["provider_settings"].update(enable=True, streaming_response=True,
                                    agent_runner_type="local", computer_use_runtime="none")
    acm = ctx.astrbot_config_mgr = NS(default_conf=cfg, get_conf=lambda umo: cfg,
                                    get_conf_info=lambda umo: {"id": "test"})
    pm = ctx.persona_manager = base.PersonaManager(db, acm)
    pm.personas_v3 = [dict(name="friend", prompt="测试人格", tools=[], skills=[])]
    umo = base.UMO
    initial = [dict(role="user", content="昨天去面试了"), dict(role="assistant", content="辛苦了")]
    conv = await db.create_conversation(umo, "demo", initial, persona_id="friend")
    cid = cm.session_conversations[umo] = conv.conversation_id

    async def history():
        return (await db.get_conversation_by_id(cid)).content

    config = dict(enabled=True, target_umo=umo, event_rules=[
        dict(type="air_high", source="air", fact="室内读数升高", mode="proactive", intent="提醒通风"),
        dict(type="doorbell", source="door", fact="门铃响起", mode="proactive", intent="提醒查看门铃"),
    ])
    assert use_native(config) and not use_native(dict(config, history_limit=0))
    instance = PresencePlugin(ctx, config)
    instance.gate = base.Gate(Path(db.db_path).with_name("presence.db"), 1800, instance.rules)
    orbit = NS(push=Mock(return_value="rendered"))
    instance._orbit = Mock(return_value=orbit)
    module = PresencePlugin.__module__
    star_map[module] = NS(name=PLUGIN, activated=True, reserved=False)
    handlers = star_handlers_registry.get_handlers_by_module_name(module)
    for h in handlers:
        h.handler = getattr(instance, h.handler_name)

    policy = {"access_control": {"allowed_ids": "user:01", "whitelist_enabled": True},
              "filtering_settings": {"memory_scope_mode": "session"}}
    hit = NS(content="记忆样本晚饭喜欢吃面", final_score=0.9, metadata={})
    search = AsyncMock(return_value=[hit])
    lm = NS(config_manager=policy, context=ctx, event_handler=True,
            initializer=NS(memory_engine=NS(search_memories=search)))
    star = NS(name=MEMORY, reserved=False, activated=True, star_cls=lm,
              module=NS(__package__="livingmemory"))
    ctx.get_registered_star = lambda name: star if name == MEMORY else None
    star_map[MEMORY] = star
    chat_hooks = AsyncMock()
    for t in (EventType.OnLLMRequestEvent, EventType.OnLLMResponseEvent):
        star_handlers_registry.append(StarHandlerMetadata(
            t, "lm_"+t.name, t.name, MEMORY, chat_hooks, []))
        assert any(h.handler is chat_hooks for h in star_handlers_registry.get_handlers_by_event_type(t))

    pipe = PipelineContext(cfg, NS(context=ctx), "test")
    scheduler = PipelineScheduler(pipe)
    await scheduler.initialize()
    bus = EventBus(queue, {"test": scheduler}, acm)
    task = asyncio.create_task(bus.dispatch())
    now = int(time.time())
    try:
        async def turn(i, kind, text):
            key = str(i)*32
            assert instance.gate.claim(key, now+i, kind) == "accepted"
            provider.text_chat = AsyncMock(return_value=base.LLMResponse(
                role="assistant", completion_text=text, reasoning_content="内心样本"))
            async with asyncio.timeout(10):
                await instance._respond(key, kind, now+i)
            event = adapter.commit_event.call_args.args[0]
            assert event.unified_msg_origin == umo and event.get_sender_id() == "presence-sensor"
            assert event.is_stopped() and event.prepared and event.answer == text
            assert event.plugins_name == [PLUGIN] and event.role != "admin"
            from livingmemory.core.astrbot_compat import is_synthetic_wakeup_event
            assert is_synthetic_wakeup_event(event)
            chat_hooks.assert_not_awaited()
            if config.get("send_to_chat") and text != "SKIP":
                adapter.send_by_session.assert_awaited_once()
            else:
                adapter.send_by_session.assert_not_awaited()
            provider.text_chat.assert_awaited_once()
            request = provider.text_chat.await_args.kwargs
            assert not request.get("func_tool")
            assert "测试人格" in str(request) and "昨天去面试了" in str(request)
            assert "非用户发言" in str(request)
            return str(request)

        req = await turn(1, "laptop_online", "SKIP")
        search.assert_awaited_once()
        assert search.await_args.kwargs["session_id"] == umo
        assert search.await_args.kwargs["persona_id"] == "friend"
        assert "记忆样本" in req and memory_scope.current_adapter_access.get() is None
        orbit.push.assert_not_called()
        rows = await history()
        assert len(rows) == 4 and "非用户发言" in rows[-2]["content"] and "SKIP" in rows[-1]["content"]
        assert "记忆样本" not in str(rows) and "内心样本" not in str(rows)
        print("PASS EventBus, 4.25 main agent, persona, history, scoped LivingMemory, silent decision")

        policy["access_control"]["allowed_ids"] = "other"
        req = await turn(2, "laptop_offline", "好好休息")
        assert "记忆样本" not in req and "我返回了 SKIP" in req
        search.assert_awaited_once()
        orbit.push.assert_called_once()
        saved = await history()
        assert len(saved) == 6 and saved[-1]["content"] == "好好休息"
        print("PASS denied memory, previous SKIP, single Orbit delivery, single history pair")

        config["write_back"] = False
        policy.clear()
        search.side_effect = RuntimeError("offline")
        await turn(3, "laptop_online", "SKIP")
        assert search.await_count == 2 and await history() == saved
        config["memory_recall"] = False
        await turn(4, "laptop_offline", "SKIP")
        assert search.await_count == 2 and await history() == saved
        print("PASS unavailable and disabled recall, disabled write-back, no chat hook leakage")

        config.update(write_back=True, send_to_chat=True, send_to_orbit=False, memory_recall=True)
        policy["filtering_settings"] = {"memory_scope_mode": "user"}
        search.side_effect = None
        await turn(5, "laptop_online", "SKIP")
        assert search.await_args.kwargs["session_id"].endswith("weixin_oc:user:01")
        await turn(6, "laptop_offline", "忙完记得喝水")
        assert len(await history()) == 10
        orbit.push.assert_called_once()
        adapter.send_by_session.assert_awaited_once()
        print("PASS user-scoped recall, chat opted in, SKIP suppressed and one chat submitted")

        # Ordinary requests retain normal plugin hooks and their own tools.
        sensor = adapter.commit_event.call_args.args[0]
        ordinary = AstrMessageEvent("你好", sensor.message_obj, adapter.meta(), sensor.session_id)
        req = ProviderRequest(prompt="你好")
        await call_event_hook(ordinary, EventType.OnLLMRequestEvent, req)
        await call_event_hook(ordinary, EventType.OnLLMResponseEvent,
                              base.LLMResponse(role="assistant", completion_text="你好"))
        assert chat_hooks.await_count == 2 and not ordinary.is_stopped()
        assert "你返回了 SKIP" in req.system_prompt
        print("PASS ordinary request and response hooks plus environment summary")

        chat_hooks.reset_mock()
        config.update(send_to_chat=False, send_to_orbit=True)
        adapter.send_by_session.reset_mock()
        req = await turn(7, "air_high", "SKIP")
        assert "室内读数升高" in req and "提醒通风" in req
        assert search.await_args.kwargs["query"] == "室内读数升高"
        req = await turn(8, "doorbell", "有人按门铃啦")
        saved = await history()
        assert "室内读数升高" in saved[-4]["content"] and "SKIP" in saved[-3]["content"]
        assert "门铃响起" in saved[-2]["content"] and saved[-1]["content"] == "有人按门铃啦"
        assert orbit.push.call_count == 2
        print("PASS custom native events, recall, SKIP and delivered history")
        cfg["plugin_set"] = [MEMORY]
        await instance._respond("7"*32, "laptop_online")
        assert adapter.commit_event.call_count == 8
        assert len(await history()) == 14
        print("PASS disabled session does not enter EventBus")
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


if __name__ == "__main__":
    base.check = check
    internal = "astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal"
    with (patch(internal+"._record_internal_agent_stats", AsyncMock()),
          patch(internal+".Metric.upload", AsyncMock()),
          patch("astrbot.core.astr_main_agent.retrieve_knowledge_base", AsyncMock(return_value=""))):
        asyncio.run(base.run())
