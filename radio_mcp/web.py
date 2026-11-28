"""HTTP surface: GUI, REST + SSE, the /mcp endpoint, and the security layer in front of them."""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
from dataclasses import asdict
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import connect as connect_mod
from .config import VERSION, Config
from .core import Radio
from .mcp_server import MCP_V2

STATIC = Path(__file__).parent / "static"
COOKIE = "rmcp_token"
PUBLIC_PATHS = ("/", "/favicon.ico", "/api/health", "/api/login")


# ───────────────────────────────────────────────────────── security ──
class Guard:
    """Pure-ASGI middleware (streaming-safe).

    * Host check when bound to loopback: blocks DNS-rebinding attacks from web pages.
    * Origin check on state-changing REST calls: blocks cross-site form/fetch tricks.
    * Bearer token (header, cookie or ?token=) when a token is configured.
    """

    def __init__(self, app, cfg: Config):
        self.app, self.cfg = app, cfg
        p = cfg.port
        self.hosts = {f"127.0.0.1:{p}", f"localhost:{p}", f"[::1]:{p}", "127.0.0.1", "localhost", "[::1]"}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        path, method = scope["path"], scope["method"]
        host = headers.get("host", "")

        if self.cfg.is_local and host not in self.hosts:
            return await _deny(send, 421, "Bad Host header (DNS-rebinding protection).")
        origin = headers.get("origin")
        if origin and method not in ("GET", "HEAD", "OPTIONS") and path.startswith("/api/"):
            if urlparse(origin).netloc != host:
                return await _deny(send, 403, "Cross-origin request refused.")
        if self.cfg.token and not (path in PUBLIC_PATHS or path.startswith("/static/")):
            if not self._authorized(headers, scope.get("query_string", b"")):
                return await _deny(send, 401, "Token required. Send 'Authorization: Bearer <token>'.",
                                   {"www-authenticate": "Bearer"})
        return await self.app(scope, receive, send)

    def _authorized(self, headers: dict, qs: bytes) -> bool:
        tok = self.cfg.token.encode()
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer ") and hmac.compare_digest(auth[7:].strip().encode(), tok):
            return True
        if "cookie" in headers:
            c = SimpleCookie()
            with contextlib.suppress(Exception):
                c.load(headers["cookie"])
            if COOKIE in c and hmac.compare_digest(c[COOKIE].value.encode(), tok):
                return True
        q = parse_qs(qs.decode("latin-1")).get("token")
        return bool(q) and hmac.compare_digest(q[0].encode(), tok)


async def _deny(send, status: int, detail: str, extra: Optional[dict] = None) -> None:
    body = json.dumps({"detail": detail}).encode()
    hdrs = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    hdrs += [(k.encode(), v.encode()) for k, v in (extra or {}).items()]
    await send({"type": "http.response.start", "status": status, "headers": hdrs})
    await send({"type": "http.response.body", "body": body})


# ─────────────────────────────────────────────────────────── models ──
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


class FavReq(BaseModel):
    target: Optional[str] = None
    tags: str = ""
    note: Optional[str] = None


class SchedReq(BaseModel):
    time: str
    kind: str = "alarm"
    days: str = "once"
    station: str = ""
    minutes: int = 0
    volume: Optional[int] = None
    fade: int = 60
    label: str = ""
    date: str = ""


class IdReq(BaseModel):
    id: str = ""
    enabled: bool = True


class RecReq(BaseModel):
    target: Optional[str] = None
    minutes: float = 60


class LoginReq(BaseModel):
    token: str


