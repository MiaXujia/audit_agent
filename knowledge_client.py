"""One MCP session owned by one async task, bridged to synchronous audit threads."""

from __future__ import annotations

import asyncio
import hashlib
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
import os
from pathlib import Path
import sys
from threading import Thread
import time
from uuid import uuid4

from env_config import load_env
from knowledge_resolver import KnowledgeSnapshot, knowledge_registry_path_default


ROOT = Path(__file__).resolve().parent
TOOL_NAME = "audit_knowledge_lookup"
_knowledge_events: ContextVar[list[dict] | None] = ContextVar("audit_knowledge_events", default=None)


@contextmanager
def knowledge_call_log():
    events = []
    token = _knowledge_events.set(events)
    try:
        yield events
    finally:
        _knowledge_events.reset(token)


class KnowledgeUnavailable(RuntimeError):
    """A transport/session failure eligible for explicitly configured local fallback."""

    def __init__(self, message: str, *, reason: str = "transport_failed"):
        super().__init__(message)
        self.reason = reason


class KnowledgeToolError(RuntimeError):
    """The server rejected a tool call; never silently turn this into fallback."""


class KnowledgeProtocolError(RuntimeError):
    """Tool discovery or result contract does not match the audit knowledge service."""


class KnowledgeVersionMismatch(KnowledgeProtocolError):
    pass


def classify_failure(exc: Exception) -> Exception:
    """Only recognized process/connection/timeouts qualify for local fallback."""
    from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
    from mcp.shared.exceptions import MCPError
    from mcp_types import CONNECTION_CLOSED, REQUEST_TIMEOUT

    if isinstance(exc, (KnowledgeUnavailable, KnowledgeToolError, KnowledgeProtocolError)):
        return exc
    if isinstance(exc, ExceptionGroup):
        errors = [classify_failure(child) for child in exc.exceptions]
        return next((error for error in errors if not isinstance(error, KnowledgeUnavailable)), errors[0])
    if isinstance(exc, MCPError):
        if exc.code in (CONNECTION_CLOSED, REQUEST_TIMEOUT):
            return KnowledgeUnavailable("MCP 连接关闭或请求超时", reason="lookup_timeout" if exc.code == REQUEST_TIMEOUT else "connection_closed")
        return KnowledgeToolError(f"MCP 请求被拒绝，code={exc.code}")
    if isinstance(exc, (TimeoutError, OSError, BrokenResourceError, ClosedResourceError, EndOfStream)):
        return KnowledgeUnavailable("MCP 传输失败或超时", reason="lookup_timeout" if isinstance(exc, TimeoutError) else "transport_failed")
    return KnowledgeProtocolError(f"MCP 协议或结果校验失败：{type(exc).__name__}")


def decode_tool_result(result) -> dict:
    if result.is_error:
        raise KnowledgeToolError("MCP 知识工具执行失败")
    payload = result.structured_content
    if not isinstance(payload, dict):
        raise KnowledgeProtocolError("MCP 工具缺少结构化结果")
    required = ("matched", "rule_text", "source", "rule_version", "match_level", "server_pid")
    if any(key not in payload for key in required) or not isinstance(payload["rule_text"], str):
        raise KnowledgeProtocolError("MCP 知识结果不符合约定")
    return payload


