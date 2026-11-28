"""Record streams to disk: clean audio (ICY metadata stripped) + a tracklist sidecar."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import secrets
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import httpx

from .config import DATA_DIR

if TYPE_CHECKING:
    from .core import Radio, Station

log = logging.getLogger("radio_mcp.recorder")

MAX_PARALLEL = 3
AUDIO_EXT = {".mp3", ".aac", ".ogg", ".opus", ".flac", ".ts", ".m4a", ".audio"}
CTYPE_EXT = {"audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/aac": ".aac", "audio/aacp": ".aac",
             "audio/x-aac": ".aac", "audio/ogg": ".ogg", "application/ogg": ".ogg", "audio/opus": ".opus",
             "audio/flac": ".flac", "audio/x-flac": ".flac", "audio/mp4": ".m4a", "video/mp2t": ".ts"}


def safe_name(s: str) -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", s).strip(" .")
    return re.sub(r"\s+", " ", s)[:60] or "stream"


class Recorder:
    def __init__(self, radio: "Radio") -> None:
        self.radio = radio
        self.dir = DATA_DIR / "recordings"
        self.max_minutes = 240
        self.active: dict[str, dict] = {}

    def configure(self, folder: str, max_minutes: int) -> None:
        self.dir = Path(folder).expanduser() if folder else DATA_DIR / "recordings"
        self.max_minutes = max(1, int(max_minutes))

    # ── views ──
    def _pub(self, rec: dict) -> dict:
        now = time.time()
        return {"id": rec["id"], "station": rec["station"].name, "file": rec["stem"] if rec["path"].suffix == ".audio" else rec["path"].name,
                "status": rec["status"], "started": rec["started"], "until": rec["until"],
                "elapsed_s": round((rec.get("ended") or now) - rec["started"]),
                "remaining_s": max(0, round(rec["until"] - now)) if rec["status"] == "recording" else 0,
                "bytes": rec["bytes"], "tracks": len(rec["titles"]), "label": rec.get("label", "")}

    def active_brief(self) -> list[dict]:
        return [self._pub(r) for r in self.active.values()]

    def snapshot(self) -> dict:
        return {"active": self.active_brief(), "dir": str(self.dir), "max_minutes": self.max_minutes}

    def list_files(self, limit: int = 50) -> list[dict]:
        if not self.dir.is_dir():
            return []
        busy = {r["path"].name for r in self.active.values()}
        out = []
        for p in self.dir.iterdir():
            if p.suffix.lower() not in AUDIO_EXT or not p.is_file():
                continue
            info: dict = {}
            side = p.with_suffix(".json")
            if side.exists():
                with contextlib.suppress(Exception):
                    info = json.loads(side.read_text(encoding="utf-8"))
            st = p.stat()
            out.append({"file": p.name, "bytes": st.st_size, "modified": st.st_mtime,
                        "station": info.get("station", {}).get("name", ""),
                        "started": info.get("started"), "duration_s": info.get("duration_s"),
                        "tracks": len(info.get("tracks", [])), "recording": p.name in busy,
                        "has_tracklist": p.with_suffix(".txt").exists()})
        out.sort(key=lambda d: -d["modified"])
        return out[:limit]

    def path_for(self, name: str) -> Path:
        """Resolve a file name inside the recordings folder; refuses anything outside it."""
        if not name or "/" in name or "\\" in name or name.startswith("."):
            raise ValueError("Invalid file name.")
        base = self.dir.resolve()
        p = (base / name).resolve()
        if p.parent != base or not p.is_file() or p.suffix.lower() not in AUDIO_EXT | {".txt", ".json"}:
            raise FileNotFoundError(name)
        return p

    def delete(self, name: str, src: str = "user") -> None:
        p = self.path_for(name)
        if p.suffix.lower() not in AUDIO_EXT:
            raise ValueError("Only recordings can be deleted.")
        if any(r["path"] == p for r in self.active.values()):
            raise ValueError("That recording is still running. Stop it first.")
        for q in (p, p.with_suffix(".txt"), p.with_suffix(".json")):
            with contextlib.suppress(FileNotFoundError):
                q.unlink()
        self.radio.note(src, f"REC DELETE {name}")
        self.radio.publish()

    # ── control ──
    async def start(self, st: "Station", minutes: float = 60, src: str = "user", label: str = "") -> dict:
        if len(self.active) >= MAX_PARALLEL:
            raise ValueError(f"Already recording {MAX_PARALLEL} streams; stop one first.")
        if any(r["station"].id == st.id for r in self.active.values()):
            raise ValueError(f"Already recording {st.name}.")
        minutes = max(0.1, min(float(minutes or 60), self.max_minutes))
        self.dir.mkdir(parents=True, exist_ok=True)
        url = await self.radio.resolve_stream(st.url)
        hls = ".m3u8" in url.lower()
        if hls and not shutil.which("ffmpeg"):
            raise ValueError("This station uses HLS; recording it needs ffmpeg installed.")
        stamp = datetime.now().strftime("%Y-%m-%d %H%M")
        stem = f"{stamp} {safe_name(st.name)}"
        n = 2
        while any(self.dir.glob(f"{glob_escape(stem)}.*")):
            stem = f"{stamp} {safe_name(st.name)} ({n})"
            n += 1
        rec = {"id": secrets.token_hex(3), "station": st, "url": url, "stem": stem,
               "path": self.dir / f"{stem}{'.ts' if hls else '.audio'}", "started": time.time(),
               "until": time.time() + minutes * 60, "bytes": 0, "titles": [], "status": "recording",
               "label": label, "src": src, "ctype": ""}
        self.active[rec["id"]] = rec
        rec["task"] = asyncio.create_task(self._run_hls(rec) if hls else self._run(rec))
        self.radio.note(src, f"● REC {st.name} · {minutes:g} min")
        self.radio.publish()
        return self._pub(rec)

    def find(self, ident: str = "") -> list[dict]:
        if not ident:
            return list(self.active.values())
        hits = [r for r in self.active.values()
                if r["id"] == ident or ident.lower() in r["station"].name.lower()]
        if not hits:
            raise ValueError(f"No active recording '{ident}'.")
        return hits

    async def stop(self, ident: str = "", src: str = "user") -> list[dict]:
        recs = self.find(ident)
        out = []
        for r in recs:
            r["stopped_by"] = src
            r["task"].cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await r["task"]
            out.append(self._pub(r))
        return out

    async def stop_all(self, src: str = "sys") -> None:
        if self.active:
            await self.stop("", src)

    # ── workers ──
    async def _run(self, rec: dict) -> None:
        from .core import IcyDemux, UA
        fh = None
        tries = 0
        try:
            while time.time() < rec["until"]:
                try:
                    async with httpx.AsyncClient(timeout=httpx.Timeout(10, read=30), follow_redirects=True,
                                                 headers={"User-Agent": UA, "Icy-MetaData": "1"}) as c:
                        async with c.stream("GET", rec["url"]) as r:
                            r.raise_for_status()
                            ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
                            if ctype.startswith("text/html"):
                                raise ValueError("stream returned a web page")
                            if fh is None:
                                rec["ctype"] = ctype
                                ext = CTYPE_EXT.get(ctype, ".mp3" if "mpeg" in ctype else ".audio")
                                rec["path"] = rec["path"].with_suffix(ext)
                                fh = open(rec["path"], "wb")
                            demux = IcyDemux(int(r.headers.get("icy-metaint") or 0))
                            async for chunk in r.aiter_raw():
                                audio, titles = demux.feed(chunk)
                                if audio:
                                    fh.write(audio)
                                    rec["bytes"] += len(audio)
                                    tries = 0
                                for t in titles:
                                    if not rec["titles"] or rec["titles"][-1][1] != t:
                                        rec["titles"].append((time.time() - rec["started"], t))
                                if time.time() >= rec["until"]:
                                    break
                except (httpx.HTTPError, OSError, ValueError) as e:
                    tries += 1
                    if tries > 5:
                        rec["error"] = f"{e.__class__.__name__}: {e}"[:200]
                        break
                    self.radio.note("sys", f"REC {rec['station'].name}: reconnecting ({tries}/5)", "warn")
                    await asyncio.sleep(min(2 ** tries, 20))
            rec["status"] = "failed" if rec.get("error") and not rec["bytes"] else "done"
        except asyncio.CancelledError:
            rec["status"] = "stopped"
        finally:
            if fh:
                fh.close()
            self._finish(rec)

    async def _run_hls(self, rec: dict) -> None:
        secs = max(1, int(rec["until"] - time.time()))
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", rec["url"], "-t", str(secs),
            "-c", "copy", "-f", "mpegts", str(rec["path"]),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        try:
            while proc.returncode is None:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(proc.wait(), 2)
                with contextlib.suppress(OSError):
                    rec["bytes"] = rec["path"].stat().st_size
            rec["status"] = "done" if rec["bytes"] else "failed"
            if proc.returncode and not rec["bytes"]:
                err = (await proc.stderr.read()).decode(errors="replace")[-200:]
                rec["error"] = err.strip() or f"ffmpeg exit {proc.returncode}"
        except asyncio.CancelledError:
            rec["status"] = "stopped"
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), 5)
        finally:
            self._finish(rec)

    def _finish(self, rec: dict) -> None:
        rec["ended"] = time.time()
        self.active.pop(rec["id"], None)
        st = rec["station"]
        dur = rec["ended"] - rec["started"]
        if rec["bytes"]:
            with contextlib.suppress(Exception):
                lines = [f"{st.name} — recorded {datetime.fromtimestamp(rec['started']):%Y-%m-%d %H:%M}", ""]
                lines += [f"{int(o // 3600):d}:{int(o % 3600 // 60):02d}:{int(o % 60):02d}  {t}"
                          for o, t in rec["titles"]] or ["(the station sent no track titles)"]
                rec["path"].with_suffix(".txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
                rec["path"].with_suffix(".json").write_text(json.dumps({
                    "station": {"id": st.id, "name": st.name, "url": st.url, "country": st.country,
                                "tags": st.tags},
                    "file": rec["path"].name, "started": rec["started"], "duration_s": round(dur),
                    "bytes": rec["bytes"], "content_type": rec["ctype"], "label": rec.get("label", ""),
                    "started_by": rec["src"], "status": rec["status"],
                    "tracks": [{"offset_s": round(o), "title": t} for o, t in rec["titles"]],
                }, indent=1), encoding="utf-8")
        else:
            with contextlib.suppress(FileNotFoundError):
                rec["path"].unlink()
        mb = rec["bytes"] / 1e6
        if rec["status"] == "failed":
            self.radio.note("sys", f"REC FAILED {st.name}: {rec.get('error', 'no audio received')}", "error")
        else:
            self.radio.note(rec.get("stopped_by", "sys"),
                            f"■ REC {st.name} saved · {dur / 60:.1f} min · {mb:.1f} MB · {len(rec['titles'])} tracks")
        self.radio.publish()


def glob_escape(s: str) -> str:
    return re.sub(r"([*?\[])", r"[\1]", s)
