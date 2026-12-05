"""providers.yaml: the envlink section and the per-instance exec_channel (FR-SBX-12)."""

from __future__ import annotations

from pathlib import Path

import pytest

from evalspleef.control.config import ConfigError, load_providers

FULL = """
envlink:
  relays:
    - wss://relay-a.example
    - wss://relay-b.example:8443
  ca_file: /etc/spleef/envlink-root.pem
  ca_file_backup: /etc/spleef/envlink-backup.pem
  signing_key_ref: vault://envlink/signing
  kid: k2026
  agent_binaries: /usr/local/lib/envlink
  grace_s: 60
sandbox_instances:
  remote-vm:
    adapter: tart
    exec_channel: relay
    agent_autostart: true
  local-docker:
    adapter: docker
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "providers.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_envlink_section_and_relay_instance(tmp_path: Path) -> None:
    config = load_providers(write(tmp_path, FULL))
    assert config.envlink is not None
    assert config.envlink.relays == ["wss://relay-a.example", "wss://relay-b.example:8443"]
    assert config.envlink.kid == "k2026"
    assert config.envlink.grace_s == 60
    assert config.envlink.signing_key_ref == "vault://envlink/signing"
    relay = config.sandbox_instances["remote-vm"]
    assert relay.exec_channel == "relay"
    assert relay.agent_autostart is True
    native = config.sandbox_instances["local-docker"]
    assert native.exec_channel == "native"  # local Docker keeps its own exec by default
    assert native.agent_autostart is None


def test_relay_channel_requires_the_envlink_section(tmp_path: Path) -> None:
    text = "sandbox_instances:\n  vm:\n    adapter: tart\n    exec_channel: relay\n"
    with pytest.raises(ConfigError, match="envlink"):
        load_providers(write(tmp_path, text))


def test_relays_must_be_wss_urls(tmp_path: Path) -> None:
    text = FULL.replace("wss://relay-a.example", "https://relay-a.example")
    with pytest.raises(ConfigError, match="wss"):
        load_providers(write(tmp_path, text))


def test_signing_key_must_be_a_secret_ref(tmp_path: Path) -> None:
    text = FULL.replace("vault://envlink/signing", "-----BEGIN PRIVATE KEY-----")
    with pytest.raises(ConfigError, match="SecretRef"):
        load_providers(write(tmp_path, text))


def test_grace_period_must_be_positive(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_providers(write(tmp_path, FULL.replace("grace_s: 60", "grace_s: 0")))


def test_exec_channel_rejects_unknown_values(tmp_path: Path) -> None:
    text = FULL.replace("exec_channel: relay", "exec_channel: carrier-pigeon")
    with pytest.raises(ConfigError):
        load_providers(write(tmp_path, text))
