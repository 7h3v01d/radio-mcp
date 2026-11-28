"""Run with:  python -m pytest -q"""
import json

import pytest

mcp_v2 = pytest.importorskip("mcp.server.mcpserver", reason="in-memory client tests need MCP SDK 2.x")
from mcp import Client  # noqa: E402

from radio_mcp import config as config_mod  # noqa: E402
from radio_mcp.config import Config  # noqa: E402
from radio_mcp.mcp_server import LITE_TOOLS, create_mcp  # noqa: E402

pytestmark = pytest.mark.anyio


def body(result) -> dict:
    return json.loads(result.content[0].text)


# ── engine ─────────────────────────────────────────────────────────
async def test_icy_title_parsing(radio):
    radio._on_meta(b"StreamTitle='Tycho - Awake';StreamUrl='';\0\0\0")
    assert radio.now_title == "Tycho - Awake"
    radio._on_meta(b"StreamTitle='Tycho - Awake';\0")  # same title again: no duplicate
    assert [h["title"] for h in radio.history] == ["Tycho - Awake"]


async def test_find_presets_names_and_urls(radio):
    assert (await radio.find("1")).name == radio.presets[0].name
    assert (await radio.find("preset 4")).name == radio.presets[3].name
    assert (await radio.find("secret agent")).name == "SomaFM Secret Agent"
    st = await radio.find("https://example.com/live.mp3")
    assert st.source == "url" and st.url.endswith("live.mp3")
    radio.presets[7] = None
    with pytest.raises(ValueError, match="empty"):
        await radio.find("8")


async def test_state_persists(radio):
    from radio_mcp.core import Radio
    await radio.set_volume(33, "test")
    radio.set_perms({"presets": False, "max_volume": 50}, "test")
    again = Radio()
    again.configure(metadata=False)
    again.load()
    assert again.volume == 33 and again.perms["presets"] is False and again.perms["max_volume"] == 50
    radio.set_perms({"presets": True, "max_volume": 100}, "test")


# ── MCP tools ──────────────────────────────────────────────────────
async def test_play_and_status_over_mcp(radio):
    async with Client(create_mcp(radio)) as c:
        r = await c.call_tool("play", {"station": "2"})
        assert not r.is_error and body(r)["tuned"]["name"] == radio.presets[1].name
        st = body(await c.call_tool("radio_status", {}))
        assert st["playing"] is True and st["audio"]["state"] == "no_output"
        assert "hint" in st  # tells the model to ask the user to open the GUI
    assert radio.mcp_calls == 2 and radio.mcp_clients


async def test_permission_denied_is_a_clear_tool_error(radio):
    radio.set_perms({"tune": False}, "test")
    try:
        async with Client(create_mcp(radio)) as c:
            r = await c.call_tool("play", {"station": "1"})
            assert r.is_error and "LLM ACCESS" in r.content[0].text
            assert not radio.playing
            st = body(await c.call_tool("radio_status", {}))
            assert st["user_limits"] == {"tune": False}
    finally:
        radio.set_perms({"tune": True}, "test")


async def test_volume_cap(radio):
    radio.set_perms({"max_volume": 40}, "test")
    try:
        async with Client(create_mcp(radio)) as c:
            out = body(await c.call_tool("set_volume", {"level": 95}))
            assert radio.volume == 40 and "Capped" in out["note"]
            body(await c.call_tool("set_volume", {"delta": -10}))
            assert radio.volume == 30
    finally:
        radio.set_perms({"max_volume": 100}, "test")


async def test_kill_switch_blocks_everything(radio):
    radio.set_perms({"enabled": False}, "test")
    try:
        async with Client(create_mcp(radio)) as c:
            for tool, args in (("radio_status", {}), ("now_playing", {}), ("stop", {})):
                r = await c.call_tool(tool, args)
                assert r.is_error and "kill switch" in r.content[0].text
    finally:
        radio.set_perms({"enabled": True}, "test")


async def test_annotations_and_lite_profile(radio):
    async with Client(create_mcp(radio)) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert len(tools) == 27
    assert tools["radio_status"].annotations.read_only_hint is True
    assert tools["play"].annotations.read_only_hint is False
    assert tools["clear_preset"].annotations.destructive_hint is True
    async with Client(create_mcp(radio, "lite")) as c:
        assert {t.name for t in (await c.list_tools()).tools} == LITE_TOOLS


# ── HTTP layer ─────────────────────────────────────────────────────
def _client(radio, **cfg):
    from fastapi.testclient import TestClient
    from radio_mcp.web import build_app
    c = Config(**cfg)
    radio.configure(metadata=False, auth=bool(c.token))
    return TestClient(build_app(radio, create_mcp(radio), c, load_state=False),
                      base_url=f"http://127.0.0.1:{c.port}")


def test_local_guard_blocks_rebinding_and_cross_site(radio):
    with _client(radio) as c:
        assert c.get("/api/health").status_code == 200
        assert c.get("/api/state", headers={"host": "evil.example:8765"}).status_code == 421
        assert c.post("/api/volume", json={"level": 99}, headers={"origin": "http://evil.example"}).status_code == 403
        assert c.post("/api/volume", json={"level": 20}, headers={"origin": "http://127.0.0.1:8765"}).status_code == 200


def test_token_auth(radio):
    with _client(radio, host="0.0.0.0", token="s3cret-token") as c:
        assert c.get("/").status_code == 200                       # GUI shell is public (shows login)
        assert c.get("/api/state").status_code == 401
        assert c.post("/mcp", json={}).status_code == 401
        ok = {"Authorization": "Bearer s3cret-token"}
        assert c.get("/api/state", headers=ok).status_code == 200
        assert c.post("/api/login", json={"token": "nope"}).status_code == 401
        assert c.post("/api/login", json={"token": "s3cret-token"}).status_code == 200
        assert c.get("/api/state").status_code == 200              # cookie now set


def test_permissions_and_connect_endpoints(radio):
    with _client(radio) as c:
        assert c.post("/api/permissions", json={"volume": False}).json()["volume"] is False
        assert c.post("/api/permissions", json={"bogus": True}).status_code == 400
        c.post("/api/permissions", json={"volume": True})
        snips = {s["id"]: s for s in c.get("/api/connect").json()["snippets"]}
        assert set(snips) == {"url", "json", "stdio", "dj", "python", "curl"}
        assert json.loads(snips["json"]["body"])["mcpServers"]["radio"]["url"].endswith("/mcp")


# ── config ─────────────────────────────────────────────────────────
def test_config_roundtrip():
    cfg = Config(port=9001, token="abc", tool_profile="lite")
    config_mod.save(cfg)
    back = config_mod.load()
    assert (back.port, back.token, back.tool_profile) == (9001, "abc", "lite")
    assert "Access token" in config_mod.CONFIG_PATH.read_text()  # commented file
    config_mod.save(Config())
