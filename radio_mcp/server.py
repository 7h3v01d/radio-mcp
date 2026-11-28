#!/usr/bin/env python3
"""
RADIO//MCP — a digital radio station with an MCP control surface.

One process, one shared radio state, three ways in:
  * Web GUI          http://HOST:PORT/            (industrial dark rack unit, plays the audio)
  * REST + SSE       http://HOST:PORT/api/...     (for your own programs)
  * MCP              http://HOST:PORT/mcp         (streamable HTTP, for LLMs/agents)
                     or `--stdio`                 (stdio transport, GUI still served)

Whatever the LLM does over MCP shows up live in the GUI, and vice versa.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import sys
import time
from collections import deque
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
try:  # MCP Python SDK 2.x
    from mcp.server.mcpserver import MCPServer as _MCPServer
    MCP_V2 = True
except ImportError:  # SDK 1.x
    from mcp.server.fastmcp import FastMCP as _MCPServer
    MCP_V2 = False
from pydantic import BaseModel

VERSION = "1.0.0"
UA = f"radio-mcp/{VERSION} (+https://modelcontextprotocol.io)"
STATIC = Path(__file__).parent / "static"
DATA_DIR = Path(os.environ.get("RADIO_MCP_HOME", Path.home() / ".radio-mcp"))
PRESET_SLOTS = 8

# Radio Browser (https://www.radio-browser.info) — free, open community station directory.
RB_HOSTS = [
    "de1.api.radio-browser.info",
    "de2.api.radio-browser.info",
    "fi1.api.radio-browser.info",
    "nl1.api.radio-browser.info",
    "at1.api.radio-browser.info",
]

log = logging.getLogger("radio-mcp")


# ───────────────────────────────────────────────────────────── model ──
@dataclass
class Station:
    id: str
    name: str
    url: str
    country: str = ""
    tags: str = ""
    codec: str = ""
    bitrate: int = 0
    favicon: str = ""
    homepage: str = ""
    source: str = "custom"

    @staticmethod
    def make_id(url: str) -> str:
        return hashlib.sha1(url.encode()).hexdigest()[:10]

    @classmethod
    def from_dict(cls, d: dict) -> "Station":
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in names})

    def brief(self) -> dict:
        d = {"id": self.id, "name": self.name}
        for k in ("country", "tags", "codec", "bitrate"):
            v = getattr(self, k)
            if v:
                d[k] = v
        return d


def _soma(slug: str, name: str, tags: str) -> Station:
    url = f"https://ice1.somafm.com/{slug}-128-mp3"
    return Station(Station.make_id(url), name, url, "US", tags, "MP3", 128,
                   homepage=f"https://somafm.com/{slug}/", source="preset")


DEFAULT_PRESETS = [
    _soma("groovesalad", "SomaFM Groove Salad", "ambient,downtempo,chill"),
    _soma("dronezone", "SomaFM Drone Zone", "ambient,drone,space"),
    _soma("defcon", "SomaFM DEF CON Radio", "electronic,hacker,techno"),
    _soma("secretagent", "SomaFM Secret Agent", "lounge,spy,jazz"),
    _soma("deepspaceone", "SomaFM Deep Space One", "ambient,space,experimental"),
    _soma("indiepop", "SomaFM Indie Pop Rocks!", "indie,pop,rock"),
    _soma("u80s", "SomaFM Underground 80s", "80s,new wave,synthpop"),
    _soma("fluid", "SomaFM Fluid", "hip-hop,instrumental,beats"),
]


# ───────────────────────────────────────────────── server-side player ──
class MpvPlayer:
    """Optional headless output: plays audio on the server machine via mpv (POSIX)."""

    def __init__(self) -> None:
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.sock = DATA_DIR / "mpv.sock"
        self.exe = shutil.which("mpv")
        if not self.exe:
            raise SystemExit("--output mpv requested but `mpv` is not on PATH")

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def play(self, url: str, volume: int) -> None:
        await self.stop()
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.proc = await asyncio.create_subprocess_exec(
            self.exe, "--no-video", "--really-quiet", "--cache=yes",
            f"--volume={volume}", f"--input-ipc-server={self.sock}", url,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL)

    async def set_volume(self, volume: int) -> None:
        if not self.running:
            return
        with contextlib.suppress(Exception):
            _, w = await asyncio.wait_for(asyncio.open_unix_connection(str(self.sock)), 1)
            w.write((json.dumps({"command": ["set_property", "volume", volume]}) + "\n").encode())
            await w.drain()
            w.close()

    async def stop(self) -> None:
        if self.running:
            self.proc.terminate()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.proc.wait(), 3)
        self.proc = None


# ──────────────────────────────────────────────────────────── radio ──
class Radio:
    def __init__(self) -> None:
        self.station: Optional[Station] = None
        self.stream_url = ""
        self.playing = False
        self.session = 0              # bumps on every tune so clients reload the stream
        self.volume = 70
        self.muted = False
        self.presets: list[Optional[Station]] = list(DEFAULT_PRESETS)
        self.catalog: dict[str, Station] = {}
        self.now_title = ""
        self.stream_meta: dict[str, Any] = {}
        self.history: deque = deque(maxlen=100)
        self.log: deque = deque(maxlen=200)
        self.message: Optional[dict] = None
        self.sleep_at: Optional[float] = None
        self.clients: dict[str, dict] = {}
        self.listeners: set[asyncio.Queue] = set()
        self.mcp_calls = 0
        self.mcp_last: Optional[dict] = None
        self.rev = 0
        self.started = time.time()
        self.output = "browser"
        self.metadata_enabled = True
        self.player: Optional[MpvPlayer] = None
        self._icy_task: Optional[asyncio.Task] = None
        self._sleep_task: Optional[asyncio.Task] = None
        self._http: Optional[httpx.AsyncClient] = None
        self._last_audio_state = ""

    # ── infra ──
    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(timeout=8, follow_redirects=True,
                                           headers={"User-Agent": UA})
        return self._http

    def configure(self, output: str, metadata: bool) -> None:
        self.output = output
        self.metadata_enabled = metadata
        self.player = MpvPlayer() if output == "mpv" else None

    def load(self) -> None:
        f = DATA_DIR / "state.json"
        if f.exists():
            try:
                d = json.loads(f.read_text())
                self.volume = max(0, min(100, int(d.get("volume", 70))))
                p = [Station.from_dict(x) if x else None for x in d.get("presets", [])]
                self.presets = (p + [None] * PRESET_SLOTS)[:PRESET_SLOTS]
                if d.get("last_station"):
                    self.station = Station.from_dict(d["last_station"])
                for s in d.get("library", []):
                    st = Station.from_dict(s)
                    self.catalog[st.id] = st
            except Exception as e:  # corrupt state shouldn't brick the radio
                log.warning("could not load state: %s", e)
        for s in self.presets:
            if s:
                self.catalog[s.id] = s
        if self.station:
            self.catalog[self.station.id] = self.station
        self.note("sys", f"RADIO//MCP v{VERSION} online · output={self.output}")

    def save(self) -> None:
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            recent = list({s.id: s for s in list(self.catalog.values())[-60:]}.values())
            data = {
                "volume": self.volume,
                "presets": [asdict(p) if p else None for p in self.presets],
                "last_station": asdict(self.station) if self.station else None,
                "library": [asdict(s) for s in recent],
            }
            tmp = DATA_DIR / "state.json.tmp"
            tmp.write_text(json.dumps(data, indent=1))
            tmp.replace(DATA_DIR / "state.json")
        except Exception as e:
            log.warning("could not save state: %s", e)

    def note(self, src: str, msg: str, level: str = "info") -> None:
        self.log.append({"t": time.time(), "src": src, "msg": msg, "level": level})

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=8)
        self.listeners.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.listeners.discard(q)

    def publish(self) -> None:
        self.rev += 1
        snap = self.snapshot()
        for q in list(self.listeners):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            q.put_nowait(snap)

    def mcp_touch(self, tool: str) -> None:
        self.mcp_calls += 1
        self.mcp_last = {"tool": tool, "t": time.time()}

    # ── views ──
    def eff_volume(self) -> int:
        return 0 if self.muted else self.volume

    def active_preset(self) -> Optional[int]:
        if not self.station:
            return None
        for i, p in enumerate(self.presets):
            if p and p.id == self.station.id:
                return i + 1
        return None

    def audio_summary(self) -> dict:
        now = time.time()
        self.clients = {k: v for k, v in self.clients.items() if now - v["seen"] < 25}
        if self.output == "mpv":
            return {"output": "mpv", "state": "playing" if self.player and self.player.running else "idle",
                    "clients": len(self.clients)}
        states = [v["state"] for v in self.clients.values()]
        if not states:
            state = "no_output"
        else:
            for s in ("playing", "buffering", "blocked", "error", "idle"):
                if s in states:
                    state = s
                    break
            else:
                state = states[0]
        out = {"output": "browser", "state": state, "clients": len(states)}
        errs = [v["error"] for v in self.clients.values() if v.get("error")]
        if errs:
            out["error"] = errs[0]
        return out

    def snapshot(self) -> dict:
        msg = self.message if self.message and self.message["until"] > time.time() else None
        return {
            "version": VERSION, "rev": self.rev, "uptime": round(time.time() - self.started),
            "playing": self.playing, "session": self.session,
            "station": asdict(self.station) if self.station else None,
            "stream_url": self.stream_url,
            "volume": self.volume, "muted": self.muted,
            "now_playing": self.now_title, "stream_meta": self.stream_meta,
            "presets": [asdict(p) if p else None for p in self.presets],
            "active_preset": self.active_preset(),
            "history": list(self.history)[::-1][:25],
            "sleep_at": self.sleep_at, "message": msg,
            "output": self.output, "audio": self.audio_summary(),
            "log": list(self.log)[-60:],
            "mcp": {"calls": self.mcp_calls, "last": self.mcp_last},
        }

    def status_for_llm(self) -> dict:
        a = self.audio_summary()
        hint = {
            "no_output": "No audio output connected. Ask the user to open the RADIO//MCP GUI in a browser.",
            "blocked": "GUI is open but audio is not armed. Ask the user to press ARM in the GUI once.",
            "error": "The audio client reported a playback error; the stream may be down. Try another station.",
            "buffering": "Stream is buffering.",
        }.get(a["state"]) if self.playing else None
        d = {
            "playing": self.playing,
            "station": self.station.brief() if self.station else None,
            "now_playing": self.now_title or None,
            "volume": self.volume, "muted": self.muted,
            "active_preset": self.active_preset(),
            "audio": a,
            "sleep_timer_min_left": round((self.sleep_at - time.time()) / 60, 1) if self.sleep_at else None,
        }
        if hint:
            d["hint"] = hint
        return d

    # ── lookup ──
    async def search(self, query: str = "", tag: str = "", country: str = "", limit: int = 10) -> list[Station]:
        limit = max(1, min(50, int(limit)))
        params: dict[str, Any] = {"limit": limit, "hidebroken": "true", "order": "clickcount", "reverse": "true"}
        if query:
            params["name"] = query
        if tag:
            params["tag"] = tag
        if country:
            params["countrycode" if len(country) == 2 else "country"] = country
        last_err: Exception | None = None
        for host in RB_HOSTS:
            try:
                r = await self.http.get(f"https://{host}/json/stations/search", params=params)
                r.raise_for_status()
                out = []
                for s in r.json():
                    url = s.get("url_resolved") or s.get("url")
                    if not url:
                        continue
                    st = Station(s.get("stationuuid", "")[:10] or Station.make_id(url),
                                 (s.get("name") or "Unnamed").strip(), url,
                                 s.get("countrycode") or s.get("country") or "",
                                 (s.get("tags") or "")[:80], s.get("codec") or "",
                                 int(s.get("bitrate") or 0), s.get("favicon") or "",
                                 s.get("homepage") or "", "radio-browser")
                    self.catalog[st.id] = st
                    out.append(st)
                return out
            except Exception as e:
                last_err = e
        raise RuntimeError(f"Station directory unreachable ({last_err.__class__.__name__}). "
                           "Presets and direct stream URLs still work.")

    def local_matches(self, text: str) -> list[Station]:
        t = text.lower()
        pool = {s.id: s for s in [*filter(None, self.presets), *self.catalog.values()]}.values()
        exact = [s for s in pool if s.name.lower() == t]
        part = [s for s in pool if s not in exact and (t in s.name.lower() or t in s.tags.lower())]
        return exact + part

    async def find(self, target: str) -> Station:
        t = (target or "").strip()
        if not t:
            raise ValueError("Give a station id, preset number 1-8, stream URL or station name.")
        m = re.fullmatch(r"(?:p|preset\s*)?(\d)", t, re.I)
        if m and 1 <= int(m.group(1)) <= PRESET_SLOTS:
            st = self.presets[int(m.group(1)) - 1]
            if not st:
                raise ValueError(f"Preset {m.group(1)} is empty.")
            return st
        if t in self.catalog:
            return self.catalog[t]
        if re.match(r"https?://", t, re.I):
            return Station(Station.make_id(t), urlparse(t).hostname or t, t, source="url")
        local = self.local_matches(t)
        if local:
            return local[0]
        res = await self.search(query=t, limit=1)
        if res:
            return res[0]
        raise ValueError(f"No station found matching '{t}'.")

    async def resolve_stream(self, url: str) -> str:
        path = urlparse(url).path.lower()
        if path.endswith((".pls", ".m3u")) or path.endswith(".asx"):
            with contextlib.suppress(Exception):
                r = await self.http.get(url)
                m = re.search(r"https?://[^\s\"'<>]+", r.text)
                if m:
                    return m.group(0)
        return url

    # ── actions ──
    async def play(self, st: Station, src: str) -> None:
        url = await self.resolve_stream(st.url)
        self.station, self.stream_url = st, url
        self.playing = True
        self.session += 1
        self.now_title, self.stream_meta = "", {}
        self.catalog[st.id] = st
        self.note(src, f"TUNE → {st.name}")
        self._start_icy(url)
        if self.player:
            await self.player.play(url, self.eff_volume())
        self.save()
        self.publish()

    async def resume(self, src: str) -> None:
        if not self.station:
            raise ValueError("Nothing to resume — no station has been tuned yet.")
        await self.play(self.station, src)

    async def stop(self, src: str) -> None:
        self.playing = False
        if self._icy_task:
            self._icy_task.cancel()
        if self.player:
            await self.player.stop()
        self.note(src, "STOP")
        self.publish()

    async def set_volume(self, level: int, src: str) -> None:
        self.volume = max(0, min(100, int(level)))
        if self.player:
            await self.player.set_volume(self.eff_volume())
        self.note(src, f"LEVEL {self.volume:03d}")
        self.save()
        self.publish()

    async def set_mute(self, muted: bool, src: str) -> None:
        self.muted = bool(muted)
        if self.player:
            await self.player.set_volume(self.eff_volume())
        self.note(src, "MUTE ON" if self.muted else "MUTE OFF")
        self.publish()

    async def step(self, direction: int, src: str) -> Station:
        filled = [i for i, p in enumerate(self.presets) if p]
        if not filled:
            raise ValueError("All preset slots are empty.")
        cur = (self.active_preset() or 0) - 1
        if cur < 0:
            idx = filled[0] if direction > 0 else filled[-1]
        else:
            pos = filled.index(cur) if cur in filled else -1
            idx = filled[(pos + (1 if direction > 0 else -1)) % len(filled)]
        await self.play(self.presets[idx], src)
        return self.presets[idx]

    def save_preset(self, slot: int, st: Station, src: str) -> None:
        if not 1 <= slot <= PRESET_SLOTS:
            raise ValueError(f"Slot must be 1-{PRESET_SLOTS}.")
        self.presets[slot - 1] = st
        self.catalog[st.id] = st
        self.note(src, f"STORE P{slot} ← {st.name}")
        self.save()
        self.publish()

    def clear_preset(self, slot: int, src: str) -> None:
        if not 1 <= slot <= PRESET_SLOTS:
            raise ValueError(f"Slot must be 1-{PRESET_SLOTS}.")
        self.presets[slot - 1] = None
        self.note(src, f"CLEAR P{slot}")
        self.save()
        self.publish()

    def set_sleep(self, minutes: float, src: str) -> None:
        if self._sleep_task:
            self._sleep_task.cancel()
        if minutes <= 0:
            self.sleep_at = None
            self.note(src, "SLEEP OFF")
        else:
            self.sleep_at = time.time() + minutes * 60
            self._sleep_task = asyncio.create_task(self._sleep(minutes * 60))
            self.note(src, f"SLEEP {minutes:g} MIN")
        self.publish()

    async def _sleep(self, secs: float) -> None:
        await asyncio.sleep(secs)
        self.sleep_at = None
        await self.stop("sys")

    def show_message(self, text: str, seconds: float, src: str) -> None:
        text = text.strip()[:200]
        seconds = max(2.0, min(120.0, float(seconds)))
        self.message = {"text": text, "until": time.time() + seconds, "seconds": seconds}
        self.note(src, f"MSG “{text}”")
        self.publish()

    def client_report(self, cid: str, state: str, error: str = "") -> None:
        self.clients[cid[:40]] = {"state": state, "error": error[:200], "seen": time.time()}
        s = self.audio_summary()["state"]
        if s != self._last_audio_state:
            self._last_audio_state = s
            if state == "error" and error:
                self.note("gui", f"AUDIO ERROR: {error}", "error")
            self.publish()

    # ── ICY in-stream metadata (now playing) ──
    def _start_icy(self, url: str) -> None:
        if self._icy_task:
            self._icy_task.cancel()
        if not self.metadata_enabled or ".m3u8" in url.lower():
            return
        self._icy_task = asyncio.create_task(self._icy_loop(url, self.session))

    async def _icy_loop(self, url: str, session: int) -> None:
        backoff = 2.0
        while self.playing and self.session == session:
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(10, read=30), follow_redirects=True,
                                             headers={"User-Agent": UA, "Icy-MetaData": "1"}) as c:
                    async with c.stream("GET", url) as r:
                        r.raise_for_status()
                        h = r.headers
                        meta = {k: h[f"icy-{k}"] for k in ("name", "genre", "br", "description")
                                if h.get(f"icy-{k}")}
                        meta["content_type"] = h.get("content-type", "")
                        self.stream_meta = meta
                        if self.station and self.station.source == "url" and meta.get("name"):
                            self.station.name = meta["name"].strip()[:80]  # name ad-hoc URL stations
                        self.publish()
                        metaint = int(h.get("icy-metaint") or 0)
                        if not metaint:
                            return  # stream carries no titles; nothing more to learn
                        buf = bytearray()
                        async for chunk in r.aiter_raw():
                            if self.session != session or not self.playing:
                                return
                            buf += chunk
                            while len(buf) > metaint:
                                ln = buf[metaint] * 16
                                if len(buf) < metaint + 1 + ln:
                                    break
                                raw = bytes(buf[metaint + 1: metaint + 1 + ln])
                                del buf[: metaint + 1 + ln]
                                if ln:
                                    self._on_meta(raw)
                backoff = 2.0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.debug("icy: %s", e)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    def _on_meta(self, raw: bytes) -> None:
        text = raw.rstrip(b"\0").decode("utf-8", "replace")
        m = re.search(r"StreamTitle='(.*?)';", text, re.S)
        title = (m.group(1) if m else "").strip()
        if title and title != self.now_title:
            self.now_title = title
            self.history.append({"t": time.time(), "title": title,
                                 "station": self.station.name if self.station else ""})
            self.note("sys", f"♪ {title}")
            self.publish()

    async def shutdown(self) -> None:
        for t in (self._icy_task, self._sleep_task):
            if t:
                t.cancel()
        if self.player:
            await self.player.stop()
        if self._http:
            await self._http.aclose()


radio = Radio()

# ────────────────────────────────────────────────────────────── MCP ──
mcp = _MCPServer(
    "radio-mcp",
    instructions=(
        "Controls RADIO//MCP, a live internet radio player the user is listening to. "
        "Use search_stations to discover stations (by name, genre tag, or country), play to tune "
        "(accepts a station id from search results, a preset number 1-8, a stream URL, or a name), "
        "and radio_status to check what is really audible — audio.state tells you whether sound is "
        "actually coming out. Follow any 'hint' field in responses. Be considerate with volume changes."
    ),
)


def _ok(**kw: Any) -> dict:
    return {"ok": True, **kw, "status": radio.status_for_llm()}


@mcp.tool()
async def radio_status() -> dict:
    """Get the current radio state: tuned station, whether audio is actually audible
    (audio.state = playing | buffering | blocked | error | idle | no_output), now-playing track,
    volume, active preset and sleep timer. Call this when unsure what's going on."""
    radio.mcp_touch("radio_status")
    radio.publish()
    return radio.status_for_llm()


