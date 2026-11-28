#!/usr/bin/env python3
"""Ollama DJ, now built in: same as `radio-mcp dj`. Kept here as a runnable example.

    python examples/ollama_dj.py "put on some jazz"

The implementation lives in radio_mcp/dj.py (about 200 lines). Copy it into your own programs.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from radio_mcp.dj import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
