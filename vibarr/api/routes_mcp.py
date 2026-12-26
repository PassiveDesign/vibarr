"""``POST /mcp``: the MCP endpoint (streamable HTTP), behind the same ``X-Api-Key`` guard.

It is a normal route, not a mounted app, because FastAPI dependencies do not protect a mount.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import Receive, Scope, Send

from vibarr.api.deps import require_api_key
from vibarr.api.mcp_tools import build_server
from vibarr.runtime_settings import SettingsStore

router = APIRouter(dependencies=[Depends(require_api_key)])


def new_session_manager(store: SettingsStore) -> StreamableHTTPSessionManager:
    """The manager for one start-up; the lifespan must enter its ``run()``."""
    server = build_server(store)
    # This call creates the manager.  Its app is not used: the route below serves /mcp.
    server.streamable_http_app(
        json_response=True,
        stateless_http=True,
        # Every request needs the key, which a rebound DNS name cannot supply.  The Origin
        # check stays on, with nothing allowed: browser pages are refused.
        transport_security=TransportSecuritySettings(validate_host=False),
    )
    return server.session_manager


class _Handoff(Response):
    """Passes the request on to the SDK, which writes the whole response."""

    def __init__(self, manager: StreamableHTTPSessionManager) -> None:
        super().__init__()
        self._manager = manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._manager.handle_request(scope, receive, send)


@router.post("/mcp")
async def mcp_endpoint(request: Request) -> Response:
    """One MCP message in, one JSON answer out."""
    manager = getattr(request.app.state, "mcp_manager", None)
    if not isinstance(manager, StreamableHTTPSessionManager):
        raise RuntimeError("the MCP session manager is not running")
    return _Handoff(manager)
