"""Settings API: ``GET`` and ``PATCH /api/settings`` for the behaviour settings.

Only the settings in :data:`vibarr.config.RUNTIME_FIELDS` exist here: no secret, path, port or
credential can be read or changed.
"""

from __future__ import annotations

from typing import Final

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict

from vibarr.api.deps import get_db, get_store, require_api_key

router = APIRouter(prefix="/api/settings", dependencies=[Depends(require_api_key)])

CONFIRM_MESSAGE: Final[str] = (
    "This change can delete files after the next complete Lidarr sync. Nothing was saved. "
    'Send the same values with "confirm" to go ahead.'
)


class SettingsPatch(BaseModel):
    """New values by setting name; ``null`` returns a setting to its default."""

    model_config = ConfigDict(extra="forbid")

    values: dict[str, bool | int | str | list[str] | None]
    confirm: str | None = None


@router.get("")
def read_settings(request: Request) -> dict[str, object]:
    """Every behaviour setting, and the saved values that are ignored."""
    store = get_store(request)
    return {"settings": store.describe(), "ignored": list(store.problems)}


@router.patch("")
def change_settings(request: Request, body: SettingsPatch) -> dict[str, object]:
    """Save all the values or none; a change that can delete files must be confirmed."""
    store = get_store(request)
    change = store.apply(get_db(request), body.values, confirm=body.confirm, actor="api")
    if change.status == "invalid":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"message": "nothing was saved", "errors": change.errors},
        )
    changed = {name: {"old": old, "new": new} for name, (old, new) in change.changed.items()}
    if change.status == "confirm" and change.removal is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": CONFIRM_MESSAGE,
                "changed": changed,
                "removal": change.removal.as_dict(),
                "confirm": change.token,
            },
        )
    return {"changed": changed, "settings": store.describe()}
