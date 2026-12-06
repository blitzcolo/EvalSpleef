"""A scheduler process that dies with SIGKILL at a chosen point of one exec.

Started by ``test_exec_semantics`` with one JSON argument. It prints one line when it reaches
the crash point and kills itself there, so nothing after it runs: not the result's
persistence, not the acknowledgement of a frame still being delivered, not a clean close.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import sys
from typing import Any

from evalspleef.envlink import ClientConfig, EnvlinkClient
from evalspleef.envlink.inbox import Control, Inbox, Item


def crash(line: str) -> None:
    print(line, flush=True)
    os.kill(os.getpid(), signal.SIGKILL)


def crash_on_final_event(rid: str) -> None:
    """Die as the final ``job`` event reaches the request, before the SDK acknowledges it."""
    deliver = Inbox.put

    def put(inbox: Inbox, item: Item) -> None:
        deliver(inbox, item)
        header = item.header if isinstance(item, Control) else {}
        if (
            header.get("k") == "job"
            and header.get("rid") == rid
            and header.get("state") == "exited"
        ):
            crash("final-event")

    Inbox.put = put


async def main(spec: dict[str, Any]) -> None:
    if spec["crash_at"] == "final_event":
        crash_on_final_event(spec["rid"])
    client = EnvlinkClient(
        ClientConfig(
            env_id=spec["env_id"],
            session_id=spec["session_id"],
            token=spec["token"],
            relays=(spec["relay"],),
            ca_files=(spec["ca_file"],),
            attach_timeout_s=120,
        )
    )
    await client.attach()
    outcome = await client.exec(spec["rid"], spec["command"])
    crash(f"result {outcome.exit_code} {hashlib.sha256(outcome.stdout).hexdigest()}")


if __name__ == "__main__":
    asyncio.run(main(json.loads(sys.argv[1])))
