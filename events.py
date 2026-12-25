"""Validate the v1 facts and render only server-defined environment notes."""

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
STATES = {
    "home_arrived": ("phone", "手机回到家庭网络，推测用户已回家"),
    "home_present": ("phone", "手机已连接家庭网络"),
    "home_left": ("phone", "手机持续离开家庭网络，推测用户可能已离家"),
    "home_unknown": ("phone", "手机状态未知"),
    "laptop_online": ("laptop", "笔记本接入家庭网络，用户可能开始工作了"),
    "laptop_offline": ("laptop", "笔记本断开家庭网络，用户可能结束工作了"),
    "laptop_unknown": ("laptop", "笔记本状态未知"),
}
GREETINGS = {
    "home_arrived": "欢迎用户回家",
    "laptop_online": "在用户开始工作时打个招呼或送上鼓励",
    "laptop_offline": "在用户结束工作时道声辛苦或聊聊休息",
}
EVENT_NAMES = {
    "home_arrived": "回家",
    "laptop_online": "笔记本上线",
    "laptop_offline": "笔记本离线",
}


def decode(payload: bytes, now: float) -> tuple[str, str, int] | None:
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
        or event["type"] not in STATES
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

    def __init__(self, path: Path, cooldown: int):
        if not 1 <= cooldown <= 86400:
            raise ValueError("cooldown_seconds must be in 1..86400")
        self.path = path
        self.cooldown = cooldown
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS seen(id TEXT PRIMARY KEY, ts REAL)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS last_run(slot INTEGER PRIMARY KEY, ts REAL)"
            )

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
            latest = db.execute("SELECT kind,ts FROM environment WHERE ts>? AND ts<=? ORDER BY ts DESC", bounds).fetchall()
            edges = db.execute(
                "SELECT kind,ts FROM recent_edges WHERE ts>? AND ts<=? ORDER BY ts DESC", bounds).fetchall()
            skipped = db.execute("""SELECT kind,ts,count(*) OVER () FROM presence_turns
                WHERE skipped=1 AND ts>? AND ts<=? ORDER BY ts DESC,rowid DESC LIMIT ?""",
                (*bounds, SKIP_LIMIT)).fetchall()
        current = [f"{stamp(ts)} {STATES[k][1]}" for k, ts in latest if k in STATES]
        earlier = [f"{stamp(ts)} {STATES[k][1]}" for k, ts in edges if (k, ts) not in latest and
                   k in ("home_arrived", "home_left", "laptop_online", "laptop_offline")]
        sections = []
        if current:
            sections.append("最近观测（北京时间，24 小时内）\n" + "\n".join(current))
        if earlier:
            sections.append("此前变化（非当前状态）\n" + "\n".join(earlier))
        if skipped:
            total = skipped[0][2]
            label = "你" if for_agent else "Agent"
            title = f"主动问候静默记录（近 24 小时共 {total} 次，按北京时间列出最近 {len(skipped)} 次）"
            rows = [f"{stamp(ts)} {EVENT_NAMES[k]}事件，{label}返回了 SKIP，未发送问候。"
                    for k, ts, _ in skipped if k in EVENT_NAMES]
            sections.append("\n".join([title, *rows]))
        return "\n".join(sections)

    def describe(self, now: float) -> str:
        facts = self.summary(now, for_agent=True)
        if not facts:
            return ""
        return ("\n【Presence 已接收的家庭网络事件，非用户发言】\n" + facts +
                "\n手机离家时间为持续断开 3 分钟后的确认时间。被问及推送时，区分插件已收到的事件和微信聊天消息。"
                "以每台设备的最近观测为准。若有静默记录，它记载了你过去收到事件后主动跳过问候的决定。")

    def claim(self, key: str, now: float,
              kind: str = "home_arrived", ts: int | None = None) -> str:
        ts = int(now) if ts is None else ts
        device = STATES[kind][0]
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
            if (device == "laptop" and previous and previous[1] == kind
                    and ts - previous[0] < 86400):
                return "unchanged"
            db.execute("INSERT OR REPLACE INTO environment VALUES(?,?,?)", (device, kind, ts))
            db.execute("INSERT OR REPLACE INTO recent_edges(kind,ts,event_id) VALUES(?,?,?)", (kind, ts, key))
            if kind not in GREETINGS:
                return "state_only"
            if device == "phone":
                last = db.execute("SELECT ts FROM last_run WHERE slot=1").fetchone()
                if last and now - last[0] < self.cooldown:
                    return "cooldown"
                db.execute("INSERT OR REPLACE INTO last_run VALUES (1, ?)", (now,))
            db.execute("INSERT INTO presence_turns(event_id,kind,ts) VALUES(?,?,?)", (key,kind,ts))
            return "accepted"
