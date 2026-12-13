"""Mirror the console's theme preference for its owning desktop splash."""

from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from starlette.responses import JSONResponse

from desktop_update_bridge import (
    _json_body,
    _read_object,
    _require_loopback,
    _require_same_origin,
    _write_object,
)

DESKTOP_THEME_PATH = "/api/hub/ui-theme"
_PREFERENCES = ("system", "dark", "light")
_LIMIT = 128


class DesktopThemeBridge:
    def __init__(self, filename: str):
        self.path = Path(filename) if filename else None

    def routes(self) -> APIRouter:
        router = APIRouter(prefix=DESKTOP_THEME_PATH)

        def mirror_path() -> Path:
            if self.path is None:
                raise HTTPException(404, "Desktop theme mirror is disabled")
            return self.path

        @router.get("")
        async def desktop_theme():
            raw = _read_object(mirror_path(), _LIMIT)
            preference = raw.get("preference") if raw is not None and raw.keys() == {"preference"} else None
            return JSONResponse({"preference": preference if preference in _PREFERENCES else "system"},
                                headers={"Cache-Control": "no-store"})

        @router.post("")
        async def set_desktop_theme(request: Request):
            path = mirror_path()
            _require_loopback(request)
            _require_same_origin(request)
            body = await _json_body(request, _LIMIT)
            if body.keys() != {"preference"} or body["preference"] not in _PREFERENCES:
                raise HTTPException(400, "Invalid desktop theme preference")
            _write_object(path, body)
            return JSONResponse(body)

        return router