@mcp.tool()
async def search_stations(query: str = "", tag: str = "", country: str = "", limit: int = 10) -> dict:
    """Search ~50k internet radio stations (Radio Browser directory), most popular first.
    query: words in the station name, e.g. "BBC", "triple j", "jazz fm".
    tag: genre/style tag, e.g. "jazz", "techno", "news", "classical", "lofi".
    country: ISO code ("AU", "GB", "US") or full English name.
    Returns station ids you can pass to play() or save_preset()."""
    radio.mcp_touch("search_stations")
    if not (query or tag or country):
        raise ValueError("Provide at least one of query, tag or country.")
    label = " ".join(x for x in (query, f"#{tag}" if tag else "", country) if x)
    try:
        res = await radio.search(query, tag, country, limit)
    except RuntimeError as e:
        local = radio.local_matches(query or tag)[:limit] if (query or tag) else []
        radio.note("mcp", f"SEARCH “{label}” — directory offline", "warn")
        radio.publish()
        return {"ok": False, "error": str(e), "local_matches": [s.brief() for s in local]}
    radio.note("mcp", f"SEARCH “{label}” → {len(res)} hits")
    radio.publish()
    return {"ok": True, "count": len(res), "stations": [s.brief() for s in res]}


@mcp.tool()
async def play(station: str) -> dict:
    """Tune and start playing. `station` may be: a station id from search_stations,
    a preset number "1"-"8", a direct stream URL (http/https, .pls/.m3u ok), or a station name
    (matched against presets/known stations, then the directory)."""
    radio.mcp_touch("play")
    st = await radio.find(station)
    await radio.play(st, "mcp")
    await asyncio.sleep(0.8)  # give the GUI a moment to report real audio state
    return _ok(tuned=st.brief())


