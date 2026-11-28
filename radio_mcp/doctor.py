"""`radio-mcp doctor`: checks the whole chain and says how to fix what's broken."""
from __future__ import annotations

import asyncio
import importlib.metadata as md
import os
import shutil
import socket
import sys
from pathlib import Path

import httpx

from . import config as config_mod
from .client import is_connect_error, mcp_connect, root_cause

COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
G, Y, R, D, A, X = (("\033[32m", "\033[33m", "\033[31m", "\033[2m", "\033[38;5;214m", "\033[0m")
                    if COLOR else ("",) * 6)


class Report:
    def __init__(self):
        self.fails = 0
        self.warns = 0

    def ok(self, label, msg="", fix=""):
        print(f"  {G}✓{X} {label:<18} {msg}")

    def warn(self, label, msg, fix=""):
        self.warns += 1
        print(f"  {Y}!{X} {label:<18} {msg}" + (f"\n    {D}→ {fix}{X}" if fix else ""))

    def fail(self, label, msg, fix=""):
        self.fails += 1
        print(f"  {R}✗{X} {label:<18} {msg}" + (f"\n    {D}→ {fix}{X}" if fix else ""))

    def section(self, title):
        print(f"\n{A}{title}{X}")


def _port_free(host: str, port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1" if host in ("0.0.0.0", "") else host, port))
            return True
        except OSError:
            return False


def run() -> int:
    rep = Report()
    cfg = config_mod.load()
    print(f"{A}RADIO//MCP doctor{X}  v{config_mod.VERSION}")

    # ── install ──
    rep.section("Install")
    v = sys.version_info
    (rep.ok if v >= (3, 11) else rep.fail)("Python", f"{v.major}.{v.minor}.{v.micro}  {D}{sys.executable}{X}",
                                           "" if v >= (3, 11) else "Python 3.11 or newer is required")
    for pkg in ("mcp", "fastapi", "uvicorn", "httpx"):
        try:
            rep.ok(pkg, md.version(pkg))
        except md.PackageNotFoundError:
            rep.fail(pkg, "not installed", "pip install -r requirements.txt  (or rerun the installer)")

    # ── config ──
    rep.section("Config")
    if config_mod.CONFIG_PATH.exists():
        rep.ok("config.toml", str(config_mod.CONFIG_PATH))
    else:
        rep.warn("config.toml", "not created yet (defaults in use)", "radio-mcp init")
    rep.ok("listen", f"{cfg.host}:{cfg.port}" + ("  (this computer only)" if cfg.is_local else "  (LAN)"))
    if not cfg.is_local and not cfg.token:
        rep.fail("token", "listening on the LAN without a token", "radio-mcp token new")
    else:
        rep.ok("token", "set" if cfg.token else f"none {D}(fine on 127.0.0.1){X}")
    rep.ok("tool profile", cfg.tool_profile)

    # ── radio ──
    rep.section("Radio")
    running = False
    try:
        h = httpx.get(f"{cfg.base_url}/api/health", timeout=2).json()
        running = h.get("app") == "radio-mcp"
    except Exception:
        h = {}
    if running:
        rep.ok("server", f"running v{h.get('version')} at {cfg.base_url}/")
        if not h.get("mcp_enabled", True):
            rep.warn("MCP control", "kill switch is ON: assistants are locked out", "radio-mcp mcp on  (or the GUI)")
        try:
            st = httpx.get(f"{cfg.base_url}/api/state", headers=cfg.auth_headers(), timeout=3)
            st.raise_for_status()
            a = st.json()["audio"]
            if a["output"] == "mpv":
                rep.ok("audio output", "mpv (headless)")
            elif a["clients"]:
                (rep.ok if a["state"] != "blocked" else rep.warn)(
                    "audio output", f"{a['clients']} GUI tab(s), state={a['state']}",
                    "press ARM in the GUI once" if a["state"] == "blocked" else "")
            else:
                rep.warn("audio output", "no GUI tab open: nothing will be audible", f"open {cfg.base_url}/")
            full = st.json()
            nxt = (full.get("schedule") or {}).get("next")
            if nxt:
                rep.ok("schedule", f"next: {nxt['kind']} {nxt['when']}")
            if (full.get("schedule") or {}).get("warning"):
                rep.warn("alarms", "alarms play through the GUI tab, and none is armed",
                         "keep a GUI tab open and armed, or: radio-mcp config set output mpv")
            dead = [f["name"] for f in (full.get("library") or {}).get("favorites", []) if f.get("health") == "dead"]
            if dead:
                rep.warn("favourites", f"{len(dead)} dead stream(s): {', '.join(dead[:3])}",
                         "radio-mcp repair <name>   (or REPAIR in the GUI)")
        except httpx.HTTPStatusError as e:
            rep.fail("REST API", f"HTTP {e.response.status_code}",
                     "token mismatch: check config.toml" if e.response.status_code == 401 else "")
        except Exception as e:
            rep.fail("REST API", str(e))
        try:
            n = asyncio.run(_mcp_probe(cfg))
            rep.ok("MCP handshake", f"{n} tools at {cfg.mcp_url}")
        except Exception as e:
            c = root_cause(e)
            rep.fail("MCP handshake", f"{type(c).__name__}: {c}"[:160])
    elif _port_free(cfg.host, cfg.port):
        rep.warn("server", "not running", "start it with: radio-mcp")
    else:
        rep.fail("server", f"port {cfg.port} is used by another program",
                 "pick another port: radio-mcp config set port 8766")
    rdir = Path(cfg.recordings_dir).expanduser() if cfg.recordings_dir else config_mod.DATA_DIR / "recordings"
    try:
        rdir.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(rdir).free / 1e9
        (rep.ok if free > 2 else rep.warn)("recordings", f"{rdir} ({free:.0f} GB free)",
                                           "" if free > 2 else "low disk space: set recordings_dir to another drive")
    except OSError as e:
        rep.warn("recordings", f"{rdir}: {e.strerror}", "radio-mcp config set recordings_dir <folder>")
    if cfg.output == "mpv":
        (rep.ok if shutil.which("mpv") else rep.fail)("mpv", shutil.which("mpv") or "not found",
                                                      "" if shutil.which("mpv") else "install mpv or set output = \"browser\"")

    # ── network ──
    rep.section("Network")
    try:
        r = httpx.get("https://de1.api.radio-browser.info/json/stats", timeout=5,
                      headers={"User-Agent": f"radio-mcp/{config_mod.VERSION}"})
        r.raise_for_status()
        rep.ok("station directory", f"radio-browser.info reachable ({r.json().get('stations', '?')} stations)")
    except Exception as e:
        rep.warn("station directory", f"unreachable ({type(e).__name__})",
                 "search won't work; presets and stream URLs still do")

    # ── ollama ──
    rep.section("Ollama (optional, for `radio-mcp dj`)")
    try:
        tags = httpx.get(f"{cfg.ollama_url}/api/tags", timeout=3).json().get("models", [])
    except Exception as e:
        if is_connect_error(e):
            rep.warn("ollama", f"not reachable at {cfg.ollama_url}", "install from ollama.com and start it")
        else:
            rep.warn("ollama", f"error: {e}")
        tags = None
    if tags is not None:
        rep.ok("ollama", f"running at {cfg.ollama_url}, {len(tags)} model(s)")
        names = [m["name"] for m in tags]
        capable = []
        for name in names[:25]:
            try:
                info = httpx.post(f"{cfg.ollama_url}/api/show", json={"model": name}, timeout=5).json()
                caps = info.get("capabilities")
                if caps is None or "tools" in caps:  # older Ollama: no capability list → unknown
                    capable.append(name if caps is not None else name + "?")
            except Exception:
                pass
        if capable:
            rep.ok("tool models", ", ".join(capable))
        else:
            rep.warn("tool models", "none of your models can call tools", "ollama pull qwen2.5:7b")
        want = cfg.ollama_model
        have = any(n == want or n.split(":")[0] == want for n in names)
        if have:
            rep.ok("dj model", want)
        else:
            rep.warn("dj model", f"{want} is not installed", f"ollama pull {want}   (or: radio-mcp config set ollama_model <name>)")

    print()
    if rep.fails:
        print(f"{R}{rep.fails} problem(s){X} to fix, {rep.warns} warning(s).")
    elif rep.warns:
        print(f"{G}Working.{X} {rep.warns} warning(s) above, all optional or easy fixes.")
    else:
        print(f"{G}All good.{X}")
    return 1 if rep.fails else 0


async def _mcp_probe(cfg) -> int:
    async with mcp_connect(cfg.mcp_url, cfg.auth_headers() or None) as (list_tools, _):
        t = await list_tools()
        return len(getattr(t, "tools", t))
