# Claude Code for the in-sandbox claude-code shell, as a layer on an environment's template:
#   spleef templates build --env <env> --layer claude-code --carrier <carrier>
# The build sets BASE_IMAGE to that environment's registered build for the carrier. The
# version is the one the runner checks (evalspleef.runners.native_shell.CLAUDE_CODE_VERSION);
# npm only installs it: the package ships a self-contained native binary, so node stays out.
ARG BASE_IMAGE

FROM node:22-bookworm-slim AS claude-code
ARG CLAUDE_CODE_VERSION=2.1.318
RUN npm install -g --no-audit --no-fund "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" && \
    cp "$(readlink -f "$(npm root -g)/@anthropic-ai/claude-code/bin/claude.exe")" /claude && \
    /claude --version | grep -qx "${CLAUDE_CODE_VERSION} (Claude Code)"

FROM ${BASE_IMAGE}
COPY --from=claude-code /claude /usr/local/bin/claude