@mcp.tool()
async def stop() -> dict:
    """Stop playback (station stays tuned; use resume to start again)."""
    radio.mcp_touch("stop")
    await radio.stop("mcp")
    return _ok()


@mcp.tool()
async def resume() -> dict:
    """Resume the last tuned station."""
    radio.mcp_touch("resume")
    await radio.resume("mcp")
    return _ok()


@mcp.tool()
async def set_volume(level: Optional[int] = None, delta: Optional[int] = None) -> dict:
    """Set volume 0-100 absolutely (`level`) or relatively (`delta`, e.g. -10 = a bit quieter).
    Unmutes if muted."""
    radio.mcp_touch("set_volume")
    if level is None and delta is None:
        raise ValueError("Pass level (0-100) or delta (e.g. +10/-10).")
    if radio.muted:
        await radio.set_mute(False, "mcp")
    await radio.set_volume(level if level is not None else radio.volume + int(delta), "mcp")
    return _ok()


@mcp.tool()
async def mute(muted: bool = True) -> dict:
    """Mute (true) or unmute (false) without changing the volume level."""
    radio.mcp_touch("mute")
    await radio.set_mute(muted, "mcp")
    return _ok()


@mcp.tool()
async def now_playing() -> dict:
    """What's on right now: station plus the current track/show title from the stream's metadata
    (not every station broadcasts titles), and stream info such as genre and bitrate."""
    radio.mcp_touch("now_playing")
    radio.publish()
    return {
        "playing": radio.playing,
        "station": radio.station.brief() if radio.station else None,
        "title": radio.now_title or None,
        "stream": radio.stream_meta or None,
        "recent_titles": [h["title"] for h in list(radio.history)[::-1][:5]],
    }


