# RADIO//MCP

A digital radio station your LLM can drive, and you stay in charge of. Everything runs on your machine.

- **Web GUI.** An industrial dark rack-unit front panel. It plays the audio.
- **MCP server.** Any MCP-capable app or your own code can tune, search and adjust volume, within limits you set.
- **CLI and REST.** `radio-mcp play jazz`, `radio-mcp vol 40`, or plain HTTP from any script.
- **Local DJ.** `radio-mcp dj` lets you chat with a model in Ollama that runs the radio. Nothing leaves your PC.

All of these share **one live radio**. When the model tunes a station, the GUI updates instantly, and the event log shows who did what.

<img width="2720" height="4288" alt="screenshot" src="screenshot.png" />

---

## 1 · Install (one command)

| | |
|---|---|
| **Windows** | `powershell -ExecutionPolicy Bypass -File .\install.ps1` |
| **macOS / Linux** | `./install.sh` |

The installer:
- finds Python 3.11 or newer;
- installs into `~/.radio-mcp/venv`;
- puts `radio-mcp` on your PATH (and adds a desktop shortcut on Windows);
- writes a commented config file;
- runs a health check.

No admin rights are needed. To uninstall, run the same script with `-Uninstall` / `--uninstall`.

Manual alternative: `pip install .` (Python 3.11+).

## 2 · Start

```bash
radio-mcp
```

The GUI opens in your browser. Press **ARM AUDIO OUTPUT** once: browsers need one click before a page may play sound. After that, your model can run the radio hands-free.

Run `radio-mcp doctor` anytime. It checks the install, config, port, MCP handshake, audio output, station directory and Ollama, and says how to fix anything that's off.

## 3 · Connect a model

`radio-mcp connect` prints ready-to-paste setup for every connection type. The GUI's **CONNECT** panel has the same snippets with copy buttons.

| Target | Use it for |
|---|---|
| `url` | Any MCP app that asks for a server URL: `http://127.0.0.1:8765/mcp` |
| `json` | Apps configured with the common `mcpServers` JSON (HTTP) |
| `stdio` | Apps that launch servers themselves. If the radio is already running, it **bridges to it**, so there's still one shared radio. |
| `dj` | The built-in local Ollama DJ |
| `python` | Your own code (MCP Python SDK) |
| `curl` | REST, no MCP |

### Local model with Ollama

```bash
ollama pull qwen2.5:7b          # any tool-calling model: llama3.1:8b, qwen3:8b, mistral-nemo…
radio-mcp dj                    # chat: "put on some jazz", "louder", "what's playing?"
radio-mcp dj "something chill from Australia"      # one-shot
radio-mcp dj -v                 # show every tool call
```

`radio-mcp doctor` lists which of your installed models can call tools. Set your favourite as the default with `radio-mcp config set ollama_model llama3.1:8b`.

## 4 · Stay in control: LLM ACCESS

The GUI's **LLM ACCESS** panel decides what connected AI may do. The server enforces it, so no client can get around it.

- **Kill switch.** One click and assistants can't see or control the radio at all. Also: `radio-mcp mcp off` / `on`.
- **Per-capability toggles:** tune, volume, search, presets, sleep timer, display messages.
- **AI volume cap.** The model can never set the volume above this level.

When something is blocked, the model gets a polite refusal telling it to ask you. `radio_status` also lists any `user_limits`, so a well-behaved model knows up front. The event log shows refused calls in amber. These settings persist across restarts.

## 5 · Everyday use

**GUI**
- Presets: click to tune, **STORE** then a slot to save, right-click to clear.
- Volume knob: drag, mouse wheel or arrow keys.
- Keyboard: `Space` play/stop, `1`–`8` presets, `m` mute.
- Paste a stream URL into the directory box to tune it directly.

**CLI quick control.** Handy for scripts and hotkeys:
```
radio-mcp status        radio-mcp play 3 | jazz | <url>     radio-mcp stop | resume
radio-mcp next | prev   radio-mcp vol 40 | +10 | -10        radio-mcp mute | unmute
radio-mcp sleep 30      radio-mcp say "Build passed"        radio-mcp search lofi
```

## MCP reference

**15 tools.** Each carries a title and read/write hints, so apps know which ones change things.

