from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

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
CLIENT_HEADER = "x-open-mechanic"


def create_app(
    service: DiagnosticAPIService | None = None, control: ControlSession | None = None
) -> FastAPI:
    app = FastAPI(title="open-mechanic API", version="0.1.0")
    api_service = service or DiagnosticAPIService()

    @app.middleware("http")
    async def local_only(request: Request, call_next: Any) -> Response:
        # Only answer requests addressed to this machine (blocks DNS rebinding) and require
        # a custom header on state-changing requests, which other websites cannot send
        # without a CORS preflight that this server never approves.
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]")
        if host not in ALLOWED_HOSTS:
            return JSONResponse({"detail": "Nur lokal erreichbar"}, status_code=403)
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

    app.include_router(build_router(control or ControlSession()))
    app.include_router(web_router)
    return app
