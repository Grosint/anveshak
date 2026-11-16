# Anveshak Analyst service
# NER, entity resolution, embedding, LLM-backed reasoning — port 8004
# Build context: project root (../../ from compose.yml)
#
# Multi-stage build: builder (compile C extensions) → runtime (slim final image).
# spaCy NLP models are baked into the image at build time.
# Large ML models (NLLB, sentence-transformers) are downloaded at first startup
# into the analyst_models volume via analyst-init container.

# ===== Stage 1: builder — compile C extensions, install wheels =====
FROM python:3.12-slim AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq-dev \
    gcc \
    g++ \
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
COPY services/analyst/pyproject.toml /workspace/services/analyst/
# requirements.txt is this service's locked third-party closure, the SDK's
# included. --prune torch leaves torch out together with what only torch needs:
# the PyPI torch wheel ships CUDA, so the lock carries nvidia-*, cuda-* and
# triton under a Linux marker, and installing them is roughly 10 GB that
# cannot execute on a CPU host. See hardware.md.
RUN uv export --project /workspace --frozen --no-dev --all-packages --all-extras \
        --no-emit-workspace --no-hashes --output-file /workspace/constraints.txt \
    && uv export --project /workspace --frozen --no-dev --package anveshak-analyst \
        --prune torch --no-emit-workspace --no-hashes \
        --output-file /workspace/requirements.txt
ENV UV_CONSTRAINT=/workspace/constraints.txt \
    PIP_CONSTRAINT=/workspace/constraints.txt

# Install torch CPU-only FIRST, from the CPU index, matching
# services/vision/Dockerfile. --no-deps keeps torch's own dependencies off the
# CPU index, which does not carry every version the lock pins. Naming torch in
# the next install makes uv resolve its dependencies from the CPU wheel already
# installed, so sympy and mpmath come from PyPI and nothing CUDA does.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --system --no-deps \
        torch \
        --index-url https://download.pytorch.org/whl/cpu \
    && uv pip install --system -r /workspace/requirements.txt torch

# spaCy NLP models — installed at build time into site-packages.
# Model names are configurable via env vars at runtime (settings.py),
# but defaults are baked in here. See hardware.md for upgrade path.
ARG SPACY_EN_MODEL=en_core_web_md
RUN python -m spacy download ${SPACY_EN_MODEL}

# Source last. Every dependency is already installed, so --no-deps.
COPY sdk/ /workspace/sdk/
WORKDIR /workspace/services/analyst
COPY services/analyst/anveshak/ anveshak/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --system --no-deps /workspace/sdk/ .

# ===== Stage 2: runtime — no gcc/g++, no build artifacts =====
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

# Copy service source
COPY --from=builder /workspace/services/analyst /workspace/services/analyst

# Geocoder custom locations overlay (shared with reporter service)
COPY infra/configs/geocoder/custom_locations.json /workspace/infra/configs/geocoder/custom_locations.json
# Mobilization lexicon (#33). Copied rather than mounted, matching the
# geocoder convention, so the image is self-contained.
COPY infra/configs/lexicons/mobilization.yaml /workspace/infra/configs/lexicons/mobilization.yaml
# Concern taxonomy (#36). The analyst scores against it and the API
# filters by it, so both images carry it.
COPY infra/configs/taxonomies/concern.yaml /workspace/infra/configs/taxonomies/concern.yaml

WORKDIR /workspace/services/analyst

# Non-root user — created BEFORE model dir so ownership is set in one layer
RUN addgroup --system anveshak && adduser --system --ingroup anveshak anveshak \
    && mkdir -p /app/models \
    && chown -R anveshak:anveshak /app/models

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HF_HOME=/app/models

USER anveshak

EXPOSE 8004

HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD curl -sf http://localhost:8004/health || exit 1

CMD ["python", "-m", "anveshak.analyst.main"]
