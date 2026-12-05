"""envlink SDK: resumable sessions with an env-agent through a relay (envlink/spec/protocol.md)."""

from .channel import RelayChannelProvider
from .client import ClientConfig, EnvlinkClient, pinned_ssl_context
from .errors import EnvlinkError, EnvRequestError, FrameError, SessionLost, TokenError
from .exec_op import ExecOutcome
from .sandbox import RelaySandbox
from .settings import ChannelSettings, relay_policy
from .timing import Disconnect

__all__ = [
    "ChannelSettings",
    "ClientConfig",
    "Disconnect",
    "EnvRequestError",
    "EnvlinkClient",
    "EnvlinkError",
    "ExecOutcome",
    "FrameError",
    "RelayChannelProvider",
    "RelaySandbox",
    "SessionLost",
    "TokenError",
    "pinned_ssl_context",
    "relay_policy",
]
