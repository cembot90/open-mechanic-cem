from __future__ import annotations

import secrets
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .control import ControlSession, build_router
from .schemas import (
    DiagnoseRequest,
    DiagnosisResponse,
    DTCResponse,
    HealthResponse,
    HealthSnapshotResponse,
    VehicleProfileResponse,
)
from .services import DiagnosticAPIService
from .web import router as web_router

ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "testserver"})
LOOPBACK_CLIENTS = frozenset({"127.0.0.1", "::1", "testclient"})
CLIENT_HEADER = "x-open-mechanic"
TOKEN_COOKIE = "om_token"
LOCKED_PAGE = """<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>open-mechanic</title></head>
<body style="font:16px/1.5 system-ui;background:#0b0b0d;color:#fff;padding:32px">
<h1 style="color:#ff2a1f">Zugangscode fehlt</h1>
<p>Öffne den Link mit Zugangscode, den <code>open-mechanic serve --lan</code> im Terminal bzw.
im Cockpit auf dem Laptop unter Einstellungen anzeigt.</p></body></html>"""


def create_app(
    service: DiagnosticAPIService | None = None,
    control: ControlSession | None = None,
    lan_token: str | None = None,
    lan_url: str | None = None,
) -> FastAPI:
    app = FastAPI(title="open-mechanic API", version="0.1.0")
    api_service = service or DiagnosticAPIService()
    session = control or ControlSession()
    session.lan_url = lan_url
    app.state.session = session

    @app.middleware("http")
    async def local_only(request: Request, call_next: Any) -> Response:
        # Only answer requests addressed to this machine (blocks DNS rebinding) and require
        # a custom header on state-changing requests, which other websites cannot send
        # without a CORS preflight that this server never approves.
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]")
        local = host in ALLOWED_HOSTS and (
            request.client is None or request.client.host in LOOPBACK_CLIENTS
        )
        if lan_token is None and host not in ALLOWED_HOSTS:
            return JSONResponse({"detail": "Nur lokal erreichbar"}, status_code=403)
        if lan_token is not None and not local:
            # LAN mode: every device except this computer needs the access code
            given = request.query_params.get("t")
            if given is not None and secrets.compare_digest(given, lan_token):
                redirect = RedirectResponse(request.url.path or "/", status_code=303)
                redirect.set_cookie(
                    TOKEN_COOKIE, lan_token, httponly=True, samesite="strict", max_age=12 * 3600
                )
                return redirect
            cookie = request.cookies.get(TOKEN_COOKIE, "")
            if not secrets.compare_digest(cookie, lan_token):
                return HTMLResponse(LOCKED_PAGE, status_code=401)
        if request.method not in {"GET", "HEAD", "OPTIONS"} and not request.headers.get(
            CLIENT_HEADER
        ):
            return JSONResponse({"detail": "Fehlender Client-Header"}, status_code=403)
        response: Response = await call_next(request)
        return response

    @app.get("/api/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        return HealthResponse(status="ok", service="open-mechanic")

    @app.get("/api/vehicle", response_model=VehicleProfileResponse)
    def vehicle() -> VehicleProfileResponse:
        return api_service.get_vehicle_profile()

    @app.get("/api/live", response_model=HealthSnapshotResponse)
    def live() -> HealthSnapshotResponse:
        return api_service.get_live_sensors()

    @app.get("/api/dtc", response_model=list[DTCResponse])
    def dtc() -> list[DTCResponse]:
        return api_service.get_dtcs()

    @app.get("/api/snapshot", response_model=HealthSnapshotResponse)
    def snapshot() -> HealthSnapshotResponse:
        return api_service.get_snapshot()

    @app.post("/api/diagnose", response_model=DiagnosisResponse)
    def diagnose(request: DiagnoseRequest) -> DiagnosisResponse:
        return api_service.diagnose(request)

    app.include_router(build_router(session))
    app.include_router(web_router)
    return app
