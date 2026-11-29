"""Branch execution records and deterministic audit result validation."""

from __future__ import annotations

import re
import time
from typing import Any, Callable

from audit_llm import model_call_context
from knowledge_client import knowledge_call_log


DIMENSIONS = {"service": ("服务流程Agent", 20), "professional": ("专业服务Agent", 40), "communication": ("沟通规范Agent", 40)}
BRANCHES = ("critical", *DIMENSIONS, "reflection")
RESULT_VERSION = 3
SCORE_ITEMS = {
    "service": {"热情迎接":5,"完整回复":10,"礼貌送客":5},
    "professional": {"分析问题并解答":30,"服务意识":10},
    "communication": {"规范用语":25,"接入时效":5,"沟通回复时效":5,"转接规范":5},
}


class InvalidAuditOutput(ValueError):
    pass


def dimension_score(result: dict, maximum: int) -> int | None:
    overall = result.get("总体结果")
    if not isinstance(overall, dict):
        return None
    match = re.fullmatch(r"(\d+)/(\d+)", str(overall.get("得分")))
    if not match or int(match[2]) != maximum or not 0 <= int(match[1]) <= maximum:
        return None
    return int(match[1])


def valid_branch(branch: str, result: dict) -> bool:
    if not isinstance(result, dict):
        return False
    if branch == "critical":
        return isinstance(result.get("总体结果"), dict) and result["总体结果"].get("是否触犯") in ("是", "否")
    if branch == "reflection":
        if result.get("反思结论") == "通过":
            return True
        if result.get("反思结论") != "需修订":
            return False
        revisions = result.get("修订后的子Agent结果")
        if not isinstance(revisions, dict):
            return False
        replacements = [(name,revisions[label]) for name,(label,_) in DIMENSIONS.items() if revisions.get(label) is not None]
        return bool(replacements) and all(valid_branch(name,value) for name,value in replacements)
    total = dimension_score(result, DIMENSIONS[branch][1])
    scores=[]
    for label,maximum in SCORE_ITEMS[branch].items():
        item=result.get(label)
        value=dimension_score({"总体结果":item},maximum) if isinstance(item,dict) else None
        if value is None or (branch=='service' and value not in (0,maximum)):
            return False
        if branch=='communication' and (value%5!=0):
            return False
        scores.append(value)
    return total is not None and sum(scores)==total


def skipped(reason: str) -> dict:
    return {"status": "skipped", "result": None, "elapsed_seconds": 0, "error": None, "reason": reason, "model_calls": []}


def execute_branch(state: dict, name: str, invoke: Callable[[], tuple]) -> dict:
    started = time.perf_counter()
    raw, parsed, trace = "", {}, []
    error = None
    with model_call_context(state["run_id"], state.get("ticket_id"), name) as calls, knowledge_call_log() as knowledge_calls:
        try:
            raw, parsed, trace = invoke()
            if not valid_branch(name, parsed):
                raise InvalidAuditOutput(f"{name} 输出缺少有效审核结果")
            status = "succeeded"
        except Exception as exc:
            status = "failed"
            error = {"type": type(exc).__name__, "status_code": getattr(exc, "status_code", None)}
            if isinstance(exc, InvalidAuditOutput):
                error["message"] = str(exc)
    return {
        "status": status, "result": parsed if status == "succeeded" else None,
        "raw": raw, "tool_calls": trace, "elapsed_seconds": round(time.perf_counter() - started, 3),
        "error": error, "model_calls": calls, "knowledge_calls": knowledge_calls,
    }


def validate_audit_result(result: dict[str, Any]) -> bool:
    if "error" in result or result.get("execution_status", "completed") != "completed":
        return False
    crit = result.get("主控Agent") or {}
    if not valid_branch("critical", crit):
        return False
    decision = crit["总体结果"]["是否触犯"]
    total = (result.get("最终汇总") or {}).get("总分")
    if decision == "是":
        return total == "0/100" and not result.get("子Agent结果")
    parts = result.get("子Agent结果") or {}
    if any(not valid_branch(name,parts.get(label)) for name,(label,_) in DIMENSIONS.items()):
        return False
    scores = [dimension_score(parts.get(label) or {}, maximum) for label, maximum in DIMENSIONS.values()]
    return None not in scores and total == f"{sum(scores)}/100"


def merge_execution(state: dict, meta: dict, trace: dict, reflected: tuple) -> dict:
    records = dict(state.get("branch_results") or {})
    critical = records.get("critical", skipped("未执行"))
    crit = state.get("critical_parsed") or {}
    decision = (crit.get("总体结果") or {}).get("是否触犯")
    status, conclusion, total = "completed", "审核完成", None
    parts = {label: state.get(f"{name}_parsed") for name, (label, _) in DIMENSIONS.items() if records.get(name, {}).get("status") == "succeeded"}
    if critical["status"] != "succeeded":
        status = "invalid" if (critical.get("error") or {}).get("type") == "InvalidAuditOutput" else "failed"
        conclusion = "红线审核未完成，未执行后续审核"
    elif decision == "是":
        total, parts, conclusion = "0/100", {}, "命中红线，后续维度跳过"
    else:
        failed = [r for r in records.values() if r["status"] == "failed"]
        if failed:
            status = "invalid" if all((r.get("error") or {}).get("type") == "InvalidAuditOutput" for r in failed) else "incomplete"
            conclusion = "部分审核或反思未完成，已保留成功分支"
        elif len(parts) != 3:
            status, conclusion = "incomplete", "审核维度缺失，未生成总分"
        else:
            svc, prof, comm, revised = reflected
            candidates = dict(zip((label for label, _ in DIMENSIONS.values()), (svc, prof, comm)))
            scores = [dimension_score(candidates[label], maximum) for label, maximum in DIMENSIONS.values()]
            if None in scores:
                status, conclusion = "invalid", "反思修订结果无效，保留原维度结果"
            else:
                parts, total = candidates, f"{sum(scores)}/100"
                meta["反思修订应用"] = revised
    for name in BRANCHES:
        records.setdefault(name, skipped("红线未通过或前置步骤失败"))
    calls = [call for record in records.values() for call in record.get("model_calls", [])]
    known_usage = [call["usage"] for call in calls if call.get("usage") is not None]
    metrics = {
        "model_request_count": len(calls),
        "http_error_count": sum(call.get("status_code", 0) >= 400 for call in calls),
        "client_http_rate_limit_count": sum(call.get("status_code") == 429 for call in calls),
        "usage_known_requests": len(known_usage),
        "total_tokens": sum(u.get("total_tokens", 0) for u in known_usage) if known_usage else None,
        "upstream_attempt_count": None,
    }
    return {
        "execution_status": status, "result_version": RESULT_VERSION,
        "主控Agent": crit, "主控通过": critical["status"] == "succeeded" and decision == "否",
        "子Agent结果": parts, "最终汇总": {"总分": total, "结论": conclusion},
        "分支执行": records, "运行指标": metrics, "元数据": meta, "工具追踪": trace,
    }
