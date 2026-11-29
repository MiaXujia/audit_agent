"""Single-worker HTTP task API. Run: project .venv Python -m audit_api."""

from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
import hmac
import logging
import sqlite3

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)
from starlette.concurrency import run_in_threadpool

from job_store import JobStore, QueueFull, IdempotencyConflict
from job_scheduler import JobScheduler
from service_config import ServiceSettings

logger = logging.getLogger(__name__)


class TicketInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticketId: StrictInt | StrictStr
    tag: str = Field(default="", max_length=200)
    parentTag: str = Field(default="", max_length=200)
    messages: str = Field(default="", max_length=60000)
    comments: str = Field(default="", max_length=60000)

    @field_validator("ticketId")
    @classmethod
    def numeric_id(cls, value):
        text = str(value)
        if not text.isascii() or not text.isdecimal():
            raise ValueError("ticketId 需要为非负数字")
        return value

    @model_validator(mode="after")
    def dialogue(self):
        self.messages = self.messages.strip()
        self.comments = self.comments.strip()
        self.tag = self.tag.strip()
        self.parentTag = self.parentTag.strip()
        if not self.messages and not self.comments:
            raise ValueError("对话不能为空")
        return self


class BodyLimitMiddleware:
    def __init__(self, app, limit):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        chunks = []
        size = 0
        while True:
            event = await receive()
            if event["type"] == "http.disconnect":
                return
            chunk = event.get("body", b"")
            size += len(chunk)
            if size > self.limit:
                return await JSONResponse(
                    {"detail": "请求体超过大小限制"}, status_code=413
                )(scope, receive, send)
            chunks.append(chunk)
            if not event.get("more_body", False):
                break
        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {
                    "type": "http.request",
                    "body": b"".join(chunks),
                    "more_body": False,
                }
            return await receive()

        await self.app(scope, replay, send)


def public_job(row):
    return {
        key: row[key]
        for key in (
            "job_id",
            "task_status",
            "audit_status",
            "created_at",
            "started_at",
            "finished_at",
            "queue_expires_at",
            "error",
        )
    }


def create_app(settings: ServiceSettings | None = None, *, runtime_factory=None):
    cfg = settings or ServiceSettings.from_env()

    @asynccontextmanager
    async def lifespan(app):
        store = JobStore(
            cfg.database, max_queued=cfg.max_queued, queue_ttl=cfg.queue_ttl
        )
        app.state.store = store
        app.state.scheduler = None
        runtime = None
        with store.exclusive_owner():
            try:
                try:
                    if runtime_factory is None:
                        from audit_runtime import AuditRuntime

                        runtime = await run_in_threadpool(AuditRuntime)
                    else:
                        runtime = await run_in_threadpool(runtime_factory)
                except Exception as exc:
                    logger.error(
                        "审核 runtime 初始化失败，保留查询并暂停接收：%s",
                        type(exc).__name__,
                    )
                    await run_in_threadpool(store.recover, None)
                if runtime is not None:
                    scheduler = JobScheduler(store, runtime, workers=cfg.workers)
                    app.state.scheduler = scheduler
                    await run_in_threadpool(scheduler.start)
                yield
            finally:
                if app.state.scheduler is not None:
                    await run_in_threadpool(app.state.scheduler.stop)
                if runtime is not None:
                    await run_in_threadpool(runtime.close)

    app = FastAPI(
        title="客服质检任务服务",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(BodyLimitMiddleware, limit=cfg.max_body_bytes)

    def caller(authorization: str | None = Header(default=None)):
        if authorization is None or not hmac.compare_digest(
            authorization.encode(), f"Bearer {cfg.api_key}".encode()
        ):
            raise HTTPException(
                401, "审核服务凭据无效", headers={"WWW-Authenticate": "Bearer"}
            )
        return cfg.caller_id

    @app.exception_handler(sqlite3.Error)
    async def storage_error(request, exc):
        return JSONResponse(
            {"detail": "任务存储暂不可用"},
            status_code=503,
            headers={"Retry-After": "2"},
        )

    @app.get("/health/live")
    def live():
        return {"status": "alive"}

    @app.get("/health/ready")
    def ready():
        try:
            app.state.store.counts()
            available = app.state.scheduler is not None and app.state.scheduler.ready()
        except Exception:
            available = False
        return JSONResponse({"ready": available}, status_code=200 if available else 503)

    @app.post("/audit-jobs")
    def submit(
        ticket: TicketInput,
        caller_id=Depends(caller),
        idempotency_key: str = Header(
            alias="Idempotency-Key", min_length=1, max_length=128
        ),
    ):
        scheduler = app.state.scheduler
        try:
            if scheduler is None:
                row, reused = app.state.store.submit(
                    caller_id,
                    idempotency_key,
                    ticket.model_dump(),
                    None,
                    allow_new=False,
                )
            else:
                row, reused = scheduler.submit(
                    caller_id, idempotency_key, ticket.model_dump()
                )
        except IdempotencyConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except QueueFull as exc:
            raise HTTPException(503, str(exc), headers={"Retry-After": "2"}) from exc
        except RuntimeError as exc:
            raise HTTPException(
                503, "审核服务暂未就绪", headers={"Retry-After": "2"}
            ) from exc
        code = (
            200 if reused and row["task_status"] not in ("queued", "running") else 202
        )
        return JSONResponse(
            {
                **public_job(row),
                "status_url": f"/audit-jobs/{row['job_id']}",
                "reused": reused,
            },
            status_code=code,
        )

    def owned_job(job_id, caller_id):
        row = app.state.store.get(job_id, caller_id)
        if row is None:
            raise HTTPException(404, "任务不存在")
        return row

    @app.get("/audit-jobs/{job_id}")
    def status(job_id: str, caller_id=Depends(caller)):
        return public_job(owned_job(job_id, caller_id))

    @app.get("/audit-jobs/{job_id}/result")
    def result(job_id: str, caller_id=Depends(caller)):
        row = owned_job(job_id, caller_id)
        if row["result"] is None:
            code = 202 if row["task_status"] in ("queued", "running") else 409
            return JSONResponse({**public_job(row), "result": None}, status_code=code)
        return {**public_job(row), "result": row["result"]}

    return app


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description="单实例客服质检任务 API")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    uvicorn.run(
        create_app(),
        host=args.host,
        port=args.port,
        workers=1,
        limit_concurrency=64,
        timeout_keep_alive=5,
    )


if __name__ == "__main__":
    main()
