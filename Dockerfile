# syntax=docker/dockerfile:1

# ---- Python dependencies ----------------------------------------------------
FROM python:3.12-slim AS deps
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /build
COPY pyproject.toml README.md LICENSE ./
COPY vibarr ./vibarr
# Pinned runtime stack plus the pinned yt-dlp binary, into a self-contained venv.
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir . yt-dlp==2026.12.06

# ---- Static ffmpeg / ffprobe ------------------------------------------------
FROM mwader/static-ffmpeg:9.1 AS ffmpeg

# ---- Runtime ----------------------------------------------------------------
FROM python:3.12-slim
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    VIBARR_PORT=8484 \
    VIBARR_DB_PATH=/config/vibarr.db

COPY --from=ffmpeg /ffmpeg /ffprobe /usr/local/bin/
COPY --from=deps /opt/venv /opt/venv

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
