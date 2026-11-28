# RADIO//MCP

<img width="2720" height="2000" alt="screenshot" src="screenshot.png" />

A digital radio station your LLM can drive. It runs entirely on your machine. One small Python process gives you:

| Surface | Where | For |
|---|---|---|
| **Web GUI** | `http://127.0.0.1:8765/` | Industrial dark rack-unit front panel. Plays the audio. |
| **MCP** | `http://127.0.0.1:8765/mcp` (streamable HTTP) or `--stdio` | LLMs and agents, local or otherwise |
| **REST + SSE** | `http://127.0.0.1:8765/api/...` | Your own programs, scripts, hotkeys |

Every surface shares **one live state**. When your model calls `play`, the GUI tunes, the display lights up and the event bus logs `MCP TUNE → …`. Turn the knob and the model's next `radio_status` sees the new level.

## Quick start

```bash
pip install -r requirements.txt          # or: pip install .
python -m radio_mcp.server               # or: radio-mcp
```

Open http://127.0.0.1:8765/ and press **ARM AUDIO OUTPUT** once. Browsers need one click before a page may play sound. After that, your model can run the radio hands-free.

## Talk to it with a local model (Ollama)

`examples/ollama_dj.py` connects a model running in [Ollama](https://ollama.com) to the radio's tools. Nothing goes to any AI company.

```bash
ollama pull qwen2.5:7b                   # any tool-calling model: llama3.1:8b, qwen3:8b, mistral-nemo…
python -m radio_mcp.server               # terminal 1 (then open the GUI and press ARM)
python examples/ollama_dj.py             # terminal 2: chat mode
```

```
you> put on some jazz
dj>  Now playing SomaFM Secret Agent, smooth spy-lounge jazz. Enjoy!
you> a bit louder
dj>  Turned it up to 80.
you> what's playing?
```

One-shot mode: `python examples/ollama_dj.py "something chill from Australia"`. Flags: `--model`, `--ollama URL` (honours `OLLAMA_HOST`), `--radio URL`, and `-v` to print every tool call.

How it works, in about 40 lines you can lift into your own programs:
1. Connect to `/mcp` and list the tools.
2. Convert each tool's JSON schema to Ollama's `tools` format.
3. Send the conversation to Ollama's `/api/chat`.
4. Run any `tool_calls` the model returns against the radio and feed the results back as `role: "tool"` messages.
5. Repeat until the model answers in plain text.

Small models do much better with a good tool-calling model. If a model "can't call tools", the script tells you and suggests one that can.

## Other ways to connect

- **Any MCP client.** MCP is an open protocol. Point any MCP-capable app at `http://127.0.0.1:8765/mcp`, or for stdio-only apps launch `radio-mcp --stdio`. `examples/stdio_client_config.json` shows the usual config shape. stdio mode still serves the GUI.
- **Your own Python, without a model:** `examples/mcp_client_demo.py`. It works with MCP SDK 2.x (`mcp.Client`) and 1.x.
- **No MCP at all:** use the REST API below from any language or `curl`.

## MCP tools

| Tool | What it does |
|---|---|
| `radio_status` | Full state, including **`audio.state`**: `playing`, `buffering`, `blocked` (GUI not armed), `error`, `idle` or `no_output`. Responses include a `hint` telling the model what to ask the user. |
| `search_stations(query, tag, country, limit)` | Searches 50k+ stations in the [Radio Browser](https://www.radio-browser.info) directory, most popular first |
| `play(station)` | Takes a station id, preset `"1"`–`"8"`, a stream URL (`.pls`/`.m3u` resolved) or a name |
| `stop` / `resume` | Transport |
| `set_volume(level \| delta)` / `mute(bool)` | Volume, absolute or relative |
| `now_playing` | Current track title from the stream's ICY metadata, plus genre and bitrate |
| `track_history(limit)` | Recently heard titles |
| `list_presets` / `save_preset(slot, station?)` / `clear_preset` / `step_preset(next\|previous)` | 8-slot preset bank |
| `set_sleep_timer(minutes)` | Stops playback after N minutes |
| `show_message(text, seconds)` | Flashes a DJ-style ticker on the front-panel display |

Also included: resources `radio://status` and `radio://presets`, and a `dj_set(mood)` prompt.

## REST API

`GET /api/state` · `GET /api/events` (SSE) · `POST /api/play {target}` · `/api/stop` · `/api/resume` · `/api/volume {level}` · `/api/mute {muted}` · `/api/step {direction}` · `GET /api/search?q=&tag=&country=` · `/api/preset/save {slot,target?}` · `/api/preset/clear {slot}` · `/api/sleep {minutes}` · `/api/message {text,seconds}`. See `examples/rest_examples.sh`.

## GUI controls

- Presets: click to tune, **STORE** then a slot to save, right-click to clear
- Volume knob: drag up or down, mouse wheel, or arrow keys
- Keyboard: `Space` play/stop, `1`–`8` presets, `m` mute
- Paste a stream URL into the directory box to tune it directly
- **Event bus** shows who did what: `MCP` (your model), `GUI`, `API`, `SYS`. Tool cards in the MCP panel light up when called.

## Privacy and network

- Listens on `127.0.0.1` only by default, so other machines can't reach it.
- No accounts, API keys, analytics or telemetry. No AI service is involved unless *you* connect one.
- The GUI is fully self-contained. Fonts and hls.js are bundled in `radio_mcp/static/`, so the page makes no third-party requests.
- The only outbound connections are:
  1. the radio streams you tune;
  2. a light side connection to the current stream for now-playing titles (turn it off with `--no-metadata`);
  3. radio-browser.info, only when you search.
- Presets, volume and last station are saved to `~/.radio-mcp/state.json`. Override the location with `RADIO_MCP_HOME`.

## Options

```
--host 127.0.0.1     bind address (0.0.0.0 exposes it to your LAN, with no auth)
--port 8765
--stdio              MCP over stdin/stdout; GUI still served
--output mpv         play audio headless on this machine via mpv instead of the browser (macOS/Linux)
--no-metadata        skip the side connection used for now-playing titles
```

## Notes

- Audio plays in the browser tab, so the machine showing the GUI is the speaker. Use `--output mpv` for a headless box.
- Not every station sends track titles.
- The spectrum display is animated, not a real analysis, because most radio streams block browser audio analysis (CORS).
- Default presets are SomaFM channels. Listener-supported, so consider donating at somafm.com.

## Third-party assets

Barlow Condensed and JetBrains Mono fonts: SIL Open Font License 1.1 (`static/fonts/*-OFL.txt`). hls.js: Apache 2.0 (`static/vendor/hls.js-LICENSE.txt`).
