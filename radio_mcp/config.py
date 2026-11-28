"""Settings: defaults ← ~/.radio-mcp/config.toml ← environment ← command-line flags."""
from __future__ import annotations

import os
import secrets
import tomllib
from dataclasses import asdict, dataclass, fields
from pathlib import Path

VERSION = "1.2.0"
DATA_DIR = Path(os.environ.get("RADIO_MCP_HOME", Path.home() / ".radio-mcp"))
CONFIG_PATH = DATA_DIR / "config.toml"
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = 8765
    token: str = ""
    output: str = "browser"          # browser | mpv
    metadata: bool = True
    open_browser: bool = True
    tool_profile: str = "full"       # full | lite
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen2.5:7b"
    recordings_dir: str = ""         # empty = ~/.radio-mcp/recordings
    max_record_minutes: int = 240
    health_check_hours: float = 12
    auto_repair: bool = False

    # ── derived ──
    @property
    def is_local(self) -> bool:
        return self.host in LOOPBACK

    @property
    def base_url(self) -> str:
        h = "127.0.0.1" if self.host in ("0.0.0.0", "::", "") else self.host
        if ":" in h and not h.startswith("["):
            h = f"[{h}]"
        return f"http://{h}:{self.port}"

    @property
    def mcp_url(self) -> str:
        return f"{self.base_url}/mcp"

    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}


_DOC = {
    "host": "Address to listen on. 127.0.0.1 = this computer only. 0.0.0.0 = whole LAN (a token is then required).",
    "port": "Port for the GUI, REST API and MCP endpoint.",
    "token": "Access token. Empty = no auth (fine on 127.0.0.1). Manage with: radio-mcp token new | clear",
    "output": "Where audio plays: \"browser\" (the GUI tab) or \"mpv\" (headless on this machine).",
    "metadata": "Read now-playing titles from streams (opens a light second connection).",
    "open_browser": "Open the GUI automatically when the server starts.",
    "tool_profile": "MCP tools to expose: \"full\" (all tools) or \"lite\" (6 core tools, best for small local models).",
    "ollama_url": "Ollama server used by `radio-mcp dj` and `radio-mcp doctor`.",
    "ollama_model": "Default Ollama model for `radio-mcp dj` (must support tool calling).",
    "recordings_dir": "Folder for recordings. Empty = recordings/ inside the radio-mcp data folder.",
    "max_record_minutes": "Longest single recording allowed, in minutes (protects your disk).",
    "health_check_hours": "How often favourites and presets are checked for dead streams. 0 = never automatically.",
    "auto_repair": "When a favourite goes dead, automatically swap in a working stream of the same station.",
}


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return f"{v:g}" if isinstance(v, float) else str(v)
    return '"' + str(v).replace("\\", "\\\\").replace('"', '\\"') + '"'


def save(cfg: Config) -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    lines = [f"# RADIO//MCP settings — edit freely, then restart the radio.  (v{VERSION})", ""]
    for f in fields(Config):
        lines += [f"# {_DOC.get(f.name, '')}", f"{f.name} = {_toml_value(getattr(cfg, f.name))}", ""]
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    tmp.replace(CONFIG_PATH)
    if cfg.token:
        try:
            os.chmod(CONFIG_PATH, 0o600)  # token inside: keep it private (no-op on Windows)
        except OSError:
            pass
    return CONFIG_PATH


def load(create: bool = False) -> Config:
    cfg = Config()
    if CONFIG_PATH.exists():
        data = tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        known = {f.name: f.type for f in fields(Config)}
        for k, v in data.items():
            if k in known:
                setattr(cfg, k, v)
    elif create:
        save(cfg)
    env = {
        "host": "RADIO_MCP_HOST", "port": "RADIO_MCP_PORT", "token": "RADIO_MCP_TOKEN",
        "tool_profile": "RADIO_MCP_TOOLS", "ollama_model": "OLLAMA_MODEL", "ollama_url": "OLLAMA_HOST",
    }
    for key, var in env.items():
        if os.environ.get(var):
            setattr(cfg, key, os.environ[var])
    cfg.port = int(cfg.port)
    cfg.max_record_minutes = int(cfg.max_record_minutes)
    cfg.health_check_hours = float(cfg.health_check_hours)
    if cfg.ollama_url and not cfg.ollama_url.startswith("http"):
        cfg.ollama_url = "http://" + cfg.ollama_url  # OLLAMA_HOST is often host:port
    if cfg.tool_profile not in ("full", "lite"):
        cfg.tool_profile = "full"
    return cfg


def new_token() -> str:
    return secrets.token_urlsafe(24)


def as_dict(cfg: Config) -> dict:
    d = asdict(cfg)
    d["token"] = bool(cfg.token)
    return d
