"""MCP surface: tools, resources and prompts that drive the shared Radio."""
from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

from mcp.types import ToolAnnotations

from .core import PermissionDenied, Radio

try:  # MCP Python SDK 2.x
    from mcp.server.mcpserver import Context, MCPServer as _Server
    from mcp.server.mcpserver.exceptions import ToolError
    MCP_V2 = True
except ImportError:  # SDK 1.x
    from mcp.server.fastmcp import Context, FastMCP as _Server
    from mcp.server.fastmcp.exceptions import ToolError
    MCP_V2 = False

LITE_TOOLS = {"radio_status", "search_stations", "play", "stop", "set_volume", "now_playing"}

INSTRUCTIONS = (
    "Controls RADIO//MCP, a live internet radio the user is listening to right now. "
    "Find stations with search_stations (genre tag, name or country), tune with play (station id from "
    "search, preset number 1-8, stream URL or name), and check radio_status: audio.state says whether "
    "sound is actually coming out. Follow any 'hint' in responses. The user controls what you may do; "
    "'user_limits' lists what is switched off, and a refused call means: tell the user, don't retry. "
    "Be considerate with volume."
)


def _ann(title: str, *, ro: bool = False, destructive: bool = False, idem: bool = False,
         open_world: bool = False) -> ToolAnnotations:
    """ToolAnnotations across SDK versions (snake_case in 2.x, camelCase in 1.x)."""
    if "read_only_hint" in ToolAnnotations.model_fields:
        return ToolAnnotations(title=title, read_only_hint=ro, destructive_hint=destructive,
                               idempotent_hint=idem, open_world_hint=open_world)
    return ToolAnnotations(title=title, readOnlyHint=ro, destructiveHint=destructive,
                           idempotentHint=idem, openWorldHint=open_world)


def client_of(ctx: Optional[Context]) -> dict:
    """Best-effort identity of the calling MCP client, for the GUI's CONNECT panel."""
    name, version, transport, sid = "MCP client", "", "in-process", None
    try:
        rc = ctx.request_context
        params = getattr(rc.session, "client_params", None)
        info = getattr(params, "client_info", None) or getattr(params, "clientInfo", None)
        if info is not None:
            name, version = info.name or name, getattr(info, "version", "") or ""
        req = getattr(rc, "request", None)
        headers = getattr(req, "headers", None)
        if headers is not None:
            transport = "http"
            sid = headers.get("mcp-session-id")
            if headers.get("x-radio-bridge"):
                transport = "stdio→http"
        else:
            transport = "stdio"
        key = f"{name}|{version}|{transport}|{sid or ''}"  # stateless clients have no session id
    except Exception:
        key = name
    return {"key": key, "name": name, "version": version, "transport": transport}


