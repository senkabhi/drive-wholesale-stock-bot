"""The pipeline's side of the MCP server: starts it as a child process and reads the day's data files through it."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import Client, StdioServerParameters

SERVER = "stockbot-data"


class McpDataError(Exception):
    """The data server could not be started or did not answer as expected."""


def _payload(result) -> dict:
    if getattr(result, "is_error", False):
        raise McpDataError("a tool call failed")
    data = getattr(result, "structured_content", None)
    if not isinstance(data, dict):
        text = next((getattr(block, "text", None) for block in getattr(result, "content", []) or [] if getattr(block, "text", None)), None)
        try:
            data = json.loads(text) if text else None
        except ValueError:
            data = None
    if isinstance(data, dict) and set(data) == {"result"} and isinstance(data["result"], dict):
        data = data["result"]
    if not isinstance(data, dict) or data.get("status") not in ("ok", "missing", "error"):
        raise McpDataError("an answer did not have the expected shape")
    return data


async def _read(params: StdioServerParameters, names: list[str], timeout: float) -> dict[str, dict]:
    async with Client(params, read_timeout_seconds=timeout) as client:
        return {name: _payload(await client.call_tool("read_data", {"file": name})) for name in names}


def read_files(pack_dir: Path, db_path: Path, data_dir: Path, names: list[str], timeout: float = 60) -> dict[str, dict]:
    """One answer per file name: {'status': 'ok', 'rows': [...]}, {'status': 'missing'} or {'status': 'error', 'message': ...}.

    The server gets no API key: it only reads files, so the child process is started without the parent's secrets.
    """
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "VIRTUAL_ENV", "PYTHONPATH", "SYSTEMROOT")}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "stockbot.mcp_server", "--pack", str(pack_dir), "--state", str(db_path), "--data-root", str(data_dir)],
        env=env, cwd=os.getcwd())
    try:
        return asyncio.run(asyncio.wait_for(_read(params, names, timeout), timeout + 5))
    except McpDataError:
        raise
    except BaseExceptionGroup as exc:
        raise McpDataError(f"{type(exc.exceptions[0]).__name__}: {exc.exceptions[0]}") from exc
    except Exception as exc:  # a server that will not start, a broken pipe, a timeout: all mean the data was not read
        raise McpDataError(f"{type(exc).__name__}: {exc}") from exc
