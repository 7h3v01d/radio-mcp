"""
Drive RADIO//MCP from your own Python program over MCP.

    python examples/mcp_client_demo.py                 # default http://127.0.0.1:8765/mcp
    python examples/mcp_client_demo.py http://host:8765/mcp

Works with the MCP Python SDK 2.x (mcp.Client) and 1.x (ClientSession).
"""
import asyncio
import json
import sys

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765/mcp"


def show(name, result):
    data = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if data is None:
        data = "\n".join(getattr(c, "text", "") for c in result.content)
    err = getattr(result, "is_error", None) or getattr(result, "isError", False)
    print(f"\n── {name} {'(ERROR)' if err else ''}")
    print(json.dumps(data, indent=1)[:900] if not isinstance(data, str) else data[:900])


async def script(call, list_tools):
    tools = await list_tools()
    tools = getattr(tools, "tools", tools)
    print("tools:", ", ".join(t.name for t in tools))
    show("play preset 1", await call("play", {"station": "1"}))
    show("set_volume -10", await call("set_volume", {"delta": -10}))
    show("search jazz/AU", await call("search_stations", {"tag": "jazz", "country": "AU", "limit": 5}))
    show("show_message", await call("show_message", {"text": "Hello from an MCP client 👋", "seconds": 8}))
    await asyncio.sleep(2)
    show("now_playing", await call("now_playing", {}))
    show("radio_status", await call("radio_status", {}))


async def main():
    try:
        from mcp import Client  # SDK 2.x
    except ImportError:
        Client = None
    if Client:
        async with Client(URL) as c:
            await script(c.call_tool, c.list_tools)
    else:  # SDK 1.x
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client
        async with streamablehttp_client(URL) as (r, w, _), ClientSession(r, w) as s:
            await s.initialize()
            await script(s.call_tool, s.list_tools)


if __name__ == "__main__":
    asyncio.run(main())
