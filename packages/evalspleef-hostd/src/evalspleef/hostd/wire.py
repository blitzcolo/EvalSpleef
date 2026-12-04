"""gRPC channel and server options shared by both directions."""

from __future__ import annotations

from typing import Any

from ._pb import hostd_pb2 as pb

MAX_MESSAGE_BYTES = 8 << 20
"""Above the 4 MiB transfer chunk plus framing; the gRPC default (4 MiB) would reject chunks."""

SERVER_OPTIONS: tuple[tuple[str, int], ...] = (
    ("grpc.max_receive_message_length", MAX_MESSAGE_BYTES),
    ("grpc.max_send_message_length", MAX_MESSAGE_BYTES),
    # Clients ping every 30 s to notice a dead host mid-exec; allow it.
    ("grpc.http2.min_ping_interval_without_data_ms", 10_000),
    # The gateway pings dial-out tunnels too, so a host that vanished behind NAT (no FIN, no
    # RST) is noticed and its in-flight calls fail instead of waiting on a dead stream.
    ("grpc.keepalive_time_ms", 30_000),
    ("grpc.keepalive_timeout_ms", 10_000),
)

CHANNEL_OPTIONS: tuple[tuple[str, int], ...] = (
    ("grpc.max_receive_message_length", MAX_MESSAGE_BYTES),
    ("grpc.max_send_message_length", MAX_MESSAGE_BYTES),
    ("grpc.keepalive_time_ms", 30_000),
    ("grpc.keepalive_timeout_ms", 10_000),
)

UPLOAD_METHOD = "Upload"
UPLOAD_PART = "UploadPart"
"""Continues an open upload; never opens a call, so a late part cannot start a new upload."""
SERVER_STREAMING = frozenset({"Exec", "Download"})
GATEWAY_METHODS = frozenset({"Heartbeat", "Renew", "ReportReclaimed"})
"""What a daemon may call on hostd-gateway through its tunnel."""
RPC_REQUESTS: dict[str, Any] = {
    "Capabilities": pb.ProviderRef,
    "GetIsolationProfile": pb.ProviderRef,
    "Preflight": pb.ProviderRef,
    "Create": pb.CreateRequest,
    "Exec": pb.ExecRequest,
    UPLOAD_METHOD: pb.UploadMessage,
    "Download": pb.DownloadRequest,
    "Destroy": pb.SandboxRef,
    "List": pb.LabelQuery,
    "Reap": pb.ReapRequest,
    "Snapshot": pb.SnapshotRequest,
    "SetNetwork": pb.SetNetworkRequest,
    "GuiEndpoint": pb.SandboxRef,
    "ExposePort": pb.ExposePortRequest,
    "Describe": pb.SandboxRef,
    "Inventory": pb.Empty,
    "Drain": pb.ModeRequest,
    "SetMaintenance": pb.ModeRequest,
    "Environment": pb.ProviderRef,
    "Heartbeat": pb.HeartbeatRequest,
    "Renew": pb.RenewRequest,
    "ReportReclaimed": pb.ReclaimedReport,
}
RPC_RESPONSES: dict[str, Any] = {
    "Capabilities": pb.SandboxCapabilities,
    "GetIsolationProfile": pb.IsolationProfile,
    "Preflight": pb.JsonDocument,
    "Create": pb.CreateResponse,
    "Exec": pb.ExecEvent,
    UPLOAD_METHOD: pb.UploadAck,
    "Download": pb.DownloadMessage,
    "Destroy": pb.Empty,
    "List": pb.ListResponse,
    "Reap": pb.ReapResponse,
    "Snapshot": pb.SnapshotResponse,
    "SetNetwork": pb.Empty,
    "GuiEndpoint": pb.EndpointResponse,
    "ExposePort": pb.EndpointResponse,
    "Describe": pb.JsonDocument,
    "Inventory": pb.HostInventory,
    "Drain": pb.HostMode,
    "SetMaintenance": pb.HostMode,
    "Environment": pb.JsonDocument,
    "Heartbeat": pb.HeartbeatResponse,
    "Renew": pb.RegisterResponse,
    "ReportReclaimed": pb.Empty,
}
HOSTD_METHODS = frozenset(RPC_REQUESTS) - GATEWAY_METHODS
"""What the control plane may call on a daemon through its tunnel."""
