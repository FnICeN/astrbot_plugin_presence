import ssl
from pathlib import Path

import paho.mqtt.client as mqtt


def client(directory: Path, *, reporter: bool = False) -> mqtt.Client:
    name = "presence-reporter" if reporter else "presence-listener"
    password = (directory / (name + ".pass")).read_text("ascii").strip()
    if not password:
        raise ValueError(f"Empty {name} password")
    conn = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        clean_session=True,
        reconnect_on_failure=not reporter,
    )
    conn.connect_timeout = 8
    conn.username_pw_set(name, password)
    conn.tls_set_context(ssl.create_default_context(cafile=str(directory / "ca.pem")))
    conn.reconnect_delay_set(min_delay=1, max_delay=60)
    return conn