def create_mcp(radio: Radio, profile: str = "full") -> _Server:
    mcp = _Server("radio-mcp", instructions=INSTRUCTIONS)

    def enter(ctx: Optional[Context], tool: str, perm: Optional[str] = None, *, quiet: bool = False) -> None:
        radio.mcp_touch(tool, client_of(ctx))
        try:
            radio.require(perm)
        except PermissionDenied as e:
            radio.note("mcp", f"DENIED {tool}: {perm or 'paused'}", "warn")
            radio.publish()
            raise ToolError(str(e)) from None
        if quiet:
            radio.publish()

    def ok(**kw: Any) -> dict:
        return {"ok": True, **kw, "status": radio.status_for_llm()}

    async def find(target: str):
        try:
            return await radio.find(target)
        except (ValueError, RuntimeError) as e:
            raise ToolError(str(e)) from None

    # ── read-only ────────────────────────────────────────────────────
    @mcp.tool(title="Radio status", annotations=_ann("Radio status", ro=True, idem=True))
    async def radio_status(ctx: Context) -> dict:
        """Current radio state: tuned station, whether audio is really audible
        (audio.state = playing | buffering | blocked | error | idle | no_output), now-playing title,
        volume, active preset, sleep timer and any user_limits. Call this when unsure."""
        enter(ctx, "radio_status", quiet=True)
        return radio.status_for_llm()

    @mcp.tool(title="Now playing", annotations=_ann("Now playing", ro=True, idem=True))
    async def now_playing(ctx: Context) -> dict:
        """What's on right now: station, current track/show title from the stream metadata
        (not every station sends titles), stream genre/bitrate, and the last few titles."""
        enter(ctx, "now_playing", quiet=True)
        return {
            "playing": radio.playing,
            "station": radio.station.brief() if radio.station else None,
            "title": radio.now_title or None,
            "stream": radio.stream_meta or None,
            "recent_titles": [h["title"] for h in list(radio.history)[::-1][:5]],
        }

    @mcp.tool(title="Track history", annotations=_ann("Track history", ro=True, idem=True))
    async def track_history(ctx: Context, limit: int = 15) -> dict:
        """Titles heard recently (newest first), with station name and unix timestamp."""
        enter(ctx, "track_history", quiet=True)
        return {"tracks": list(radio.history)[::-1][: max(1, min(100, limit))]}

    @mcp.tool(title="List presets", annotations=_ann("List presets", ro=True, idem=True))
    async def list_presets(ctx: Context) -> dict:
        """The 8 preset slots and which one is active. Empty slots are marked empty."""
        enter(ctx, "list_presets", quiet=True)
        return {"presets": [{"slot": i + 1, **(p.brief() if p else {"empty": True})}
                            for i, p in enumerate(radio.presets)],
                "active_preset": radio.active_preset()}

    @mcp.tool(title="Search stations", annotations=_ann("Search stations", ro=True, idem=True, open_world=True))
    async def search_stations(ctx: Context, query: str = "", tag: str = "", country: str = "",
                              limit: int = 10) -> dict:
        """Search ~50k internet radio stations (Radio Browser directory), most popular first.
        query: words in the station name, e.g. "BBC", "triple j", "jazz fm".
        tag: genre/style, e.g. "jazz", "techno", "news", "classical", "lofi".
        country: ISO code ("AU", "GB", "US") or English name.
        Returns station ids for play() / save_preset()."""
        enter(ctx, "search_stations", "search")
        if not (query or tag or country):
            raise ToolError("Provide at least one of query, tag or country.")
        label = " ".join(x for x in (query, f"#{tag}" if tag else "", country) if x)
        try:
            res = await radio.search(query, tag, country, limit)
        except RuntimeError as e:
            local = radio.local_matches(query or tag)[:limit] if (query or tag) else []
            radio.note("mcp", f"SEARCH “{label}”: directory offline", "warn")
            radio.publish()
            return {"ok": False, "error": str(e), "local_matches": [s.brief() for s in local]}
        radio.note("mcp", f"SEARCH “{label}” → {len(res)} hits")
        radio.publish()
        return {"ok": True, "count": len(res), "stations": [s.brief() for s in res]}

    # ── playback ─────────────────────────────────────────────────────
    @mcp.tool(title="Play station", annotations=_ann("Play station", open_world=True))
    async def play(ctx: Context, station: str) -> dict:
        """Tune and start playing. `station` may be a station id from search_stations, a preset
        number "1"-"8", a direct stream URL (.pls/.m3u ok), or a station name (matched against
        presets and known stations first, then the directory)."""
        enter(ctx, "play", "tune")
        st = await find(station)
        await radio.play(st, "mcp")
        await asyncio.sleep(0.8)  # let the GUI report the real audio state
        return ok(tuned=st.brief())

    @mcp.tool(title="Stop", annotations=_ann("Stop", idem=True))
    async def stop(ctx: Context) -> dict:
        """Stop playback. The station stays tuned; use resume to start again."""
        enter(ctx, "stop", "tune")
        await radio.stop("mcp")
        return ok()

    @mcp.tool(title="Resume", annotations=_ann("Resume", idem=True, open_world=True))
    async def resume(ctx: Context) -> dict:
        """Resume the last tuned station."""
        enter(ctx, "resume", "tune")
        try:
            await radio.resume("mcp")
        except ValueError as e:
            raise ToolError(str(e)) from None
        return ok()

    @mcp.tool(title="Next / previous preset", annotations=_ann("Next / previous preset", open_world=True))
    async def step_preset(ctx: Context, direction: str = "next") -> dict:
        """Jump to the next or previous filled preset ("next" | "previous"), like a seek button."""
        enter(ctx, "step_preset", "tune")
        try:
            st = await radio.step(-1 if direction.lower().startswith("p") else 1, "mcp")
        except ValueError as e:
            raise ToolError(str(e)) from None
        return ok(tuned=st.brief())

    @mcp.tool(title="Set volume", annotations=_ann("Set volume", idem=True))
    async def set_volume(ctx: Context, level: Optional[int] = None, delta: Optional[int] = None) -> dict:
        """Set volume 0-100 absolutely (`level`) or relatively (`delta`, e.g. -10 = a bit quieter).
        Unmutes if muted. The user may have set a maximum the assistant can't exceed."""
        enter(ctx, "set_volume", "volume")
        if level is None and delta is None:
            raise ToolError("Pass level (0-100) or delta (e.g. +10 / -10).")
        target = level if level is not None else radio.volume + int(delta)
        target, capped = radio.cap_volume(max(0, min(100, int(target))))
        if radio.muted:
            await radio.set_mute(False, "mcp")
        await radio.set_volume(target, "mcp")
        extra = {"note": f"Capped at {target}: the user limits assistant volume to {target}."} if capped else {}
        return ok(**extra)

    @mcp.tool(title="Mute", annotations=_ann("Mute", idem=True))
    async def mute(ctx: Context, muted: bool = True) -> dict:
        """Mute (true) or unmute (false) without changing the volume level."""
        enter(ctx, "mute", "volume")
        await radio.set_mute(muted, "mcp")
        return ok()

    # ── presets / timer / display ────────────────────────────────────
    @mcp.tool(title="Save preset", annotations=_ann("Save preset", destructive=True, idem=True))
    async def save_preset(ctx: Context, slot: int, station: Optional[str] = None) -> dict:
        """Store a station into preset slot 1-8 (replaces what's there). `station` accepts the same
        forms as play(); omit it to store the currently tuned station."""
        enter(ctx, "save_preset", "presets")
        st = await find(station) if station else radio.station
        if not st:
            raise ToolError("Nothing is tuned; pass a station.")
        try:
            radio.save_preset(slot, st, "mcp")
        except ValueError as e:
            raise ToolError(str(e)) from None
        return ok(saved={"slot": slot, **st.brief()})

    @mcp.tool(title="Clear preset", annotations=_ann("Clear preset", destructive=True, idem=True))
    async def clear_preset(ctx: Context, slot: int) -> dict:
        """Empty preset slot 1-8."""
        enter(ctx, "clear_preset", "presets")
        try:
            radio.clear_preset(slot, "mcp")
        except ValueError as e:
            raise ToolError(str(e)) from None
        return ok()

    @mcp.tool(title="Sleep timer", annotations=_ann("Sleep timer", idem=True))
    async def set_sleep_timer(ctx: Context, minutes: float) -> dict:
        """Stop playback automatically after N minutes. 0 cancels the timer."""
        enter(ctx, "set_sleep_timer", "sleep")
        radio.set_sleep(minutes, "mcp")
        return ok()

    @mcp.tool(title="Show message", annotations=_ann("Show message"))
    async def show_message(ctx: Context, text: str, seconds: float = 10) -> dict:
        """Flash a short message on the radio's front-panel display, like a DJ ticker
        (a song fact, a greeting). Max 200 characters, 2-120 seconds."""
        enter(ctx, "show_message", "messages")
        radio.show_message(text, seconds, "mcp")
        return {"ok": True}

    # ── resources & prompts ──────────────────────────────────────────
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
        return (f"Act as my radio DJ. Find a station that fits the mood '{mood}' with search_stations, "
                "play it, check radio_status to confirm audio is playing, then use show_message to put "
                "a one-line intro on the display. Leave the volume alone unless I ask.")

    if profile == "lite":
        for name in [t for t in _tool_names(mcp) if t not in LITE_TOOLS]:
            _remove_tool(mcp, name)
    return mcp


def _tool_names(mcp) -> list[str]:
    tm = getattr(mcp, "_tool_manager", None)
    if tm is not None and hasattr(tm, "_tools"):
        return list(tm._tools)
    return [t.name for t in asyncio.run(mcp.list_tools())]


def _remove_tool(mcp, name: str) -> None:
    if hasattr(mcp, "remove_tool"):
        mcp.remove_tool(name)
    else:  # SDK 1.x
        mcp._tool_manager._tools.pop(name, None)
