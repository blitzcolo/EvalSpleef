FROM rust:1.99.1-slim-bookworm

# Prevent interactive prompts during package installation
ENV DEBIAN_FRONTEND=noninteractive

# Install essential tools: bash, coreutils, patch
# python3 is needed by scripts/build_templates.py's in-container fingerprint probe.
RUN apt-get update && \
    apt-get install -y --no-install-recommends bash coreutils patch python3 && \
    apt-get purge -y sudo 2>/dev/null || true && \
    rm -rf /var/lib/apt/lists/*

# Create unprivileged agent user (UID 10001) and workspace
RUN groupadd -g 10001 agent && \
    useradd -u 10001 -g 10001 -m -s /bin/bash agent && \
    mkdir -p /workspace && \
    chown -R 10001:10001 /workspace /home/agent

# Pre-fetch the crates pinned by tasks/rust-001/starter/Cargo.lock into the agent's
# cargo home so the sandbox builds with no network. prefetch/ must stay byte-identical
# to the starter's Cargo.toml and Cargo.lock.
ENV CARGO_HOME=/home/agent/.cargo
COPY prefetch/Cargo.toml prefetch/Cargo.lock /opt/jobrun-prefetch/
RUN mkdir -p /opt/jobrun-prefetch/src && \
    printf 'fn main() {}\n' > /opt/jobrun-prefetch/src/main.rs && \
    : > /opt/jobrun-prefetch/src/lib.rs && \
    cargo fetch --locked --manifest-path /opt/jobrun-prefetch/Cargo.toml && \
    rm -rf /opt/jobrun-prefetch && \
    chown -R 10001:10001 /home/agent

# Remove setuid / setgid bits from binaries to prevent privilege escalation
RUN find / -xdev -perm /6000 -type f -exec chmod a-s {} + 2>/dev/null || true

# Set environment
USER agent
WORKDIR /workspace
ENV HOME=/home/agent \
    USER=agent \
    CARGO_NET_OFFLINE=true
