"""Write request identifiers and usage, without dialogue or credentials."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import unquote

from litellm.integrations.custom_logger import CustomLogger


ROOT = Path(__file__).resolve().parents[1]
_write_lock = Lock()


def _context(data: dict[str, Any]) -> dict[str, str | None]:
    params = data.get("litellm_params") or {}
    proxy_request = data.get("proxy_server_request") or params.get("proxy_server_request") or {}
    headers = {key.lower(): value for key, value in (proxy_request.get("headers") or {}).items()}
    return {
        target: unquote(headers[source]) if headers.get(source) else None
        for target, source in (
            ("run_id", "x-audit-run-id"),
            ("ticket_id", "x-audit-ticket-id"),
            ("branch", "x-audit-branch"),
            ("logical_request_id", "x-audit-request-id"),
        )
    }


def _write(record: dict[str, Any]) -> None:
    path = Path(os.getenv("AUDIT_GATEWAY_LOG", str(ROOT / "gateway/logs/requests.jsonl")))
    path.parent.mkdir(parents=True, exist_ok=True)
    with _write_lock, path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")


class AuditLogger(CustomLogger):
    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        _write({"event": "deployment_attempt", "timestamp": datetime.now(timezone.utc).isoformat(),
                **_context(kwargs), "model": kwargs.get("model")})
        return None

    async def async_post_call_failure_deployment_hook(self, request_data, exception, call_type, fallback_depth=None):
        _write({"event": "deployment_failed", "timestamp": datetime.now(timezone.utc).isoformat(),
                **_context(dict(request_data)), "model": request_data.get("model"),
                "error_type": type(exception).__name__, "status_code": getattr(exception, "status_code", None)})

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        # Persist a received event even if the model call subsequently fails.
        _write({
            "event": "received",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            **_context(data),
            "model": data.get("model"),
        })
        return data

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        usage = getattr(response_obj, "usage", None)
        _write({
            "event": "succeeded",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            **_context(kwargs),
            "gateway_call_id": kwargs.get("litellm_call_id"),
            "response_id": getattr(response_obj, "id", None),
            "model": kwargs.get("model"),
            "elapsed_seconds": round((end_time - start_time).total_seconds(), 3),
            "usage": usage.model_dump() if usage is not None else None,
        })

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        error = kwargs.get("exception")
        _write({
            "event": "failed",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            **_context(kwargs),
            "gateway_call_id": kwargs.get("litellm_call_id"),
            "model": kwargs.get("model"),
            "elapsed_seconds": round((end_time - start_time).total_seconds(), 3),
            "error_type": type(error).__name__ if error is not None else "unknown",
            "status_code": getattr(error, "status_code", None),
        })


audit_logger = AuditLogger()
