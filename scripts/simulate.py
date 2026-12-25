"""Publish one arrival, or a three-packet deduplication/cooldown exercise."""

import argparse
import json
import threading
import time
import uuid
from pathlib import Path

if __package__ and "." in __package__:
    from ..events import TOPIC
    from ..transport import client
else:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from events import TOPIC
    from transport import client


def arrival():
    return {
        "v": 1,
        "id": uuid.uuid4().hex,
        "type": "home_arrived",
        "ts": int(time.time()),
    }


def simulate(directory, host, port, burst):
    conn = client(directory, reporter=True)
    connected = threading.Event()

    def on_connect(c, userdata, flags, reason, properties):
        if not reason.is_failure:
            connected.set()

    conn.on_connect = on_connect
    conn.connect(host, port, keepalive=30)
    conn.loop_start()
    try:
        if not connected.wait(10):
            raise RuntimeError("MQTT connection failed. Check reporter credentials.")
        first = arrival()
        for event in [first, first, arrival()] if burst else [first]:
            info = conn.publish(TOPIC, json.dumps(event), qos=1, retain=False)
            info.wait_for_publish(8)
            if not info.is_published():
                raise TimeoutError("Missing PUBACK")
            print("PUBACK", event["type"], event["id"])
    finally:
        conn.disconnect()
        conn.loop_stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dir",
        dest="directory",
        type=Path,
        required=True,
        help="ca.pem and presence-reporter.pass",
    )
    parser.add_argument("--host", required=True, help="MQTT broker hostname")
    parser.add_argument("--port", default=8883, type=int)
    parser.add_argument("--burst", action="store_true")
    simulate(**vars(parser.parse_args()))
