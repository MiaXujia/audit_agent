"""Run stage B functional scenarios through a real local LiteLLM gateway."""

from __future__ import annotations

from collections import Counter
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from threading import Lock
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx
from scripts.smoke_gateway import SmokeUpstream, offline_gateway


class ControlledUpstream(SmokeUpstream):
    lock = Lock()
    counts = Counter()
    observations = []
    active = 0
    peak = 0

    @classmethod
    def reset(cls):
        with cls.lock:
            cls.counts.clear()
            cls.observations.clear()
            cls.peak = cls.active

    def reflection_output(self, prompt):
        if "CASE=reflect_invalid " in prompt:
            return {"反思结论": "需修订"}
        return super().reflection_output(prompt)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        body = json.loads(raw)
        prompt = str(body["messages"][0].get("content", ""))
        match = re.search(r"CASE=([a-z_0-9]+)", prompt)
        case = match[1] if match else "normal"
        branch = "reflection" if "反思结论" in prompt else (
            "critical" if "严重错误红线" in prompt else (
            "professional" if "`专业服务`" in prompt else (
            "communication" if "`沟通规范`" in prompt else "service")))
        tool_return = any(message["role"] == "tool" for message in body["messages"])
        if case == "tool_timeout":
            branch = "tool_return" if tool_return else "tool_first"
        cls = type(self)
        with cls.lock:
            cls.counts[case, branch] += 1
            attempt = cls.counts[case, branch]
            cls.active += 1
            cls.peak = max(cls.peak, cls.active)
            cls.observations.append({"case": case, "branch": branch, "attempt": attempt,
                                     "rule": "RULE_A" if "RULE_A" in prompt else ("RULE_B" if "RULE_B" in prompt else None)})
        try:
            code = None
            if case == "auth" and branch == "professional":
                code = 401
            elif case == "prof_fail" and branch == "professional":
                code = 503
            elif case == "critical_fail" and branch == "critical":
                code = 503
            elif case == "reflect_fail" and branch == "reflection":
                code = 503
            elif case == "transient" and branch == "professional" and attempt == 1:
                code = 503
            elif case == "rate" and branch == "professional" and attempt == 1:
                code = 429
            if code is not None:
                payload = json.dumps({"error": {"message": "controlled upstream error", "type": "test_error", "code": code}}).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Retry-After", "0")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if case == "tool_timeout" and branch == "tool_return" and attempt == 1:
                time.sleep(3.5)
            else:
                time.sleep(0.08)
            self.rfile = io.BytesIO(raw)
            try:
                super().do_POST()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
        finally:
            with cls.lock:
                cls.active -= 1


def ticket(case: str, number: int) -> dict:
    return {"ticketId": number, "tag": "配送-时效", "parentTag": "配送服务",
            "messages": f"end-user: CASE={case} TICKET={number} 请问配送时间？\nagent: 您好，请到订单详情查看。\nend-user: 解决了，谢谢。\nagent: 感谢咨询，祝您用餐愉快。"}


ROUTER = {
    "num_retries": 2, "timeout": 2, "retry_after": 0.2, "disable_cooldowns": True,
    "optional_pre_call_checks": ["enforce_model_rate_limits"],
    "retry_policy": {"DefaultRetries": 0, "AuthenticationErrorRetries": 0,
                     "BadRequestErrorRetries": 0, "TimeoutErrorRetries": 2,
                     "RateLimitErrorRetries": 2, "InternalServerErrorRetries": 2,
                     "ServiceUnavailableErrorRetries": 2},
}


