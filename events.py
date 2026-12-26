"""Validate the v1 facts and render only server-defined environment notes."""

from dataclasses import dataclass
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from contextlib import closing
from pathlib import Path

TOPIC = "orbit/presence/event"
MAX_AGE = 90
CLOCK_SKEW = 10
SKIP_LIMIT = 8
SHANGHAI = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class Rule:
    source: str
    fact: str
    mode: str = "context"
    intent: str = ""
    ttl_seconds: int = 86400
    cooldown_seconds: int = 0
    repeat: bool = False
    label: str = ""
    keep_edge: bool = False


# Optional compatibility profile. Source keys are mutually exclusive state slots.
DEFAULTS = {
    "home_arrived": Rule("phone", "手机回到家庭网络，推测用户已回家", "proactive",
                         "欢迎用户回家", repeat=True, label="回家", keep_edge=True),
    "home_present": Rule("phone", "手机已连接家庭网络", repeat=True),
    "home_left": Rule("phone", "手机持续离开家庭网络，推测用户可能已离家", repeat=True, keep_edge=True),
    "home_unknown": Rule("phone", "手机状态未知", repeat=True),
    "laptop_online": Rule("laptop", "笔记本接入家庭网络，用户可能开始工作了", "proactive",
                          "在用户开始工作时打个招呼或送上鼓励", label="笔记本上线", keep_edge=True),
    "laptop_offline": Rule("laptop", "笔记本断开家庭网络，用户可能结束工作了", "proactive",
                           "在用户结束工作时道声辛苦或聊聊休息", label="笔记本离线", keep_edge=True),
    "laptop_unknown": Rule("laptop", "笔记本状态未知"),
}
IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,47}")


def catalog(config):
    """Only trusted local settings supply model-facing text. No global mutation."""
    rules = DEFAULTS.copy() if config.get("network_preset", True) else {}
    rows = config.get("event_rules", [])
    if not isinstance(rows, list) or len(rows) > 64:
        raise ValueError("event_rules must be a list of up to 64 entries")
    fields = {"__template_key", "template", "type", "source", "fact", "mode",
              "intent", "ttl_seconds", "cooldown_seconds", "repeat"}
    for i, row in enumerate(rows, 1):
        def invalid(field):
            raise ValueError(f"event_rules[{i}] invalid or reserved {field}")

        if not isinstance(row, dict) or row.keys() - fields:
            invalid("fields")
        kind, source = row.get("type"), row.get("source")
        for name, value in (("type", kind), ("source", source)):
            if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
                invalid(name)
        if kind in DEFAULTS or kind in rules:
            invalid("type")
        if source in ("phone", "laptop"):
            invalid("source")
        mode = row.get("mode", "context")
        if mode not in ("record", "context", "proactive"):
            invalid("mode")
        fact, intent = row.get("fact"), row.get("intent", "")
        for field, text in (("fact", fact), ("intent", intent)):
            if not isinstance(text, str) or len(text) > 96 or not text.isprintable():
                invalid(field)
        if not fact.strip() or (mode == "proactive" and not intent.strip()):
            invalid("fact/intent")
        ttl, cooldown = row.get("ttl_seconds", 86400), row.get("cooldown_seconds", 1800)
        if type(ttl) is not int or not 1 <= ttl <= 86400:
            invalid("ttl_seconds")
        if type(cooldown) is not int or not 0 <= cooldown <= 86400:
            invalid("cooldown_seconds")
        repeat = row.get("repeat", False)
        if type(repeat) is not bool:
            invalid("repeat")
        rules[kind] = Rule(source, fact.strip(), mode, intent.strip(), ttl, cooldown, repeat)
    return rules


