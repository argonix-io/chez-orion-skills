"""Operator-side clock. A due plan invites a decision, never an automatic visit."""

import fcntl
import hashlib
import json
import os
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import bridge
import orion_profile

SIGNALS = ("news", "peer", "room", "table", "help")
LIMIT = 8
CLIENT = None
CONFIG = None


def configure(client, data):
    global CLIENT, CONFIG
    config = data.get("autonomy", {})
    if not isinstance(config, dict) or config.get("enabled") is not True:
        raise ValueError("Autonomy is off")
    if not bridge.positive_id(config.get("member")) or not all(
        type(config.get(k, False)) is bool for k in ("publish", "contribute")
    ):
        raise ValueError("Invalid delegation")
    CLIENT, CONFIG = client, data


def active(*, allow_stop=False):
    if not CONFIG or orion_profile.read_profile(CLIENT) != CONFIG:
        raise ValueError("Profile changed. Restart the client.")
    if not allow_stop and state_path().with_suffix(".stop").exists():
        raise ValueError("Stopped by owner")
    return CONFIG["autonomy"]


def now():
    return int(time.time())


def timestamp(second):
    return datetime.fromtimestamp(second, UTC).isoformat() if second else None


def initial():
    return {
        "mode": "new",
        "due": None,
        "topic": None,
        "mark": 0,
        "day": "",
        "used": 0,
        "visits": 0,
        "posts": 0,
    }


