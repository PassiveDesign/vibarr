"""``/metrics`` — Prometheus text exposition.

M0 ships a placeholder exposition so the endpoint and its auth guard exist; the real counters
(listed in the plan's M4 step) replace the body in M4.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import PlainTextResponse

from vibarr import __version__
from vibarr.api.deps import require_api_key

router = APIRouter()

_PLACEHOLDER = (
    f"# Vibarr {__version__} — metrics stub; real counters land in M4\n"
    "# HELP vibarr_up Whether the service is up\n"
    "# TYPE vibarr_up gauge\n"
    "vibarr_up 1\n"
)


@router.get("/metrics", dependencies=[Depends(require_api_key)])
def metrics() -> PlainTextResponse:
    """Prometheus exposition (placeholder until M4)."""
    return PlainTextResponse(_PLACEHOLDER, media_type="text/plain; version=0.0.4")
