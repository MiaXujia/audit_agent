"""Bounded ticket scheduling, serialized persistence and version-aware resume."""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import hashlib
from contextlib import ExitStack
import inspect
import json
import os
from pathlib import Path
import statistics
import time
from typing import Callable
from uuid import uuid4

from audit_execution import validate_audit_result
from audit_runtime import AuditRuntime, digest
from audit_metrics import gateway_observations
from env_config import load_env


def _write_json(path: Path, value) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    return round(ordered[lower] + (ordered[min(lower + 1, len(ordered) - 1)] - ordered[lower]) * (position - lower), 3)


def _summary(records: list[dict], total: int, *, run_id: str, reused_ids: set[str], started: float,
             max_inflight: int, peak_inflight: int) -> dict:
    successful = [r for r in records if r["status"] == "success" and validate_audit_result(r.get("audit_result") or {})]
    fresh = [r for r in records if str(r["ticketId"]) not in reused_ids]
    fresh_success = [r for r in successful if str(r["ticketId"]) not in reused_ids]
    elapsed = time.perf_counter() - started
    scores = [int(r["audit_result"]["最终汇总"]["总分"].split("/")[0]) for r in successful]
    times = [r["elapsed_seconds"] for r in fresh]
    calls = [c for r in fresh for b in (r.get("audit_result", {}).get("分支执行") or {}).values() for c in b.get("model_calls", [])]
    usage = [c["usage"] for c in calls if c.get("usage") is not None]
    return {
        "run_id": run_id, "total": total, "completed": len(successful),
        "errors": len(records) - len(successful), "remaining": total - len(records),
        "incomplete": sum(r["status"] == "incomplete" for r in records),
        "failed": sum(r["status"] in ("failed", "error") for r in records),
        "invalid_results": sum(r["status"] == "invalid" for r in records),
        "redline_count": sum(r["audit_result"]["主控Agent"]["总体结果"]["是否触犯"] == "是" for r in successful),
        "average_score": round(statistics.mean(scores), 2) if scores else None,
        "median_score": statistics.median(scores) if scores else None,
        "min_score": min(scores) if scores else None, "max_score": max(scores) if scores else None,
        "average_elapsed_seconds": round(statistics.mean(r["elapsed_seconds"] for r in fresh_success), 3) if fresh_success else None,
        "performance": {
            "reused": len(reused_ids), "executed": len(fresh), "newly_completed": len(fresh_success),
            "batch_elapsed_seconds": round(elapsed, 3),
            "completed_per_second": round(len(fresh_success) / elapsed, 4) if elapsed else 0,
            "p50_seconds": percentile(times, 0.5), "p95_seconds": percentile(times, 0.95),
            "max_inflight_tickets": max_inflight, "peak_inflight_tickets": peak_inflight,
            "model_request_count": len(calls),
            "http_error_count": sum(c.get("status_code", 0) >= 400 for c in calls),
            "client_http_rate_limit_count": sum(c.get("status_code") == 429 for c in calls),
            "usage_known_requests": len(usage),
            "total_tokens": sum(u.get("total_tokens", 0) for u in usage) if usage else None,
            "upstream_attempt_count": None,
        },
        "tickets": [{
            "ticketId": r["ticketId"], "status": r["status"],
            "reused": str(r["ticketId"]) in reused_ids,
            "score": int(r["audit_result"]["最终汇总"]["总分"].split("/")[0]) if r in successful else None,
            "elapsed_seconds": r["elapsed_seconds"], "file": f"ticket_{r['ticketId']}.json",
        } for r in records],
    }


