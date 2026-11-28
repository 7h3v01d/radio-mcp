"""radio-mcp command line.

    radio-mcp                     start the radio (GUI + REST + MCP)
    radio-mcp --stdio             MCP over stdio (bridges to a running radio if there is one)
    radio-mcp dj ["request"]      chat with a local Ollama model that drives the radio
    radio-mcp doctor              check everything, with fixes
    radio-mcp connect [target]    print setup snippets: url | json | stdio | dj | python | curl
    radio-mcp init                write ~/.radio-mcp/config.toml
    radio-mcp config [set K V]    show or change settings
    radio-mcp token [new|clear]   manage the access token

  quick control (talks to the running radio):
    status · play <preset|name|url> · stop · resume · next · prev · vol <0-100|+N|-N>
    mute · unmute · sleep <min> · say "<text>" · search <query> · mcp on|off

  favourites & health:
    fav [ls [tag]] · fav add [station] [--tags a,b] · fav rm <name> · check [name] · repair <name>

  alarms & schedule (local time):
    alarm 06:30 [station] [--days weekdays] [--vol 30] [--fade 60] [--stop-after 90] [--label "Wake up"]
    alarm 22:00 --kind stop --days daily            bedtime stop
    alarm 20:00 "BBC World Service" --kind record --stop-after 60      scheduled recording
    schedule [ls] · schedule rm <id> · schedule on|off <id>

  recording:
    rec [minutes] [station] · rec stop [id] · rec ls
"""
from __future__ import annotations

import argparse
import logging
import sys
import threading
import webbrowser

import httpx

from . import config as config_mod
from .config import VERSION, Config

CTL = {"status", "play", "stop", "resume", "next", "prev", "vol", "volume", "mute", "unmute",
       "sleep", "say", "search", "mcp", "fav", "favs", "favorites", "favourites", "check", "repair",
       "alarm", "schedule", "alarms", "rec"}
COMMANDS = {"serve", "dj", "doctor", "connect", "init", "config", "token", "help", "version"} | CTL
A, D, R, G, X = ("\033[38;5;214m", "\033[2m", "\033[31m", "\033[32m", "\033[0m") if sys.stdout.isatty() else ("",) * 5


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv and argv[0] in COMMANDS else "serve"
    rest = argv[1:] if argv and argv[0] in COMMANDS else argv
    if cmd == "help":
        print(__doc__)
        return 0
    if cmd == "version":
        print(f"radio-mcp {VERSION}")
        return 0
    if cmd == "serve":
        return serve(rest)
    if cmd == "dj":
        from .dj import main as dj_main
        return dj_main(rest)
    if cmd == "doctor":
        from .doctor import run
        return run()
    if cmd == "connect":
        return connect(rest)
    if cmd == "init":
        return init(rest)
    if cmd == "config":
        return config_cmd(rest)
    if cmd == "token":
        return token_cmd(rest)
    return ctl(cmd, rest)


