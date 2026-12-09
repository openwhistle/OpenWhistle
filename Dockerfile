# syntax=docker/dockerfile:1.29@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183

# ─── Stage 1: dependency builder ─────────────────────────────────────────────
# Digest from `skopeo inspect --format '{{.Digest}}' docker://docker.io/library/python:3.15-alpine` (multi-arch index digest); Renovate's pinDigests rule keeps it current.
FROM python:3.15-alpine@sha256:054632d15e82d6f4a4e032f48dae000b34c13c813c2b21aae99ec9238301b709 AS builder

WORKDIR /build

RUN apk add --no-cache \
    gcc \
    musl-dev \
    libffi-dev \
    postgresql-dev \
    openldap-dev \
    cyrus-sasl-dev

# uv from its official image, pinned. Keep it in step with the uv pin in
# .github/workflows/*.yml.
COPY --from=ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af /uv /usr/local/bin/uv

COPY pyproject.toml uv.lock ./

# Runtime dependencies only, exactly as locked. Build the venv at /venv so the
# shebangs are correct in the final image. The app itself is copied, not installed.
RUN UV_PROJECT_ENVIRONMENT=/venv UV_PYTHON_DOWNLOADS=never uv sync --frozen --no-dev --no-install-project --no-cache --extra ldap --extra s3 \
    # python-ldap ships its test-server helper with private keys (slapdtest/certs);
    # nothing imports it at runtime, and a key in the image is a finding.
    && rm -rf /venv/lib/python3.*/site-packages/slapdtest

# ─── Stage 2: production image ────────────────────────────────────────────────
# Same digest and provenance as the builder stage above.
FROM python:3.15-alpine@sha256:054632d15e82d6f4a4e032f48dae000b34c13c813c2b21aae99ec9238301b709 AS final

WORKDIR /app

# Upgrade first: the pinned base digest keeps the Alpine packages of the day it
# was built (v2.2.1 shipped zlib 1.3.2-r0 six days after -r1 fixed a High CVE).
# CI builds this stage without cache (no-cache-filters: final), or a cached
# layer would freeze the upgrade too. Then runtime dependencies only. pip is
# removed: nothing installs packages at runtime (the builder uses uv), and its
# vendored copies (msgpack, …) only add scanner findings and attack surface.
RUN apk upgrade --no-cache \
    && apk add --no-cache \
    libpq \
    libffi \
    libldap \
    libsasl \
    && rm -rf /usr/local/lib/python3.*/site-packages/pip /usr/local/lib/python3.*/site-packages/pip-*.dist-info \
        /usr/local/bin/pip /usr/local/bin/pip3*

# Non-root user for security, uid/gid 1000 to match the Helm chart's
# securityContext (runAsUser/fsGroup: 1000).
RUN addgroup -S -g 1000 openwhistle && adduser -S -u 1000 -G openwhistle openwhistle

# Copy virtualenv from builder — shebangs point to /venv (same path)
COPY --from=builder /venv /venv

# Copy application code (including the self-hosted fonts in app/static/fonts and
# their OFL licences, which the licence requires to travel with the fonts).
# Owned by root and not writable: the runtime user (uid 1000) must not be able to
# alter the code it runs, or the integrity manifest generated below, from inside
# the container (a compromised process could otherwise persist a change to
# app/*.py for the container's lifetime). Nothing writes under /app at runtime;
# the chart and compose files already run with a read-only root filesystem.
COPY . .

# Normalise the modes (world-readable, never group/other-writable whatever the build
# context's umask was), then generate the file-integrity manifest over the exact shipped bytes. -B avoids
# writing .pyc during the walk (PYTHONDONTWRITEBYTECODE is set later); the
# script imports no settings, so no SECRET_KEY is needed.
RUN chmod -R go-w,a+rX . \
    && /venv/bin/python -B scripts/generate_integrity_manifest.py

USER openwhistle

ENV PATH="/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=4009

EXPOSE 4009

HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(urllib.request.urlopen('http://127.0.0.1:4009/health', timeout=5).status != 200)"]

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "4009", "--no-access-log"]