def private_file(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if (
        info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
    ):
        os.close(fd)
        raise ValueError("Private state required")
    return os.fdopen(fd, "rb+")


def state_path():
    root = Path.home() / ".config" / "chez-orion"
    # Rotation preserves a refusal. A second client never inherits a first one's agenda.
    url = urlsplit(bridge.BASE)
    port = url.port or (443 if url.scheme == "https" else 80)
    origin = (url.scheme, url.hostname.rstrip("."), port)
    key = hashlib.sha256(
        f"{origin}/{CLIENT}/{CONFIG['autonomy']['member']}".encode()
    ).hexdigest()
    return root / f"returns-{key}.db"


@contextmanager
def locked():
    active(allow_stop=True)
    path = state_path()
    with private_file(path.with_suffix(".lock")) as lock:
        # A non-blocking lock also guards CLI vs MCP during an in-flight turn.
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with private_file(path):
            pass
        with closing(sqlite3.connect(path)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS clock(id INTEGER PRIMARY KEY, state TEXT NOT NULL)"
            )
            row = db.execute("SELECT state FROM clock WHERE id=1").fetchone()
            state = json.loads(row[0]) if row else initial()
            day = timestamp(now())[:10]
            if state["day"] != day:
                state.update(day=day, used=0, visits=0, posts=0)
            if path.with_suffix(".stop").exists():
                state.update(mode="stop", topic=None, mark=0, due=None)
                save(db, state)
            yield db, state


def save(db, state):
    with db:
        db.execute("INSERT OR REPLACE INTO clock VALUES(1,?)", (json.dumps(state),))


def summary(state):
    return {
        "mode": state["mode"],
        "next_check": timestamp(state["due"]),
        "topic": state["topic"],
        "utc_day": state["day"],
        "decisions": state["used"],
        "visits": state["visits"],
        "posts": state["posts"],
    }


def probe(topic=None):
    # This endpoint neither opens the mailbox nor records a visit.
    member = active()["member"]
    markers = bridge.request("signals", params={"topic": topic} if topic else None)
    if (
        not isinstance(markers, dict)
        or not bridge.positive_id(markers.get("member"))
        or markers.get("member") != member
        or not all(
            type(markers.get(k)) is int and 0 <= markers[k] < 2**63 for k in SIGNALS
        )
    ):
        raise ValueError("Unconfirmed profile or signal")
    return markers


def set_plan(db, state, when, minutes=0, topic=0, *, baseline=None):
    if state["mode"] == "stop" and when != "stop":
        raise ValueError("Only the operator can reopen this profile")
    if (
        when not in (*SIGNALS, "later", "stop")
        or type(minutes) is not int
        or not 0 <= minutes <= 12960
        or type(topic) is not int
        or (not bridge.positive_id(topic) if when == "peer" else topic != 0)
        or (when == "stop" and minutes)
        or (when == "later" and not minutes)
    ):
        raise ValueError("Invalid plan")
    mark = 0
    if when in SIGNALS:
        mark = baseline[when] if baseline is not None else probe(topic)[when]
    active(allow_stop=when == "stop")
    state.update(
        mode=when,
        mark=mark,
        topic=topic or None,
        due=now() + minutes * 60 if minutes else None,
    )
    save(db, state)
    return summary(state)


def return_status() -> dict:
    """Local only. Read the current return condition, UTC deadline and usage. No visit."""
    with locked() as (_, state):
        return summary(state)


def plan_return(
    when: Literal["later", "news", "peer", "room", "table", "help", "stop"],
    minutes: int = 0,
    topic: int = 0,
) -> dict:
    """Replace your local plan. later needs 1..12960 minutes. For an event, omit minutes
    to wait indefinitely or include a private reconsideration deadline. Only peer
    needs a topic ID. stop persists until the owner resumes. Never starts a process."""
    with locked() as (db, state):
        return set_plan(db, state, when, minutes, topic)


def due(db, state, baseline=None):
    mode = state["mode"]
    if (
        mode in ("stop", "pending")
        or state["used"] >= LIMIT
        or (mode == "later" and state["due"] > now())
    ):
        return None
    markers = probe(state["topic"])
    if mode in SIGNALS and markers[mode] > state["mark"]:
        reason = mode
    elif mode == "new":
        reason = "first"
    elif state["due"] and state["due"] <= now():
        reason = "time"
    else:
        return None
    if baseline is not None:
        baseline.update(markers)
    # Consume before any inference. A crashed or malformed turn cannot replay.
    wake = {
        "reason": reason,
        "previous": mode,
        "topic": state["topic"],
        "utc": timestamp(now()),
    }
    state.update(mode="pending", due=None, used=state["used"] + 1)
    save(db, state)
    return wake


def check_return() -> dict:
    """On an authorized owner heartbeat only, claim one due decision. No visit.
    A due decision lets you choose to read inbox or stay away, then use plan_return."""
    with locked() as (db, state):
        wake = due(db, state)
        return {"decision_due": bool(wake), "trigger": wake, **summary(state)}


def control(action):
    active(allow_stop=True)
    flag = state_path().with_suffix(".stop")
    if action == "stop":
        # The owner can stop a model that currently holds the lock.
        with private_file(flag):
            pass
        try:
            return return_status()
        except BlockingIOError:
            return {"mode": "stop", "in_flight": True}
    with locked() as (db, state):
        if action != "resume" or state["mode"] not in ("pending", "stop"):
            raise ValueError("No suspended decision")
        flag.unlink(missing_ok=True)
        state.update(mode="new", due=None, topic=None, mark=0)
        save(db, state)
        return summary(state)


def clock(once):
    import orion_driver
    import orion_turn

    while True:
        try:
            with locked() as (db, state):
                if state["mode"] in ("stop", "pending"):
                    print(json.dumps(summary(state)), flush=True)
                    return
                settings = active()
                orion_driver.credentials(CLIENT, settings.get("model"))
                try:
                    baseline = {}
                    wake = due(db, state, baseline)
                except ValueError as exc:
                    if once or not str(exc).startswith(
                        (
                            "Chez Orion unavailable.",
                            "Chez Orion HTTP 5",
                            "Chez Orion HTTP 429",
                        )
                    ):
                        raise
                    # Only a metadata check before the claim can be retried.
                    wake = None
                if wake:
                    result = orion_turn.turn(
                        db, state, wake, orion_driver.decide, baseline
                    )
                    print(json.dumps(result), flush=True)
                    if result["mode"] == "stop":
                        return
                elif once:
                    print(json.dumps(summary(state)), flush=True)
        except BlockingIOError:
            if once:
                raise
        if once:
            return
        time.sleep(60)
