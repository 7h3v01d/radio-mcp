"""Favourites library + station health: probes streams, flags dead ones, finds working mirrors."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from dataclasses import asdict
from typing import TYPE_CHECKING, Optional

import httpx

if TYPE_CHECKING:
    from .core import Radio, Station

log = logging.getLogger("radio_mcp.library")

SLOW_S = 2.5          # first audio later than this = "slow"
PROBE_BYTES = 8192
PROBE_TIMEOUT = 8.0


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()


class Library:
    def __init__(self, radio: "Radio") -> None:
        self.radio = radio
        self.favs: dict[str, dict] = {}     # id -> {station, tags, note, added, plays, last_played}
        self.health: dict[str, dict] = {}   # id -> {state, checked, latency_ms, error, fails}
        self.interval_h = 12.0
        self.auto_repair = False
        self.checking = False
        self._task: Optional[asyncio.Task] = None
        self._suspects: set[str] = set()

    # ── persistence ──
    def load(self, d: dict) -> None:
        from .core import Station
        for f in d.get("favorites", []):
            with contextlib.suppress(Exception):
                st = Station.from_dict(f["station"])
                self.favs[st.id] = {**f, "station": st}
        self.health = {k: v for k, v in d.get("health", {}).items() if isinstance(v, dict)}

    def dump(self) -> dict:
        return {"favorites": [{**f, "station": asdict(f["station"])} for f in self.favs.values()],
                "health": self.health}

    # ── queries ──
    def stations(self) -> list["Station"]:
        return [f["station"] for f in self.favs.values()]

    def all_tags(self) -> list[str]:
        return sorted({t for f in self.favs.values() for t in f["tags"]})

    def entry(self, f: dict, brief: bool = False) -> dict:
        st = f["station"]
        h = self.health.get(st.id, {})
        d = {**(st.brief() if brief else asdict(st)), "fav_tags": f["tags"], "plays": f["plays"],
             "health": h.get("state", "unknown")}
        if f.get("note"):
            d["note"] = f["note"]
        if not brief:
            d.update(added=f["added"], last_played=f.get("last_played"), health_info=h)
        return d

    def list(self, tag: str = "", query: str = "", brief: bool = False) -> list[dict]:
        tag, q = tag.strip().lower(), query.strip().lower()
        out = []
        for f in self.favs.values():
            st = f["station"]
            if tag and tag not in f["tags"]:
                continue
            if q and q not in st.name.lower() and q not in st.tags.lower() and q not in " ".join(f["tags"]):
                continue
            out.append(f)
        out.sort(key=lambda f: (-f["plays"], f["station"].name.lower()))
        return [self.entry(f, brief) for f in out]

    def find(self, target: str) -> Optional[dict]:
        t = (target or "").strip()
        if t in self.favs:
            return self.favs[t]
        n = _norm(t)
        for f in self.favs.values():
            if _norm(f["station"].name) == n or f["station"].url == t:
                return f
        part = [f for f in self.favs.values() if n and n in _norm(f["station"].name)]
        return part[0] if len(part) == 1 else None

    def snapshot(self) -> dict:
        ids = set(self.favs) | {p.id for p in self.radio.presets if p}
        return {"favorites": self.list(), "tags": self.all_tags(), "checking": self.checking,
                "health": {i: self.health[i] for i in ids if i in self.health},
                "auto_repair": self.auto_repair}

    # ── changes ──
    @staticmethod
    def _tags(tags) -> list[str]:
        if isinstance(tags, str):
            tags = re.split(r"[,\s]+", tags)
        return sorted({t.strip().lower()[:24] for t in tags or [] if t and t.strip()})

    def add(self, st: "Station", tags=None, note: Optional[str] = "", src: str = "user") -> dict:
        note = note or ""
        f = self.favs.get(st.id)
        if f:
            f["tags"] = sorted(set(f["tags"]) | set(self._tags(tags)))
            if note:
                f["note"] = note[:200]
            self.radio.note(src, f"★ UPDATE {st.name}")
        else:
            f = {"station": st, "tags": self._tags(tags), "note": note[:200], "added": time.time(),
                 "plays": 0, "last_played": None}
            self.favs[st.id] = f
            self.radio.note(src, f"★ ADD {st.name}")
            if st.id not in self.health:
                self._spawn(self.check([st]))
        self.radio.catalog[st.id] = st
        self.radio.save()
        self.radio.publish()
        return self.entry(f)

    def remove(self, target: str, src: str = "user") -> "Station":
        f = self.find(target)
        if not f:
            raise ValueError(f"'{target}' is not in the favourites.")
        st = f["station"]
        del self.favs[st.id]
        self.radio.note(src, f"★ REMOVE {st.name}")
        self.radio.save()
        self.radio.publish()
        return st

    def set_tags(self, target: str, tags, note: Optional[str], src: str) -> dict:
        f = self.find(target)
        if not f:
            raise ValueError(f"'{target}' is not in the favourites.")
        f["tags"] = self._tags(tags)
        if note is not None:
            f["note"] = note[:200]
        self.radio.save()
        self.radio.publish()
        return self.entry(f)

    def on_play(self, st: "Station") -> None:
        f = self.favs.get(st.id)
        if f:
            f["plays"] += 1
            f["last_played"] = time.time()

    # ── health ──
    async def probe(self, url: str) -> dict:
        """Open the stream and read a little audio. Returns {state, latency_ms, error, content_type}."""
        t0 = time.monotonic()
        try:
            url = await self.radio.resolve_stream(url)
            async with httpx.AsyncClient(timeout=httpx.Timeout(PROBE_TIMEOUT), follow_redirects=True,
                                         headers={"User-Agent": "radio-mcp-healthcheck"}) as c:
                async with c.stream("GET", url) as r:
                    if r.status_code >= 400:
                        return {"state": "dead", "error": f"HTTP {r.status_code}"}
                    ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
                    got, first = 0, None
                    head = b""
                    async for chunk in r.aiter_raw():
                        if first is None:
                            first = time.monotonic() - t0
                        if len(head) < 512:
                            head += chunk[:512]
                        got += len(chunk)
                        if got >= PROBE_BYTES or time.monotonic() - t0 > PROBE_TIMEOUT:
                            break
            if got == 0:
                return {"state": "dead", "error": "no data"}
            is_hls = ".m3u8" in url.lower() or "mpegurl" in ctype
            if is_hls and not head.lstrip().startswith(b"#EXTM3U"):
                return {"state": "dead", "error": "bad HLS playlist"}
            if ctype == "text/html" or head.lstrip()[:15].lower().startswith((b"<!doctype", b"<html")):
                return {"state": "dead", "error": "web page, not audio", "content_type": ctype}
            lat = round((first or 0) * 1000)
            state = "slow" if (first or 0) > SLOW_S or (not is_hls and got < PROBE_BYTES // 2) else "ok"
            return {"state": state, "latency_ms": lat, "content_type": ctype}
        except httpx.TimeoutException:
            return {"state": "dead", "error": "timeout"}
        except Exception as e:  # DNS, refused, TLS…
            return {"state": "dead", "error": e.__class__.__name__}

    def _targets(self) -> list["Station"]:
        seen: dict[str, "Station"] = {}
        for st in [*self.stations(), *filter(None, self.radio.presets)]:
            seen.setdefault(st.id, st)
        return list(seen.values())

    async def check(self, stations: Optional[list["Station"]] = None, src: str = "sys") -> dict:
        """Probe stations (default: all favourites + presets). Returns {id: health}."""
        stations = stations if stations is not None else self._targets()
        if not stations:
            return {}
        self.checking = True
        for st in stations:
            prev = self.health.get(st.id, {})
            self.health[st.id] = {**prev, "state": "checking"}
        self.radio.publish()
        sem = asyncio.Semaphore(6)

        async def one(st):
            async with sem:
                res = await self.probe(st.url)
            prev = self.health.get(st.id, {})
            fails = prev.get("fails", 0) + 1 if res["state"] == "dead" else 0
            self.health[st.id] = {**res, "checked": time.time(), "fails": fails, "name": st.name}
            return st, res

        try:
            results = await asyncio.gather(*(one(s) for s in stations))
        finally:
            self.checking = False
        dead = [st for st, r in results if r["state"] == "dead"]
        if len(stations) > 1 or dead:
            ok = sum(1 for _, r in results if r["state"] != "dead")
            self.radio.note(src, f"HEALTH {ok}/{len(stations)} OK" + (f" · DEAD: {', '.join(s.name for s in dead)}"
                                                                      if dead else ""),
                            "warn" if dead else "info")
        if self.auto_repair:
            for st in dead:
                if st.id in self.favs or any(p and p.id == st.id for p in self.radio.presets):
                    with contextlib.suppress(Exception):
                        await self.repair(st.id, "sys")
        self.radio.save()
        self.radio.publish()
        return {st.id: self.health[st.id] for st, _ in results}

    def suspect(self, st: "Station") -> None:
        """The GUI reported a playback error: re-probe this station soon (once)."""
        if st.id in self._suspects:
            return
        self._suspects.add(st.id)

        async def later():
            try:
                await asyncio.sleep(3)
                await self.check([st])
            finally:
                self._suspects.discard(st.id)
        self._spawn(later())

    def _resolve_target(self, target: str) -> "Station":
        f = self.find(target)
        if f:
            return f["station"]
        from .core import PRESET_SLOTS
        m = re.fullmatch(r"(?:p|preset\s*)?(\d)", (target or "").strip(), re.I)
        if m and 1 <= int(m.group(1)) <= PRESET_SLOTS and self.radio.presets[int(m.group(1)) - 1]:
            return self.radio.presets[int(m.group(1)) - 1]
        for p in self.radio.presets:
            if p and (p.id == target or _norm(p.name) == _norm(target)):
                return p
        raise ValueError(f"'{target}' is not a favourite or preset.")

    async def repair(self, target: str, src: str = "user") -> dict:
        """Find a working stream for the same station in the directory and swap it in."""
        old = self._resolve_target(target)
        cands = await self.radio.search(query=old.name, limit=10)
        n = _norm(old.name)
        cands.sort(key=lambda c: (_norm(c.name) != n, -c.bitrate))
        tried = 0
        for c in cands:
            if c.url == old.url or (n not in _norm(c.name) and _norm(c.name) not in n):
                continue
            tried += 1
            res = await self.probe(c.url)
            if res["state"] == "dead":
                continue
            from .core import Station
            new = Station(old.id, old.name, c.url, old.country or c.country, old.tags or c.tags,
                          c.codec, c.bitrate, old.favicon or c.favicon, old.homepage or c.homepage, old.source)
            if old.id in self.favs:
                self.favs[old.id]["station"] = new
            self.radio.presets = [new if p and p.id == old.id else p for p in self.radio.presets]
            self.radio.catalog[old.id] = new
            if self.radio.station and self.radio.station.id == old.id:
                self.radio.station = new
            self.health[old.id] = {**res, "checked": time.time(), "fails": 0, "name": old.name,
                                   "repaired": time.time()}
            self.radio.note(src, f"REPAIR {old.name} → new stream ({c.codec or '?'} {c.bitrate or '?'}k)")
            self.radio.save()
            self.radio.publish()
            return {"repaired": True, "station": new.brief(), "old_url": old.url, "new_url": c.url}
        self.radio.note(src, f"REPAIR {old.name}: no working alternative found", "warn")
        return {"repaired": False, "station": old.brief(), "candidates_tried": tried,
                "hint": "No working stream with the same name was found. Try search_stations for a substitute."}

    # ── background ──
    def _spawn(self, coro) -> None:
        try:
            asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()

    def start(self) -> None:
        if self._task or self.interval_h <= 0:
            return
        self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        await asyncio.sleep(60)
        while True:
            with contextlib.suppress(Exception):
                await self.check()
            await asyncio.sleep(max(0.1, self.interval_h) * 3600)

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None
