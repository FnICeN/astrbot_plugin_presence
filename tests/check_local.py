import asyncio
import json
import logging
import socket
import sys
import time
import tempfile
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from amqtt.broker import Broker
from astrbot.api.star import Context
from astrbot.core.config.default import VERSION
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
from astrbot_plugin_orbit import main as orbit
from astrbot_plugin_presence import main as plugin
from ..scripts.simulate import simulate
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

logging.getLogger("amqtt").setLevel(logging.WARNING)
logging.getLogger("transitions").setLevel(logging.WARNING)


def tls(d):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]),
            False,
        )
        .sign(key, hashes.SHA256())
    )
    (d / "ca.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (d / "test.key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    for role in ["listener", "reporter"]:
        (d / f"presence-{role}.pass").write_text("local-test")


async def check(d):
    print("AstrBot", VERSION)
    tls(d)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = {
        "listeners": {
            "default": {
                "type": "tcp",
                "bind": f"127.0.0.1:{port}",
                "ssl": True,
                "certfile": str(d / "ca.pem"),
                "keyfile": str(d / "test.key"),
            }
        },
        "plugins": {
            "amqtt.plugins.authentication.AnonymousAuthPlugin": {
                "allow_anonymous": True
            }
        },
    }
    broker = Broker(settings)
    config = {
        k: v["default"]
        for k, v in json.loads(
            Path(plugin.__file__).with_name("_conf_schema.json").read_text("utf8")
        ).items()
    }
    config.update(enabled=True, host="127.0.0.1", port=port, provider_id="test",
                  event_rules=[dict(type="lamp_on", source="lamp", fact="夜灯已打开"),
                               dict(type="bell", source="door", fact="门铃响起", mode="proactive",
                                    intent="提醒查看门铃"),
                               dict(type="chime", source="entry", fact="访客按铃", mode="proactive",
                                    intent="提醒查看门口", repeat=True)])
    provider = ProviderOpenAIOfficial(
        dict(id="test", type="openai_chat_completion", key=["dummy"], model="test"),
        {},
    )
    provider.text_chat = AsyncMock(
        return_value=LLMResponse(role="assistant", completion_text="欢迎回家！")
    )
    ctx = object.__new__(Context)
    ctx.provider_manager = SimpleNamespace(
        get_provider_by_id=AsyncMock(return_value=provider)
    )
    ctx.get_registered_star = Mock(
        return_value=SimpleNamespace(
            module=orbit, activated=True, star_cls=orbit.OrbitPlugin(ctx)
        )
    )
    statuses = []

    def push(text, directory, pin):
        print("Agent output", text, flush=True)
        status = "mock-rendered"
        statuses.append(status)
        return status

    with (
        patch.object(plugin.StarTools, "get_data_dir", return_value=d),
        patch.object(orbit, "push", side_effect=push) as send,
    ):
        presence = plugin.PresencePlugin(ctx, config)
        await broker.start()
        try:
            decisions = []
            await presence.initialize()
            claim = presence.gate.claim

            def record(*args):
                decision = claim(*args)
                decisions.append(decision)
                return decision

            presence.gate.claim = record
            await asyncio.wait_for(presence.ready.wait(), 10)
            await broker.shutdown()
            await asyncio.sleep(0.5)
            assert not presence.ready.is_set()
            broker = Broker(settings)
            await broker.start()
            await asyncio.wait_for(presence.ready.wait(), 10)
            print("PASS reconnect")
            if "--reporter" in sys.argv:
                from presence_probe.publish import packet, send as publish
                from presence_probe.state import Tracker, fingerprint
                secret = bytes(range(32))
                (d / "bindings.json").write_text(json.dumps({
                    "key": secret.hex(), "devices": {
                        "xiaomi13": fingerprint(secret, "aa0000000001"),
                        "laptop": fingerprint(secret, "aa0000000002"),
                    }}))
                tracker = Tracker(d)
                t = int(time.time())
                tracker.start(t-255)
                tracker.update(t-250, "xiaomi13", "leave")
                tracker.update(t-84, "laptop", "join")
                facts = []
                tracker.publish = lambda kind, ts: facts.append(packet(kind, ts))
                tracker.update(t-70)
                tracker.update(t-69)
                tracker.update(t-67, "laptop", "leave")
                tracker.update(t-15, "xiaomi13", "join")
                tracker.update(t-7)
                tracker.update(t)
                assert [item["type"] for item in facts] == [
                    "home_left", "laptop_online", "laptop_offline", "home_arrived"]
                for item, expected in zip(facts[:-1], ["state_only", "accepted", "accepted"]):
                    assert await asyncio.to_thread(publish, item, d, "127.0.0.1", port) == "PUBACK"
                    async with asyncio.timeout(5):
                        while not decisions:
                            await asyncio.sleep(0.01)
                        await presence.inbox.join()
                        if presence.turn:
                            await presence.turn
                    assert decisions == [expected], decisions
                    decisions.clear()
                assert send.call_count == provider.text_chat.await_count == 2
                for call, hint in zip(provider.text_chat.await_args_list, ["可能开始工作", "可能结束工作"]):
                    assert hint in str(call) and "欢迎用户回家" not in str(call)
                provider.text_chat.reset_mock()
                ctx.provider_manager.get_provider_by_id.reset_mock()
                send.reset_mock()
                statuses.clear()
                config["target_umo"] = "demo:FriendMessage:test"
                for private, umo, expect in [(False,config["target_umo"],False),
                                             (True,"demo:FriendMessage:other",False),
                                             (True,config["target_umo"],True)]:
                    req = SimpleNamespace(system_prompt="original")
                    await presence.add_environment(SimpleNamespace(
                        is_private_chat=lambda: private, unified_msg_origin=umo), req)
                    assert ("可能已离家" in req.system_prompt) == expect
                    assert ("笔记本断开" in req.system_prompt) == expect
                    assert ("可能结束工作" in req.system_prompt) == expect
                    assert ("可能开始工作" in req.system_prompt) == expect
                config["target_umo"] = ""
                print("PASS TLS laptop events, quiet departure and bound-only context")
                for item in [facts[-1],facts[-1],packet("home_arrived", t)]:
                    assert await asyncio.to_thread(publish, item, d, "127.0.0.1", port) == "PUBACK"
            else:
                await asyncio.to_thread(simulate, d, "127.0.0.1", port, True)
            await asyncio.sleep(0.8)
            await presence.inbox.join()
            assert decisions == ["accepted", "duplicate", "cooldown"], decisions
            assert presence.turn
            await presence.turn
            if "--reporter" in sys.argv:
                config["target_umo"] = "demo:FriendMessage:test"
                for private, target, expected in [(False, True, False), (True, False, False), (True, True, True)]:
                    message = SimpleNamespace(is_private_chat=lambda: private, stop_event=Mock(),
                        unified_msg_origin=config["target_umo"] if target else "demo:FriendMessage:other",
                        plain_result=lambda x: x)
                    result = "".join([text async for text in presence.presence_status(message)])
                    assert ("已回家" in result and "可能已离家" in result) == expected
                    if expected:
                        assert "已订阅" in result and "此前变化" in result
                    else:
                        assert "笔记本" not in result and "已回家" not in result
                config["target_umo"] = ""
                print("PASS /presence recent events, private binding and group isolation")
            print(
                "agent calls",
                ctx.provider_manager.get_provider_by_id.await_count,
                "push calls",
                send.call_count,
                "receipt",
                statuses,
            )
            assert (
                ctx.provider_manager.get_provider_by_id.await_count
                == send.call_count
                == len(statuses)
                == 1
            )
            provider.text_chat.assert_awaited_once()
            for bad in ["SKIP", "x" * 49, "a\nb"]:
                provider.text_chat.return_value = LLMResponse(
                    role="assistant", completion_text=bad
                )
                await presence._respond("0" * 32)
            send.assert_called_once()
            print("PASS silence and output validation")
            if "--reporter" in sys.argv:
                decisions.clear()
                provider.text_chat.return_value = LLMResponse(role="assistant", completion_text="有访客啦")
                for kind in ["lamp_on", "bell"]:
                    item = packet(kind, int(time.time()), {"lamp_on", "bell"})
                    assert await asyncio.to_thread(publish, item, d, "127.0.0.1", port) == "PUBACK"
                async with asyncio.timeout(5):
                    while len(decisions) < 2:
                        await asyncio.sleep(0.01)
                    await presence.inbox.join()
                    await presence.turn
                assert decisions == ["state_only", "accepted"]
                request = str(provider.text_chat.await_args)
                assert "门铃响起" in request and "夜灯已打开" in request and "提醒查看门铃" in request
                assert send.call_count == 2
                print("PASS custom context and proactive events over TLS")
                # A second press during cooldown must not cancel the first reply.
                generating = asyncio.Event()
                finish = asyncio.Event()

                async def chime_reply(key, target, kind):
                    generating.set()
                    await finish.wait()
                    return None, "有人按铃"

                decisions.clear()
                send.reset_mock()
                with patch.object(presence, "_generate", side_effect=chime_reply) as reply:
                    async with asyncio.timeout(5):
                        for _ in range(2):
                            item = packet("chime", int(time.time()), {"chime"})
                            presence._enqueue(json.dumps(item).encode())
                            await presence.inbox.join()
                            await generating.wait()
                        finish.set()
                        await presence.turn
                assert decisions == ["accepted", "cooldown"], decisions
                reply.assert_awaited_once()
                send.assert_called_once()
                print("PASS repeated custom event preserves first reply during cooldown")
                started = asyncio.Event()
                release = asyncio.Event()
                calls = []

                async def generate(key, target, kind):
                    calls.append(kind)
                    if kind == "laptop_online":
                        started.set()
                        await release.wait()
                    return None, kind

                presence._generate = generate
                send.reset_mock()
                presence.gate.cooldown = 1
                await asyncio.sleep(1.1)
                async with asyncio.timeout(5):
                    for kind in ("laptop_online", "home_arrived", "laptop_offline"):
                        presence._enqueue(json.dumps(packet(kind, int(time.time()))).encode())
                        await presence.inbox.join()
                        if kind == "laptop_online":
                            await started.wait()
                    assert calls == ["laptop_online"], calls
                    release.set()
                    await presence.turn
                assert calls == ["laptop_online", "home_arrived", "laptop_offline"], calls
                assert [c.args[0] for c in send.call_args_list] == ["home_arrived", "laptop_offline"]
                print("PASS serialized home and laptop turns, superseded greeting skipped")
        finally:
            await presence.terminate()
            await broker.shutdown()
            await provider.client.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as root:
        asyncio.run(check(Path(root)))