@mcp.tool()
async def track_history(limit: int = 15) -> dict:
    """Titles heard recently (newest first), with station and unix timestamp."""
    radio.mcp_touch("track_history")
    radio.publish()
    return {"tracks": list(radio.history)[::-1][: max(1, min(100, limit))]}


@mcp.tool()
async def list_presets() -> dict:
    """The 8 preset slots (empty slots are null)."""
    radio.mcp_touch("list_presets")
    radio.publish()
    return {"presets": [{"slot": i + 1, **(p.brief() if p else {"empty": True})}
                        for i, p in enumerate(radio.presets)],
            "active_preset": radio.active_preset()}


@mcp.tool()
async def save_preset(slot: int, station: Optional[str] = None) -> dict:
    """Store a station into preset slot 1-8. `station` accepts the same forms as play();
    omit it to store the currently tuned station."""
    radio.mcp_touch("save_preset")
    if station:
        st = await radio.find(station)
    elif radio.station:
        st = radio.station
    else:
        raise ValueError("Nothing tuned; pass a station.")
    radio.save_preset(slot, st, "mcp")
    return _ok(saved={"slot": slot, **st.brief()})


@mcp.tool()
async def clear_preset(slot: int) -> dict:
    """Empty preset slot 1-8."""
    radio.mcp_touch("clear_preset")
    radio.clear_preset(slot, "mcp")
    return _ok()


