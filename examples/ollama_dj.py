#!/usr/bin/env python3
"""
OLLAMA DJ — talk to RADIO//MCP through a model running locally in Ollama.

Everything stays on your machine: the model runs in Ollama, the radio runs locally, and
they talk over localhost. The only outside traffic is the radio streams themselves and
station searches (radio-browser.info).

Setup
    1. Install Ollama (https://ollama.com) and pull a model that supports tool calling:
           ollama pull qwen2.5:7b        # good default; llama3.1:8b, qwen3:8b, mistral-nemo also work
    2. Start the radio in another terminal, open the GUI and press ARM once:
           python -m radio_mcp.server
    3. Talk to it:
           python examples/ollama_dj.py                        # chat mode
           python examples/ollama_dj.py "put on some jazz"     # one-shot

Options
    --model NAME       Ollama model (default: $OLLAMA_MODEL or qwen2.5:7b)
    --ollama URL       Ollama server (default: $OLLAMA_HOST or http://127.0.0.1:11434)
    --radio URL        RADIO//MCP endpoint (default: http://127.0.0.1:8765/mcp)
    -v                 show every tool call and its result

Only needs packages the radio already uses: mcp, httpx.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import sys

import httpx

SYSTEM_PROMPT = """You are the DJ for the user's local internet radio. You control it with tools.

How to work:
- To find music, call search_stations (use `tag` for genres like jazz, techno, classical, lofi;
  `query` for station names; `country` for a 2-letter country code). Then call play with the
  station `id` from the results.
