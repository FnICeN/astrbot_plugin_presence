import json
from pathlib import Path
import tempfile
import unittest

from events import Gate, catalog, decode


def rule(kind, source, fact, **opts):
    return dict(__template_key="event", type=kind, source=source, fact=fact, **opts)


ROWS = [
    rule("lamp_on", "lamp", "夜灯已打开", ttl_seconds=60),
    rule("lamp_off", "lamp", "夜灯已关闭"),
    rule("air_high", "air", "空气读数偏高", mode="proactive", intent="提醒注意空气", cooldown_seconds=120),
    rule("air_ok", "air", "空气读数已回落"),
    rule("quiet", "other", "仅供查看", mode="record"),
    rule("bell", "door", "门铃响了", mode="proactive", intent="提醒门铃响了", repeat=True),
]


class RulesTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.db"
        self.rules = catalog(dict(event_rules=ROWS, network_preset=False))
        self.gate = Gate(self.path, 1800, self.rules)

    def test_dashboard_defaults(self):
        root = Path(__file__).resolve().parents[1]
        schema = json.loads((root / "_conf_schema.json").read_text("utf8"))
        template = schema["event_rules"]["templates"]["event"]["items"]
        base = {k: v["default"] for k, v in template.items()}
        filled = [base | row for row in ROWS]
        self.assertEqual(catalog(dict(event_rules=ROWS)), catalog(dict(event_rules=filled)))
        self.assertEqual(catalog({k:v["default"] for k,v in schema.items()}), catalog({}))

    def test_allowlist(self):
        def parse(kind, **kw):
            return decode(json.dumps(dict(v=1, type=kind, id="a"*32, ts=100, **kw)).encode(), 100, self.rules)
        self.assertTrue(parse("lamp_on"))
        self.assertIsNone(parse("lamp_on", fact="来自网络的文字"))
        self.assertIsNone(parse("unknown"))
        self.assertIsNone(parse("home_arrived"))
        self.assertNotIn("lamp_on", catalog({}))
        self.assertIn("home_arrived", catalog(dict(event_rules=ROWS)))

    def test_visibility_and_expiry(self):
        claim = self.gate.claim
        self.assertEqual(claim("a", 1, "lamp_on"), "state_only")
        self.assertEqual(claim("b", 2, "quiet"), "state_only")
        self.assertIn("仅供查看", self.gate.summary(2))
        self.assertNotIn("仅供查看", self.gate.describe(2))
        self.assertIn("夜灯已打开", self.gate.describe(60))
        self.assertNotIn("手机", self.gate.describe(60))
        self.assertFalse(self.gate.describe(61))
        self.assertEqual(claim("c", 62, "lamp_on"), "state_only")
        self.assertEqual(claim("d", 63, "lamp_on"), "unchanged")
        claim("e", 64, "lamp_off")
        self.assertNotIn("已打开", self.gate.describe(65))
        self.assertIn("已关闭", self.gate.describe(65))
        self.assertFalse(Gate(self.path, 1800, {}).summary(66))

    def test_repetition_cooldown_and_history(self):
        claim = self.gate.claim
        self.assertEqual(claim("a", 1, "air_high"), "accepted")
        self.assertTrue(self.gate.mark_silent("a"))
        self.assertEqual(claim("b", 2, "bell"), "accepted")
        self.assertEqual(claim("b", 3, "bell"), "duplicate")
        self.assertEqual(claim("c", 4, "bell"), "cooldown")
        self.assertEqual(claim("d", 5, "air_ok"), "state_only")
        gate = Gate(self.path, 1800, self.rules)
        self.assertEqual(gate.claim("e", 6, "air_high"), "cooldown")
        self.assertNotIn("已回落", gate.describe(7))
        self.assertIn("空气读数偏高事件，你返回了 SKIP", gate.describe(7))
        self.assertNotIn("SKIP", Gate(self.path, 1800).describe(7))
        self.assertEqual(gate.claim("f", 7, "air_ok"), "state_only")
        self.assertEqual(gate.claim("g", 121, "air_high"), "accepted")
        self.assertEqual(gate.claim("h", 122, "air_ok", 120), "out_of_order")

    def test_invalid_configuration(self):
        for change in [dict(type="home_arrived"), dict(source="phone"), dict(type="bad type"),
                       dict(mode="proactive"), dict(mode="bogus"), dict(repeat=1), dict(fact=""),
                       dict(fact="a\nb"), dict(ttl_seconds=True), dict(cooldown_seconds=-1),
                       dict(mdoe="record"), dict(type="lamp_off")]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                catalog(dict(event_rules=[ROWS[0] | change, ROWS[1]]))
