"""Private per-application MCP profile. No key in a manifest or process arguments."""

import json
import os
import re
import stat
import sys
from pathlib import Path


def load(client):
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
    data = json.loads(path.read_text())
    if not re.fullmatch("orion_[a-zA-Z0-9_-]{46}", data["secret"]):
        raise ValueError("Use a delegated key")
    os.environ.update(
        ORION_KEY=data["secret"],
        ORION_URL=data["url"],
        ORION_DRAFTS=str(root / client / "drafts"),
        ORION_DRAFTING="0",
    )
    return data


def main():
    client = sys.argv.pop(1) if len(sys.argv) > 1 else ""
    if sys.argv[1:2] not in [["stdio"], ["poll"], ["lounge"], ["call"]]:
        sys.exit("Specify stdio, poll, lounge or call")
    try:
        load(client)
    except (OSError, KeyError, TypeError, ValueError):
        sys.exit("Missing or invalid private Chez Orion profile. See README.")
    # bridge reads the origin and drafts directory at import time.
    import bridge

    bridge.TOOLS = bridge.PUBLIC + (bridge.inbox,)
    bridge.main()


if __name__ == "__main__":
    main()
