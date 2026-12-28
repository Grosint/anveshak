# Anveshak Scraper service
# Headless browser web collection — port 8001
# Build context: project root (../../ from compose.yml)
#
# Multi-stage build: builder (compile C extensions) → runtime (Chromium + Playwright).

# ===== Stage 1: builder — compile C extensions, install wheels =====
FROM python:3.12-slim AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq-dev \
    gcc \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.12.10 /uv /usr/local/bin/uv
# The uv cache lives in a BuildKit cache mount on every install below, so
# wheels survive between builds. UV_LINK_MODE=copy because the mount is a
# different filesystem from site-packages and uv cannot hardlink across it.
ENV UV_SYSTEM_PYTHON=1 \
    UV_LINK_MODE=copy \
    PYTHONDONTWRITEBYTECODE=1

# Hold every install below to the versions uv.lock pins. Without this each
# build resolves the open ranges in pyproject.toml against PyPI afresh, so the
# image drifts from what the tests ran on, and one new release can break it.
# UV_CONSTRAINT applies to every `uv pip install`, including any added later,
# and PIP_CONSTRAINT to anything that still goes through pip.
# See tests/unit/test_dockerfile_dependency_lock.py.
#
# Layer order: dependencies first, source last. Only the manifests are copied
# here, so a code edit leaves every layer down to the source COPY cached and
# the build reinstalls nothing but the two local packages.
# See tests/unit/test_dockerfile_layer_order.py.
COPY pyproject.toml uv.lock /workspace/
COPY sdk/pyproject.toml /workspace/sdk/
COPY services/scraper/pyproject.toml /workspace/services/scraper/
# requirements.txt is this service's locked third-party closure, the SDK's
# included.
RUN uv export --project /workspace --frozen --no-dev --all-packages --all-extras \
        --no-emit-workspace --no-hashes --output-file /workspace/constraints.txt \
    && uv export --project /workspace --frozen --no-dev --package anveshak-scraper \
        --no-emit-workspace --no-hashes --output-file /workspace/requirements.txt
ENV UV_CONSTRAINT=/workspace/constraints.txt \
    PIP_CONSTRAINT=/workspace/constraints.txt
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --system -r /workspace/requirements.txt

# Install Chromium browser (pinned via Playwright version)
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN python -m playwright install chromium --with-deps

# Source last. Every dependency is already installed, so --no-deps.
COPY sdk/ /workspace/sdk/
WORKDIR /workspace/services/scraper
COPY services/scraper/anveshak/ anveshak/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --system --no-deps /workspace/sdk/ .

# ===== Stage 2: runtime — Playwright + Chromium, no build tools =====
FROM python:3.12-slim AS runtime

# Runtime system deps — Playwright / Chromium dependency chain
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    libpq5 \
    libnss3 \
    libnspr4 \
    libatk1.0-0 \
    libatk-bridge2.0-0 \
    libcups2 \
    libdrm2 \
    libdbus-1-3 \
    libxkbcommon0 \
    libxcomposite1 \
    libxdamage1 \
    libxfixes3 \
    libxrandr2 \
    libgbm1 \
    libasound2 \
    libpango-1.0-0 \
    libpangocairo-1.0-0 \
    && rm -rf /var/lib/apt/lists/*

# Copy installed Python packages + SDK source from builder
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin
COPY --from=builder /workspace/sdk /workspace/sdk

# Copy Chromium installation from builder
COPY --from=builder /ms-playwright /ms-playwright

# Copy service source
COPY --from=builder /workspace/services/scraper /workspace/services/scraper
WORKDIR /workspace/services/scraper

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# Non-root user
RUN addgroup --system anveshak && adduser --system --ingroup anveshak anveshak \
    && chown -R anveshak:anveshak /ms-playwright 2>/dev/null || true
USER anveshak

EXPOSE 8001

HEALTHCHECK --interval=30s --timeout=10s --start-period=45s --retries=3 \
    CMD curl -sf http://localhost:8001/health || exit 1

CMD ["python", "-m", "anveshak.scraper.main"]