@mcp.tool()
async def step_preset(direction: str = "next") -> dict:
    """Jump to the next or previous filled preset ("next" | "previous"), like a seek button."""
    radio.mcp_touch("step_preset")
    st = await radio.step(-1 if direction.lower().startswith("p") else 1, "mcp")
    return _ok(tuned=st.brief())


@mcp.tool()
async def set_sleep_timer(minutes: float) -> dict:
    """Stop playback automatically after N minutes. 0 cancels the timer."""
    radio.mcp_touch("set_sleep_timer")
    radio.set_sleep(minutes, "mcp")
    return _ok()


@mcp.tool()
async def show_message(text: str, seconds: float = 10) -> dict:
    """Flash a short message on the radio's front-panel display (like a DJ ticker),
    e.g. a song fact or a greeting. Max 200 chars, 2-120 seconds."""
    radio.mcp_touch("show_message")
    radio.show_message(text, seconds, "mcp")
    return {"ok": True}


@mcp.resource("radio://status", mime_type="application/json")
def status_resource() -> str:
    """Live radio status as JSON."""
    return json.dumps(radio.status_for_llm(), indent=1)


@mcp.resource("radio://presets", mime_type="application/json")
def presets_resource() -> str:
    """Preset bank as JSON."""
    return json.dumps([p.brief() if p else None for p in radio.presets], indent=1)