def run_batch(tickets: list[dict], output_dir: Path, *, audit_fn: Callable | None = None,
              max_inflight: int | None = None, runtime: AuditRuntime | None = None,
              configuration_fingerprint: str | None = None) -> dict:
    """Keep at most max_inflight submitted tickets, and write from one collector."""
    load_env(keys={"AUDIT_MAX_INFLIGHT_TICKETS", "AUDIT_GATEWAY_LOG"})
    maximum = max_inflight if max_inflight is not None else int(os.getenv("AUDIT_MAX_INFLIGHT_TICKETS", "2"))
    if maximum < 1:
        raise ValueError("工单并发必须大于 0")
    if runtime is not None and audit_fn is not None:
        raise ValueError("runtime 与 audit_fn 不能同时指定")
    ids = [str(ticket.get("ticketId", "")) for ticket in tickets]
    if any(not key.isdecimal() or not key.isascii() for key in ids) or len(ids) != len(set(ids)):
        raise ValueError("每条工单需要唯一的数字 ticketId")
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    started, run_id = time.perf_counter(), uuid4().hex
    records, reused_ids = {}, set()
    peak = 0

    with ExitStack() as resources:
        if audit_fn is None:
            runtime = runtime or resources.enter_context(AuditRuntime())
            invoke = lambda ticket: runtime.audit_ticket(ticket, run_id=run_id)
            fingerprint, cacheable = runtime.fingerprint, runtime.cacheable
            _write_json(output_dir / "run_manifest.json", {"run_id": run_id, "configuration": runtime.manifest})
        else:
            invoke = audit_fn
            try:
                source = inspect.getsource(audit_fn)
            except (OSError, TypeError):
                source = f"{audit_fn.__module__}.{audit_fn.__qualname__}"
            config = configuration_fingerprint or digest(source)
            fingerprint, cacheable = lambda ticket: digest({"input": ticket, "configuration": config}), True

        def execute(ticket: dict, signature: str) -> dict:
            start = time.perf_counter()
            record = {"ticketId": ticket["ticketId"], "run_id": run_id,
                      "tag": ticket.get("tag"), "parentTag": ticket.get("parentTag"), "fingerprint": signature}
            try:
                result = invoke(ticket)
                status = result.get("execution_status", "completed")
                record.update(status="success" if validate_audit_result(result) else ("invalid" if status == "completed" else status), audit_result=result)
            except Exception as exc:
                record.update(status="failed", error={"type": type(exc).__name__})
            record["elapsed_seconds"] = round(time.perf_counter() - start, 3)
            return record

        def summary():
            return _summary([records[key] for key in ids if key in records], len(tickets), run_id=run_id,
                            reused_ids=reused_ids, started=started, max_inflight=maximum, peak_inflight=peak)

        def work_items():
            for ticket, key in zip(tickets, ids):
                signature = fingerprint(ticket)
                path = output_dir / f"ticket_{key}.json"
                if path.is_file() and cacheable:
                    try:
                        old = json.loads(path.read_text(encoding="utf-8"))
                    except (ValueError, OSError):
                        old = {}
                    if old.get("fingerprint") == signature and old.get("status") == "success" and validate_audit_result(old.get("audit_result") or {}):
                        records[key] = old
                        reused_ids.add(key)
                        continue
                yield ticket, signature

        items = iter(work_items())
        with ThreadPoolExecutor(max_workers=maximum) as pool:
            pending = {}

            def submit_one() -> bool:
                nonlocal peak
                item = next(items, None)
                if item is None:
                    return False
                ticket, signature = item
                pending[pool.submit(execute, ticket, signature)] = str(ticket["ticketId"])
                peak = max(peak, len(pending))
                return True

            for _ in range(maximum):
                if not submit_one():
                    break
            while pending:
                finished, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in finished:
                    key = pending.pop(future)
                    record = future.result()
                    records[key] = record
                    target = output_dir / f"ticket_{key}.json"
                    if target.is_file():
                        old_bytes = target.read_bytes()
                        archive = output_dir / "history" / f"ticket_{key}_{hashlib.sha256(old_bytes).hexdigest()[:16]}.json"
                        archive.parent.mkdir(exist_ok=True)
                        archive.write_bytes(old_bytes)
                    _write_json(target, record)
                    print(f"[{len(records)}/{len(tickets)}] ticket {key}: {record['status']} ({record['elapsed_seconds']}s)", flush=True)
                    _write_json(output_dir / "summary.json", summary())
                    submit_one()
        result = summary()
        result["performance"].update(gateway_observations(run_id))
        _write_json(output_dir / "summary.json", result)
        return result
