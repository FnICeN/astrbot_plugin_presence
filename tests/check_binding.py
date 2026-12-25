"""Run as python -m astrbot_plugin_presence.tests.check_binding in an isolated SDK env."""

import asyncio
import json
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from astrbot.api.star import Context
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.config.default import VERSION
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.persona_mgr import PersonaManager
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial

from ..main import PresencePlugin
from ..binding import parse_target, recent_text
from ..events import Gate

UMO = "demo:FriendMessage:user:01"
KEY = "a" * 32
WELCOME = "欢迎回来，今天的面试还顺利吗？"


async def check(db, provider):
    ctx = object.__new__(Context)
    ctx.provider_manager = SimpleNamespace(
        get_provider_by_id=AsyncMock(return_value=provider),
        get_using_provider=Mock(return_value=provider),
    )
    adapter = SimpleNamespace(
        meta=lambda: SimpleNamespace(id="demo", name="demo"),
        send_by_session=AsyncMock(),
    )
    ctx.platform_manager = SimpleNamespace(platform_insts=[adapter])
    cm = ctx.conversation_manager = ConversationManager(db)
    acm = ctx.astrbot_config_mgr = SimpleNamespace(
        default_conf={}, get_conf=lambda umo: {}
    )
    pm = ctx.persona_manager = PersonaManager(db, acm)
    pm.personas_v3 = [
        dict(
            name="friend",
            prompt="像老朋友一样说话",
            _begin_dialogs_processed=[
                dict(role="user", content="示例问", _no_save=True),
                dict(role="assistant", content="示例答", _no_save=True),
            ],
        ),
        dict(name="forced", prompt="强制人格"),
    ]
    initial = [
        dict(role="user", content="旧消息"),
        dict(role="assistant", content="旧回复"),
        dict(
            role="user",
            content=[
                dict(type="text", text="我去面试"),
                dict(type="image_url", image_url="hidden"),
            ],
        ),
        dict(role="assistant", content="", tool_calls=[{}]),
        dict(role="tool", content="hidden"),
        dict(role="assistant", content="加油！"),
    ]
    assert recent_text(initial, 2) == [
        dict(role="user", content="我去面试"),
        initial[-1],
    ]
    assert (
        len(recent_text([dict(role="user", content="x" * 15000)], 1)[0]["content"])
        == 12000
    )
    conv = await db.create_conversation(UMO, "demo", initial, persona_id="friend")
    cid = cm.session_conversations[UMO] = conv.conversation_id

    async def history():
        return (await db.get_conversation_by_id(cid)).content

    schema = json.loads((Path(__file__).parents[1] / "_conf_schema.json").read_text("utf8"))
    old = dict(
        enabled=True,
        host="localhost",
        port=8883,
        cooldown_seconds=37,
        provider_id="old-test",
        persona="Old",
    )
    path = Path(db.db_path).with_name("old.json")
    path.write_text(json.dumps(old), encoding="utf8")
    config = AstrBotConfig(str(path), schema=schema)
    assert all(config[k] == v for k, v in old.items())
    assert not config["target_umo"] and not config["send_to_chat"]
    assert config["send_to_orbit"] and config["write_back"]
    print("PASS old AstrBot config migration")
    assert config["native_session"] and config["memory_recall"]
    config.update(target_umo=UMO, provider_id="override", history_limit=2, native_session=False)
    instance = PresencePlugin(ctx, config)
    orbit = SimpleNamespace(push=Mock(return_value="rendered"))
    instance._orbit = Mock(return_value=orbit)
    ctx.tool_loop_agent = AsyncMock(wraps=ctx.tool_loop_agent)
    provider.text_chat = AsyncMock(
        return_value=LLMResponse(role="assistant", completion_text=WELCOME)
    )
    await instance._respond(KEY)
    args = ctx.tool_loop_agent.await_args.kwargs
    assert args["chat_provider_id"] == "session-model"
    assert args["system_prompt"].startswith("像老朋友一样说话")
    assert [m["content"] for m in args["contexts"]] == [
        "示例问",
        "示例答",
        "我去面试",
        "加油！",
    ]
    assert not args["event"].is_admin() and args["tools"] is None
    assert provider.text_chat.await_count == 1
    assert "我去面试" in str(provider.text_chat.await_args) and "hidden" not in str(
        provider.text_chat.await_args
    )
    adapter.send_by_session.assert_not_awaited()
    orbit.push.assert_called_once()
    saved = await history()
    assert (
        saved[:-2] == initial
        and "Orbit 已显示" in saved[-2]["content"]
        and saved[-1]["content"] == WELCOME
    )
    print("PASS SDK agent, persona, model, text-only context, SQLite append, no chat")
    with patch(
        "astrbot.core.persona_mgr.sp.get_async",
        AsyncMock(return_value={"persona_id": "forced"}),
    ):
        orbit.push.return_value = "stored"
        await instance._respond(KEY)
        assert ctx.tool_loop_agent.await_args.kwargs["system_prompt"].startswith(
            "强制人格"
        )
        assert "Orbit 已收存" in (await history())[-2]["content"]
        assert (
            ctx.tool_loop_agent.await_args.kwargs["contexts"][-1]["content"] == WELCOME
        )
    print("PASS session rule, stored receipt, next-turn recall")

    saved = await history()
    config.update(follow_model=False, follow_persona=False, history_limit=0)
    orbit.push.return_value = "busy"
    await instance._respond(KEY)
    args = ctx.tool_loop_agent.await_args.kwargs
    assert not args["contexts"] and args["system_prompt"].startswith(config["persona"])
    assert args["chat_provider_id"] == "override"
    orbit.push.side_effect = TimeoutError
    await instance._respond(KEY)
    orbit.push.side_effect = None
    orbit.push.return_value = "rendered"
    config.update(write_back=False)
    await instance._respond(KEY)
    assert saved == await history()
    print("PASS overrides, history off, delivery failure, optional write-back")

    config.update(write_back=True, send_to_orbit=False, send_to_chat=True)
    orbit.push.reset_mock()
    await instance._respond(KEY)
    adapter.send_by_session.assert_awaited_once()
    dest, chain = adapter.send_by_session.await_args.args
    assert str(dest) == UMO and chain.chain[0].text == WELCOME
    assert "私聊适配器" in (await history())[-2]["content"]
    orbit.push.assert_not_called()
    print("PASS explicit private chat only (mock adapter)")

    config.update(send_to_chat=False, send_to_orbit=True)
    saved = await history()
    ctx.tool_loop_agent.reset_mock()
    for bad in ("demo:GroupMessage:123", "broken", "absent:FriendMessage:1"):
        config["target_umo"] = bad
        await instance._respond(KEY)
    config["target_umo"] = UMO
    other = await db.create_conversation("demo:FriendMessage:other", "demo")
    cm.session_conversations[UMO] = other.conversation_id
    await instance._respond(KEY)
    ctx.tool_loop_agent.assert_not_awaited()
    cm.session_conversations[UMO] = cid
    second = await db.create_conversation(
        UMO, "demo", content=[dict(role="user", content="新对话")]
    )

    async def change(**kw):
        cm.session_conversations[UMO] = second.conversation_id
        return LLMResponse(role="assistant", completion_text=WELCOME)

    ctx.tool_loop_agent.side_effect = change
    await instance._respond(KEY)
    orbit.push.assert_not_called()
    assert saved == await history()
    ctx.tool_loop_agent.side_effect = None
    config["history_limit"] = 30
    await instance._respond(KEY)
    assert ctx.tool_loop_agent.await_args.kwargs["contexts"][0]["content"] == "新对话"
    assert len((await db.get_conversation_by_id(second.conversation_id)).content) == 3
    print("PASS invalid targets, ownership, mid-turn switch, next conversation")
    cm.session_conversations[UMO] = cid

    async def append(**kw):
        await cm.add_message_pair(
            cid,
            dict(role="user", content="hello"),
            dict(role="assistant", content="ok"),
        )
        return LLMResponse(role="assistant", completion_text=WELCOME)

    ctx.tool_loop_agent.side_effect = append
    orbit.push.reset_mock()
    await instance._respond(KEY)
    orbit.push.assert_not_called()
    assert len(await history()) == len(saved) + 2
    ctx.tool_loop_agent.side_effect = None
    orbit.push.side_effect = lambda *_: (
        cm.session_conversations.update({UMO: second.conversation_id}) or "rendered"
    )
    await instance._respond(KEY)
    assert len(await history()) == len(saved) + 2
    assert len((await db.get_conversation_by_id(second.conversation_id)).content) == 3
    print("PASS concurrent messages and post-delivery switch")
    cm.session_conversations[UMO] = cid
    orbit.push.side_effect = None
    orbit.push.return_value = "rendered"
    config.update(environment_context=False, history_limit=0)
    for kind, hint in [("laptop_online", "可能开始工作"), ("laptop_offline", "可能结束工作")]:
        provider.text_chat.return_value = LLMResponse(role="assistant", completion_text="加油呀")
        await instance._respond(KEY, kind)
        args = ctx.tool_loop_agent.await_args.kwargs
        assert hint in args["prompt"] and hint in args["event"].message_str
        assert "回家" not in args["system_prompt"] + args["prompt"]
        note = (await history())[-2]["content"]
        assert hint in note and "回家" not in note
    print("PASS laptop prompts and correct bound history without extra context")

    # A new same-kind observation may arrive while a previous model call runs.
    db_path = Path(db.db_path).with_name("presence.db")
    instance.gate = Gate(db_path, 1800)
    config.update(environment_context=True)
    now = int(time.time())
    assert instance.gate.claim(KEY, now-5, "home_arrived") == "accepted"
    saved = await history()
    orbit.push.reset_mock()
    adapter.send_by_session.reset_mock()

    async def skip(**kwargs):
        assert instance.gate.claim("b"*32, now, "home_arrived") == "cooldown"
        return LLMResponse(role="assistant", completion_text="SKIP")

    ctx.tool_loop_agent.side_effect = skip
    await instance._respond(KEY, "home_arrived", now-5)
    ctx.tool_loop_agent.side_effect = None
    orbit.push.assert_not_called()
    adapter.send_by_session.assert_not_awaited()
    after_skip = await history()
    assert saved == after_skip[:-2]
    assert "回家" in after_skip[-2]["content"] and "北京时间" in after_skip[-2]["content"]
    assert "我返回了 SKIP" in after_skip[-1]["content"]
    instance.gate = Gate(db_path, 1800)
    event = SimpleNamespace(is_private_chat=lambda: True, unified_msg_origin=UMO,
                            stop_event=Mock(), plain_result=lambda x: x)
    status = "".join([text async for text in instance.presence_status(event)])
    assert "v0.4.0" in status and "Agent返回了 SKIP" in status
    req = SimpleNamespace(system_prompt="人格")
    await instance.add_environment(event, req)
    await instance.add_environment(event, req)
    assert req.system_prompt.count("你返回了 SKIP") == 1
    await instance._generate("c"*32, parse_target(config), "laptop_online")
    assert "你返回了 SKIP" in ctx.tool_loop_agent.await_args.kwargs["system_prompt"]
    assert "你返回了 SKIP" in str(provider.text_chat.await_args)
    config.update(environment_context=False, history_limit=2)
    await instance._generate("d"*32, parse_target(config), "laptop_offline")
    assert "我返回了 SKIP" in str(provider.text_chat.await_args)
    config.update(write_back=False)
    provider.text_chat.return_value = LLMResponse(role="assistant", completion_text="SKIP")
    assert instance.gate.claim("e"*32, now, "laptop_offline") == "accepted"
    await instance._respond("e"*32, "laptop_offline", now)
    assert "笔记本离线事件，Agent返回了 SKIP" in instance.gate.summary(now)
    assert after_skip == await history()
    config.update(write_back=True)
    async def switch_and_skip(**kw):
        cm.session_conversations[UMO] = second.conversation_id
        return LLMResponse(role="assistant", completion_text="SKIP")
    ctx.tool_loop_agent.side_effect = switch_and_skip
    assert instance.gate.claim("f"*32, now, "laptop_online") == "accepted"
    await instance._respond("f"*32, "laptop_online", now)
    assert after_skip == await history()
    assert len((await db.get_conversation_by_id(second.conversation_id)).content) == 3
    assert "笔记本上线事件，Agent返回了 SKIP" in instance.gate.summary(now)
    orbit.push.assert_not_called()
    adapter.send_by_session.assert_not_awaited()
    print("PASS SKIP in history, disabled write-back, session switch, no delivery")
    for private, target, enabled in [(False, UMO, True), (True, "other", True), (True, UMO, False)]:
        config.update(environment_context=enabled)
        req = SimpleNamespace(system_prompt="人格")
        event.is_private_chat = lambda: private
        event.unified_msg_origin = target
        await instance.add_environment(event, req)
        assert req.system_prompt == "人格"
    print("PASS SKIP during cooldown, persistence, /presence, bound chat, agent prompt, isolation")


async def run():
    print("AstrBot", VERSION)
    with tempfile.TemporaryDirectory() as root:
        db = SQLiteDatabase(str(Path(root) / "check.db"))
        provider = ProviderOpenAIOfficial(
            dict(
                id="session-model",
                type="openai_chat_completion",
                key=["dummy"],
                model="test",
            ),
            {},
        )
        try:
            await db.initialize()
            with (
                patch(
                    "astrbot.core.persona_mgr.sp.get_async", AsyncMock(return_value={})
                ),
                patch(
                    "astrbot_plugin_presence.main.StarTools.get_data_dir",
                    return_value=Path(root),
                ),
            ):
                await check(db, provider)
        finally:
            await provider.client.close()
            await db.engine.dispose()


if __name__ == "__main__":
    asyncio.run(run())
