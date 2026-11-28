import os
import sys
import tempfile
from pathlib import Path

import pytest

# Isolate state/config BEFORE radio_mcp is imported.
os.environ["RADIO_MCP_HOME"] = tempfile.mkdtemp(prefix="radio-mcp-test-")
for var in ("RADIO_MCP_HOST", "RADIO_MCP_PORT", "RADIO_MCP_TOKEN", "RADIO_MCP_TOOLS"):
    os.environ.pop(var, None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def radio():
    from radio_mcp.core import Radio
    r = Radio()
    r.configure(output="browser", metadata=False)  # no side connections during tests
    r.load()
    return r
