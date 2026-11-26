"""Standard MCP stdio server. stdout is reserved for protocol messages."""

from __future__ import annotations

import argparse
import logging
import os
import sys

from mcp.server import MCPServer
from pydantic import StrictStr

from knowledge_resolver import KnowledgeLookupResult, KnowledgeSnapshot, knowledge_registry_path_default


def create_server(snapshot: KnowledgeSnapshot) -> MCPServer:
    server = MCPServer("AuditKnowledge", version="1.0.0", log_level="WARNING")

    @server.tool(structured_output=True)
    def audit_knowledge_lookup(tag: StrictStr, parent_tag: StrictStr = "") -> KnowledgeLookupResult:
        """按业务标签查询质检规则；返回匹配层级、规则版本和来源。"""
        return {**snapshot.lookup(tag, parent_tag, source="mcp_stdio"), "server_pid": os.getpid()}

    return server


def main():
    parser = argparse.ArgumentParser(description="Standard MCP audit knowledge server (stdio)")
    parser.add_argument("--registry", default=knowledge_registry_path_default())
    args = parser.parse_args()
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    snapshot = KnowledgeSnapshot.load(args.registry)
    create_server(snapshot).run(transport="stdio")


if __name__ == "__main__":
    main()