@mcp.prompt()
def dj_set(mood: str = "focused work") -> str:
    """Ask the assistant to act as a radio DJ for a mood."""
    return (f"Act as my radio DJ. Find a station that fits the mood '{mood}' using search_stations, "
            "play it, check radio_status to confirm audio is playing, then use show_message to put a "
            "one-line intro on the radio display. Keep volume where it is unless I ask.")


# ───────────────────────────────────────────────────────── web / REST ──
class PlayReq(BaseModel):
    target: str


class VolReq(BaseModel):
    level: int


class MuteReq(BaseModel):
    muted: bool


class SlotReq(BaseModel):
    slot: int
    target: Optional[str] = None


class StepReq(BaseModel):
    direction: int = 1


class SleepReq(BaseModel):
    minutes: float


class MsgReq(BaseModel):
    text: str
    seconds: float = 10


class ClientReq(BaseModel):
    client_id: str
    state: str
    error: str = ""


def build_app(host: str = "127.0.0.1") -> FastAPI:
    # serves /mcp; also creates mcp.session_manager. `host` feeds DNS-rebinding protection.
    if MCP_V2:
        mcp_app = mcp.streamable_http_app(host=host)
    else:
        mcp.settings.host = host
        mcp_app = mcp.streamable_http_app()

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        radio.load()
        async with mcp.session_manager.run():
            yield
        await radio.shutdown()

    app = FastAPI(title="RADIO//MCP", version=VERSION, lifespan=lifespan)

    async def guard(coro):
        try:
            return await coro
        except (ValueError, RuntimeError) as e:
            raise HTTPException(400, str(e))

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/state")
    async def state():
        return radio.snapshot()

    @app.get("/api/events")
    async def events(request: Request):
        async def gen():
            q = radio.subscribe()
            try:
                yield f"data: {json.dumps(radio.snapshot())}\n\n"
                while not await request.is_disconnected():
                    try:
                        snap = await asyncio.wait_for(q.get(), 15)
                        yield f"data: {json.dumps(snap)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
            finally:
                radio.unsubscribe(q)
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/play")
    async def api_play(r: PlayReq):
        async def go():
            st = await radio.find(r.target)
            await radio.play(st, "gui")
            return {"ok": True, "station": st.brief()}
        return await guard(go())

    @app.post("/api/stop")
    async def api_stop():
        await radio.stop("gui")
        return {"ok": True}

    @app.post("/api/resume")
    async def api_resume():
        return await guard(radio.resume("gui")) or {"ok": True}

    @app.post("/api/volume")
    async def api_volume(r: VolReq):
        await radio.set_volume(r.level, "gui")
        return {"ok": True}

    @app.post("/api/mute")
    async def api_mute(r: MuteReq):
        await radio.set_mute(r.muted, "gui")
        return {"ok": True}

    @app.post("/api/step")
    async def api_step(r: StepReq):
        st = await guard(radio.step(r.direction, "gui"))
        return {"ok": True, "station": st.brief()}

    @app.get("/api/search")
    async def api_search(q: str = "", tag: str = "", country: str = "", limit: int = 20):
        try:
            res = await radio.search(q, tag, country, limit)
            radio.note("gui", f"SEARCH “{' '.join(x for x in (q, tag, country) if x)}” → {len(res)} hits")
            radio.publish()
            return {"ok": True, "stations": [asdict(s) for s in res]}
        except RuntimeError as e:
            local = radio.local_matches(q or tag) if (q or tag) else []
            return {"ok": False, "error": str(e), "stations": [asdict(s) for s in local]}

    @app.post("/api/preset/save")
    async def api_preset_save(r: SlotReq):
        async def go():
            st = await radio.find(r.target) if r.target else radio.station
            if not st:
                raise ValueError("Nothing tuned to store.")
            radio.save_preset(r.slot, st, "gui")
            return {"ok": True}
        return await guard(go())

    @app.post("/api/preset/clear")
    async def api_preset_clear(r: SlotReq):
        try:
            radio.clear_preset(r.slot, "gui")
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True}

    @app.post("/api/sleep")
    async def api_sleep(r: SleepReq):
        radio.set_sleep(r.minutes, "gui")
        return {"ok": True}

    @app.post("/api/message")
    async def api_message(r: MsgReq):
        radio.show_message(r.text, r.seconds, "api")
        return {"ok": True}

    @app.post("/api/client")
    async def api_client(r: ClientReq):
        radio.client_report(r.client_id, r.state, r.error)
        return {"ok": True}

    @app.get("/api/tools")
    async def api_tools():
        tools = await mcp.list_tools()
        return [{"name": t.name, "description": (t.description or "").split("\n")[0]} for t in tools]

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    app.mount("/", mcp_app)  # last: provides POST/GET /mcp
    return app


