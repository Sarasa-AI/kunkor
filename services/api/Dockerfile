# syntax=mirror.gcr.io/docker/dockerfile:1
#
# Production image for the Kunkor API.
#
# Differences from the development image this replaces:
#   - multi-stage, so build tooling and dev dependencies never reach the runtime
#   - installs `requirements.txt` only; `requirements-dev.txt` (pytest, ruff,
#     mypy) is deliberately absent from the shipped image
#   - runs as an unprivileged UID, not root
#   - declares a HEALTHCHECK against the real `/healthz` route
#
# The base image is pinned by digest so a rebuilt tag cannot silently change the
# runtime underneath this project.
FROM mirror.gcr.io/library/python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34 AS builder

WORKDIR /build

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

# Compilers are needed only if a dependency lacks a wheel. They stay in this
# stage and never appear in the runtime image.
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        libpq-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /build/requirements.txt

# Install into an isolated prefix so the runtime stage can copy exactly the
# production dependency tree and nothing else.
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/venv/bin/pip install --no-cache-dir -r /build/requirements.txt \
    # The build tooling in a fresh venv ships its own advisories (setuptools,
    # wheel, jaraco.context) that the runtime never needs. Upgrade them to the
    # patched releases so the scanned image carries no known-vulnerable copies.
    && /opt/venv/bin/pip install --no-cache-dir --upgrade \
        "setuptools>=70.3.0" "wheel>=0.45.1" "jaraco.context>=6.1.0"


FROM mirror.gcr.io/library/python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34 AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    PORT=8000

# Pull the Debian security updates that already have fixed versions published
# for this base image. Without this the image keeps whatever point-in-time
# packages the digest shipped with, including advisories already patched
# upstream. No compiler or curl is installed: the healthcheck uses the stdlib.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 1001 kunkor \
    && useradd --system --uid 1001 --gid kunkor --no-create-home kunkor

# The base image ships its own setuptools under /usr/local/lib; the venv above
# does not inherit it, but it is still inside the scanned filesystem and it
# bundles vulnerable vendored copies (jaraco.context 5.3.0, setuptools 70.3.0).
# Upgrading the system interpreter's tooling to the patched releases removes
# those copies instead of allowlisting them.
RUN python -m pip install --no-cache-dir --upgrade \
        "setuptools>=78.1.1" "wheel>=0.45.1" "jaraco.context>=6.1.0" \
    && python -m pip cache purge

COPY --from=builder /opt/venv /opt/venv
COPY --chown=kunkor:kunkor . /app

# The runtime never installs packages, so pip and its vendored tooling are
# removed: they are pure attack surface here. This also removes an incorrect
# vulnerability signal — pip ships `_vendor/bom.cdx.json`, a static manifest that
# declares the tooling pip was *built against* (setuptools 70.3.0), which image
# scanners read as an installed component even though the environment carries
# setuptools 84.2.1. Deleting the unused tooling fixes the cause, not the report.
RUN /opt/venv/bin/python -m pip uninstall -y pip setuptools wheel \
    && rm -rf /opt/venv/lib/python3.11/site-packages/pip \
              /opt/venv/lib/python3.11/site-packages/pip-*.dist-info \
              /opt/venv/lib/python3.11/site-packages/setuptools \
              /opt/venv/lib/python3.11/site-packages/setuptools-*.dist-info \
              /opt/venv/lib/python3.11/site-packages/wheel \
              /opt/venv/lib/python3.11/site-packages/wheel-*.dist-info

WORKDIR /app

USER 1001:1001

EXPOSE 8000

# This probe targets the dependency-free `/healthz` route only, so it works with
# no 9router and no Telegram access. It uses the Python standard library rather
# than curl, so the runtime image needs no extra package for it.
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status == 200 else 1)"]

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
