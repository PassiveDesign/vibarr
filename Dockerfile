# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183

# ---- Python dependencies ----------------------------------------------------
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS deps
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_NO_CACHE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=0
WORKDIR /build
# git is needed only to fetch the pinned GPL-3.0 yt-dlp plugin from its pinned commit.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
# uv exists in this build stage only; the runtime stage copies nothing but /opt/venv.
RUN pip install uv==0.14.0
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY vibarr ./vibarr
# Every version comes from uv.lock, and --locked fails the build when the lock does not match
# pyproject.toml.  The `image` group there adds the pinned yt-dlp, its EJS challenge-solver
# scripts and the bgutil PO-token plugin.  yt-dlp 2026.12.06 solves YouTube's `n` challenge with
# the external `yt-dlp-ejs` scripts and only accepts the vendored version's bytes (0.9.0:
# major.minor + SHA3-512 gate, research findings §2.3), so the solver version is pinned
# explicitly rather than through yt-dlp's default extra, which also pulls 7 unused, partly
# unpinned distributions — see docs/DECISIONS.md 49 and research findings §1.1/§5.  The plugin
# is GPL-3.0 and image-only (see THIRD_PARTY_NOTICES.md and docs/DECISIONS.md 39); the bbilly1
# fork commit is the 2.0.2 source that adds the `disable` extractor arg upstream lacks.
RUN uv sync --locked --no-editable --group image

# ---- Static ffmpeg / ffprobe ------------------------------------------------
FROM mwader/static-ffmpeg:9.1@sha256:dd09509d8c2152bfa601c8c20e3dd166bde906d37951b9f7e8bbd922267f5ac9 AS ffmpeg

# ---- Deno (JS runtime found by yt-dlp) --------------------------------------
FROM denoland/deno:bin-2.9.8@sha256:b507583d3c68ba69f3ed2ce5969ae5b8b70f43421c781279c7aea06435263543 AS deno

# ---- Runtime ----------------------------------------------------------------
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    VIBARR_PORT=8484 \
    VIBARR_DB_PATH=/config/vibarr.db \
    HOME=/tmp \
    DENO_DIR=/tmp/deno

COPY --from=ffmpeg /ffmpeg /ffprobe /usr/local/bin/
COPY --from=deno /deno /usr/local/bin/deno
COPY --from=deps /opt/venv /opt/venv
COPY THIRD_PARTY_NOTICES.md /usr/share/vibarr/THIRD_PARTY_NOTICES.md

RUN mkdir -p /config /music /musicvideos

VOLUME ["/config"]
EXPOSE 8484

LABEL org.opencontainers.image.source="https://github.com/passivedesign/vibarr" \
      org.opencontainers.image.title="vibarr" \
      org.opencontainers.image.licenses="MIT"

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('VIBARR_PORT', '8484') + '/api/health', timeout=4).status == 200 else 1)"

# No USER directive on purpose: the container starts as root only so `cli.py serve` can take
# ownership of /config and drop to VIBARR_PUID:VIBARR_PGID in-process.  The service process
# never runs as root, and /music and /musicvideos are never chowned.  uvicorn handles SIGTERM
# by draining in-flight requests before exiting.
ENTRYPOINT ["python", "-m", "vibarr.cli", "serve"]
