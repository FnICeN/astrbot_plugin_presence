"""One-time setup on the existing Ubuntu Orbit host. Run with sudo python3."""

import os
import secrets
import shutil
import subprocess
from pathlib import Path

ROOT = Path("/opt/orbit-mqtt")
OUTPUT = Path("/root/orbit-presence")
ROLES = ("presence-listener", "presence-reporter")
ACL = b"""
user presence-listener
topic read orbit/presence/event

user presence-reporter
topic write orbit/presence/event
"""


def docker(*args, data=None):
    return subprocess.run(
        ["docker", *args], input=data, stdout=subprocess.PIPE, check=True
    ).stdout


def replace(target, content):
    info = target.stat()
    pending = target.with_name(target.name + ".presence-new")
    with pending.open("xb") as stream:
        stream.write(content)
        os.fchown(stream.fileno(), info.st_uid, info.st_gid)
        os.fchmod(stream.fileno(), info.st_mode & 0o777)
    pending.replace(target)


def setup():
    os.umask(0o077)
    passwd = ROOT / "passwd"
    acl = ROOT / "acl"
    old = {path: path.read_bytes() for path in (passwd, acl)}
    if any(role.encode() in value for role in ROLES for value in old.values()):
        raise SystemExit("Presence roles already exist. Refusing to change them.")
    image = docker("inspect", "-f", "{{.Image}}", "orbit-mqtt").decode().strip()
    passwords = {name: secrets.token_hex(24) for name in ROLES}
    plain = "".join(f"{name}:{pw}\n" for name, pw in passwords.items()).encode()
    hashed = docker(
        "run",
        "--rm",
        "-i",
        "--network",
        "none",
        "--tmpfs",
        "/work:rw,mode=1777",
        "--entrypoint",
        "sh",
        image,
        "-ec",
        "umask 077; cat >/work/p; mosquitto_passwd -U /work/p >&2; cat /work/p",
        data=plain,
    )
    if [row.split(b":", 1)[0] for row in hashed.splitlines()] != [
        s.encode() for s in ROLES
    ] or any(pw.encode() in hashed for pw in passwords.values()):
        raise SystemExit("Unexpected mosquitto_passwd output")
    OUTPUT.mkdir(mode=0o700, exist_ok=False)
    for name, pw in passwords.items():
        (OUTPUT / (name + ".pass")).write_text(pw, encoding="ascii")
    for path in old:
        shutil.copyfile(path, OUTPUT / (path.name + ".before"))
    if any(path.read_bytes() != content for path, content in old.items()):
        raise SystemExit("Broker files changed concurrently. No update made.")
    try:
        replace(passwd, old[passwd].rstrip(b"\n") + b"\n" + hashed)
        replace(acl, old[acl].rstrip(b"\n") + b"\n" + ACL)
        docker("kill", "--signal=HUP", "orbit-mqtt")
    except Exception:
        for path, content in old.items():
            if path.read_bytes() != content:
                replace(path, content)
        docker("kill", "--signal=HUP", "orbit-mqtt")
        raise
    print("Sent HUP. Check docker logs orbit-mqtt. Credentials and backups:", OUTPUT)


if __name__ == "__main__":
    setup()
