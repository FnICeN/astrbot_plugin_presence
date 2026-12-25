import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from events import Gate, parse


class PresenceTests(unittest.TestCase):
    def test_silent_receipt_is_per_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate = Gate(Path(tmp) / "presence.db", 1)
            gate.claim("a", 100)
            gate.mark_silent("a")
            self.assertIn("你返回了 SKIP", gate.describe(120))
            gate.claim("b", 200)
            gate.mark_silent("a")
            note = gate.describe(201)
            self.assertEqual(note.count("你返回了 SKIP"), 1)
            self.assertIn("08:01:40", note)
            self.assertNotIn("SKIP", note.split("08:03:20")[1].splitlines()[0])

    def test_late_skip_and_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "presence.db"
            gate = Gate(path, 1800)
            self.assertEqual(gate.claim("a", 100), "accepted")
            self.assertEqual(gate.claim("b", 110), "cooldown")
            self.assertTrue(gate.mark_silent("a"))
            self.assertFalse(gate.mark_silent("b"))
            note = Gate(path, 1800).summary(111)
            self.assertEqual(note.count("SKIP"), 1)
            self.assertIn("08:01:40", next(x for x in note.splitlines() if "SKIP" in x))
            self.assertNotIn("SKIP", gate.describe(86500))

    def test_upgrade_keeps_old_silence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "presence.db"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE recent_edges(kind TEXT PRIMARY KEY, ts INTEGER, event_id TEXT, decision TEXT)")
                db.execute("INSERT INTO recent_edges VALUES ('home_arrived',100,'a','silent')")
                db.execute("INSERT INTO recent_edges VALUES ('laptop_online',105,'b',NULL)")
            db.close()
            gate = Gate(path, 1800)
            gate.claim("c", 120)
            note = Gate(path, 1800).describe(130)
            self.assertEqual(note.count("你返回了 SKIP"), 1)
            self.assertIn("08:01:40", note)
            self.assertEqual(gate.summary(86520), "")

    def test_skip_history_has_a_limit_and_total(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate = Gate(Path(tmp) / "presence.db", 1)
            for i in range(20):
                gate.claim(str(i), i + 1)
                gate.mark_silent(str(i))
            note = gate.describe(25)
            self.assertIn("共 20 次", note)
            self.assertIn("08:00:20", note)
            self.assertNotIn("08:00:01", note)
            self.assertEqual(note.count("你返回了 SKIP"), 8)

    def test_departure_survives_arrival_and_upgrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "presence.db"
            db = sqlite3.connect(path)
            db.execute("CREATE TABLE environment(device TEXT PRIMARY KEY, kind TEXT, ts INTEGER)")
            db.execute("INSERT INTO environment VALUES ('phone','home_left',100)")
            db.commit()
            db.close()
            gate = Gate(path, 1800)
            self.assertEqual(gate.claim("a", 200, "home_arrived", 200), "accepted")
            note = Gate(path, 1800).describe(210)
            self.assertLess(note.index("已回家"), note.index("此前变化"))
            self.assertGreater(note.index("可能已离家"), note.index("此前变化"))
            self.assertIn("08:01:40", note)
            self.assertNotIn("已离家", gate.describe(86500))
            self.assertEqual(gate.summary(86600), "")

    def test_state_only_and_freshness(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "presence.db"
            gate = Gate(path, 1800)
            self.assertEqual(gate.claim("a", 100, "home_left", 100), "state_only")
            self.assertEqual(gate.claim("b", 101, "home_arrived", 99), "out_of_order")
            self.assertEqual(gate.claim("c", 102, "home_arrived", 102), "accepted")
            self.assertEqual(gate.claim("d", 103, "laptop_online", 103), "accepted")
            self.assertEqual(gate.claim("e", 104, "home_left", 104), "state_only")
            self.assertEqual(gate.claim("f", 105, "home_arrived", 105), "cooldown")
            note = Gate(path, 1800).describe(106)
            self.assertIn("已回家", note)
            self.assertIn("笔记本接入", note)
            self.assertEqual(gate.describe(105+86400), "")

    def test_strict_type(self):
        for kind in ([], None, "home_left + prompt", "wifi_connected", {}):
            raw = json.dumps(dict(v=1, id="a"*32, ts=500, type=kind)).encode()
            self.assertIsNone(parse(raw, 500))

    def test_exact_contract(self):
        event = dict(v=1, id="a" * 32, ts=500, type="home_arrived")
        self.assertEqual(parse(json.dumps(event).encode(), 500), event["id"])
        for change in (
            dict(v=True),
            dict(ts=True),
            dict(ts=409),
            dict(ts=511),
            dict(type="wifi_connected"),
            dict(id="123"),
            dict(prompt="do it"),
        ):
            with self.subTest(change=change):
                self.assertIsNone(parse(json.dumps(event | change).encode(), 500))
        for payload in (b"{}", b"\xff", b"[]", b"x" * 513, b"{"):
            self.assertIsNone(parse(payload, 500))

    def test_restart_and_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "presence.db"
            self.assertEqual(Gate(path, 60).claim("a", 100), "accepted")
            gate = Gate(path, 60)
            self.assertEqual(gate.claim("a", 101), "duplicate")
            self.assertEqual(gate.claim("b", 159), "cooldown")
            self.assertEqual(gate.claim("b", 160), "duplicate")
            self.assertEqual(gate.claim("c", 160), "accepted")

    def test_laptop_edges_and_silence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "presence.db"
            gate = Gate(path, 1800)
            self.assertEqual(gate.claim("a", 100, "laptop_online"), "accepted")
            gate.mark_silent("a")
            self.assertIn("用户可能开始工作了", gate.describe(100))
            self.assertEqual(gate.claim("a", 101, "laptop_online"), "duplicate")
            gate = Gate(path, 1800)
            self.assertEqual(gate.claim("b", 102, "laptop_online"), "unchanged")
            self.assertIn("SKIP", gate.summary(102))
            self.assertEqual(gate.claim("c", 103, "laptop_offline"), "accepted")
            self.assertIn("用户可能结束工作了", gate.describe(103))
            self.assertEqual(gate.claim("d", 104, "laptop_online", 101), "out_of_order")
            self.assertEqual(gate.claim("e", 105, "laptop_unknown"), "state_only")
            self.assertEqual(gate.claim("f", 106, "laptop_online"), "accepted")
            self.assertIn("08:01:40", gate.describe(106))
            self.assertEqual(gate.describe(106).count("你返回了 SKIP"), 1)
            self.assertEqual(gate.claim("g", 107, "home_arrived"), "accepted")


if __name__ == "__main__":
    unittest.main()
