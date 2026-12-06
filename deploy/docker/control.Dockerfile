# Multi-stage Dockerfile for evalspleef-control
# Installs workspace packages using uv from repository
FROM ghcr.io/astral-sh/uv:0.5.11 AS uv-bin

FROM python:3.12-slim-bookworm AS builder

COPY --from=uv-bin /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /workspace

COPY pyproject.toml uv.lock ./
COPY packages/ ./packages/

# What a batch on the local Docker daemon needs next to the control plane: the runners
# (terminus and friends), the docker sandbox adapter and the OpenAI-compatible model adapter.
# Override with --build-arg to add adapters (one workspace package name per word).
ARG SPLEEF_EXTRA_PACKAGES="evalspleef-runners evalspleef-sbx-docker evalspleef-model-openai-compat"

# --no-editable: workspace members must be copied into the venv, because the runtime
# stage does not carry /workspace/packages. --inexact keeps what the previous sync installed.
RUN uv sync --frozen --no-dev --no-editable --package evalspleef-control && \
    for package in ${SPLEEF_EXTRA_PACKAGES}; do \
        uv sync --frozen --no-dev --no-editable --inexact --package "$package" || exit 1; \
    done

# --- Final Runtime Image ---
FROM python:3.12-slim-bookworm AS runtime

# The state and log directories exist in the image, owned by spleef, so the named volumes
# mounted there start out writable for uid 10001.
RUN groupadd -g 10001 spleef && \
    useradd -u 10001 -g spleef -m -s /bin/bash spleef && \
    mkdir -p /var/lib/evalspleef /var/log/evalspleef && \
    chown spleef:spleef /var/lib/evalspleef /var/log/evalspleef

COPY --from=builder --chown=spleef:spleef /opt/venv /opt/venv

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER spleef
WORKDIR /home/spleef

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python3 -c "import evalspleef.control, evalspleef_sbx_docker" || exit 1

ENTRYPOINT ["spleef"]
# The resident control-plane service; any other spleef command overrides it.
CMD ["service", "serve"]
