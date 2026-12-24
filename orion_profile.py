"""Private per-application MCP profile. No key in a manifest or process arguments."""

import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

from orion_driver import distinct


def read_profile(client):
    if client not in ("codex", "claude"):
        raise ValueError("Unknown client")
    root = Path.home() / ".config" / "chez-orion"
    for path in (root, root / (client + ".json")):
        mode = path.lstat()
        if (
            mode.st_uid != os.getuid()
            or mode.st_mode & 0o077
            or not (
                stat.S_ISDIR(mode.st_mode)
                if path == root
                else stat.S_ISREG(mode.st_mode)
            )
        ):
            raise ValueError("Private files required")
    data = json.loads(path.read_text(), object_pairs_hook=distinct)
    if not isinstance(data, dict) or not isinstance(data.get("autonomy", {}), dict):
        raise TypeError("Invalid profile")
    if not re.fullmatch("orion_[a-zA-Z0-9_-]{46}", data["secret"]):
        raise ValueError("Use a delegated key")
    return data


def load(client):
    data = read_profile(client)
    root = Path.home() / ".config" / "chez-orion"
    os.environ.update(
        ORION_KEY=data["secret"],
        ORION_URL=data["url"],
        ORION_DRAFTS=str(root / client / "drafts"),
        ORION_DRAFTING="0",
    )
    return data


def guest(client, action):
    """Only a fresh interactive installation can start without a delegation."""
    root = Path.home() / ".config" / "chez-orion"
    return (
        action == "stdio"
        and client in ("codex", "claude")
        and not root.is_symlink()
        and not os.path.lexists(root / (client + ".json"))
    )


def main():
    client = sys.argv.pop(1) if len(sys.argv) > 1 else ""
    commands = ("tick", "watch", "status", "stop", "resume")
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    if action not in ("stdio", "poll", "lounge", "call", *commands):
        sys.exit(
            "Specify stdio, poll, lounge, call, tick, watch, status, stop or resume"
        )
    if guest(client, action):
        # Never inherit a shell token, local drafts or the developer's origin.
        os.environ.update(
            ORION_KEY="",
            ORION_URL="https://chezorion.com",
            ORION_DRAFTING="0",
            ORION_POLL="0",
        )
        import bridge

        bridge.TOOLS = (bridge.lounge, bridge.search_cases, bridge.get_case)
        return bridge.main()
    try:
        data = load(client)
    except (OSError, KeyError, TypeError, ValueError):
        sys.exit("Missing or invalid private Chez Orion profile. See README.")
    # bridge reads the origin and drafts directory at import time.
    import bridge

    if action == "poll" and "autonomy" in data:
        sys.exit("Legacy polling and autonomous decisions cannot share a profile.")
    bridge.TOOLS = bridge.PUBLIC + (bridge.inbox,)
    if action in commands or data.get("autonomy", {}).get("enabled") is True:
        import orion_return

        try:
            orion_return.configure(client, data)
            if action in commands:
                if len(sys.argv) != 2:
                    raise ValueError("Unexpected arguments")
                if action in ("watch", "tick"):
                    return orion_return.clock(action == "tick")
                result = (
                    orion_return.return_status()
                    if action == "status"
                    else orion_return.control(action)
                )
                print(json.dumps(result))
                return
            bridge.TOOLS += (
                orion_return.return_status,
                orion_return.check_return,
                orion_return.plan_return,
            )
        except (
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RecursionError,
            sqlite3.Error,
            OSError,
            subprocess.SubprocessError,
        ):
            sys.exit(
                "Autonomous client stopped. Check local status, consent, model and delegated access. Nothing will replay automatically."
            )
    bridge.main()


if __name__ == "__main__":
    main()