def decode(payload: bytes, now: float, rules=DEFAULTS) -> tuple[str, str, int] | None:
    if len(payload) > 512:
        return None
    try:
        event = json.loads(payload.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(event, dict) or set(event) != {"v", "id", "type", "ts"}:
        return None
    if (
        type(event["v"]) is not int
        or event["v"] != 1
        or not isinstance(event["type"], str)
        or event["type"] not in rules
    ):
        return None
    if (
        type(event["ts"]) is not int
        or not now - MAX_AGE <= event["ts"] <= now + CLOCK_SKEW
    ):
        return None
    key = event["id"]
    if isinstance(key, str) and re.fullmatch("[0-9a-f]{32}", key):
        return key, event["type"], event["ts"]
    return None


def parse(payload: bytes, now: float) -> str | None:
    result = decode(payload, now)
    return result[0] if result else None


class Gate:
    """One installation, one owner. Reserve before invoking any external service."""

    def __init__(self, path: Path, cooldown: int, rules=None):
        if not 1 <= cooldown <= 86400:
            raise ValueError("cooldown_seconds must be in 1..86400")
        self.path = path
        self.rules = DEFAULTS if rules is None else rules
        self.cooldown = cooldown
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS seen(id TEXT PRIMARY KEY, ts REAL)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS last_run(slot INTEGER PRIMARY KEY, ts REAL)"
            )

            db.execute("CREATE TABLE IF NOT EXISTS rule_runs(kind TEXT PRIMARY KEY, ts REAL)")
            db.execute("CREATE TABLE IF NOT EXISTS environment(device TEXT PRIMARY KEY, kind TEXT, ts INTEGER)")
            db.execute("""CREATE TABLE IF NOT EXISTS recent_edges(
                kind TEXT PRIMARY KEY, ts INTEGER, event_id TEXT, decision TEXT)""")
            db.execute("INSERT OR IGNORE INTO recent_edges(kind,ts) SELECT kind,ts FROM environment")
            # One row per accepted event, independent of the latest device state.
            db.execute("""CREATE TABLE IF NOT EXISTS presence_turns(
                event_id TEXT PRIMARY KEY, kind TEXT NOT NULL, ts INTEGER NOT NULL,
                skipped INTEGER NOT NULL DEFAULT 0)""")
            db.execute("""INSERT OR IGNORE INTO presence_turns(event_id,kind,ts,skipped)
                SELECT event_id,kind,ts,1 FROM recent_edges
                WHERE decision='silent' AND event_id IS NOT NULL AND ts IS NOT NULL""")

    def mark_silent(self, key: str) -> bool:
        with closing(sqlite3.connect(self.path)) as db, db:
            saved = db.execute("UPDATE presence_turns SET skipped=1 WHERE event_id=? AND skipped=0", (key,)).rowcount
            if saved:
                db.execute("UPDATE recent_edges SET decision='silent' WHERE event_id=?", (key,))
            return bool(saved)

    def summary(self, now: float, *, for_agent=False) -> str:
        def stamp(ts):
            return datetime.fromtimestamp(ts, SHANGHAI).strftime("%m-%d %H:%M:%S")

        with closing(sqlite3.connect(self.path)) as db:
            db.execute("BEGIN")
            bounds = (now - 86400, now + CLOCK_SKEW)
            visible = {k: r for k, r in self.rules.items() if not for_agent or r.mode != "record"}
            if not visible:
                return ""
            latest = db.execute("SELECT device,kind,ts FROM environment WHERE ts>? AND ts<=? ORDER BY ts DESC", bounds)
            current = [f"{stamp(ts)} {visible[k].fact}" for device, k, ts in latest
                       if k in visible and visible[k].source == device and now - ts < visible[k].ttl_seconds]
            edges = db.execute("""SELECT kind,ts FROM recent_edges e WHERE ts>? AND ts<=?
                AND NOT EXISTS (SELECT 1 FROM environment WHERE kind=e.kind AND ts=e.ts)
                ORDER BY ts DESC""", bounds)
            earlier = [f"{stamp(ts)} {visible[k].fact}" for k, ts in edges
                       if k in visible and visible[k].keep_edge]
            slots = ",".join("?" for _ in visible)
            skipped = db.execute(f"""SELECT kind,ts,count(*) OVER () FROM presence_turns
                WHERE skipped=1 AND ts>? AND ts<=? AND kind IN ({slots})
                ORDER BY ts DESC,rowid DESC LIMIT ?""", (*bounds, *visible, SKIP_LIMIT)).fetchall()
        sections = []
        if current:
            sections.append("最近观测（北京时间，24 小时内）\n" + "\n".join(current))
        if earlier:
            sections.append("此前变化（非当前状态）\n" + "\n".join(earlier))
        if skipped:
            total = skipped[0][2]
            label = "你" if for_agent else "Agent"
            title = f"主动问候静默记录（近 24 小时共 {total} 次，按北京时间列出最近 {len(skipped)} 次）"
            rows = [f"{stamp(ts)} {visible[k].label or visible[k].fact}事件，{label}返回了 SKIP，未发送问候。"
                    for k, ts, _ in skipped]
            sections.append("\n".join([title, *rows]))
        return "\n".join(sections)

    def describe(self, now: float) -> str:
        facts = self.summary(now, for_agent=True)
        if not facts:
            return ""
        return ("\n【Presence 已接收的环境事件，非用户发言】\n" + facts +
                ("\n手机离家时间为持续断开 3 分钟后的确认时间。" if "home_left" in self.rules else "")
                + "\n被问及推送时，区分插件已收到的事件和微信聊天消息。设备变化不能证明操作者身份。"
                "以每台设备的最近观测为准。若有静默记录，它记载了你过去收到事件后主动跳过问候的决定。")

    def claim(self, key: str, now: float,
              kind: str = "home_arrived", ts: int | None = None) -> str:
        ts = int(now) if ts is None else ts
        rule = self.rules[kind]
        device = rule.source
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM seen WHERE ts < ?", (now - 86400,))
            db.execute("DELETE FROM presence_turns WHERE ts <= ?", (now - 86400,))
            if not db.execute(
                "INSERT OR IGNORE INTO seen VALUES (?, ?)", (key, now)
            ).rowcount:
                return "duplicate"
            previous = db.execute("SELECT ts,kind FROM environment WHERE device=?", (device,)).fetchone()
            if previous and ts < previous[0]:
                return "out_of_order"
            if (not rule.repeat and previous and previous[1] == kind
                    and ts - previous[0] < rule.ttl_seconds):
                return "unchanged"
            db.execute("INSERT OR REPLACE INTO environment VALUES(?,?,?)", (device, kind, ts))
            db.execute("INSERT OR REPLACE INTO recent_edges(kind,ts,event_id) VALUES(?,?,?)", (kind, ts, key))
            if rule.mode != "proactive":
                return "state_only"
            if kind == "home_arrived":
                last = db.execute("SELECT ts FROM last_run WHERE slot=1").fetchone()
                if last and now - last[0] < self.cooldown:
                    return "cooldown"
                db.execute("INSERT OR REPLACE INTO last_run VALUES (1, ?)", (now,))
            elif rule.cooldown_seconds:
                last = db.execute("SELECT ts FROM rule_runs WHERE kind=?", (kind,)).fetchone()
                if last and now - last[0] < rule.cooldown_seconds:
                    return "cooldown"
                db.execute("INSERT OR REPLACE INTO rule_runs VALUES (?, ?)", (kind, now))
            db.execute("INSERT INTO presence_turns(event_id,kind,ts) VALUES(?,?,?)", (key,kind,ts))
            return "accepted"
