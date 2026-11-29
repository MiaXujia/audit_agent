"""Functional smoke check through a real LiteLLM proxy, with an offline upstream.

Run from the project root: python scripts/smoke_gateway.py
Use --live to check the already running upstream gateway instead (paid API calls).
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from threading import Thread
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx


class SmokeUpstream(BaseHTTPRequestHandler):
    """Normal responses only; fault injection belongs to stage B."""

    requests_seen: list[dict] = []

    def log_message(self, format, *args):
        pass

    def reflection_output(self, prompt):
        return {"反思结论": "通过"}

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.requests_seen.append({
            "keys": list(body),
            "response_format": body.get('response_format'),
            "audit_headers": [k for k in self.headers if k.lower().startswith("x-audit-")],
        })
        messages = body["messages"]
        prompt = str(messages[0].get("content", ""))
        message = {"role": "assistant", "content": "GATEWAY_OK"}
        finish = "stop"
        if body.get("tools") and any(t["function"]["name"] == "smoke_add" for t in body["tools"]):
            if any(m["role"] == "tool" for m in messages):
                message["content"] = "42"
            else:
                message = {
                    "role": "assistant", "content": None,
                    "tool_calls": [{"id": "call_smoke_add", "type": "function", "function": {
                        "name": "smoke_add", "arguments": '{"a": 20, "b": 22}',
                    }}],
                }
                finish = "tool_calls"
        elif "反思结论" in prompt:
            message["content"] = json.dumps(self.reflection_output(prompt), ensure_ascii=False)
        elif "严重错误红线" in prompt:
            message["content"] = json.dumps({"总体结果": {"是否触犯": "否", "结论": "正常对话"}}, ensure_ascii=False)
        elif "`专业服务`" in prompt:
            message["content"] = json.dumps(dimension_fixture('professional'), ensure_ascii=False)
        elif "`沟通规范`" in prompt:
            message["content"] = json.dumps(dimension_fixture('communication'), ensure_ascii=False)
        elif '"服务流程"' in prompt or "`服务流程`" in prompt:
            message["content"] = json.dumps(dimension_fixture('service'), ensure_ascii=False)
        payload = {
            "id": "chatcmpl-" + uuid4().hex,
            "object": "chat.completion", "created": int(time.time()), "model": body["model"],
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        }
        encoded = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


def dimension_fixture(name):
    items={
        'service':{'热情迎接':5,'完整回复':10,'礼貌送客':5},
        'professional':{'分析问题并解答':30,'服务意识':10},
        'communication':{'规范用语':25,'接入时效':5,'沟通回复时效':5,'转接规范':5},
    }[name]
    return {**{key:{'得分':f'{score}/{score}','结论':'开发样例'} for key,score in items.items()},
            '总体结果':{'得分':f'{sum(items.values())}/{sum(items.values())}'}}


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def offline_gateway(output: Path, *, handler=SmokeUpstream, router_settings=None, model_params=None, general_settings=None):
    import yaml

    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    port = free_port()
    config = {
        "model_list": [{"model_name": "audit-qwen", "litellm_params": {
            "model": "openai/audit-smoke",
            "api_base": f"http://127.0.0.1:{server.server_port}/v1",
            "api_key": "smoke-upstream-key",
        }}],
        "router_settings": {"num_retries": 0, "timeout": 30},
        "litellm_settings": {"callbacks": "gateway.logging_callbacks.audit_logger", "turn_off_message_logging": True},
        "general_settings": {"master_key": "os.environ/AUDIT_LLM_API_KEY"},
    }
    config_path = output / "gateway-smoke.yaml"
    config["model_list"][0]["litellm_params"].update(model_params or {})
    config["model_list"][0]["model_info"] = {"id": "audit-smoke-primary"}
    config["router_settings"].update(router_settings or {})
    config["general_settings"].update(general_settings or {})
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    previous_env = {key: os.environ.get(key) for key in (
        "AUDIT_LLM_BASE_URL", "AUDIT_LLM_API_KEY", "AUDIT_LLM_MODEL", "AUDIT_GATEWAY_LOG", "NO_PROXY", "PYTHONUTF8",
    )}
    os.environ.update({
        "AUDIT_LLM_BASE_URL": f"http://127.0.0.1:{port}/v1",
        "AUDIT_LLM_API_KEY": "sk-smoke-local-gateway",
        "AUDIT_LLM_MODEL": "audit-qwen",
        "AUDIT_GATEWAY_LOG": str(output / "gateway-requests.jsonl"),
        "NO_PROXY": "127.0.0.1,localhost",
        "PYTHONUTF8": "1",
    })
    executable = ROOT / "gateway/.venv/Scripts/python.exe"
    if not executable.is_file():
        raise RuntimeError("请先按 README 安装 gateway/.venv 网关环境")
    process = None
    try:
        with (output / "gateway-console.log").open("w", encoding="utf-8") as log:
            process = subprocess.Popen(
                [str(executable), "-m", "gateway.start", "--config", str(config_path), "--port", str(port)],
                cwd=ROOT, env=os.environ.copy(), stdout=log, stderr=subprocess.STDOUT,
            )
            with httpx.Client(trust_env=False, timeout=1) as client:
                for _ in range(180):
                    if process.poll() is not None:
                        raise RuntimeError(f"网关启动失败，查看 {output / 'gateway-console.log'}")
                    try:
                        if client.get(f"http://127.0.0.1:{port}/health/liveliness").status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    time.sleep(0.5)
                else:
                    raise RuntimeError("网关启动超时")
            yield
    finally:
        if process is not None:
            process.terminate()
            process.wait(timeout=15)
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)
        for key, value in previous_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def check_functions(output: Path, live: bool) -> None:
    from langchain.agents import create_agent
    from langchain_openai import ChatOpenAI
    from audit_agent import audit_ticket
    from audit_llm import gateway_http_client, get_llm_settings, model_call_context
    from batch_audit import validate_audit_result

    settings = get_llm_settings()
    model = ChatOpenAI(
        model=settings.model, api_key=settings.api_key, base_url=settings.base_url,
        timeout=settings.timeout_seconds, max_retries=0, temperature=0,
        http_client=gateway_http_client(),
    )
    run_id = "stage-a-" + uuid4().hex
    with model_call_context(run_id, "smoke", "plain"):
        reply = model.invoke("Reply with exactly GATEWAY_OK, no other text.")
    assert "GATEWAY_OK" in str(reply.content), reply.content
    assert reply.usage_metadata, "模型响应缺少 token 用量"

    executed = []

    def smoke_add(a: int, b: int) -> str:
        """Add two integers and return the sum."""
        executed.append((a, b))
        return str(a + b)

    agent = create_agent(model, [smoke_add])
    with model_call_context(run_id, "smoke", "tool"):
        tool_reply = agent.invoke({"messages": [{"role": "user", "content":
            "You must call smoke_add to add 20 and 22. After using the tool, reply with only the sum."}]})
    assert executed == [(20, 22)], executed
    assert "42" in str(tool_reply["messages"][-1].content)

    ticket = {
        "ticketId": 900000001,
        "messages": "end-user: 您好，订单配送时间在哪里查看？\nagent: 您好，您可以进入订单详情页查看预计送达时间。\nend-user: 看到了，谢谢，问题解决了。\nagent: 不客气，感谢您的咨询，祝您用餐愉快。",
        "tag": "配送-时效咨询", "parentTag": "配送服务",
    }
    result = audit_ticket(ticket, run_id=run_id)
    assert validate_audit_result(result), "完整审核流程未产生有效结果"
    assert result["工具追踪"]["反思"]["解析结果"], "反思节点未完成"
    (output / "audit-result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    log_path = Path(os.getenv("AUDIT_GATEWAY_LOG", str(ROOT / "gateway/logs/requests.jsonl")))
    events = []
    expected = {"plain", "tool", "critical", "service", "professional", "communication", "reflection"}
    for _ in range(100):
        if log_path.exists():
            events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            events = [event for event in events if event.get("run_id") == run_id]
        successful = [event for event in events if event["event"] == "succeeded"]
        if expected <= {event.get("branch") for event in successful}:
            break
        time.sleep(0.1)
    assert expected <= {event.get("branch") for event in successful}, "网关日志未完整关联到所有分支"
    assert all(event.get("logical_request_id") and event.get("ticket_id") for event in successful)
    if not live:
        assert all(not item["audit_headers"] for item in SmokeUpstream.requests_seen), "关联头不应被透传至上游"
    report = {
        "mode": "live-upstream" if live else "real-litellm-with-mock-upstream",
        "run_id": run_id, "plain_reply": "passed", "tool_call": "passed",
        "full_audit_with_reflection": "passed", "gateway_correlation": "passed",
        "successful_model_calls": len(successful), "branches": sorted(expected),
        "usage_returned": True, "audit_score": result["最终汇总"]["总分"],
        "used_test_data_json": False,
    }
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=True, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Use the running real upstream gateway (paid API calls)")
    args = parser.parse_args()
    output = ROOT / "results/stage_a" / ("live-" if args.live else "smoke-") / uuid4().hex
    output.mkdir(parents=True)
    if args.live:
        check_functions(output, live=True)
    else:
        with offline_gateway(output):
            check_functions(output, live=False)
    print(f"Report: {output / 'report.json'}")


if __name__ == "__main__":
    main()