- If search reports the directory is offline, use its local_matches, or list_presets and play a preset.
- "Next"/"skip"/"another one" → step_preset or search again and pick a different station.
- "Louder"/"quieter" → set_volume with delta (+10 / -10). "Mute"/"unmute" → mute.
- "What's playing?" → now_playing.
- After play, look at status.audio.state. If a `hint` is present, pass it on to the user.
- Never invent station ids. Reply in one or two short, friendly sentences.
"""

MAX_TOOL_ROUNDS = 8
MAX_HISTORY = 30
AMBER, BLUE, DIM, RED, RESET = "\033[38;5;214m", "\033[38;5;75m", "\033[2m", "\033[31m", "\033[0m"
if not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
    AMBER = BLUE = DIM = RED = RESET = ""


# ───────────────────────────────────────── MCP connection (SDK 2.x or 1.x) ──
@contextlib.asynccontextmanager
async def mcp_connect(url: str):
    """Yield (list_tools, call_tool) for the radio, whichever MCP SDK version is installed."""
    try:
        from mcp import Client  # SDK 2.x
    except ImportError:
        Client = None
    if Client:
        async with Client(url) as c:
            yield c.list_tools, c.call_tool
    else:  # SDK 1.x
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client
        async with streamablehttp_client(url) as (r, w, _), ClientSession(r, w) as s:
            await s.initialize()
            yield s.list_tools, s.call_tool


def _clean_schema(node):
    """Drop pydantic 'title' noise so small models see a compact schema."""
    if isinstance(node, dict):
        return {k: _clean_schema(v) for k, v in node.items() if k != "title"}
    if isinstance(node, list):
        return [_clean_schema(v) for v in node]
    return node


def mcp_tools_to_ollama(tools) -> list[dict]:
    out = []
    for t in tools:
        schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {"type": "object", "properties": {}}
        out.append({
            "type": "function",
            "function": {
                "name": t.name,
                "description": (t.description or "").strip(),
                "parameters": _clean_schema(schema),
            },
        })
    return out


def result_text(result) -> str:
    text = "\n".join(getattr(c, "text", "") for c in (result.content or []) if getattr(c, "text", None))
    if getattr(result, "is_error", None) or getattr(result, "isError", False):
        text = "ERROR: " + (text or "tool failed")
    return text[:4000] or "{}"


# ───────────────────────────────────────────────────────────── Ollama ──
class OllamaError(RuntimeError):
    pass


async def ollama_chat(http: httpx.AsyncClient, base: str, model: str, messages: list, tools: list) -> dict:
    payload = {"model": model, "messages": messages, "tools": tools, "stream": False,
               "options": {"temperature": 0.2}}
    try:
        r = await http.post(f"{base.rstrip('/')}/api/chat", json=payload)
    except httpx.ConnectError:
        raise OllamaError(f"Can't reach Ollama at {base}. Is it running? (start the app or `ollama serve`)")
    if r.status_code == 404:
        raise OllamaError(f"Model '{model}' isn't installed. Run: ollama pull {model}")
    if r.status_code >= 400:
        detail = r.text
        with contextlib.suppress(Exception):
            detail = r.json().get("error", detail)
        if "does not support tools" in str(detail):
            raise OllamaError(f"'{model}' can't call tools. Try: ollama pull qwen2.5:7b  (then --model qwen2.5:7b)")
        raise OllamaError(f"Ollama error {r.status_code}: {detail}")
    return r.json()["message"]


# ─────────────────────────────────────────────────────────────── agent ──
class DJ:
    def __init__(self, http, ollama_url, model, tools, call_tool, verbose=False):
        self.http, self.ollama_url, self.model = http, ollama_url, model
        self.tools, self.call_tool, self.verbose = tools, call_tool, verbose
        self.messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]

    def _trim(self):
        if len(self.messages) > MAX_HISTORY:
            rest = self.messages[-(MAX_HISTORY - 1):]
            while rest and rest[0]["role"] == "tool":  # never start on an orphaned tool result
                rest.pop(0)
            self.messages = [self.messages[0], *rest]

    async def ask(self, text: str) -> str:
        self.messages.append({"role": "user", "content": text})
        for _ in range(MAX_TOOL_ROUNDS):
            msg = await ollama_chat(self.http, self.ollama_url, self.model, self.messages, self.tools)
            calls = msg.get("tool_calls") or []
            self.messages.append({k: v for k, v in msg.items() if k in ("role", "content", "tool_calls")})
            if not calls:
                self._trim()
                return re.sub(r"<think>.*?</think>", "", msg.get("content") or "", flags=re.S).strip() or "(done)"
            for call in calls:
                fn = call.get("function", {})
                name, args = fn.get("name", ""), fn.get("arguments") or {}
                if isinstance(args, str):
                    with contextlib.suppress(json.JSONDecodeError):
                        args = json.loads(args or "{}")
                    if isinstance(args, str):
                        args = {}
                if self.verbose:
                    print(f"{BLUE}  → {name}({json.dumps(args, ensure_ascii=False)}){RESET}")
                try:
                    out = result_text(await self.call_tool(name, args))
                except Exception as e:  # unknown tool, bad args, radio went away…
                    out = f"ERROR: {e}"
                if self.verbose:
                    print(f"{DIM}    {out[:300]}{'…' if len(out) > 300 else ''}{RESET}")
                self.messages.append({"role": "tool", "tool_name": name, "content": out})
        self._trim()
        return "(stopped: too many tool calls in one turn)"


async def main() -> int:
    ap = argparse.ArgumentParser(description="Control RADIO//MCP with a local Ollama model.")
    ap.add_argument("prompt", nargs="*", help="one-shot request, e.g. \"put on some jazz\"")
    ap.add_argument("--model", default=os.environ.get("OLLAMA_MODEL", "qwen2.5:7b"))
    ap.add_argument("--ollama", default=os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434"))
    ap.add_argument("--radio", default=os.environ.get("RADIO_MCP_URL", "http://127.0.0.1:8765/mcp"))
    ap.add_argument("-v", "--verbose", action="store_true", help="show tool calls")
    a = ap.parse_args()
    if not a.ollama.startswith("http"):
        a.ollama = "http://" + a.ollama  # OLLAMA_HOST is often set as host:port

    try:
        async with mcp_connect(a.radio) as (list_tools, call_tool), \
                httpx.AsyncClient(timeout=httpx.Timeout(10, read=300)) as http:
            listed = await list_tools()
            tools = mcp_tools_to_ollama(getattr(listed, "tools", listed))
            dj = DJ(http, a.ollama, a.model, tools, call_tool, a.verbose)

            if a.prompt:
                print(f"{AMBER}dj>{RESET} {await dj.ask(' '.join(a.prompt))}")
                return 0

            print(f"{AMBER}RADIO//MCP · OLLAMA DJ{RESET}  model={a.model}  tools={len(tools)}")
            print(f"{DIM}Try: put on some jazz · something chill from Australia · louder · what's playing? · stop{RESET}")
            print(f"{DIM}Ctrl+C or 'quit' to exit.{RESET}\n")
            while True:
                try:
                    text = (await asyncio.to_thread(input, "you> ")).strip()
                except EOFError:
                    break
                if text.lower() in ("quit", "exit", "q"):
                    break
                if not text:
                    continue
                try:
                    print(f"{AMBER}dj>{RESET} {await dj.ask(text)}\n")
                except OllamaError as e:
                    print(f"{RED}! {e}{RESET}\n")
    except Exception as e:  # the MCP client wraps errors in ExceptionGroups; report the real cause
        cause = _root_cause(e)
        if isinstance(cause, OllamaError):
            msg = str(cause)
        elif isinstance(cause, (ConnectionError, OSError)) or type(cause).__name__ in ("ConnectError", "ConnectTimeout"):
            msg = f"Can't reach the radio at {a.radio}. Start it with: python -m radio_mcp.server"
        else:
            raise
        print(f"{RED}! {msg}{RESET}", file=sys.stderr)
        return 1
    return 0


def _root_cause(e: BaseException) -> BaseException:
    """Dig through (nested) ExceptionGroups to the first meaningful error."""
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = next((x for x in e.exceptions if isinstance(x, OllamaError)), e.exceptions[0])
    return e


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        sys.exit(asyncio.run(main()))
