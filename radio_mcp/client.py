"""Tiny MCP client helper used by `radio-mcp dj`, `doctor` and the examples (SDK 2.x or 1.x)."""
from __future__ import annotations

import contextlib


@contextlib.asynccontextmanager
async def mcp_connect(url: str, headers: dict | None = None):
    """Yield (list_tools, call_tool) for an MCP server over streamable HTTP."""
    try:
        from mcp import Client  # SDK 2.x
    except ImportError:
        Client = None
    if Client:
        target = url
        if headers:
            from mcp.client.streamable_http import streamable_http_client
            from mcp.shared._httpx_utils import create_mcp_http_client
            target = streamable_http_client(url, http_client=create_mcp_http_client(headers=headers))
        async with Client(target) as c:
            yield c.list_tools, c.call_tool
    else:  # SDK 1.x
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client
        async with streamablehttp_client(url, headers=headers or None) as (r, w, _), ClientSession(r, w) as s:
            await s.initialize()
            yield s.list_tools, s.call_tool


def root_cause(e: BaseException, prefer: type | tuple = ()) -> BaseException:
    """Dig through (nested) ExceptionGroups, as raised by anyio task groups, to the real error."""
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = next((x for x in e.exceptions if prefer and isinstance(x, prefer)), e.exceptions[0])
    return e


def is_connect_error(e: BaseException) -> bool:
    return isinstance(e, (ConnectionError, OSError)) or type(e).__name__ in ("ConnectError", "ConnectTimeout")
