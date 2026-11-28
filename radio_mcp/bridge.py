"""stdio ⇄ HTTP bridge.

When an MCP app launches `radio-mcp --stdio` while the radio is already running, we don't start a
second radio (two states, two GUIs). Instead we relay JSON-RPC between the app's stdin/stdout and
the running radio's /mcp endpoint, so every client shares one radio.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

import httpx

from .config import Config


DEBUG = bool(os.environ.get("RADIO_MCP_BRIDGE_DEBUG"))


class Bridge:
    def __init__(self, cfg: Config):
        self.url = cfg.mcp_url
        self.base = {**cfg.auth_headers(), "Accept": "application/json, text/event-stream",
                     "Content-Type": "application/json", "X-Radio-Bridge": "1"}
        self.session_id: str | None = None
        self.protocol: str | None = None
        self.pending: set[asyncio.Task] = set()
        self.out = sys.stdout.buffer

    def emit(self, obj) -> None:
        if isinstance(obj, dict) and isinstance(obj.get("result"), dict):
            pv = obj["result"].get("protocolVersion")
            if pv and not self.protocol:
                self.protocol = pv
        self.out.write(json.dumps(obj, separators=(",", ":")).encode() + b"\n")
        self.out.flush()

    def fail(self, msg: dict, text: str) -> None:
        if isinstance(msg, dict) and "id" in msg and "method" in msg:
            self.emit({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": text}})

    def headers(self) -> dict:
        h = dict(self.base)
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        if self.protocol:
            h["MCP-Protocol-Version"] = self.protocol
        return h

    async def forward(self, client: httpx.AsyncClient, msg) -> None:
        if DEBUG:
            print(f"[bridge] → {json.dumps(msg)[:300]}  sid={self.session_id}", file=sys.stderr)
        init = isinstance(msg, dict) and msg.get("method") == "initialize"
        if init:  # a handshake always starts a fresh session
            self.session_id, self.protocol = None, None
        try:
            async with client.stream("POST", self.url, content=json.dumps(msg), headers=self.headers()) as r:
                sid = r.headers.get("mcp-session-id")
                if sid and r.status_code < 400 and (init or not self.session_id):
                    self.session_id = sid  # only adopt ids from successful responses
                if r.status_code == 202:
                    return
                if DEBUG:
                    print(f"[bridge] ← {r.status_code} {dict(r.headers)}", file=sys.stderr)
                if r.status_code >= 400:
                    body = (await r.aread()).decode("utf-8", "replace")[:300]
                    hint = " (token missing or wrong: set it in config.toml)" if r.status_code == 401 else ""
                    return self.fail(msg, f"radio returned HTTP {r.status_code}{hint}: {body}")
                ctype = r.headers.get("content-type", "")
                if ctype.startswith("application/json"):
                    data = json.loads(await r.aread())
                    for item in data if isinstance(data, list) else [data]:
                        self.emit(item)
                    return
                buf: list[str] = []
                async for line in r.aiter_lines():  # text/event-stream
                    if line.startswith("data:"):
                        buf.append(line[5:].lstrip())
                    elif not line and buf:
                        self.emit(json.loads("\n".join(buf)))
                        buf = []
                if buf:
                    self.emit(json.loads("\n".join(buf)))
        except httpx.HTTPError as e:
            self.fail(msg, f"radio unreachable at {self.url}: {e.__class__.__name__}")

    async def run(self) -> None:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15, read=None)) as client:
            while True:
                line = await asyncio.to_thread(sys.stdin.buffer.readline)
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict) and msg.get("method") == "initialize":
                    await self.forward(client, msg)  # must finish first: it creates the session
                    continue
                t = asyncio.create_task(self.forward(client, msg))
                self.pending.add(t)
                t.add_done_callback(self.pending.discard)
            if self.pending:
                await asyncio.wait(self.pending, timeout=10)
            if self.session_id:
                try:
                    await client.delete(self.url, headers=self.headers())
                except httpx.HTTPError:
                    pass


def radio_running(cfg: Config) -> bool:
    try:
        r = httpx.get(f"{cfg.base_url}/api/health", timeout=1.5)
        return r.status_code == 200 and r.json().get("app") == "radio-mcp"
    except Exception:
        return False


def run_bridge(cfg: Config) -> None:
    asyncio.run(Bridge(cfg).run())