# ───────────────────────────────────────────────────────────── main ──
def port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def main() -> None:
    ap = argparse.ArgumentParser(prog="radio-mcp", description="Digital radio station with MCP control.")
    ap.add_argument("--host", default=os.environ.get("RADIO_MCP_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("RADIO_MCP_PORT", 8765)))
    ap.add_argument("--stdio", action="store_true",
                    help="speak MCP over stdin/stdout (GUI is still served on --port)")
    ap.add_argument("--output", choices=["browser", "mpv"], default="browser",
                    help="where audio plays: the web GUI (default) or headless via mpv on this machine")
    ap.add_argument("--no-metadata", action="store_true",
                    help="don't open a side connection to read now-playing titles (saves bandwidth)")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()

    logging.basicConfig(stream=sys.stderr, level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    radio.configure(a.output, not a.no_metadata)
    app = build_app(a.host)

    import uvicorn

    if not a.stdio:
        print(f"\n  RADIO//MCP  GUI → http://{a.host}:{a.port}/   MCP → http://{a.host}:{a.port}/mcp\n",
              file=sys.stderr)
        uvicorn.run(app, host=a.host, port=a.port, log_level="warning")
        return

    import anyio

    async def run_stdio() -> None:
        gui = port_free(a.host, a.port)
        if not gui:
            log.warning("port %s busy — running MCP over stdio without GUI/HTTP", a.port)
        server = None
        async with anyio.create_task_group() as tg:
            if gui:
                server = uvicorn.Server(uvicorn.Config(app, host=a.host, port=a.port, log_level="warning"))
                server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
                tg.start_soon(server.serve)
                log.info("GUI → http://%s:%s/", a.host, a.port)
            else:
                radio.load()
            try:
                await mcp.run_stdio_async()
            finally:
                if server:
                    server.should_exit = True  # graceful: lets lifespan shut down cleanly
                else:
                    await radio.shutdown()

    anyio.run(run_stdio)


if __name__ == "__main__":
    main()