| Tool | Kind | What it does |
|---|---|---|
| `radio_status` | read | Full state. `audio.state` = `playing`/`buffering`/`blocked`/`error`/`idle`/`no_output`, plus a `hint` for what to ask the user |
| `now_playing` | read | Current track title (from ICY metadata), genre, bitrate, recent titles |
| `track_history` | read | Recently heard titles |
| `list_presets` | read | The 8 preset slots |
| `search_stations` | read | Searches 50k+ stations in [Radio Browser](https://www.radio-browser.info) by name, tag or country |
| `play` | write | Takes a station id, preset `"1"`–`"8"`, a stream URL or a name |
| `stop` / `resume` / `step_preset` | write | Transport |
| `set_volume` / `mute` | write | Absolute or relative volume; respects the cap |
| `save_preset` / `clear_preset` | write (destructive) | Edit preset slots |
| `set_sleep_timer` | write | Stop after N minutes |
| `show_message` | write | DJ ticker on the front-panel display |

Also included: resources `radio://status` and `radio://presets`, and a `dj_set(mood)` prompt.

**Lite profile.** `tool_profile = "lite"` exposes only 6 core tools: status, search, play, stop, volume and now playing. Small local models pick the right tool far more reliably with fewer choices.

Works with MCP Python SDK **2.x and 1.x** (≥ 1.10).

## Config

`~/.radio-mcp/config.toml` is created on first run, with a comment on every setting:

```toml
host = "127.0.0.1"        # 0.0.0.0 = share on your LAN (token then required)
port = 8765
token = ""
output = "browser"        # or "mpv": play headless on this machine
metadata = true
open_browser = true
tool_profile = "full"     # or "lite"
ollama_url = "http://127.0.0.1:11434"
ollama_model = "qwen2.5:7b"
```

Change settings with `radio-mcp config set <key> <value>` and view them with `radio-mcp config`. Flags such as `--port` and `--tools lite` override for one run. Environment overrides: `RADIO_MCP_HOST`, `RADIO_MCP_PORT`, `RADIO_MCP_TOKEN`, `RADIO_MCP_TOOLS`, `OLLAMA_HOST`, `OLLAMA_MODEL`, and `RADIO_MCP_HOME` for the data folder.

## Security and privacy

**On this computer (default)**
- The radio listens on `127.0.0.1` only.
- Host-header checks block DNS-rebinding attacks from web pages.
- Cross-site requests can't change anything.

**On your LAN**
- Run `radio-mcp init --lan` or set `host = "0.0.0.0"`.
- An access token is generated automatically and required for the API and MCP.
- The GUI shows a token login. MCP apps send `Authorization: Bearer <token>`, and `radio-mcp connect` includes it.
- Manage it with `radio-mcp token show | new | clear`.

**Privacy**
- No accounts, telemetry or AI service unless *you* connect one.
- The GUI is fully self-contained (fonts and hls.js are bundled), so the page makes no third-party requests.
- Outbound traffic is only the streams you tune, a light side connection for now-playing titles (turn it off with `metadata = false`), and radio-browser.info when you search.

## REST API

Interactive docs are at **`/api/docs`** while the radio runs. Highlights:

- `GET /api/state` · `GET /api/events` (SSE live updates) · `GET /api/health`
- `POST /api/play {target}` · `/stop` · `/resume` · `/volume {level}` · `/mute {muted}` · `/step {direction}`
- `GET /api/search?q=&tag=&country=` · `/preset/save {slot,target?}` · `/preset/clear {slot}`
- `/sleep {minutes}` · `/message {text,seconds}` · `GET|POST /api/permissions` · `GET /api/connect`

See `examples/rest_examples.sh`.

## Project layout

```
radio_mcp/
  core.py        radio engine, ICY metadata, permissions, persistence
  mcp_server.py  MCP tools, resources, prompt, lite profile
  web.py         GUI, REST + SSE, security layer
  bridge.py      stdio ⇄ HTTP bridge to a running radio
  cli.py         radio-mcp commands     dj.py  Ollama DJ     doctor.py  health check
  config.py      config.toml handling   connect.py  setup snippets   client.py  MCP client helper
  static/        GUI (HTML/CSS/JS, bundled fonts + hls.js)
tests/           pytest suite: python -m pytest -q
examples/        mcp_client_demo.py · ollama_dj.py · rest_examples.sh · stdio_client_config.json
```

## Notes

- Audio plays in the browser tab, so the machine showing the GUI is the speaker. Use `output = "mpv"` for a headless box (mpv must be installed).
- Not every station sends track titles.
- The spectrum display is animated, not a real analysis, because most radio streams block browser audio analysis (CORS).
- Default presets are SomaFM channels. Listener-supported, so consider donating at somafm.com.

## Third-party assets

Barlow Condensed and JetBrains Mono fonts: SIL Open Font License 1.1 (`static/fonts/*-OFL.txt`). hls.js: Apache 2.0 (`static/vendor/hls.js-LICENSE.txt`).
