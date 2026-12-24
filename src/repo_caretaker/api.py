"""HTTP entry point: GitHub webhooks, and approvals for the maintainer."""

import hmac
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel

from . import approvals, ingest
from .clock import RealClock
from .config import Settings


class DecisionBody(BaseModel):
    approve: bool
    edited: str | None = None


def create_app(settings: Settings) -> FastAPI:
    pool = ConnectionPool(
        settings.database_url,
        kwargs={"autocommit": True, "row_factory": dict_row},
        open=True,
        max_size=5,
    )
    clock = RealClock()
    app = FastAPI(title="repo-caretaker")

    def require_admin(authorization: Annotated[str, Header()] = "") -> None:
        expected = f"Bearer {settings.admin_token}".encode()
        if not settings.admin_token or not hmac.compare_digest(expected, authorization.encode()):
            raise HTTPException(401)

    @app.get("/healthz")
    def healthz() -> dict:
        with pool.connection() as conn:
            conn.execute("select 1")
        return {"ok": True}

    @app.post("/webhooks/github", status_code=202)
    async def webhook(
        request: Request,
        x_github_delivery: Annotated[str, Header()] = "",
        x_github_event: Annotated[str, Header()] = "",
        x_hub_signature_256: Annotated[str, Header()] = "",
    ) -> dict:
        body = await request.body()

        def store() -> str:
            with pool.connection() as conn:
                return ingest.receive(
                    conn,
                    settings,
                    clock.now(),
                    delivery=x_github_delivery,
                    event=x_github_event,
                    signature=x_hub_signature_256,
                    body=body,
                )

        try:
            return {"status": await run_in_threadpool(store)}
        except ingest.BadSignature:
            raise HTTPException(401, "bad signature") from None
        except ingest.BadPayload as e:
            raise HTTPException(400, str(e)) from None

    @app.get("/approvals", dependencies=[Depends(require_admin)])
    def list_approvals() -> list[dict]:
        with pool.connection() as conn:
            return approvals.pending(conn)

    @app.post("/approvals/{approval_id}", status_code=202, dependencies=[Depends(require_admin)])
    def decide(approval_id: int, body: DecisionBody) -> dict:
        try:
            with pool.connection() as conn:
                approvals.decide(
                    conn, approval_id, approve=body.approve, edited=body.edited, now=clock.now()
                )
        except approvals.NotPending:
            raise HTTPException(409, "already decided, or out of date") from None
        return {"status": "queued"}

    return app
