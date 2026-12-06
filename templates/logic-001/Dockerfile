# Claude Code for the in-sandbox claude-code shell, pinned to the release the runner
# checks (evalspleef.runners.native_shell.CLAUDE_CODE_VERSION). npm only installs it:
# the package ships a self-contained native binary, so node stays out of the image.
FROM node:22-bookworm-slim AS claude-code
ARG CLAUDE_CODE_VERSION=2.1.318
RUN npm install -g --no-audit --no-fund "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" && \
    cp "$(readlink -f "$(npm root -g)/@anthropic-ai/claude-code/bin/claude.exe")" /claude && \
    /claude --version | grep -qx "${CLAUDE_CODE_VERSION} (Claude Code)"

FROM python:3.12-slim

# Prevent interactive prompts during package installation
ENV DEBIAN_FRONTEND=noninteractive

# Install essential tools: bash, coreutils, patch
RUN apt-get update && \
    apt-get install -y --no-install-recommends bash coreutils patch && \
    apt-get purge -y sudo 2>/dev/null || true && \
    rm -rf /var/lib/apt/lists/*

# Create unprivileged agent user (UID 10001) and workspace
RUN groupadd -g 10001 agent && \
    useradd -u 10001 -g 10001 -m -s /bin/bash agent && \
    mkdir -p /workspace && \
    chown -R 10001:10001 /workspace /home/agent

COPY --from=claude-code /claude /usr/local/bin/claude

# Remove setuid / setgid bits from binaries to prevent privilege escalation
RUN find / -xdev -perm /6000 -type f -exec chmod a-s {} + 2>/dev/null || true

# Set environment
USER agent
WORKDIR /workspace
ENV HOME=/home/agent \
    USER=agent
