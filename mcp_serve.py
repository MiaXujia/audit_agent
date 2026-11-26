"""
本地 MCP 风格 HTTP 网关（学习/联调用）

与 learn.py 中的 `knowledge_search_via_mcp` 约定一致：
- POST 路径: /mcp/call
- 请求体 JSON: {"tool_name": "knowledge.search", "arguments": {"query": "..."}}
- 响应: JSON 字符串

用法（另开一个终端）:
    python audit_service/mcp_mock_gateway.py
    # 默认 http://127.0.0.1:8765/mcp/call

再运行:
    export MCP_GATEWAY_URL=http://127.0.0.1:8765/mcp/call
    python audit_service/learn.py --demo mcp
"""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict
from urllib.parse import urlparse

from env_config import load_env

load_env()

_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 8765

def _handle_knowledge_search(arguments: Dict[str, Any]) -> Dict[str, Any]:
    q = str(arguments.get("query") or "").lower()
    snippets = [
        {
            "title": "退换货政策",
            "text": (
                "签收后 7 日内可申请无理由退货（商品完好、附件齐全）；"
                "质量问题 15 日内可换货或退款。请通过订单页发起售后。"
            ),
        },
        {
            "title": "运费与时效",
            "text": "标准快递一般 3–5 个工作日送达，偏远地区可能延长。",
        },
    ]
    focused: list[Dict[str, str]] = []
    if any(k in q for k in ("退", "换", "refund", "return", "售后", "政策")):
        focused.append(snippets[0])
    if any(k in q for k in ("运", "物流", "shipping", "快递", "时效")):
        focused.append(snippets[1])
    matches = focused if focused else snippets
    return {
        "ok": True,
        "tool": "knowledge.search",
        "query": arguments.get("query"),
        "matches": matches,
    }

class _MCPGatewayHandler(BaseHTTPRequestHandler):
    server_version = "MCPMockGateway/0.1"

    def log_message(self, format: str, *args: Any) -> None:
        # 精简日志，便于学习时阅读
        print(f"[mcp-gateway] {self.address_string()} - {format % args}")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/mcp/call":
            self.send_error(404, "only /mcp/call is supported")
            return
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            self._write_json(400, {"ok": False, "error": "invalid JSON body"})
            return

        tool_name = payload.get("tool_name")
        arguments = payload.get("arguments") or {}
        if tool_name == "knowledge.search":
            body = _handle_knowledge_search(arguments if isinstance(arguments, dict) else {})
        else:
            body = {"ok": False, "error": f"unknown tool_name: {tool_name!r}"}

        self._write_json(200, body)

    def _write_json(self, status: int, obj: Dict[str, Any]) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

def main() -> None:
    host = os.getenv("MCP_MOCK_HOST", _DEFAULT_HOST)
    port = int(os.getenv("MCP_MOCK_PORT", str(_DEFAULT_PORT)))
    httpd = ThreadingHTTPServer((host, port), _MCPGatewayHandler)
    print(f"MCP mock gateway listening on http://{host}:{port}/mcp/call")
    print("Press Ctrl+C to stop.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        httpd.shutdown()

if __name__ == "__main__":
    main()
