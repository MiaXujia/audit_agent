"""A standard MCP test server used only to exercise an in-flight lookup timeout."""

import argparse
import asyncio
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from mcp.server import MCPServer
from knowledge_resolver import KnowledgeLookupResult, KnowledgeSnapshot

parser = argparse.ArgumentParser()
parser.add_argument("--registry", required=True)
args = parser.parse_args()
snapshot = KnowledgeSnapshot.load(args.registry)
server = MCPServer("SlowAuditKnowledge", log_level="WARNING")


@server.tool(structured_output=True)
async def audit_knowledge_lookup(tag: str, parent_tag: str = "") -> KnowledgeLookupResult:
    """Return a real snapshot after a controlled delay for nonempty queries."""
    if tag:
        await asyncio.sleep(4.5)
    return {**snapshot.lookup(tag, parent_tag, source="mcp_stdio"), "server_pid": os.getpid()}


if __name__ == "__main__":
    server.run(transport="stdio")
