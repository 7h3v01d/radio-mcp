"""Alarms, timed shows, scheduled recordings and stop timers (local time)."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import secrets
import time
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from .core import Radio

log = logging.getLogger("radio_mcp.scheduler")

KINDS = ("alarm", "show", "record", "stop")
DAY_NAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
GRACE_S = 180        # a fire missed by more than this (PC asleep, radio off) is skipped
MAX_ENTRIES = 50


def parse_time(s: str) -> str:
    m = re.fullmatch(r"\s*(\d{1,2})(?::?(\d{2}))?\s*(am|pm)?\s*", (s or "").lower())
    if not m:
        raise ValueError(f"Time must look like 06:30, 6:30pm or 1830 (got '{s}').")
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ap:
        if not 1 <= h <= 12:
            raise ValueError("With am/pm the hour must be 1-12.")
        h = h % 12 + (12 if ap == "pm" else 0)
    if h > 23 or mi > 59:
        raise ValueError(f"Invalid time '{s}'.")
    return f"{h:02d}:{mi:02d}"


def parse_days(spec) -> list[int]:
    """'daily' | 'weekdays' | 'weekends' | 'once' | 'mon,wed,fri' | [0, 2, 4] → weekday ints (Mon=0); [] = once."""
    if spec is None or spec == "":
        return []
    if isinstance(spec, (list, tuple)):
        if all(isinstance(x, int) for x in spec):
            return sorted({x for x in spec if 0 <= x <= 6})
        spec = ",".join(map(str, spec))
    s = str(spec).lower().strip()
    presets = {"daily": range(7), "everyday": range(7), "every day": range(7), "weekdays": range(5),
               "workdays": range(5), "weekends": (5, 6), "weekend": (5, 6), "once": ()}
    if s in presets:
        return list(presets[s])
    out = set()
    for part in re.split(r"[,\s]+", s):
        if not part:
            continue
        rng = part.split("-")
        idx = [next((i for i, d in enumerate(DAY_NAMES) if p.startswith(d) or d.startswith(p[:3])), None)
               for p in rng]
        if None in idx or not part:
            raise ValueError(f"Unknown day '{part}'. Use daily, weekdays, weekends, once or mon,tue…")
        if len(idx) == 2:
            a, b = idx
            out |= set(range(a, b + 1)) if a <= b else set(range(a, 7)) | set(range(0, b + 1))
        else:
            out.add(idx[0])
    return sorted(out)


def describe_days(days: list[int], on: Optional[str]) -> str:
    if not days:
        return f"once {on}" if on else "once"
    if days == list(range(7)):
        return "daily"
    if days == list(range(5)):
        return "weekdays"
    if days == [5, 6]:
        return "weekends"
    return ",".join(DAY_NAMES[d] for d in days)


def next_fire(e: dict, after: float) -> Optional[float]:
    h, m = map(int, e["time"].split(":"))
    base = datetime.fromtimestamp(after)
    if not e["days"]:
        if e.get("date"):
            d = date.fromisoformat(e["date"])
            t = datetime(d.year, d.month, d.day, h, m).timestamp()
            return t if t > after else None
        return None
    for i in range(8):
        d = (base + timedelta(days=i)).date()
        if d.weekday() not in e["days"]:
            continue
        t = datetime(d.year, d.month, d.day, h, m).timestamp()
        if t > after:
            return t
    return None


class Scheduler:
    def __init__(self, radio: "Radio") -> None:
        self.radio = radio
        self.entries: list[dict] = []
        self._task: Optional[asyncio.Task] = None
        self._wake: Optional[asyncio.Event] = None
        self._fades: set[asyncio.Task] = set()

    # ── persistence ──
    def load(self, d: dict) -> None:
        self.entries = [e for e in d.get("schedule", []) if isinstance(e, dict) and e.get("kind") in KINDS]
        self._recompute()

    def dump(self) -> dict:
        return {"schedule": [{k: v for k, v in e.items() if k != "next"} for e in self.entries]}

    def _recompute(self) -> None:
        now = time.time()
        for e in self.entries:
            e["next"] = next_fire(e, now) if e.get("enabled", True) else None
            if not e["days"] and e["next"] is None and e.get("enabled"):
                e["enabled"] = False      # a one-off whose time has passed
        self._kick()

    def _kick(self) -> None:
        if self._wake:
            self._wake.set()

    # ── views ──
    def view(self, e: dict) -> dict:
        d = {k: e[k] for k in ("id", "kind", "time", "label", "enabled", "created_by") if k in e}
        d["days"] = describe_days(e["days"], e.get("date"))
        for k in ("station", "minutes", "volume", "fade"):
            if e.get(k) not in (None, ""):
                d[k] = e[k]
        if e.get("next"):
            d["next"] = datetime.fromtimestamp(e["next"]).strftime("%a %d %b %H:%M")
            d["next_ts"] = e["next"]
        return d

    def list(self) -> list[dict]:
        return [self.view(e) for e in sorted(self.entries, key=lambda e: (e.get("next") or 9e12, e["time"]))]

    def snapshot(self) -> dict:
        return {"entries": self.list(), "next": self.next_event(), "warning": self.inaudible_warning()}

    def next_event(self) -> Optional[dict]:
        live = [e for e in self.entries if e.get("enabled") and e.get("next")]
        if not live:
            return None
        e = min(live, key=lambda e: e["next"])
        v = self.view(e)
        return {"id": v["id"], "kind": v["kind"], "when": v["next"], "label": v.get("label") or v.get("station", ""),
                "in_min": round((e["next"] - time.time()) / 60)}

    def inaudible_warning(self) -> Optional[str]:
        if not any(e.get("enabled") and e["kind"] in ("alarm", "show") for e in self.entries):
            return None
        if self.radio.output != "browser":
            return None
        a = self.radio.audio_summary()
        if a["state"] in ("no_output", "blocked"):
            return ("Alarms play through the GUI tab. Keep a RADIO//MCP tab open and armed, "
                    "or set output = \"mpv\" for alarms without a browser.")
        return None

    def find(self, ident: str) -> dict:
        ident = (ident or "").strip()
        for e in self.entries:
            if e["id"] == ident:
                return e
        matches = [e for e in self.entries if ident and ident.lower() in (e.get("label") or "").lower()]
        if len(matches) == 1:
            return matches[0]
        raise ValueError(f"No schedule entry '{ident}'. Use list_schedule to see ids.")

    # ── changes ──
    def add(self, kind: str, at: str, days=None, station: str = "", minutes: float = 0,
            volume: Optional[int] = None, fade: int = 60, label: str = "", on_date: str = "",
            src: str = "user") -> dict:
        kind = (kind or "alarm").lower()
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}.")
        if len(self.entries) >= MAX_ENTRIES:
            raise ValueError(f"Schedule is full ({MAX_ENTRIES} entries). Remove some first.")
        e = {"id": secrets.token_hex(3), "kind": kind, "time": parse_time(at), "days": parse_days(days),
             "station": (station or "").strip(), "label": (label or "").strip()[:60],
             "enabled": True, "created_by": src, "created": time.time()}
        if kind == "record" and not e["station"]:
            raise ValueError("A scheduled recording needs a station.")
        if kind in ("show", "record"):
            e["minutes"] = max(1, min(24 * 60, int(minutes or 60)))
        elif kind == "alarm" and minutes:
            e["minutes"] = max(1, min(24 * 60, int(minutes)))   # auto-stop after N minutes
        if volume is not None and kind in ("alarm", "show"):
            v = max(0, min(100, int(volume)))
            if src == "mcp":                     # assistants stay under the user's volume cap
                v, _ = self.radio.cap_volume(v)
            e["volume"] = v
        if kind == "alarm":
            e["fade"] = max(0, min(600, int(fade)))
        if on_date:
            if e["days"]:
                raise ValueError("Give either repeating days or a single date, not both.")
            e["date"] = date.fromisoformat(on_date).isoformat()
        e["next"] = next_fire(e, time.time())
        if not e["days"] and not e.get("date"):       # 'once' without a date → the next occurrence
            nxt = datetime.fromtimestamp(time.time())
            h, m = map(int, e["time"].split(":"))
            t = nxt.replace(hour=h, minute=m, second=0, microsecond=0)
            if t.timestamp() <= time.time():
                t += timedelta(days=1)
            e["date"] = t.date().isoformat()
            e["next"] = t.timestamp()
        if e["next"] is None:
            raise ValueError("That date and time is already in the past.")
        self.entries.append(e)
        v = self.view(e)
        self.radio.note(src, f"SCHEDULE + {kind.upper()} {v['time']} {v['days']}"
                             + (f" · {e['station']}" if e["station"] else ""))
        self._changed()
        out = self.view(e)
        w = self.inaudible_warning()
        if w:
            out["warning"] = w
        return out

    def remove(self, ident: str, src: str = "user") -> dict:
        e = self.find(ident)
        self.entries.remove(e)
        self.radio.note(src, f"SCHEDULE − {e['kind'].upper()} {e['time']}")
        self._changed()
        return self.view(e)

    def set_enabled(self, ident: str, enabled: bool, src: str = "user") -> dict:
        e = self.find(ident)
        e["enabled"] = bool(enabled)
        if e["enabled"] and not e["days"]:
            nf = next_fire(e, time.time())
            if nf is None:
                e["enabled"] = False
                raise ValueError("That one-off entry is in the past. Add a new one instead.")
        e["next"] = next_fire(e, time.time()) if e["enabled"] else None
        self.radio.note(src, f"SCHEDULE {e['kind'].upper()} {e['time']} {'ON' if e['enabled'] else 'OFF'}")
        self._changed()
        return self.view(e)

    def _changed(self) -> None:
        self._kick()
        self.radio.save()
        self.radio.publish()

    # ── engine ──
    def start(self) -> None:
        if not self._task:
            self._wake = asyncio.Event()
            self._recompute()
            self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None
        for t in list(self._fades):
            t.cancel()

    async def _loop(self) -> None:
        while True:
            now = time.time()
            due = [e for e in self.entries if e.get("enabled") and e.get("next") and e["next"] <= now]
            for e in due:
                late = now - e["next"]
                if late <= GRACE_S:
                    with contextlib.suppress(Exception):
                        await self.fire(e)
                else:
                    self.radio.note("sched", f"SKIPPED {e['kind'].upper()} {e['time']} (missed by {late / 60:.0f} min)",
                                    "warn")
                e["next"] = next_fire(e, max(now, e["next"]))
                if not e["days"]:
                    e["enabled"] = False
                    e["next"] = None
            if due:
                self.radio.save()
                self.radio.publish()
            pending = [e["next"] for e in self.entries if e.get("enabled") and e.get("next")]
            wait = min([30.0] + [max(0.2, p - time.time()) for p in pending])
            self._wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), wait)   # wake early on any edit; 30 s cap survives clock jumps

    async def fire(self, e: dict) -> None:
        r = self.radio
        label = e.get("label") or e["kind"].upper()
        r.note("sched", f"⏰ {label} ({e['kind']} {e['time']})")
        if e["kind"] == "stop":
            await r.stop("sched")
            return
        if e["kind"] == "record":
            st = await r.find(e["station"])
            await r.recorder.start(st, e.get("minutes", 60), "sched", label=e.get("label", ""))
            return
        # alarm / show
        target = e.get("volume", r.volume)
        if e["station"]:
            st = await r.find(e["station"])
        elif r.station:
            st = r.station
        else:
            st = next((p for p in r.presets if p), None)
            if not st:
                raise ValueError("Nothing to play")
        fade = e.get("fade", 0) if e["kind"] == "alarm" else 0
        if r.muted:
            await r.set_mute(False, "sched")
        await r.set_volume(0 if fade else target, "sched", quiet=bool(fade))
        await r.play(st, "sched")
        if e.get("label"):
            r.show_message(f"⏰ {e['label']}", 20, "sched")
        if fade:
            t = asyncio.create_task(self._fade(target, fade))
            self._fades.add(t)
            t.add_done_callback(self._fades.discard)
        if e.get("minutes"):
            r.set_sleep(e["minutes"], "sched")

    async def _fade(self, target: int, secs: float) -> None:
        r = self.radio
        steps = max(1, min(int(secs), 60))
        expected = r.volume
        for i in range(1, steps + 1):
            await asyncio.sleep(secs / steps)
            if r.volume != expected or not r.playing:
                return          # someone touched the volume (or stopped): hand control back
            expected = round(target * i / steps)
            await r.set_volume(expected, "sched", quiet=True)
        r.note("sched", f"LEVEL {r.volume:03d} (fade-in done)")
        r.save()