# ─────────────────────────────────────────────────────────── serve ──
def serve(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="radio-mcp", description="Start the radio: GUI + REST + MCP.",
                                 epilog="Other commands: dj, doctor, connect, init, config, token, status, play… "
                                        "(radio-mcp help)")
    ap.add_argument("--host", help="listen address (config: host)")
    ap.add_argument("--port", type=int, help="port (config: port)")
    ap.add_argument("--stdio", action="store_true", help="MCP over stdin/stdout for apps that launch servers")
    ap.add_argument("--output", choices=["browser", "mpv"], help="where audio plays (config: output)")
    ap.add_argument("--tools", choices=["full", "lite"], help="MCP tool set (config: tool_profile)")
    ap.add_argument("--no-metadata", action="store_true", help="don't read now-playing titles")
    ap.add_argument("--no-open", action="store_true", help="don't open the GUI in a browser")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)

    logging.basicConfig(stream=sys.stderr, level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log = logging.getLogger("radio-mcp")
    for noisy in ("httpx", "httpcore", "httpx2", "httpcore2"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    cfg = config_mod.load(create=not a.stdio)
    for k, v in (("host", a.host), ("port", a.port), ("output", a.output), ("tool_profile", a.tools)):
        if v is not None:
            setattr(cfg, k, v)
    if a.no_metadata:
        cfg.metadata = False

    if not cfg.is_local and not cfg.token:  # secure by default on the LAN
        cfg.token = config_mod.new_token()
        disk = config_mod.load()
        disk.token = cfg.token
        config_mod.save(disk)
        print(f"\n  {A}LAN mode: generated an access token{X} (saved to {config_mod.CONFIG_PATH}):\n"
              f"  {cfg.token}\n", file=sys.stderr)

    from .bridge import radio_running, run_bridge

    if a.stdio and radio_running(cfg):
        log.info("radio already running at %s: bridging stdio to it", cfg.base_url)
        run_bridge(cfg)
        return 0
    if not a.stdio and radio_running(cfg):
        print(f"RADIO//MCP is already running at {cfg.base_url}/", file=sys.stderr)
        if cfg.open_browser and not a.no_open:
            webbrowser.open(f"{cfg.base_url}/")
        return 0

    from .core import Radio
    from .mcp_server import create_mcp
    from .web import build_app

    radio = Radio()
    try:
        radio.apply_config(cfg)
    except RuntimeError as e:
        print(f"{R}! {e}{X}", file=sys.stderr)
        return 1
    mcp = create_mcp(radio, cfg.tool_profile)
    app = build_app(radio, mcp, cfg)

    import uvicorn

    if not a.stdio:
        if not _port_free(cfg.host, cfg.port):
            print(f"{R}! Port {cfg.port} is in use by another program.{X} "
                  f"Try: radio-mcp --port {cfg.port + 1}   (or radio-mcp config set port {cfg.port + 1})",
                  file=sys.stderr)
            return 1
        _banner(cfg)
        if cfg.open_browser and not a.no_open:
            threading.Timer(1.2, webbrowser.open, args=(f"{cfg.base_url}/",)).start()
        uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="warning")
        return 0

    import anyio

    async def run_stdio() -> None:
        gui = _port_free(cfg.host, cfg.port)
        if not gui:
            log.warning("port %s is busy (not a radio): MCP over stdio only, no GUI", cfg.port)
        server = None
        async with anyio.create_task_group() as tg:
            if gui:
                server = uvicorn.Server(uvicorn.Config(app, host=cfg.host, port=cfg.port, log_level="warning"))
                server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
                tg.start_soon(server.serve)
                log.info("GUI → %s/", cfg.base_url)
            else:
                radio.load()
                radio.start_background()
            try:
                await mcp.run_stdio_async()
            finally:
                if server:
                    server.should_exit = True
                else:
                    await radio.shutdown()

    anyio.run(run_stdio)
    return 0


def _port_free(host: str, port: int) -> bool:
    import socket
    fam = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(fam, socket.SOCK_STREAM) as s:
        if sys.platform != "win32":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def _banner(cfg: Config) -> None:
    lines = [
        f"{A}RADIO//MCP{X} v{VERSION}",
        f"  GUI      {cfg.base_url}/",
        f"  MCP      {cfg.mcp_url}" + (f"   {D}(Bearer token required){X}" if cfg.token else ""),
        f"  Tools    {cfg.tool_profile}   ·   Output {cfg.output}   ·   "
        + ("this computer only" if cfg.is_local else f"{A}LAN{X}"),
        f"  {D}Config   {config_mod.CONFIG_PATH}{X}",
        f"  {D}Setup snippets: radio-mcp connect   ·   Health check: radio-mcp doctor   ·   Ctrl+C to stop{X}",
    ]
    print("\n" + "\n".join(lines) + "\n", file=sys.stderr)


# ───────────────────────────────────────────────── setup commands ──
def connect(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="radio-mcp connect", description="Print ready-to-paste setup snippets.")
    ap.add_argument("target", nargs="?", help="url | json | stdio | dj | python | curl  (default: all)")
    ap.add_argument("--hide-token", action="store_true", help="mask the token in the output")
    a = ap.parse_args(argv)
    from .connect import render_text
    print(render_text(config_mod.load(), a.target, reveal=not a.hide_token))
    return 0


def init(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="radio-mcp init", description="Write a commented config.toml.")
    ap.add_argument("--force", action="store_true", help="overwrite an existing config")
    ap.add_argument("--lan", action="store_true", help="listen on the LAN (0.0.0.0) with a new token")
    a = ap.parse_args(argv)
    if config_mod.CONFIG_PATH.exists() and not a.force:
        print(f"Config already exists: {config_mod.CONFIG_PATH}  (use --force to reset)")
        return 0
    cfg = Config()
    if a.lan:
        cfg.host, cfg.token = "0.0.0.0", config_mod.new_token()
    path = config_mod.save(cfg)
    print(f"{G}Wrote{X} {path}")
    if a.lan:
        print(f"LAN mode on. Token: {cfg.token}")
    return 0


def config_cmd(argv: list[str]) -> int:
    cfg = config_mod.load()
    if not argv or argv[0] == "show":
        print(f"{D}{config_mod.CONFIG_PATH}{'' if config_mod.CONFIG_PATH.exists() else '  (not created yet)'}{X}")
        for k, v in config_mod.as_dict(cfg).items():
            if k == "token":
                v = "set" if v else "none"
            print(f"  {k:<14} {v}")
        return 0
    if argv[0] == "path":
        print(config_mod.CONFIG_PATH)
        return 0
    if argv[0] == "set" and len(argv) == 3:
        key, raw = argv[1], argv[2]
        disk = config_mod.load()
        if not hasattr(disk, key) or key.startswith("_"):
            print(f"{R}Unknown setting '{key}'.{X} Settings: {', '.join(config_mod.as_dict(disk))}")
            return 1
        cur = getattr(disk, key)
        try:
            val = (raw.lower() in ("1", "true", "yes", "on")) if isinstance(cur, bool) else \
                int(raw) if isinstance(cur, int) else float(raw) if isinstance(cur, float) else raw
        except ValueError:
            print(f"{R}'{raw}' is not a valid value for {key}.{X}")
            return 1
        setattr(disk, key, val)
        config_mod.save(disk)
        print(f"{G}Set{X} {key} = {val}  {D}(restart the radio to apply){X}")
        return 0
    print("Usage: radio-mcp config [show | path | set <key> <value>]")
    return 1


def token_cmd(argv: list[str]) -> int:
    disk = config_mod.load()
    sub = argv[0] if argv else "show"
    if sub == "show":
        print(disk.token or "(no token: auth disabled)")
    elif sub == "new":
        disk.token = config_mod.new_token()
        config_mod.save(disk)
        print(f"{G}New token:{X} {disk.token}\n{D}Restart the radio, then update your MCP apps "
              f"(radio-mcp connect prints fresh snippets).{X}")
    elif sub == "clear":
        if disk.host not in config_mod.LOOPBACK:
            print(f"{R}Refusing:{X} the radio listens on the LAN ({disk.host}); a token is required there.")
            return 1
        disk.token = ""
        config_mod.save(disk)
        print("Token cleared (auth disabled). Restart the radio to apply.")
    else:
        print("Usage: radio-mcp token [show | new | clear]")
        return 1
    return 0


# ─────────────────────────────────────────────────────── quick control ──
def ctl(cmd: str, argv: list[str]) -> int:
    cfg = config_mod.load()
    base, h = cfg.base_url, cfg.auth_headers()

    def call(method: str, path: str, body=None):
        r = httpx.request(method, base + path, json=body, headers=h, timeout=15)
        if r.status_code >= 400:
            detail = r.json().get("detail") if r.headers.get("content-type", "").startswith("application/json") else r.text
            raise SystemExit(f"{R}! {detail}{X}")
        return r.json()

    arg = " ".join(argv).strip()
    try:
        if cmd == "status":
            return _print_status(call("GET", "/api/state"))
        if cmd == "play":
            if not arg:
                call("POST", "/api/resume")
            else:
                r = call("POST", "/api/play", {"target": arg})
                print(f"▶ {r['station']['name']}")
            return 0
        if cmd in ("stop", "resume"):
            call("POST", f"/api/{cmd}")
            return 0
        if cmd in ("next", "prev"):
            r = call("POST", "/api/step", {"direction": 1 if cmd == "next" else -1})
            print(f"▶ {r['station']['name']}")
            return 0
        if cmd in ("vol", "volume"):
            st = call("GET", "/api/state")
            if not arg:
                print(st["volume"])
                return 0
            lvl = st["volume"] + int(arg) if arg[0] in "+-" else int(arg)
            call("POST", "/api/volume", {"level": max(0, min(100, lvl))})
            print(f"volume {max(0, min(100, lvl))}")
            return 0
        if cmd in ("mute", "unmute"):
            call("POST", "/api/mute", {"muted": cmd == "mute"})
            return 0
        if cmd == "sleep":
            call("POST", "/api/sleep", {"minutes": float(arg or 0)})
            return 0
        if cmd == "say":
            call("POST", "/api/message", {"text": arg, "seconds": 12})
            return 0
        if cmd == "search":
            r = httpx.get(base + "/api/search", params={"q": arg, "limit": 15}, headers=h, timeout=20).json()
            if not r.get("ok"):
                print(f"{D}{r.get('error')}{X}")
            for s in r.get("stations", []):
                print(f"  {s['id']:<12} {s['name'][:48]:<48} {D}{s.get('country', '')} {s.get('tags', '')[:30]}{X}")
            print(f"{D}play one with: radio-mcp play <id>{X}")
            return 0
        if cmd in ("fav", "favs", "favorites", "favourites"):
            sub, rest = (argv[0] if argv else "ls"), " ".join(argv[1:]).strip()
            if sub in ("ls", "list"):
                r = call("GET", "/api/favorites" + (f"?tag={rest}" if rest else ""))
                if not r["favorites"]:
                    print(f"{D}No favourites yet. Add what's playing with: radio-mcp fav add{X}")
                led = {"ok": G + "●" + X, "slow": A + "●" + X, "dead": R + "●" + X}
                for f in r["favorites"]:
                    tags = " ".join("#" + t for t in f["fav_tags"])
                    print(f"  {led.get(f['health'], D + '○' + X)} {f['name'][:44]:<44} {D}{tags}  ▶{f['plays']}{X}")
                return 0
            if sub == "add":
                tags = ""
                if "--tags" in argv:
                    i = argv.index("--tags")
                    tags = " ".join(argv[i + 1:])
                    rest = " ".join(argv[1:i]).strip()
                r = call("POST", "/api/favorites", {"target": rest or None, "tags": tags})
                print(f"★ {r['favorite']['name']}")
                return 0
            if sub in ("rm", "remove", "del"):
                r = call("POST", "/api/favorites/remove", {"target": rest})
                print(f"removed {r['removed']['name']}")
                return 0
            print("Usage: radio-mcp fav [ls [tag] | add [station] [--tags a,b] | rm <name>]")
            return 1
        if cmd == "check":
            print(f"{D}probing streams…{X}")
            r = call("POST", "/api/health/check", {"target": arg} if arg else None)
            st = call("GET", "/api/state")
            for i, hh in r["results"].items():
                col = {"ok": G, "slow": A, "dead": R}.get(hh["state"], D)
                extra = hh.get("error") or (f"{hh['latency_ms']} ms" if hh.get("latency_ms") is not None else "")
                print(f"  {col}{hh['state']:<5}{X} {hh.get('name', i)[:44]:<44} {D}{extra}{X}")
            if any(hh["state"] == "dead" for hh in r["results"].values()):
                print(f"{D}fix one with: radio-mcp repair <name>{X}")
            return 0
        if cmd == "repair":
            r = call("POST", "/api/health/repair", {"target": arg})
            print(f"{G}repaired{X} {r['station']['name']}" if r["repaired"] else f"{A}{r['hint']}{X}")
            return 0
        if cmd == "alarm":
            import argparse
            ap = argparse.ArgumentParser(prog="radio-mcp alarm")
            ap.add_argument("time")
            ap.add_argument("station", nargs="*")
            ap.add_argument("--days", default="once", help="once | daily | weekdays | weekends | mon,wed,fri")
            ap.add_argument("--vol", type=int)
            ap.add_argument("--fade", type=int, default=60)
            ap.add_argument("--stop-after", type=int, default=0, metavar="MIN")
            ap.add_argument("--label", default="")
            ap.add_argument("--kind", default="alarm", choices=["alarm", "show", "record", "stop"])
            ap.add_argument("--date", default="")
            o = ap.parse_args(argv)
            r = call("POST", "/api/schedule", {"time": o.time, "kind": o.kind, "days": o.days,
                                                "station": " ".join(o.station), "minutes": o.stop_after,
                                                "volume": o.vol, "fade": o.fade, "label": o.label, "date": o.date})
            e = r["entry"]
            print(f"⏰ {e['kind']} {e['time']} {e['days']}  {e.get('station', '')}  {D}next: {e.get('next', '-')}  id {e['id']}{X}")
            if e.get("warning"):
                print(f"{A}! {e['warning']}{X}")
            return 0
        if cmd in ("schedule", "alarms"):
            sub, rest = (argv[0] if argv else "ls"), " ".join(argv[1:]).strip()
            if sub in ("rm", "remove", "del"):
                call("POST", "/api/schedule/remove", {"id": rest})
                print("removed")
                return 0
            if sub in ("on", "off"):
                call("POST", "/api/schedule/enable", {"id": rest, "enabled": sub == "on"})
                print(f"{rest} {sub}")
                return 0
            r = call("GET", "/api/schedule")
            if not r["entries"]:
                print(f"{D}Nothing scheduled. Example: radio-mcp alarm 06:30 jazz --days weekdays{X}")
            for e in r["entries"]:
                flag = G + "on " + X if e["enabled"] else D + "off" + X
                print(f"  {e['id']}  {flag} {e['kind']:<6} {e['time']} {e['days']:<14} {e.get('station', '')[:28]:<28}"
                      f" {D}{e.get('label', '')} {('next ' + e['next']) if e.get('next') else ''}{X}")
            if r.get("warning"):
                print(f"{A}! {r['warning']}{X}")
            return 0
        if cmd == "rec":
            sub = argv[0] if argv else ""
            if sub == "stop":
                r = call("POST", "/api/record/stop", {"id": " ".join(argv[1:])})
                for x in r["stopped"]:
                    print(f"■ {x['station']} → {x['file']}")
                return 0
            if sub in ("ls", "list"):
                r = call("GET", "/api/recordings")
                for x in r["active"]:
                    print(f"  {R}●{X} {x['station']}  {x['elapsed_s'] // 60} min  {x['bytes'] / 1e6:.1f} MB")
                for f in [f for f in r["files"] if not f["recording"]]:
                    print(f"  {f['file'][:60]:<60} {D}{f['bytes'] / 1e6:6.1f} MB  {f['tracks']} tracks{X}")
                print(f"{D}{r['folder']}{X}")
                return 0
            minutes, target = 60.0, argv
            if argv and argv[0].replace(".", "", 1).isdigit():
                minutes, target = float(argv[0]), argv[1:]
            r = call("POST", "/api/record/start", {"target": " ".join(target) or None, "minutes": minutes})
            x = r["recording"]
            print(f"{R}●{X} recording {x['station']} for {minutes:g} min → {x['file']}")
            return 0
        if cmd == "mcp":
            if arg not in ("on", "off"):
                print("Usage: radio-mcp mcp on|off   (off = kill switch: assistants can't see or control the radio)")
                return 1
            call("POST", "/api/permissions", {"enabled": arg == "on"})
            print("MCP control " + ("enabled" if arg == "on" else "DISABLED (kill switch on)"))
            return 0
    except httpx.ConnectError:
        print(f"{R}! The radio isn't running at {base}.{X} Start it with: radio-mcp", file=sys.stderr)
        return 1
    except ValueError:
        print(f"{R}! Bad value: {arg}{X}", file=sys.stderr)
        return 1
    return 1


def _print_status(s: dict) -> int:
    st = s.get("station") or {}
    a = s["audio"]
    state = "ON AIR" if s["playing"] and a["state"] == "playing" else ("TUNED (" + a["state"] + ")" if s["playing"] else "STOPPED")
    print(f"{A}{state}{X}  {st.get('name', '—')}")
    if s.get("now_playing"):
        print(f"  ♪ {s['now_playing']}")
    print(f"  volume {s['volume']}{' (muted)' if s['muted'] else ''}  ·  preset {s.get('active_preset') or '-'}"
          f"  ·  MCP {'on' if s['permissions']['enabled'] else 'OFF'}  ·  {s['mcp']['calls']} MCP calls")
    nxt = (s.get("schedule") or {}).get("next")
    if nxt:
        print(f"  ⏰ next: {nxt['kind']} {nxt['when']}  {nxt.get('label', '')}")
    for x in (s.get("recording") or {}).get("active", []):
        print(f"  {R}●{X} recording {x['station']} ({x['elapsed_s'] // 60} min)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
