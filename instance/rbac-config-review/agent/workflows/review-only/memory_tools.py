"""Resolve the Bot Memory MCP client used by workflow helper scripts."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def resolve_memory_tools():
    home = os.environ.get("HOME")
    if home:
        sys.path.insert(0, str(Path(home) / "app"))
    try:
        from bot.memory_mcp import memory_call, memory_cleanup
    except ImportError as exc:
        raise RuntimeError(f"Bot Memory MCP client is unavailable: {exc}") from exc
    return memory_call, memory_cleanup
