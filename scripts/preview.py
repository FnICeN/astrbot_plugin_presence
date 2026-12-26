"""Offline rule preview. No credentials, network or AstrBot runtime needed."""
import argparse
import json
from pathlib import Path
import sys
import tempfile
import time
import uuid

if __package__ and "." in __package__:
    from ..events import Gate, catalog, decode
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from events import Gate, catalog, decode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rules", type=Path, help="JSON array of event_rules")
    parser.add_argument("events", nargs="*", help="event types, simulated in order")
    args = parser.parse_args()
    try:
        rows = json.loads(args.rules.read_text(encoding="utf-8-sig"))
        rules = catalog(dict(network_preset=False, event_rules=rows))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(f"已加载 {len(rules)} 条自定义规则。离线预览，不调用模型。")
    with tempfile.TemporaryDirectory() as folder:
        gate = Gate(Path(folder) / "preview.db", 1800, rules)
        now = int(time.time())
        for kind in args.events:
            data = json.dumps(dict(id=uuid.uuid4().hex, type=kind, v=1, ts=now)).encode()
            decoded = decode(data, now, rules)
            if not decoded:
                parser.error(f"未登记的事件类型 {kind}")
            key, kind, ts = decoded
            decision = gate.claim(key, now, kind, ts)
            print(kind, rules[kind].mode, decision)
            now += 1
        if args.events:
            print("\n/presence\n" + (gate.summary(now-1) or "（空）"))
            print("\n模型上下文" + (gate.describe(now-1) or "（空）"))


if __name__ == "__main__":
    main()