def main():
    from audit_runtime import AuditRuntime
    from batch_runner import run_batch
    from audit_execution import validate_audit_result
    from audit_llm import model_call_context
    from langchain.agents import create_agent

    output = ROOT / "results/stage_b" / uuid4().hex
    output.mkdir(parents=True)
    report = {"used_test_data_json": False, "faults": {}, "benchmarks": []}
    rules = output / "rules.json"
    rules.write_text(json.dumps({"配送服务": "RULE_A"}), encoding="utf-8")
    case_dir = output / "functional"
    case_dir.mkdir()
    with offline_gateway(case_dir, handler=ControlledUpstream, router_settings=ROUTER,
                         model_params={"max_parallel_requests": 4, "rpm": 1000, "tpm": 1000000, "max_retries": 0}):
        with AuditRuntime(knowledge_registry_path=str(rules)) as runtime:
            assert runtime.cacheable, "网关应返回可验证的生效配置摘要"
            for case, status in [("transient", "completed"), ("rate", "completed"), ("auth", "incomplete"),
                                 ("prof_fail", "incomplete"), ("critical_fail", "failed"), ("reflect_fail", "incomplete"),
                                 ("reflect_invalid", "invalid")]:
                ControlledUpstream.reset()
                result = runtime.audit_ticket(ticket(case, 910000001))
                assert result["execution_status"] == status, (case, result)
                if status != "completed":
                    assert result["最终汇总"]["总分"] is None
                if case != "critical_fail":
                    assert ControlledUpstream.counts[case, "service"] == 1
                    assert ControlledUpstream.counts[case, "communication"] == 1
                if case in ("prof_fail", "auth"):
                    assert result["分支执行"]["reflection"]["status"] == "skipped"
                    assert len(result["子Agent结果"]) == 2
                if case == "auth":
                    assert ControlledUpstream.counts[case, "professional"] == 1
                if case == "prof_fail":
                    assert ControlledUpstream.counts[case, "professional"] == 3
                if case == "critical_fail":
                    assert not any(ControlledUpstream.counts[case, name] for name in ("service", "professional", "communication", "reflection"))
                report["faults"][case] = {"status": status, "attempts": dict((branch, count) for (c, branch), count in ControlledUpstream.counts.items())}

            ControlledUpstream.reset()
            executed = []

            def smoke_add(a: int, b: int) -> str:
                """Add two integers."""
                executed.append((a, b))
                return str(a + b)

            # Reuse the same configured model used by the graph, without touching internals.
            from langchain_openai import ChatOpenAI
            model = ChatOpenAI(model=runtime.settings.model, api_key=runtime.settings.api_key,
                               base_url=runtime.settings.base_url, http_client=runtime.client,
                               max_retries=0, timeout=15, temperature=0)
            agent = create_agent(model, [smoke_add])
            with model_call_context("stage-b-tool", 910000002, "tool") as calls:
                result = agent.invoke({"messages": [{"role": "user", "content": "CASE=tool_timeout Use smoke_add for 20+22, then return only the sum."}]})
            assert executed == [(20, 22)] and "42" in str(result["messages"][-1].content)
            assert len(calls) == 2 and ControlledUpstream.counts["tool_timeout", "tool_return"] == 2
            report["faults"]["timeout_after_tool"] = {"tool_executions": len(executed), "logical_model_calls": len(calls), "upstream_calls": sum(ControlledUpstream.counts.values())}
            # Wait for the timed-out mock worker to finish, so it cannot pollute concurrency measurements.
            deadline = time.monotonic() + 5
            while ControlledUpstream.active and time.monotonic() < deadline:
                time.sleep(0.05)

            for workers in (1, 2, 4):
                ControlledUpstream.reset()
                batch = run_batch([ticket(f"bench_{n}", 920000000 + n) for n in range(1, 7)],
                                  output / f"bench-{workers}", runtime=runtime, max_inflight=workers)
                assert batch["performance"]["peak_inflight_tickets"] <= workers
                assert ControlledUpstream.peak <= 4
                if workers <= 2:
                    assert batch["completed"] == 6, batch
                report["benchmarks"].append({"workers": workers, "completed": batch["completed"],
                                             "errors": batch["errors"], "observed_upstream_parallel": ControlledUpstream.peak,
                                             **batch["performance"]})

            ControlledUpstream.reset()
            rows = [ticket(f"resume_{n}", 930000000 + n) for n in range(1, 4)]
            first = run_batch(rows, output / "resume", runtime=runtime, max_inflight=2)
            assert first["completed"] == 3
            unchanged = run_batch(rows, output / "resume", runtime=runtime, max_inflight=2)
            assert unchanged["performance"]["reused"] == 3 and unchanged["performance"]["model_request_count"] == 0
            rows[0] = ticket("resume_changed", rows[0]["ticketId"])
            changed = run_batch(rows, output / "resume", runtime=runtime, max_inflight=2)
            assert changed["performance"]["executed"] == 1 and changed["performance"]["reused"] == 2
            rules.write_text(json.dumps({"配送服务": "RULE_B"}), encoding="utf-8")
            ControlledUpstream.reset()
            old = runtime.audit_ticket(ticket("snapshot", 940000001))
            assert validate_audit_result(old)
            assert any(row["rule"] == "RULE_A" for row in ControlledUpstream.observations)
        with AuditRuntime(knowledge_registry_path=str(rules)) as new_runtime:
            changed_rules = run_batch(rows, output / "resume", runtime=new_runtime, max_inflight=2)
            assert changed_rules["performance"]["executed"] == 3
            assert list((output / "resume/history").glob("*.json"))
        report["resume"] = {"unchanged_reused": 3, "input_changed_executed": 1, "rules_changed_executed": 3,
                            "old_runtime_rules_snapshot": "preserved", "history": "preserved"}
        bench_input = output / "benchmark-input.json"
        bench_input.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        bench_root = output / "isolated-benchmarks"
        for invocation in range(2):
            with (output / f"benchmark-{invocation}.log").open("w", encoding="utf-8") as log:
                subprocess.run([sys.executable, str(ROOT / "scripts/benchmark_audit.py"), "--input", str(bench_input),
                                "--concurrency", "1", "1", "--output-dir", str(bench_root)],
                               cwd=ROOT, env=os.environ.copy(), stdout=log, stderr=subprocess.STDOUT, check=True, timeout=90)
        benchmark_reports = list(bench_root.glob("*/report.json"))
        assert len(benchmark_reports) == 2
        for path in benchmark_reports:
            trials = json.loads(path.read_text(encoding="utf-8"))
            assert len(trials) == 2 and all(t["reused"] == 0 and t["executed"] == 3 and t["model_request_count"] > 0 for t in trials)
        report["benchmark_isolation"] = {"invocations": 2, "trials_per_invocation": 2, "cached_trials": 0}

    report["limits"] = {}
    for label, params in [("rpm", {"rpm": 1, "tpm": 1000000}), ("tpm", {"rpm": 1000, "tpm": 1})]:
        folder = output / label
        folder.mkdir()
        with offline_gateway(folder, handler=ControlledUpstream,
                             router_settings={**ROUTER, "num_retries": 0, "retry_policy": {"DefaultRetries": 0}},
                             model_params={**params, "max_parallel_requests": 4, "max_retries": 0}):
            ControlledUpstream.reset()
            with httpx.Client(trust_env=False, timeout=15) as client:
                kwargs = {"headers": {"Authorization": "Bearer " + os.environ["AUDIT_LLM_API_KEY"]},
                          "json": {"model": "audit-qwen", "messages": [{"role": "user", "content": "GATEWAY_OK"}]}}
                statuses = [client.post(os.environ["AUDIT_LLM_BASE_URL"] + "/chat/completions", **kwargs).status_code for _ in range(3)]
            assert statuses[0] == 200 and 429 in statuses[1:], (label, statuses)
            assert sum(ControlledUpstream.counts.values()) == 1
            report["limits"][label] = {"http_statuses": statuses, "upstream_requests": 1}

    report["status"] = "passed"
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=True, indent=2))
    print(f"Report: {output / 'report.json'}")


if __name__ == "__main__":
    main()
