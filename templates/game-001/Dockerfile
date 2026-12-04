FROM python:3.12.16-slim-trixie

# Prevent interactive prompts during package installation
ENV DEBIAN_FRONTEND=noninteractive

# Install essential tools: bash, coreutils, patch
RUN apt-get update && \
    apt-get install -y --no-install-recommends bash coreutils patch && \
    apt-get purge -y sudo 2>/dev/null || true && \
    rm -rf /var/lib/apt/lists/*

# pygame is the engine under test; the wheel bundles SDL2, so no system SDL is needed.
# Installed at build time because the agent sandbox runs with the network off.
RUN pip install --no-cache-dir pygame==2.6.1

# Create unprivileged agent user (UID 10001) and workspace
RUN groupadd -g 10001 agent && \
    useradd -u 10001 -g 10001 -m -s /bin/bash agent && \
    mkdir -p /workspace && \
    chown -R 10001:10001 /workspace /home/agent

# Remove setuid / setgid bits from binaries to prevent privilege escalation
RUN find / -xdev -perm /6000 -type f -exec chmod a-s {} + 2>/dev/null || true

# Headless SDL: replay, frame capture and bench run without a display or audio device
USER agent
WORKDIR /workspace
ENV HOME=/home/agent \
    USER=agent \
    SDL_VIDEODRIVER=dummy \
    SDL_AUDIODRIVER=dummy \
    PYGAME_HIDE_SUPPORT_PROMPT=1
