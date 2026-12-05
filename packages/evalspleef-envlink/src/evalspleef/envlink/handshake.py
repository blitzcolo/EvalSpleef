"""The causality checks of the ``resumed`` handshake answer (spec 5.2).

A pure decision: given what the env claims and what we have seen, either the session continues
or it is void. No I/O, no clock.
"""

from __future__ import annotations

from dataclasses import dataclass

from .ctl import Seen
from .errors import SessionLost
from .fields import bool_field, int_field, str_field
from .frames import Header


@dataclass(frozen=True)
class ResumedState:
    agent_instance: str
    incarnation: str
    state_rev: int
    epoch: int
    reset: bool
    peer_recv: int


def validate_resumed(header: Header, *, session_id: str, seen: Seen, ctl_sent: int) -> ResumedState:
    if str_field(header, "session_id") != session_id:
        raise SessionLost("causality", "resumed answers another session id")
    state = ResumedState(
        agent_instance=str_field(header, "agent_instance"),
        incarnation=str_field(header, "incarnation"),
        state_rev=int_field(header, "state_rev"),
        epoch=int_field(header, "epoch", minimum=1),
        reset=bool_field(header, "reset"),
        peer_recv=int_field(header, "ctl_recv"),
    )
    if seen.attached:
        if state.incarnation != seen.incarnation:
            raise SessionLost(
                "incarnation_changed",
                f"env incarnation {state.incarnation!r} != {seen.incarnation!r}",
            )
        if state.state_rev < seen.state_rev:
            raise SessionLost(
                "causality", f"env state_rev went backwards: {state.state_rev} < {seen.state_rev}"
            )
        if state.epoch < seen.epoch:
            raise SessionLost(
                "causality", f"env epoch went backwards: {state.epoch} < {seen.epoch}"
            )
        if state.epoch != seen.epoch:
            raise SessionLost(
                "fenced", f"env epoch {state.epoch} no longer matches ours {seen.epoch}"
            )
    if not state.reset and state.peer_recv > ctl_sent:
        raise SessionLost(
            "causality", f"env claims {state.peer_recv} control frames but we sent {ctl_sent}"
        )
    return state


def rejection(header: Header) -> SessionLost:
    return SessionLost(
        "rejected", f"{header.get('code')}: {header.get('msg', 'env rejected the attach')}"
    )


def resume_request(
    *, session_id: str, client_instance: str, seen: Seen, ctl_sent: int, ctl_recv: int
) -> Header:
    """The unsequenced handshake C sends on every new path (spec 5.2)."""
    return {
        "t": "resume",
        "session_id": session_id,
        "mode": "resume" if seen.attached else "attach",
        "epoch": seen.epoch,
        "client_instance": client_instance,
        "seen": seen.as_header(ctl_sent, ctl_recv),
    }
