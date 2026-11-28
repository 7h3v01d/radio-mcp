"""v1.2: favourites + health, scheduler, recorder, IcyDemux, new MCP tools and REST endpoints."""
import asyncio
import json
import time
from datetime import datetime, timedelta

import pytest

from radio_mcp.core import IcyDemux, Station
from radio_mcp.scheduler import next_fire, parse_days, parse_time

pytestmark = pytest.mark.anyio

METAINT = 1000
AUDIO = bytes(range(256)) * 4  # recognisable pattern, no 'StreamTitle' inside


def icy_block(title: str) -> bytes:
    m = f"StreamTitle='{title}';".encode()
    m += b"\0" * (-len(m) % 16)
    return bytes([len(m) // 16]) + m


async def _serve(reader, writer, kind):
    try:
        req = await reader.readuntil(b"\r\n\r\n")
    except Exception:
        writer.close()
        return
    if kind == "html":
        writer.write(b"HTTP/1.0 200 OK\r\nContent-Type: text/html\r\n\r\n<!doctype html><html>nope</html>" + b" " * 9000)
        await writer.drain()
        writer.close()
        return
    if kind == "404":
        writer.write(b"HTTP/1.0 404 Not Found\r\nContent-Type: text/plain\r\n\r\nno")
        await writer.drain()
        writer.close()
        return
    want = b"icy-metadata: 1" in req.lower()
    hdr = b"HTTP/1.0 200 OK\r\nContent-Type: audio/mpeg\r\nicy-name: Test FM\r\n"
    if want:
        hdr += f"icy-metaint: {METAINT}\r\n".encode()
    writer.write(hdr + b"\r\n")
    n = 0
    try:
        while True:
            writer.write(AUDIO[:METAINT])
            if want:
                n += 1
                writer.write(icy_block(f"Artist - Song {n // 3}") if n % 3 == 1 else b"\0")
            await writer.drain()
            await asyncio.sleep(0.01)
    except Exception:
        pass


@pytest.fixture
async def streams():
    servers, urls = [], {}
    for kind in ("ok", "html", "404"):
        s = await asyncio.start_server(lambda r, w, k=kind: _serve(r, w, k), "127.0.0.1", 0)
        servers.append(s)
        urls[kind] = f"http://127.0.0.1:{s.sockets[0].getsockname()[1]}/stream"
    yield urls
    for s in servers:
        s.close()


# ── pure units ──
def test_icy_demux_splits_audio_and_titles():
    stream = b"".join(AUDIO[:METAINT] + (icy_block(f"T{i}") if i % 2 == 0 else b"\0") for i in range(6))
    d = IcyDemux(METAINT)
    audio, titles = bytearray(), []
    for i in range(0, len(stream), 333):            # awkward chunking across block boundaries
        a, t = d.feed(stream[i:i + 333])
        audio += a
        titles += t
    assert bytes(audio) == AUDIO[:METAINT] * 6
    assert titles == ["T0", "T2", "T4"]


def test_schedule_parsing():
    assert parse_time("6:30pm") == "18:30" and parse_time("0700") == "07:00" and parse_time("7") == "07:00"
    assert parse_days("weekdays") == [0, 1, 2, 3, 4]
    assert parse_days("Sat,sun") == [5, 6] and parse_days("fri-mon") == [0, 4, 5, 6]
    assert parse_days("once") == []
    with pytest.raises(ValueError):
        parse_time("25:00")
    with pytest.raises(ValueError):
        parse_days("funday")
    now = datetime(2026, 11, 27, 7, 0).timestamp()        # a Friday 07:00
    nxt = datetime.fromtimestamp(next_fire({"time": "06:30", "days": [0, 1, 2, 3, 4]}, now))
    assert (nxt.weekday(), nxt.hour, nxt.minute) == (0, 6, 30)   # skips the weekend → Monday


# ── library ──
async def test_favorites_persist_and_feed_find(radio):
    st = Station("abc123", "Night Jazz", "http://example.invalid/jazz", tags="jazz")
    radio.library.add(st, "late, Chill", "for reading")
    radio.library.add(st, "jazz")                       # second add merges tags
    f = radio.library.list()[0]
    assert f["fav_tags"] == ["chill", "jazz", "late"] and f["note"] == "for reading"
    assert (await radio.find("night jazz")).id == "abc123"
    radio.save()
    from radio_mcp.core import Radio
    again = Radio()
    again.configure(metadata=False)
    again.load()
    assert again.library.list(tag="late")[0]["name"] == "Night Jazz"
    again.library.remove("Night Jazz")
    assert again.library.list() == []


async def test_health_probe_states(radio, streams):
    lib = radio.library
    assert (await lib.probe(streams["ok"]))["state"] in ("ok", "slow")
    html = await lib.probe(streams["html"])
    assert html["state"] == "dead" and "web page" in html["error"]
    assert (await lib.probe(streams["404"])) == {"state": "dead", "error": "HTTP 404"}
    assert (await lib.probe("http://127.0.0.1:1/x"))["state"] == "dead"
    good = Station("good01", "Good", streams["ok"])
    bad = Station("bad001", "Bad", streams["404"])
    lib.favs.clear()
    lib.add(good)
    lib.add(bad)
    res = await lib.check([good, bad])
    assert res["bad001"]["state"] == "dead" and res["good01"]["state"] != "dead"
    assert radio.snapshot()["library"]["health"]["bad001"]["fails"] >= 1


async def test_repair_swaps_in_working_mirror(radio, streams, monkeypatch):
    dead = Station("dead01", "Groove FM", streams["404"], tags="funk")
    radio.library.add(dead, "funk")
    radio.save_preset(3, dead, "test")

    async def fake_search(query="", tag="", country="", limit=10):
        return [Station("x1", "Groove FM", streams["html"]), Station("x2", "Groove FM", streams["ok"], bitrate=128)]
    monkeypatch.setattr(radio, "search", fake_search)
    r = await radio.library.repair("Groove FM")
    assert r["repaired"] and r["new_url"] == streams["ok"]
    fav = radio.library.favs["dead01"]
    assert fav["station"].url == streams["ok"] and fav["tags"] == ["funk"] and fav["station"].name == "Groove FM"
    assert radio.presets[2].url == streams["ok"] and radio.presets[2].id == "dead01"


# ── scheduler ──
async def test_alarm_fires_with_fade_and_respects_cap(radio, streams):
    st = Station("ok0001", "Wake FM", streams["ok"])
    radio.catalog[st.id] = st
    radio.perms["max_volume"] = 40
    soon = (datetime.now() + timedelta(minutes=2)).strftime("%H:%M")
    e = radio.scheduler.add("alarm", soon, "daily", "ok0001", volume=90, fade=1, label="Up", src="mcp")
    assert e["volume"] == 40                         # model-made alarm is capped
    entry = radio.scheduler.find(e["id"])
    await radio.scheduler.fire(entry)
    assert radio.playing and radio.station.id == "ok0001" and radio.volume == 0
    await asyncio.sleep(1.4)
    assert radio.volume == 40
    await radio.stop("test")
    radio.scheduler.stop()


async def test_scheduler_loop_fires_due_and_disables_once(radio):
    e = radio.scheduler.add("stop", "06:00", "once", src="user")
    entry = radio.scheduler.find(e["id"])
    radio.playing = True
    radio.scheduler.start()
    entry["next"] = time.time() - 1                  # due now
    radio.scheduler._kick()
    await asyncio.sleep(0.3)
    assert radio.playing is False and entry["enabled"] is False
    old = radio.scheduler.find(radio.scheduler.add("stop", "06:00", "daily")["id"])
    radio.playing = True
    old["next"] = time.time() - 600                  # missed long ago (PC was asleep) → skipped
    radio.scheduler._kick()
    await asyncio.sleep(0.3)
    assert radio.playing is True and old["enabled"] and old["next"] > time.time()
    radio.scheduler.stop()


# ── recorder ──
async def test_recording_strips_metadata_and_writes_tracklist(radio, streams, tmp_path):
    radio.recorder.configure(str(tmp_path), 10)
    st = Station("rec001", "Test FM", streams["ok"])
    info = await radio.recorder.start(st, 0.03, "test")            # ~2 seconds
    assert radio.status_for_llm()["recording"][0]["station"] == "Test FM"
    for _ in range(60):
        if not radio.recorder.active:
            break
        await asyncio.sleep(0.1)
    files = radio.recorder.list_files()
    assert len(files) == 1 and files[0]["file"].endswith(".mp3") and files[0]["tracks"] >= 1
    data = (tmp_path / files[0]["file"]).read_bytes()
    assert len(data) % METAINT == 0 and data[:METAINT] == AUDIO[:METAINT] and b"StreamTitle" not in data
    meta = json.loads((tmp_path / files[0]["file"]).with_suffix(".json").read_text())
    assert meta["station"]["name"] == "Test FM" and meta["tracks"][0]["title"].startswith("Artist - Song")
    assert "Artist - Song" in (tmp_path / files[0]["file"]).with_suffix(".txt").read_text()
    with pytest.raises((ValueError, FileNotFoundError)):
        radio.recorder.path_for("../config.toml")
    radio.recorder.delete(files[0]["file"])
    assert radio.recorder.list_files() == [] and not list(tmp_path.iterdir())
    assert info["id"]


async def test_recording_stop_keeps_file(radio, streams, tmp_path):
    radio.recorder.configure(str(tmp_path), 10)
    await radio.recorder.start(Station("rec002", "Long FM", streams["ok"]), 5, "test")
    await asyncio.sleep(0.5)
    stopped = await radio.recorder.stop("long")
    assert stopped[0]["status"] == "stopped" and not radio.recorder.active
    assert radio.recorder.list_files()[0]["bytes"] > 0


# ── MCP + REST surface ──
async def test_mcp_new_tools_and_permissions(radio, streams, tmp_path):
    from mcp import Client
    from radio_mcp.mcp_server import create_mcp
    radio.recorder.configure(str(tmp_path), 10)
    st = Station("ok0002", "Tool FM", streams["ok"])
    radio.catalog[st.id] = st
    async with Client(create_mcp(radio)) as c:
        r = await c.call_tool("add_favorite", {"station": "ok0002", "tags": "test"})
        assert not _err(r)
        r = await c.call_tool("list_favorites", {"tag": "test"})
        assert _json(r)["favorites"][0]["name"] == "Tool FM"
        r = await c.call_tool("add_schedule", {"time": "7:15am", "kind": "alarm", "days": "weekdays", "station": "Tool FM"})
        assert _json(r)["entry"]["time"] == "07:15" and _json(r)["entry"]["created_by"] == "mcp"
        radio.set_perms({"record": False}, "test")
        r = await c.call_tool("start_recording", {"station": "ok0002", "minutes": 1})
        assert _err(r)
        r = await c.call_tool("add_schedule", {"time": "20:00", "kind": "record", "station": "ok0002"})
        assert _err(r)                                   # record permission also gates scheduled recordings
        radio.set_perms({"schedule": False}, "test")
        r = await c.call_tool("remove_schedule", {"id": radio.scheduler.entries[0]["id"]})
        assert _err(r) and len(radio.scheduler.entries) == 1
        r = await c.call_tool("list_schedule", {})        # reading stays allowed
        assert len(_json(r)["entries"]) == 1
        r = await c.call_tool("check_stations", {"station": "ok0002"})
        assert _json(r)["results"][0]["health"] in ("ok", "slow")


def test_rest_endpoints(radio, tmp_path):
    from fastapi.testclient import TestClient
    from radio_mcp.config import Config
    from radio_mcp.mcp_server import create_mcp
    from radio_mcp.web import build_app
    radio.recorder.configure(str(tmp_path), 10)
    (tmp_path / "2026-01-01 0600 Old FM.mp3").write_bytes(b"ID3fake")
    (tmp_path / "secret.toml").write_text("token = 'x'")
    cfg = Config()
    app = build_app(radio, create_mcp(radio), cfg, load_state=False)
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        st = Station("rest01", "REST FM", "http://example.invalid/s")
        radio.catalog[st.id] = st
        assert c.post("/api/favorites", json={"target": "rest01", "tags": "a,b"}).json()["favorite"]["fav_tags"] == ["a", "b"]
        r = c.post("/api/schedule", json={"time": "06:45", "days": "weekdays", "station": "REST FM", "volume": 95})
        e = r.json()["entry"]
        assert e["volume"] == 95                          # the user is not capped
        assert c.post("/api/schedule/enable", json={"id": e["id"], "enabled": False}).json()["entry"]["enabled"] is False
        assert c.post("/api/schedule", json={"time": "nope"}).status_code == 400
        snap = c.get("/api/state").json()
        assert snap["schedule"]["entries"][0]["id"] == e["id"] and snap["library"]["favorites"][0]["id"] == "rest01"
        files = c.get("/api/recordings").json()["files"]
        assert [f["file"] for f in files] == ["2026-01-01 0600 Old FM.mp3"]
        assert c.get("/api/recordings/file/2026-01-01 0600 Old FM.mp3").content == b"ID3fake"
        assert c.get("/api/recordings/file/secret.toml").status_code == 404   # only recordings are served
        assert c.post("/api/recordings/delete", json={"id": "secret.toml"}).status_code == 404
        assert c.get("/api/recordings/file/..%2Fstate.json").status_code == 404
        assert c.post("/api/recordings/delete", json={"id": "2026-01-01 0600 Old FM.mp3"}).json()["ok"]
        assert c.post("/api/favorites/remove", json={"target": "REST FM"}).json()["removed"]["id"] == "rest01"


def _err(r):
    return getattr(r, "is_error", None) or getattr(r, "isError", False)


def _json(r):
    return json.loads(r.content[0].text)
