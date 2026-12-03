"""FastAPI application for ai-team-sync."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles

from fastapi import Depends

from sqlalchemy.ext.asyncio import AsyncSession

from ai_team_sync.database import get_db, init_db
from ai_team_sync.config import settings
from ai_team_sync import external_reviewer
from ai_team_sync.liveness import liveness_from_request
from ai_team_sync.routers import restart_leases  # registers restart_leases on Base (#3580)
from ai_team_sync.routers import sessions, locks, decisions, override_requests, git_status, websocket, dashboard, presence_ws, presence_http, restarts, workers, briefs, delegations, version, authority, file_activities, messages, observability, lifecycle


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()

    # Start background tasks
    from ai_team_sync.background_tasks import start_background_tasks
    await start_background_tasks()
    # #3580: settle expired restart leases eagerly ('unknown' outcome + drain
    # release), so a SIGKILLed `ats safe-restart` still leaves an outcome row.
    restart_leases.start_sweeper()

    yield


def bound_external_capability(request: Request) -> None:
    approval = request.headers.get("X-ATS-Approval-Token", "")
    # #3841 (Codex b20a177c S3): the parent-link proof is a session capability too.
    parent = request.headers.get("X-ATS-Parent-Approval-Token", "")
    external = request.headers.get(external_reviewer.CAPABILITY_HEADER)
    if approval.startswith(external_reviewer.TOKEN_PREFIX) or parent.startswith(
            external_reviewer.TOKEN_PREFIX) or (
            external is not None and
            (request.method != "POST" or request.url.path not in external_reviewer.CAPABILITY_PATHS)):
        raise HTTPException(403, "External reviewer capability only authorizes scoped engineering messaging")


def create_app() -> FastAPI:
    app = FastAPI(
        title="ai-team-sync",
        description="Change management API for AI-assisted development teams",
        version="0.2.0",
        lifespan=lifespan,
        # Any request carrying a session header proves that session is alive, so
        # read-heavy work (Read/Bash/queries) is no longer invisible to the
        # reaper. See liveness.py for the incident this closes.
        dependencies=[Depends(bound_external_capability), Depends(liveness_from_request)],
    )
    app.include_router(sessions.router, prefix="/api")
    app.include_router(locks.router, prefix="/api")
    app.include_router(decisions.router, prefix="/api")
    app.include_router(decisions.session_scoped, prefix="/api")  # nested alias (#2517)
    app.include_router(override_requests.router, prefix="/api")
    app.include_router(git_status.router, prefix="/api")
    # Restart leases (#3580) BEFORE the record router, so /restarts/leases is never
    # read as a /restarts/{restart_id}.
    app.include_router(restart_leases.router, prefix="/api")
    app.include_router(restarts.router, prefix="/api")  # shared-service restarts (#2559)
    app.include_router(workers.router, prefix="/api")  # worker capability/authority registry
    app.include_router(briefs.router, prefix="/api")   # task-claim context packet
    app.include_router(delegations.router, prefix="/api")  # bounded worker-to-worker delegation
    app.include_router(version.router, prefix="/api")      # build identity (REST vs MCP skew)
    app.include_router(authority.router, prefix="/api")    # base vs delegation-narrowed authority
    app.include_router(websocket.router)
    app.include_router(dashboard.router)
    app.include_router(presence_ws.router)
    app.include_router(presence_http.router, prefix="/api")
    app.include_router(file_activities.router, prefix="/api")
    app.include_router(messages.router, prefix="/api")
    app.include_router(observability.router, prefix="/api")
    app.include_router(lifecycle.router, prefix="/api")   # ticket coordination lifecycle (#3841 D)

    # Serve extension download
    project_root = Path(__file__).resolve().parent.parent.parent
    vsix = project_root / "vscode-extension"
    if vsix.exists():
        app.mount("/ext", StaticFiles(directory=str(vsix)), name="extension")

    @app.get("/health")
    async def health():
        return {"status": "ok", "service": "ai-team-sync"}

    @app.get("/api/completion-events/health")
    async def completion_events_health(db: AsyncSession = Depends(get_db)):
        """Outbox counters for completion events sent to Echo (#3537)."""
        from ai_team_sync import completion_events
        return await completion_events.health(db)

    return app


app = create_app()


def main():
    uvicorn.run(
        "ai_team_sync.server:app",
        host=settings.ats_host,
        port=settings.ats_port,
        # reload=False: in production this server is process-managed (e.g. systemd).
        # uvicorn's StatReload supervisor conflicts with external process tracking.
        reload=False,
        # Nothing proxies ATS. uvicorn's default trusts X-Forwarded-For from
        # 127.0.0.1 and rewrites the client address, port included, to whatever
        # it names — which would let a local caller point caller identity at
        # another process's socket (#2741). peer_identity refuses such requests
        # on its own; this keeps the address honest for everything else.
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()
