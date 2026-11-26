"""An independent official-SDK client, separate from the application's sync bridge."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mcp import Client, StdioServerParameters
from knowledge_resolver import knowledge_registry_path_default


async def query(args):
    params = StdioServerParameters(command=sys.executable,
                                  args=[str(ROOT / "mcp_knowledge_server.py"), "--registry", str(Path(args.registry).resolve())],
                                  cwd=str(ROOT), env={"PYTHONUTF8": "1"})
    async with Client(params, mode="legacy" if args.legacy else "auto", cache=None, read_timeout_seconds=8) as client:
        tools = await client.list_tools()
        result = await client.call_tool("audit_knowledge_lookup", {"tag": args.tag, "parent_tag": args.parent_tag})
        return {"protocol_version": client.session.protocol_version,
                "tools": [{"name": tool.name, "input_schema": tool.input_schema} for tool in tools.tools],
                "is_error": result.is_error, "result": result.structured_content}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="用独立标准 MCP 客户端查询质检知识")
    parser.add_argument("--registry", default=knowledge_registry_path_default())
    parser.add_argument("--tag", default="")
    parser.add_argument("--parent-tag", default="")
    parser.add_argument("--legacy", action="store_true", help="使用 SDK 的兼容握手模式验证旧版客户端互操作")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(query(args)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
