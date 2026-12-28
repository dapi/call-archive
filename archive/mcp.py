"""Stdio adapter. The server associates the credential with its project scope."""

import asyncio
import os

import httpx
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from .models import TOOLS

server = Server("call-archive")


@server.list_tools()
async def list_tools():
    return [
        types.Tool(name=name, description=description, inputSchema=model.model_json_schema())
        for name, (model, _, description) in TOOLS.items()
    ]


@server.call_tool()
async def call_tool(name, arguments):
    if name not in TOOLS:
        raise ValueError("Неизвестный инструмент")
    async with httpx.AsyncClient(
        base_url=os.environ.get("CALL_ARCHIVE_URL", "http://archive"),
        transport=httpx.AsyncHTTPTransport(uds=os.environ.get("CALL_ARCHIVE_SOCKET")),
        trust_env=False,
        headers={"Authorization": "Bearer " + os.environ["CALL_ARCHIVE_TOKEN"]},
        timeout=120,
    ) as client:
        try:
            response = await client.post("/v1/" + name, json=arguments)
        except httpx.HTTPError:
            raise ValueError("Архив звонков недоступен") from None
        if response.status_code != 200:
            raise ValueError(f"Архив отклонил запрос (HTTP {response.status_code})")
        return response.json()


async def main():
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