# ────────────────────────────────────────────────────────────── app ──
def build_app(radio: Radio, mcp, cfg: Config, *, load_state: bool = True) -> FastAPI:
    if MCP_V2:
        mcp_app = mcp.streamable_http_app(host=cfg.host)  # also creates mcp.session_manager
    else:
        mcp.settings.host = cfg.host
        mcp_app = mcp.streamable_http_app()

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        if load_state:
            radio.load()
            radio.start_background()
        async with mcp.session_manager.run():
            yield
        await radio.shutdown()

    app = FastAPI(title="RADIO//MCP", version=VERSION, lifespan=lifespan,
                  docs_url="/api/docs", redoc_url=None, openapi_url="/api/openapi.json")

    async def guard(coro):
        try:
            return await coro
        except (ValueError, RuntimeError) as e:
            raise HTTPException(400, str(e))

    # ── pages & meta ──
    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/health")
    async def health():
        return {"ok": True, "app": "radio-mcp", "version": VERSION, "auth": bool(cfg.token),
                "playing": radio.playing, "mcp_enabled": radio.perms["enabled"]}

    @app.post("/api/login")
    async def login(r: LoginReq):
        if not cfg.token or not hmac.compare_digest(r.token.strip().encode(), cfg.token.encode()):
            raise HTTPException(401, "Wrong token.")
        resp = JSONResponse({"ok": True})
        resp.set_cookie(COOKIE, cfg.token, httponly=True, samesite="strict", max_age=31536000, path="/")
        return resp

    @app.post("/api/logout")
    async def logout():
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE, path="/")
        return resp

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

    # ── transport ──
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
        await guard(radio.resume("gui"))
        return {"ok": True}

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

    # ── presets / timer / display ──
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

    # ── control & connect ──
    # ── favourites & health ──
    @app.get("/api/favorites")
    async def api_favs(tag: str = "", q: str = ""):
        return {"favorites": radio.library.list(tag, q), "tags": radio.library.all_tags()}

    @app.post("/api/favorites")
    async def api_fav_add(r: FavReq):
        async def go():
            st = await radio.find(r.target) if r.target else radio.station
            if not st:
                raise ValueError("Nothing tuned to add.")
            return {"ok": True, "favorite": radio.library.add(st, r.tags, r.note, "gui")}
        return await guard(go())

    @app.post("/api/favorites/update")
    async def api_fav_update(r: FavReq):
        try:
            return {"ok": True, "favorite": radio.library.set_tags(r.target or "", r.tags, r.note, "gui")}
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/favorites/remove")
    async def api_fav_rm(r: PlayReq):
        try:
            return {"ok": True, "removed": radio.library.remove(r.target, "gui").brief()}
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/health/check")
    async def api_check(r: Optional[FavReq] = None):
        async def go():
            sts = [await radio.find(r.target)] if r and r.target else None
            return {"ok": True, "results": await radio.library.check(sts, "gui")}
        return await guard(go())

    @app.post("/api/health/repair")
    async def api_repair(r: PlayReq):
        return await guard(radio.library.repair(r.target, "gui"))

    # ── schedule ──
    @app.get("/api/schedule")
    async def api_sched():
        return radio.scheduler.snapshot()

    @app.post("/api/schedule")
    async def api_sched_add(r: SchedReq):
        try:
            return {"ok": True, "entry": radio.scheduler.add(r.kind, r.time, r.days, r.station, r.minutes,
                                                             r.volume, r.fade, r.label, r.date, "gui")}
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/schedule/remove")
    async def api_sched_rm(r: IdReq):
        try:
            return {"ok": True, "removed": radio.scheduler.remove(r.id, "gui")}
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/schedule/enable")
    async def api_sched_en(r: IdReq):
        try:
            return {"ok": True, "entry": radio.scheduler.set_enabled(r.id, r.enabled, "gui")}
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/schedule/test")
    async def api_sched_test(r: IdReq):
        """Fire an entry right now (try an alarm before relying on it)."""
        try:
            e = radio.scheduler.find(r.id)
            await radio.scheduler.fire(e)
        except (ValueError, RuntimeError) as ex:
            raise HTTPException(400, str(ex))
        return {"ok": True}

    # ── recordings ──
    @app.get("/api/recordings")
    async def api_recs():
        return {"active": radio.recorder.active_brief(), "files": radio.recorder.list_files(100),
                "folder": str(radio.recorder.dir)}

    @app.post("/api/record/start")
    async def api_rec_start(r: RecReq):
        async def go():
            st = await radio.find(r.target) if r.target else radio.station
            if not st:
                raise ValueError("Nothing tuned to record.")
            return {"ok": True, "recording": await radio.recorder.start(st, r.minutes, "gui")}
        return await guard(go())

    @app.post("/api/record/stop")
    async def api_rec_stop(r: Optional[IdReq] = None):
        return {"ok": True, "stopped": await guard(radio.recorder.stop(r.id if r else "", "gui"))}

    @app.get("/api/recordings/file/{name}")
    async def api_rec_file(name: str, download: bool = True):
        try:
            p = radio.recorder.path_for(name)
        except (ValueError, FileNotFoundError):
            raise HTTPException(404, "No such recording")
        return FileResponse(p, filename=p.name if download else None,
                            content_disposition_type="attachment" if download else "inline")

    @app.post("/api/recordings/delete")
    async def api_rec_del(r: IdReq):
        try:
            radio.recorder.delete(r.id, "gui")
        except FileNotFoundError:
            raise HTTPException(404, "No such recording")
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True}

    @app.get("/api/permissions")
    async def get_perms():
        return radio.perms

    @app.post("/api/permissions")
    async def set_perms(changes: dict):
        try:
            return radio.set_perms(changes, "gui")
        except (ValueError, TypeError) as e:
            raise HTTPException(400, str(e))

    @app.get("/api/connect")
    async def api_connect(reveal: bool = False):
        return {"profile": radio.tool_profile, "auth": bool(cfg.token),
                "snippets": connect_mod.snippets(cfg, reveal)}

    @app.get("/api/tools")
    async def api_tools():
        tools = await mcp.list_tools()
        tools = getattr(tools, "tools", tools)
        out = []
        for t in tools:
            a = getattr(t, "annotations", None)
            ro = getattr(a, "read_only_hint", None)
            if ro is None:
                ro = getattr(a, "readOnlyHint", None)
            out.append({"name": t.name, "title": getattr(t, "title", None) or t.name,
                        "description": (t.description or "").split("\n")[0], "read_only": bool(ro)})
        return out

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    app.mount("/", mcp_app)  # last: provides /mcp
    app.add_middleware(Guard, cfg=cfg)
    return app

