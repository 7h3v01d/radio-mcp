"""
Drive RADIO//MCP from your own Python program over MCP.

    python examples/mcp_client_demo.py
    python examples/mcp_client_demo.py http://host:8765/mcp  --token XYZ

Uses radio_mcp.client.mcp_connect, a tiny helper that works with MCP SDK 2.x and 1.x
and adds the Bearer token when the radio runs in LAN mode. Copy it into your own code.
"""
import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from radio_mcp import config  # noqa: E402
from radio_mcp.client import mcp_connect  # noqa: E402


def show(name, result):
    text = "\n".join(getattr(c, "text", "") for c in result.content)
    err = getattr(result, "is_error", None) or getattr(result, "isError", False)
    try:
        text = json.dumps(json.loads(text), indent=1)
    except ValueError:
        pass
    print(f"\n── {name}{' (refused/error)' if err else ''}\n{text[:700]}")


async def main(url: str, token: str):
    headers = {"Authorization": f"Bearer {token}"} if token else None
    async with mcp_connect(url, headers) as (list_tools, call):
        tools = await list_tools()
        print("tools:", ", ".join(t.name for t in getattr(tools, "tools", tools)))
        show("play preset 1", await call("play", {"station": "1"}))
        show("set_volume -10", await call("set_volume", {"delta": -10}))
        show("search jazz in AU", await call("search_stations", {"tag": "jazz", "country": "AU", "limit": 5}))
        show("show_message", await call("show_message", {"text": "Hello from an MCP client", "seconds": 8}))
        await asyncio.sleep(2)
        show("now_playing", await call("now_playing", {}))


if __name__ == "__main__":
    cfg = config.load()
    ap = argparse.ArgumentParser()
    ap.add_argument("url", nargs="?", default=cfg.mcp_url)
    ap.add_argument("--token", default=cfg.token)
    a = ap.parse_args()
    asyncio.run(main(a.url, a.token))
