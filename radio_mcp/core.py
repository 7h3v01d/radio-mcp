"""Radio engine: station model, playback state, ICY metadata, permissions, persistence."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import shutil
import sys
import time
from collections import deque
from dataclasses import asdict, dataclass, fields
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from .config import DATA_DIR, VERSION

UA = f"radio-mcp/{VERSION}"
PRESET_SLOTS = 8

# Radio Browser (https://www.radio-browser.info): free, open community station directory.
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


# ───────────────────────────────────────────────── ICY metadata ──
def parse_title(raw: bytes) -> str:
    text = raw.rstrip(b"\0").decode("utf-8", "replace")
    m = re.search(r"StreamTitle='(.*?)';", text, re.S)
    return (m.group(1) if m else "").strip()


class IcyDemux:
    """Splits an ICY stream into clean audio bytes and StreamTitle updates."""

    def __init__(self, metaint: int):
        self.metaint = metaint
        self.left = metaint
        self.buf = bytearray()

    def feed(self, chunk: bytes) -> tuple[bytes, list[str]]:
        if not self.metaint:
            return chunk, []
        self.buf += chunk
        out, titles = bytearray(), []
        while True:
            if self.left:
                take = min(self.left, len(self.buf))
                out += self.buf[:take]
                del self.buf[:take]
                self.left -= take
                if self.left:
                    break
            if not self.buf:
                break
            ln = self.buf[0] * 16
            if len(self.buf) < 1 + ln:
                break
            meta = bytes(self.buf[1:1 + ln])
            del self.buf[:1 + ln]
            self.left = self.metaint
            if ln and (t := parse_title(meta)):
                titles.append(t)
        return bytes(out), titles


# ───────────────────────────────────────────────── server-side player ──
class MpvPlayer:
    """Optional headless output: plays audio on this machine via mpv (Linux, macOS, Windows)."""

    def __init__(self) -> None:
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.win = sys.platform == "win32"
        self.ipc = r"\\.\pipe\radio-mcp-mpv" if self.win else str(DATA_DIR / "mpv.sock")
        self.exe = shutil.which("mpv")
        if not self.exe:
            raise RuntimeError("output = \"mpv\" but mpv is not installed / not on PATH")

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def play(self, url: str, volume: int) -> None:
        await self.stop()
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.proc = await asyncio.create_subprocess_exec(
            self.exe, "--no-video", "--really-quiet", "--cache=yes",
            f"--volume={volume}", f"--input-ipc-server={self.ipc}", url,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL)

    async def set_volume(self, volume: int) -> None:
        if not self.running:
            return
        payload = (json.dumps({"command": ["set_property", "volume", volume]}) + "\n").encode()
        with contextlib.suppress(Exception):
            if self.win:
                await asyncio.to_thread(self._pipe_write, payload)
            else:
                _, w = await asyncio.wait_for(asyncio.open_unix_connection(self.ipc), 1)
                w.write(payload)
                await w.drain()
                w.close()

    def _pipe_write(self, payload: bytes) -> None:
        with open(self.ipc, "wb", buffering=0) as f:
            f.write(payload)

    async def stop(self) -> None:
        if self.running:
            self.proc.terminate()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.proc.wait(), 3)
        self.proc = None


# ───────────────────────────────────────────────────── permissions ──
class PermissionDenied(Exception):
    """Raised when the user has not allowed the LLM to do something."""


DEFAULT_PERMS: dict[str, Any] = {
    "enabled": True,      # master switch: False = kill switch, MCP can't see or touch the radio
    "tune": True,         # play / stop / resume / next / previous
    "volume": True,       # set_volume / mute
    "max_volume": 100,    # cap for volume set by the LLM
    "presets": True,      # save / clear preset slots
    "search": True,       # station directory lookups
    "sleep": True,        # sleep timer
    "messages": True,     # show_message on the display
    "library": True,      # add / remove favourites, health checks, repairs
    "schedule": True,     # alarms, timed shows and recordings, stop timers
    "record": True,       # start / stop recordings (writes files to disk)
}
PERM_LABELS = {
    "tune": "change stations or start/stop playback",
    "volume": "change the volume",
    "presets": "edit presets",
    "search": "search the station directory",
    "sleep": "set the sleep timer",
    "messages": "post messages on the display",
    "library": "change the favourites library",
    "schedule": "change alarms and schedules",
    "record": "record streams to disk",
}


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
        self.mcp_clients: dict[str, dict] = {}
        self.perms: dict[str, Any] = dict(DEFAULT_PERMS)
        self.tool_profile = "full"
        self.auth = False
        self.rev = 0
        self.started = time.time()
        self.output = "browser"
        self.metadata_enabled = True
        self.player: Optional[MpvPlayer] = None
        self._icy_task: Optional[asyncio.Task] = None
        self._sleep_task: Optional[asyncio.Task] = None
        self._http: Optional[httpx.AsyncClient] = None
        self._last_audio_state = ""
        from .library import Library
        from .recorder import Recorder
        from .scheduler import Scheduler
        self.library = Library(self)
        self.scheduler = Scheduler(self)
        self.recorder = Recorder(self)

    def apply_config(self, cfg) -> None:
        """Push config.toml settings into the engine and its subsystems."""
        self.configure(cfg.output, cfg.metadata, cfg.tool_profile, bool(cfg.token))
        self.library.interval_h = float(cfg.health_check_hours)
        self.library.auto_repair = bool(cfg.auto_repair)
        self.recorder.configure(cfg.recordings_dir, int(cfg.max_record_minutes))

    def start_background(self) -> None:
        self.library.start()
        self.scheduler.start()

    # ── infra ──
    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(timeout=8, follow_redirects=True,
                                           headers={"User-Agent": UA})
        return self._http

    def configure(self, output: str = "browser", metadata: bool = True,
                  tool_profile: str = "full", auth: bool = False) -> None:
        self.output = output
        self.metadata_enabled = metadata
        self.tool_profile = tool_profile
        self.auth = auth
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
                self.perms.update({k: v for k, v in d.get("permissions", {}).items() if k in DEFAULT_PERMS})
                self.library.load(d)
                self.scheduler.load(d)
            except Exception as e:  # corrupt state shouldn't brick the radio
                log.warning("could not load state: %s", e)
        for s in self.presets:
            if s:
                self.catalog[s.id] = s
        if self.station:
            self.catalog[self.station.id] = self.station
        self.note("sys", f"RADIO//MCP v{VERSION} online · output={self.output} · tools={self.tool_profile}"
                         + (" · MCP PAUSED" if not self.perms["enabled"] else ""))

    def save(self) -> None:
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            recent = list({s.id: s for s in list(self.catalog.values())[-60:]}.values())
            data = {
                "volume": self.volume,
                "presets": [asdict(p) if p else None for p in self.presets],
                "last_station": asdict(self.station) if self.station else None,
                "library": [asdict(s) for s in recent],
                "permissions": self.perms,
                **self.library.dump(),
                **self.scheduler.dump(),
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

    def mcp_touch(self, tool: str, client: Optional[dict] = None) -> None:
        now = time.time()
        self.mcp_calls += 1
        self.mcp_last = {"tool": tool, "t": now}
        c = client or {"key": "unknown", "name": "MCP client", "transport": "?"}
        rec = self.mcp_clients.setdefault(c["key"], {**c, "first": now, "calls": 0})
        rec.update(last=now, last_tool=tool, calls=rec["calls"] + 1)
        if len(self.mcp_clients) > 20:  # forget the stalest
            oldest = min(self.mcp_clients, key=lambda k: self.mcp_clients[k]["last"])
            self.mcp_clients.pop(oldest)

    # ── permissions ──
    def require(self, perm: Optional[str] = None) -> None:
        if not self.perms["enabled"]:
            raise PermissionDenied(
                "The user has paused AI control of the radio (MCP kill switch is on). Tell them it's "
                "paused; they can turn it back on in the LLM ACCESS panel of the radio GUI.")
        if perm and not self.perms.get(perm, False):
            raise PermissionDenied(
                f"The user hasn't allowed the assistant to {PERM_LABELS.get(perm, perm)}. Tell them; "
                "they can allow it in the LLM ACCESS panel of the radio GUI.")

    def cap_volume(self, level: int) -> tuple[int, bool]:
        cap = int(self.perms.get("max_volume", 100))
        return (cap, True) if level > cap else (level, False)

    def set_perms(self, changes: dict, src: str) -> dict:
        changed = []
        for k, v in changes.items():
            if k not in DEFAULT_PERMS:
                raise ValueError(f"Unknown permission '{k}'.")
            v = max(0, min(100, int(v))) if k == "max_volume" else bool(v)
            if self.perms[k] != v:
                self.perms[k] = v
                changed.append(f"{k}={'ON' if v is True else 'OFF' if v is False else v}")
        if changed:
            if "enabled" in changes:
                self.note(src, "MCP CONTROL RESUMED" if self.perms["enabled"] else "MCP KILL SWITCH ENGAGED",
                          "info" if self.perms["enabled"] else "warn")
            rest = [c for c in changed if not c.startswith("enabled=")]
            if rest:
                self.note(src, "LLM ACCESS " + " ".join(rest))
            self.save()
            self.publish()
        return dict(self.perms)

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
            "mcp": {"calls": self.mcp_calls, "last": self.mcp_last, "profile": self.tool_profile,
                    "clients": sorted(self.mcp_clients.values(), key=lambda c: -c["last"])[:8]},
            "permissions": self.perms, "auth": self.auth,
            "library": self.library.snapshot(),
            "schedule": self.scheduler.snapshot(),
            "recording": self.recorder.snapshot(),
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
        nxt = self.scheduler.next_event()
        if nxt:
            d["next_scheduled"] = nxt
        recs = self.recorder.active_brief()
        if recs:
            d["recording"] = recs
        limits = {k: v for k, v in self.perms.items() if v is False}
        if self.perms["max_volume"] < 100:
            limits["max_volume"] = self.perms["max_volume"]
        if limits:
            d["user_limits"] = limits  # what the user has NOT allowed the assistant to do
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
        pool = {s.id: s for s in [*self.library.stations(), *filter(None, self.presets),
                                   *self.catalog.values()]}.values()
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
        self.library.on_play(st)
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

    async def set_volume(self, level: int, src: str, quiet: bool = False) -> None:
        self.volume = max(0, min(100, int(level)))
        if self.player:
            await self.player.set_volume(self.eff_volume())
        if not quiet:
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
                if self.station:
                    self.library.suspect(self.station)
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
                        demux = IcyDemux(metaint)
                        async for chunk in r.aiter_raw():
                            if self.session != session or not self.playing:
                                return
                            for title in demux.feed(chunk)[1]:
                                self._on_title(title)
                backoff = 2.0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.debug("icy: %s", e)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    def _on_meta(self, raw: bytes) -> None:
        self._on_title(parse_title(raw))

    def _on_title(self, title: str) -> None:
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
        self.scheduler.stop()
        self.library.stop()
        await self.recorder.stop_all("sys")
        if self.player:
            await self.player.stop()
        if self._http:
            await self._http.aclose()

