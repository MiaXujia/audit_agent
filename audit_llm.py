"""Gateway configuration and request correlation for the synchronous audit graph."""

from __future__ import annotations

import atexit
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
import os
import time
from typing import Iterator
from urllib.parse import quote
from uuid import uuid4

import httpx

from env_config import load_env


@dataclass(frozen=True)
class LLMSettings:
    base_url: str
    api_key: str
    model: str
    timeout_seconds: float


def get_llm_settings(model_id: str | None = None) -> LLMSettings:
    load_env(keys={
        "AUDIT_LLM_BASE_URL", "AUDIT_LLM_API_KEY", "AUDIT_LLM_MODEL",
        "AUDIT_LLM_CLIENT_TIMEOUT_SECONDS",
    })
    key = os.getenv("AUDIT_LLM_API_KEY", "").strip()
    if not key:
        raise RuntimeError("请在 .env 中配置 AUDIT_LLM_API_KEY，并启动 LiteLLM 网关。")
    return LLMSettings(
        base_url=os.getenv("AUDIT_LLM_BASE_URL", "http://127.0.0.1:4000/v1").rstrip("/"),
        api_key=key,
        model=model_id or os.getenv("AUDIT_LLM_MODEL", "audit-qwen"),
        timeout_seconds=float(os.getenv("AUDIT_LLM_CLIENT_TIMEOUT_SECONDS", "120")),
    )


_call_context: ContextVar[dict[str, str] | None] = ContextVar("audit_call_context", default=None)
_call_records: ContextVar[list[dict] | None] = ContextVar("audit_call_records", default=None)


@contextmanager
def model_call_context(run_id: str, ticket_id: object, branch: str) -> Iterator[list[dict]]:
    calls: list[dict] = []
    records_token = _call_records.set(calls)
    token = _call_context.set({
        "run-id": run_id,
        "ticket-id": str(ticket_id) if ticket_id is not None else "dialogue",
        "branch": branch,
    })
    try:
        yield calls
    finally:
        _call_context.reset(token)
        _call_records.reset(records_token)


def attach_request_context(request: httpx.Request) -> None:
    """Executed per HTTP request, including successive turns inside one Agent."""
    for name, value in (_call_context.get() or {}).items():
        request.headers[f"x-audit-{name}"] = quote(value, safe="-_.")
    request.headers["x-audit-request-id"] = uuid4().hex
    calls = _call_records.get()
    if calls is not None:
        record = {"logical_request_id": request.headers["x-audit-request-id"]}
        calls.append(record)
        request.extensions["audit_record"] = record
        request.extensions["audit_started"] = time.perf_counter()


def record_response(response: httpx.Response) -> None:
    record = response.request.extensions.get("audit_record")
    if record is None:
        return
    record.update(status_code=response.status_code, elapsed_seconds=round(time.perf_counter() - response.request.extensions["audit_started"], 3))
    # The audit path uses non-streaming Chat Completions responses.
    response.read()
    try:
        record["usage"] = response.json().get("usage")
    except ValueError:
        record["usage"] = None


def create_gateway_http_client() -> httpx.Client:
    return httpx.Client(event_hooks={"request": [attach_request_context], "response": [record_response]}, trust_env=False)


@lru_cache(maxsize=1)
def gateway_http_client() -> httpx.Client:
    # Local gateway access must not be sent through a machine-wide HTTP proxy.
    client = create_gateway_http_client()
    atexit.register(client.close)
    return client
