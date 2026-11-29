"""Functional checks for the real MCP stdio service and its audit integration."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from knowledge_client import KnowledgeClient, KnowledgeProvider, KnowledgeProtocolError, KnowledgeToolError, KnowledgeUnavailable
from scripts.smoke_gateway import SmokeUpstream, offline_gateway


@contextmanager
def settings(**values):
    previous = {key: os.environ.get(key) for key in values}
    for key, value in values.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = str(value)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def pid_alive(pid):
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def expect_closed(client):
    assert not client.thread.is_alive(), "MCP 会话线程仍存活"
    assert not pid_alive(client.info["server_pid"]), "MCP 服务进程未回收"


class KnowledgeToolUpstream(SmokeUpstream):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        body = json.loads(raw)
        if any(t["function"]["name"] == "audit_fetch_professional_knowledge" for t in body.get("tools", [])) and not any(m["role"] == "tool" for m in body["messages"]):
            response = {"id": "chatcmpl-" + uuid4().hex, "object": "chat.completion", "created": int(time.time()),
                        "model": body["model"], "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                            "role": "assistant", "content": None, "tool_calls": [{"id": "call_knowledge", "type": "function",
                            "function": {"name": "audit_fetch_professional_knowledge", "arguments": '{"tag":"WRONG","parent_tag":""}'}}]}}],
                        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}}
            encoded = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        else:
            for message in body["messages"]:
                if message["role"] == "tool" and message.get("tool_call_id") == "call_knowledge":
                    payload = json.loads(message["content"])
                    assert set(payload) == {"tag", "parent_tag", "补充规则正文"}, "知识工具只应向模型返回业务内容"
            self.rfile = io.BytesIO(raw)
            super().do_POST()


def ticket(number):
    return {"ticketId": number, "tag": "A", "parentTag": "P",
            "messages": "end-user: 请问如何查看订单？\nagent: 您好，请在订单详情查看。\nend-user: 解决了，谢谢。\nagent: 感谢咨询，祝您用餐愉快。"}


def main():
    from audit_runtime import AuditRuntime
    from batch_runner import run_batch

    output = ROOT / "results/stage_c" / uuid4().hex
    output.mkdir(parents=True)
    path = output / "rules.json"
    registry = {"tags": {"A": "规则A"}, "parent_tags": {"P": "父级规则"}}
    path.write_text(json.dumps(registry, ensure_ascii=False), encoding="utf-8")
    report = {"used_test_data_json": False, "used_paid_model": False}

    with settings(AUDIT_KNOWLEDGE_MODE="strict", AUDIT_KNOWLEDGE_TIMEOUT_SECONDS=8,
                  AUDIT_KNOWLEDGE_MCP_SERVER=None, AUDIT_KNOWLEDGE_MCP_PYTHON=None):
        first = KnowledgeProvider(str(path))
        client = first.client
        try:
            assert first.lookup("A", "P")["match_level"] == "tag"
            assert first.lookup("unknown", "P")["match_level"] == "parent_tag"
            assert first.lookup("unknown", "unknown")["matched"] is False
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda n: first.lookup("A", "P"), range(12)))
            assert all(r["server_pid"] == client.info["server_pid"] and r["rule_text"] == "规则A" for r in results)
            old_version = client.info["rule_version"]
            registry["tags"]["A"] = "规则B"
            registry["default"] = "默认规则"
            path.write_text(json.dumps(registry, ensure_ascii=False), encoding="utf-8")
            assert first.lookup("A", "P")["rule_text"] == "规则A"
            second = KnowledgeProvider(str(path))
            try:
                assert second.lookup("A", "P")["rule_text"] == "规则B"
                assert second.lookup("unknown", "unknown")["match_level"] == "default"
                assert second.snapshot.version != old_version
            finally:
                second.close()
            expect_closed(second.client)
        finally:
            first.close()
        expect_closed(client)
        report["lookup"] = {"tag_parent_default_none": "passed", "unicode": "passed",
                            "concurrent_queries": 12, "shared_process": True,
                            "batch_snapshot": "passed", "cleanup": "passed",
                            "protocol_version": client.info["protocol_version"]}

        independent = []
        for legacy in (False, True):
            args = [sys.executable, str(ROOT / "scripts/query_knowledge.py"), "--registry", str(path), "--tag", "A", "--parent-tag", "P"]
            if legacy:
                args.append("--legacy")
            result = subprocess.run(args, cwd=output, capture_output=True, text=True, encoding="utf-8", check=True, timeout=25)
            data = json.loads(result.stdout)
            assert data["result"]["rule_text"] == "规则B" and not data["is_error"]
            assert data["tools"][0]["input_schema"]["properties"]["tag"]["type"] == "string"
            assert not pid_alive(data["result"]["server_pid"])
            independent.append({"mode": "legacy" if legacy else "auto", "protocol_version": data["protocol_version"], "status": "passed"})
        report["independent_clients"] = independent

    for mode in ("strict", "fallback"):
        with settings(AUDIT_KNOWLEDGE_MODE=mode, AUDIT_KNOWLEDGE_MCP_SERVER=output / "missing_server.py"):
            provider = KnowledgeProvider(str(path))
            try:
                assert provider.startup_error is not None
                if mode == "strict":
                    try:
                        provider.lookup("A", "P")
                    except KnowledgeUnavailable:
                        pass
                    else:
                        raise AssertionError("严格模式发生了静默回退")
                else:
                    assert provider.lookup("A", "P")["source"] == "local_fallback"
            finally:
                provider.close()
        report[f"startup_{mode}"] = "passed"

    with settings(AUDIT_KNOWLEDGE_MODE="fallback", AUDIT_KNOWLEDGE_MCP_SERVER=None):
        provider = KnowledgeProvider(str(path))
        try:
            try:
                provider.lookup(123, "P")
            except KnowledgeToolError:
                pass
            else:
                raise AssertionError("非法参数不能被回退掩盖")
        finally:
            provider.close()
        expect_closed(provider.client)
        report["invalid_arguments_no_fallback"] = "passed"

    with settings(AUDIT_KNOWLEDGE_MODE="fallback", AUDIT_KNOWLEDGE_MCP_SERVER=None):
        from mcp.shared.exceptions import MCPError
        provider = KnowledgeProvider(str(path))
        original = provider.client._lookup
        try:
            for error in (RuntimeError("malformed structured output"), MCPError(-32603, "internal error")):
                async def broken_lookup(*args):
                    raise error
                provider.client._lookup = broken_lookup
                try:
                    provider.lookup("A", "P")
                except (KnowledgeProtocolError, KnowledgeToolError):
                    pass
                else:
                    raise AssertionError("协议或工具内部错误不能被本地回退掩盖")
                provider.client._lookup = original
                assert provider.lookup("A", "P")["source"] == "mcp_stdio", "单次协议错误不应禁用有效会话"
        finally:
            provider.client._lookup = original
            provider.close()
        expect_closed(provider.client)
        report["protocol_errors_no_fallback_or_session_poisoning"] = "passed"

    with settings(AUDIT_KNOWLEDGE_MODE="fallback", AUDIT_KNOWLEDGE_TIMEOUT_SECONDS=2,
                  AUDIT_KNOWLEDGE_MCP_SERVER=ROOT / "scripts/fixtures/slow_knowledge_server.py"):
        provider = KnowledgeProvider(str(path))
        try:
            assert provider.startup_error is None, "慢服务应先成功建立会话再测试查询超时"
            started = time.perf_counter()
            result = provider.lookup("A", "P")
            assert result["source"] == "local_fallback" and result["rule_version"] == provider.snapshot.version
            report["lookup_timeout"] = {"source": result["source"], "elapsed_seconds": round(time.perf_counter() - started, 3)}
        finally:
            provider.close()
        expect_closed(provider.client)

    corrupt = output / "corrupt.json"
    corrupt.write_text("{broken", encoding="utf-8")
    with settings(AUDIT_KNOWLEDGE_MODE="fallback"):
        try:
            KnowledgeProvider(str(corrupt))
        except json.JSONDecodeError:
            report["corrupt_registry_no_fallback"] = "passed"
        else:
            raise AssertionError("损坏规则不能当作未匹配或服务不可达")

    gateway_dir = output / "gateway"
    gateway_dir.mkdir()
    with settings(AUDIT_KNOWLEDGE_MODE="strict", AUDIT_KNOWLEDGE_MCP_SERVER=None, AUDIT_KNOWLEDGE_TIMEOUT_SECONDS=8):
        with offline_gateway(gateway_dir, handler=KnowledgeToolUpstream):
            with AuditRuntime(knowledge_registry_path=str(path)) as runtime:
                pid = runtime.knowledge.client.info["server_pid"]
                fingerprint = runtime.configuration_fingerprint
                rows = [ticket(960000001), ticket(960000002)]
                batch = run_batch(rows, output / "batch", runtime=runtime, max_inflight=2)
                assert batch["completed"] == 2
                for row in rows:
                    saved = json.loads((output / "batch" / f"ticket_{row['ticketId']}.json").read_text(encoding="utf-8"))
                    calls = saved["audit_result"]["分支执行"]["professional"]["knowledge_calls"]
                    assert len(calls) == 2 and all(c["source"] == "mcp_stdio" and c["server_pid"] == pid for c in calls)
                    assert all(c['tag']=='A' and c['parent_tag']=='P' and c['matched'] for c in calls)
                os.kill(pid, signal.SIGTERM)
                failed = runtime.audit_ticket(ticket(960000003))
                assert failed["execution_status"] == "incomplete" and failed["最终汇总"]["总分"] is None
                assert len(failed["子Agent结果"]) == 2
                assert failed["元数据"]["knowledge_source"]["actual_lookups"][0]["status"] == "failed"
                assert runtime.knowledge.client.info["server_pid"] == pid
            expect_closed(runtime.knowledge.client)
            with AuditRuntime(knowledge_registry_path=str(path)) as resumed:
                assert resumed.configuration_fingerprint == fingerprint, "新进程 PID 不应改变配置指纹"
                cached = run_batch(rows, output / "batch", runtime=resumed, max_inflight=2)
                assert cached["performance"]["reused"] == 2
            expect_closed(resumed.knowledge.client)
            with settings(AUDIT_KNOWLEDGE_MODE="fallback"):
                with AuditRuntime(knowledge_registry_path=str(path)) as fallback:
                    os.kill(fallback.knowledge.client.info["server_pid"], signal.SIGTERM)
                    result = fallback.audit_ticket(ticket(960000004))
                    assert result["execution_status"] == "completed"
                    calls = result["元数据"]["knowledge_source"]["actual_lookups"]
                    assert len(calls) == 2 and all(c["source"] == "local_fallback" and c.get("fallback_reason") for c in calls)
                expect_closed(fallback.knowledge.client)
            report["audit_integration"] = {"parallel_tickets": 2, "mcp_calls_per_professional": 2,
                                          "prefetch_and_agent_tool_shared_session": True,
                                          "strict_mid_batch_failure": "incomplete_with_partial_results",
                                          "fallback_mid_batch_failure": "completed_with_source_records",
                                          "resume_across_new_server_pid": "passed", "cleanup": "passed"}

    report["status"] = "passed"
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=True, indent=2))
    print(f"Report: {output / 'report.json'}")


if __name__ == "__main__":
    main()
