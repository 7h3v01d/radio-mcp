"""Backwards-compatible entry point: `python -m radio_mcp.server` == `radio-mcp`.

The code now lives in: core.py (engine) · mcp_server.py (MCP tools) · web.py (GUI/REST/security)
· cli.py (commands) · bridge.py (stdio bridge) · dj.py (Ollama DJ) · doctor.py · config.py
"""
import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
