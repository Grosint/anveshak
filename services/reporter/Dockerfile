# Anveshak Reporter service
# PDF / DOCX intelligence report generation — port 8005
# Build context: project root (../../ from compose.yml)
#
# Multi-stage build: builder (compile C extensions) → runtime (slim + WeasyPrint).
# sentence-transformers removed — RAG embeddings are served by analyst service.
# WeasyPrint requires a suite of system libraries for PDF rendering.

# ===== Stage 1: builder — compile C extensions, install wheels =====
FROM python:3.12-slim AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq-dev \
    gcc \
    libffi-dev \
    libxml2-dev \
    libxslt1-dev \
    libssl-dev \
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
COPY services/reporter/pyproject.toml /workspace/services/reporter/
# requirements.txt is this service's locked third-party closure, the SDK's
# included.
RUN uv export --project /workspace --frozen --no-dev --all-packages --all-extras \
        --no-emit-workspace --no-hashes --output-file /workspace/constraints.txt \
    && uv export --project /workspace --frozen --no-dev --package anveshak-reporter \
        --no-emit-workspace --no-hashes --output-file /workspace/requirements.txt
ENV UV_CONSTRAINT=/workspace/constraints.txt \
    PIP_CONSTRAINT=/workspace/constraints.txt
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --system -r /workspace/requirements.txt

# Source last. Every dependency is already installed, so --no-deps.
COPY sdk/ /workspace/sdk/
WORKDIR /workspace/services/reporter
COPY services/reporter/anveshak/ anveshak/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --system --no-deps /workspace/sdk/ .

# ===== Stage 2: runtime — WeasyPrint rendering stack, no build tools =====
FROM python:3.12-slim AS runtime

# Runtime system deps — WeasyPrint PDF rendering chain (unavoidable)
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    libpq5 \
    # WeasyPrint: Cairo + Pango + GDK-Pixbuf rendering stack
    libcairo2 \
    libpango-1.0-0 \
    libpangocairo-1.0-0 \
    libgdk-pixbuf-2.0-0 \
    shared-mime-info \
    # Font rendering
    fonts-liberation \
    fonts-dejavu-core \
    fontconfig \
    # Runtime libs for lxml
    libxml2 \
    libxslt1.1 \
    libssl3 \
    libffi8 \
    && rm -rf /var/lib/apt/lists/* \
    && fc-cache -fv

# Copy installed Python packages + SDK source from builder
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin
COPY --from=builder /workspace/sdk /workspace/sdk

# Copy service source + templates
COPY --from=builder /workspace/services/reporter /workspace/services/reporter
WORKDIR /workspace/services/reporter
COPY services/reporter/templates/ templates/

# Recommended actions per report audience (#57). The customer owns this file
# and compose mounts it read-only over this copy; the copy is what makes the
# container start without the mount.
COPY infra/configs/audiences/report_actions.yaml /workspace/infra/configs/audiences/report_actions.yaml

# Geocoder custom locations overlay. anveshak.geo resolves it first, so a
# report's map pins the curated defence places; without it they resolve by
# name or not at all.
COPY infra/configs/geocoder/custom_locations.json /workspace/infra/configs/geocoder/custom_locations.json

# Output directory (volume-mounted in compose)
RUN mkdir -p /app/reports

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Non-root user
RUN addgroup --system anveshak && adduser --system --ingroup anveshak anveshak \
    && chown -R anveshak:anveshak /app/reports
USER anveshak

EXPOSE 8005

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -sf http://localhost:8005/health || exit 1

CMD ["python", "-m", "anveshak.reporter.main"]
