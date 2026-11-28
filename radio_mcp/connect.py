"""Ready-to-paste connection snippets, shared by `radio-mcp connect` and the GUI CONNECT panel."""
from __future__ import annotations

import json
import sys

from .config import Config

TARGETS = ["url", "json", "stdio", "dj", "python", "curl"]


def _tok(cfg: Config, reveal: bool) -> str:
    if not cfg.token:
        return ""
    return cfg.token if reveal else cfg.token[:4] + "…" + cfg.token[-2:]


def snippets(cfg: Config, reveal: bool = True) -> list[dict]:
    tok = _tok(cfg, reveal)
    hdr = {"Authorization": f"Bearer {tok}"} if tok else {}
    http_entry: dict = {"url": cfg.mcp_url}
    if hdr:
        http_entry["headers"] = hdr
    py = sys.executable.replace("\\", "/")
    out = [
        {
            "id": "url", "title": "MCP URL", "lang": "text",
            "body": cfg.mcp_url + (f"\nAuthorization: Bearer {tok}" if tok else ""),
            "note": "Streamable HTTP endpoint. Paste into any MCP app that asks for a server URL"
                    + (" and add the Authorization header." if tok else "."),
        },
        {
            "id": "json", "title": "MCP app config (HTTP)", "lang": "json",
            "body": json.dumps({"mcpServers": {"radio": http_entry}}, indent=2),
            "note": "The common `mcpServers` JSON shape. Most MCP apps accept this, sometimes "
                    "with `type: \"http\"` / `\"streamable-http\"` added.",
        },
        {
            "id": "stdio", "title": "MCP app config (stdio)", "lang": "json",
            "body": json.dumps({"mcpServers": {"radio": {"command": py, "args": ["-m", "radio_mcp", "--stdio"]}}},
                               indent=2),
            "note": "For apps that launch servers themselves. If the radio is already running it bridges "
                    "to it (one shared radio); otherwise it starts one, GUI included.",
        },
        {
            "id": "dj", "title": "Local Ollama DJ", "lang": "shell",
            "body": f"ollama pull {cfg.ollama_model}\nradio-mcp dj\nradio-mcp dj \"put on some jazz\"",
            "note": "Chat with a local model that drives the radio. Nothing leaves your machine.",
        },
        {
            "id": "python", "title": "Your own Python", "lang": "python",
            "body": _python_snippet(cfg, tok),
            "note": "MCP Python SDK 2.x. See examples/mcp_client_demo.py for 1.x as well.",
        },
        {
            "id": "curl", "title": "REST (no MCP)", "lang": "shell",
            "body": _curl_snippet(cfg, tok),
            "note": "Plain HTTP for scripts, hotkeys and home automation.",
        },
    ]
    return out


def _python_snippet(cfg: Config, tok: str) -> str:
    if tok:
        return (
            "from mcp import Client\n"
            "from mcp.client.streamable_http import streamable_http_client\n"
            "from mcp.shared._httpx_utils import create_mcp_http_client\n\n"
            f"http = create_mcp_http_client(headers={{\"Authorization\": \"Bearer {tok}\"}})\n"
            f"async with Client(streamable_http_client(\"{cfg.mcp_url}\", http_client=http)) as radio:\n"
            "    await radio.call_tool(\"play\", {\"station\": \"jazz\"})"
        )
    return (
        "from mcp import Client\n\n"
        f"async with Client(\"{cfg.mcp_url}\") as radio:\n"
        "    await radio.call_tool(\"play\", {\"station\": \"jazz\"})\n"
        "    print(await radio.call_tool(\"now_playing\", {}))"
    )


def _curl_snippet(cfg: Config, tok: str) -> str:
    h = f" -H 'Authorization: Bearer {tok}'" if tok else ""
    j = " -H 'Content-Type: application/json'"
    b = cfg.base_url
    return "\n".join([
        f"curl{h} {b}/api/state",
        f"curl{h}{j} -d '{{\"target\":\"3\"}}' {b}/api/play",
        f"curl{h}{j} -d '{{\"level\":40}}' {b}/api/volume",
        f"curl{h} -X POST {b}/api/stop",
        "# or the CLI:  radio-mcp play jazz | radio-mcp vol 40 | radio-mcp stop",
    ])


def render_text(cfg: Config, target: str | None = None, reveal: bool = True) -> str:
    items = snippets(cfg, reveal)
    if target:
        items = [s for s in items if s["id"] == target]
        if not items:
            raise SystemExit(f"Unknown target '{target}'. Choose from: {', '.join(TARGETS)}")
    blocks = []
    for s in items:
        blocks.append(f"── {s['title']} ({s['id']})\n{s['body']}\n   {s['note']}")
    return "\n\n".join(blocks)