class KnowledgeClient:
    def __init__(self, registry_path: str | Path, *, server_path: str | Path | None = None,
                 python: str | None = None, timeout: float = 8):
        self.registry_path = str(Path(registry_path).resolve())
        self.server_path = str(Path(server_path or ROOT / "mcp_knowledge_server.py").resolve())
        self.python = python or sys.executable
        self.timeout = timeout
        if timeout <= 0:
            raise ValueError("MCP 查询超时必须大于 0")
        self.ready: Future = Future()
        self.loop = None
        self.stop = None
        self.client = None
        self.failure = None
        self.closed = False
        self.thread = Thread(target=self._thread_main, name="audit-mcp-" + uuid4().hex[:8], daemon=True)
        self.thread.start()
        try:
            self.info = self.ready.result(timeout=timeout + 8)
        except Exception as exc:
            self.close()
            raise classify_failure(exc) from exc

    def _thread_main(self):
        try:
            asyncio.run(self._serve())
        except Exception as exc:
            self.failure = classify_failure(exc)
            if not self.ready.done():
                self.ready.set_exception(self.failure)

    async def _serve(self):
        from mcp import Client, StdioServerParameters

        self.loop = asyncio.get_running_loop()
        self.stop = asyncio.Event()
        params = StdioServerParameters(
            command=self.python, args=[self.server_path, "--registry", self.registry_path],
            cwd=str(ROOT), env={"PYTHONUTF8": "1"},
        )
        # Keep __aenter__/__aexit__ in the SAME task; SDK uses AnyIO task groups.
        async with Client(params, read_timeout_seconds=self.timeout, cache=None) as client:
            self.client = client
            try:
                listing = await client.list_tools()
                tool = next((tool for tool in listing.tools if tool.name == TOOL_NAME), None)
                if tool is None or not {"tag", "parent_tag"} <= set(tool.input_schema.get("properties", {})):
                    raise KnowledgeProtocolError("MCP 服务缺少约定的知识工具或参数")
                info = decode_tool_result(await client.call_tool(TOOL_NAME, {"tag": "", "parent_tag": ""}))
                info["protocol_version"] = client.session.protocol_version
                self.ready.set_result(info)
            except Exception as exc:
                self.ready.set_exception(classify_failure(exc))
            await self.stop.wait()

    async def _lookup(self, tag: str, parent_tag: str):
        from mcp.shared.exceptions import MCPError
        try:
            result = await self.client.call_tool(TOOL_NAME, {"tag": tag, "parent_tag": parent_tag})
        except MCPError as exc:
            if exc.code in (-32600, -32601, -32602):
                raise KnowledgeToolError(f"MCP 工具请求被拒绝，code={exc.code}") from exc
            raise
        return decode_tool_result(result)

    def lookup(self, tag: str, parent_tag: str = "") -> dict:
        if self.failure is not None and not isinstance(self.failure, KnowledgeUnavailable):
            raise self.failure
        if self.closed or self.failure is not None or not self.thread.is_alive():
            raise KnowledgeUnavailable("MCP 知识会话不可用；本批次不自动重启", reason="session_unavailable")
        pending = asyncio.run_coroutine_threadsafe(self._lookup(tag, parent_tag), self.loop)
        try:
            return pending.result(timeout=self.timeout + 1)
        except (KnowledgeToolError, KnowledgeProtocolError):
            raise
        except Exception as exc:
            failure = classify_failure(exc)
            if isinstance(failure, KnowledgeUnavailable):
                pending.cancel()
                self.failure = failure
            raise failure from exc

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.loop is not None and self.loop.is_running() and self.stop is not None:
            self.loop.call_soon_threadsafe(self.stop.set)
        self.thread.join(timeout=self.timeout + 10)
        if self.thread.is_alive():
            raise RuntimeError("MCP 会话线程未能按时关闭")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class KnowledgeProvider:
    """Batch snapshot plus one optional MCP client; calls report their actual source."""

    def __init__(self, registry_path: str | None = None):
        load_env(keys={"AUDIT_KNOWLEDGE_MODE", "AUDIT_KNOWLEDGE_TIMEOUT_SECONDS",
                       "AUDIT_KNOWLEDGE_MCP_SERVER", "AUDIT_KNOWLEDGE_MCP_PYTHON"})
        self.mode = os.getenv("AUDIT_KNOWLEDGE_MODE", "strict")
        if self.mode not in ("strict", "fallback", "local"):
            raise ValueError("AUDIT_KNOWLEDGE_MODE 必须是 strict、fallback 或 local")
        self.snapshot = KnowledgeSnapshot.load(knowledge_registry_path_default(registry_path))
        self.client = None
        self.startup_error = None
        self.meta = {"mode": "mcp_stdio" if self.mode != "local" else "local", "policy": self.mode,
                     "rule_version": self.snapshot.version, "registry_path": self.snapshot.path}
        if self.mode != "local":
            server_path = Path(os.getenv("AUDIT_KNOWLEDGE_MCP_SERVER") or ROOT / "mcp_knowledge_server.py").resolve()
            self.meta.update(server_script=str(server_path),
                             server_script_hash=hashlib.sha256(server_path.read_bytes()).hexdigest() if server_path.is_file() else None,
                             server_python=os.getenv("AUDIT_KNOWLEDGE_MCP_PYTHON") or sys.executable,
                             timeout_seconds=float(os.getenv("AUDIT_KNOWLEDGE_TIMEOUT_SECONDS", "8")))
            try:
                self.client = KnowledgeClient(
                    self.snapshot.path, server_path=server_path,
                    python=os.getenv("AUDIT_KNOWLEDGE_MCP_PYTHON"),
                    timeout=float(os.getenv("AUDIT_KNOWLEDGE_TIMEOUT_SECONDS", "8")),
                )
                if self.client.info["rule_version"] != self.snapshot.version:
                    self.client.close()
                    raise KnowledgeVersionMismatch("MCP 规则快照与本批次本地快照不一致")
                self.meta.update(server_pid=self.client.info["server_pid"], protocol_version=self.client.info["protocol_version"])
            except KnowledgeUnavailable as exc:
                self.startup_error = exc
                self.meta["startup_error"] = type(exc).__name__

    def lookup(self, tag: str, parent_tag: str = "") -> dict:
        start = time.perf_counter()
        event = {"tag": tag, "parent_tag": parent_tag}
        try:
            result = self._lookup(tag, parent_tag)
            event.update({key: value for key, value in result.items() if key != "rule_text"})
            event["status"] = "succeeded"
            return result
        except Exception as exc:
            event.update(status="failed", source="mcp_stdio" if self.mode != "local" else "local", error=type(exc).__name__, rule_version=self.snapshot.version)
            if isinstance(exc, KnowledgeUnavailable):
                event["reason"] = exc.reason
            raise
        finally:
            event["elapsed_seconds"] = round(time.perf_counter() - start, 3)
            events = _knowledge_events.get()
            if events is not None:
                events.append(event)

    def _lookup(self, tag: str, parent_tag: str = "") -> dict:
        if self.mode == "local":
            return self.snapshot.lookup(tag, parent_tag, source="local")
        try:
            if self.startup_error is not None:
                raise self.startup_error
            result = self.client.lookup(tag, parent_tag)
            if result["rule_version"] != self.snapshot.version:
                raise KnowledgeVersionMismatch("同一批次的 MCP 规则版本发生变化")
            return result
        except KnowledgeUnavailable as exc:
            if self.mode != "fallback":
                raise
            return {**self.snapshot.lookup(tag, parent_tag, source="local_fallback"), "fallback_reason": exc.reason}

    def close(self):
        if self.client is not None:
            self.client.close()
