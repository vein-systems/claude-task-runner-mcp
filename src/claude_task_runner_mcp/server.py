"""MCP server entry point.

Transport: stdio only (OQ-5 confirmed; SSE is v2 consideration).
"""

import asyncio

from mcp.server import Server
from mcp.server.stdio import stdio_server

from .config import load_config
from .tools import register_tools


async def _serve() -> None:
    config = load_config()
    server = Server("claude-task-runner-mcp")
    register_tools(server, config)

    async with stdio_server() as (read_stream, write_stream):
        init_options = server.create_initialization_options()
        await server.run(read_stream, write_stream, init_options)


def main() -> None:
    """Entry point registered in pyproject.toml [project.scripts]."""
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
