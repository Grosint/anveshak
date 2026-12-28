# Anveshak API service
# FastAPI application — port 8000
# Build context: project root (../../ from compose.yml)
#
# Multi-stage build: builder (compile C extensions) → runtime (slim final image).
# sentence-transformers removed — search embeddings are served by analyst service.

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
COPY services/api/pyproject.toml /workspace/services/api/
# requirements.txt is this service's locked third-party closure, the SDK's
# included.
RUN uv export --project /workspace --frozen --no-dev --all-packages --all-extras \
        --no-emit-workspace --no-hashes --output-file /workspace/constraints.txt \
    && uv export --project /workspace --frozen --no-dev --package anveshak-api \
        --no-emit-workspace --no-hashes --output-file /workspace/requirements.txt
ENV UV_CONSTRAINT=/workspace/constraints.txt \
    PIP_CONSTRAINT=/workspace/constraints.txt
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --system -r /workspace/requirements.txt

# Source last. Every dependency is already installed, so --no-deps.
COPY sdk/ /workspace/sdk/
WORKDIR /workspace/services/api
COPY services/api/anveshak/ anveshak/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --system --no-deps /workspace/sdk/ .

# ===== Stage 2: runtime — no gcc, no build artifacts =====
FROM python:3.12-slim AS runtime

# Runtime-only system deps (libpq for asyncpg, curl for healthcheck)
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    libpq5 \
    && rm -rf /var/lib/apt/lists/*

# Copy installed Python packages + SDK source from builder
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin
COPY --from=builder /workspace/sdk /workspace/sdk

# Copy service source + migrations
COPY --from=builder /workspace/services/api /workspace/services/api
WORKDIR /workspace/services/api
COPY services/api/migrations/ migrations/
COPY services/api/alembic.ini alembic.ini

# Geocoder custom locations (Indian states, defence locations, localities)
COPY infra/configs/geocoder/custom_locations.json /workspace/infra/configs/geocoder/custom_locations.json
# Concern taxonomy (#36). The analyst scores against it and the API
# filters by it, so both images carry it.
COPY infra/configs/taxonomies/concern.yaml /workspace/infra/configs/taxonomies/concern.yaml
# Source credibility rubric (#51). The API creates Sources, so it computes
# the structural baseline a Source starts at.
COPY infra/configs/credibility/source_rubric.yaml /workspace/infra/configs/credibility/source_rubric.yaml

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Non-root user
RUN addgroup --system anveshak && adduser --system --ingroup anveshak anveshak
USER anveshak

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -sf http://localhost:8000/health || exit 1

CMD ["uvicorn", "anveshak.api.main:app", \
     "--host", "0.0.0.0", \
     "--port", "8000", \
     "--workers", "2"]
