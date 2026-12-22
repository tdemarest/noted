"""End-to-end test of ``noted mcp`` as a client starts it."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters, stdio_client

from notes_world import IMAGE_UUID, fingerprint, make_world

_COMMAND = [sys.executable, "-c", "from noted.cli import app; app()", "--debug", "mcp"]


def _environment(home: Path) -> dict[str, str]:
    """Build an environment whose home directory is the synthetic one.

    Args:
        home: Home directory.

    Returns:
        Environment variables.
    """
    return {**os.environ, "HOME": str(home)}


def test_every_tool_leaves_apple_files_alone(tmp_path: Path) -> None:
    """Every tool works with the guard installed, and changes no file of Apple's."""
    home = tmp_path / "home"
    notes_dir = make_world(home)
    before = fingerprint(notes_dir)
    calls: dict[str, dict[str, object]] = {
        "get_status": {},
        "get_stats": {},
        "list_folders": {},
        "list_tags": {},
        "list_notes": {},
        "search_notes": {"query": "zebra"},
        "list_attachments": {},
        "get_note": {"note": 1},
        "get_note_outline": {"note": 1},
        "get_note_tables": {"note": 1},
        "get_note_links": {"note": 1},
        "list_checklist_items": {},
        "export_note": {"note": 1, "zip": True},
        "export_notes": {"all_notes": True, "zip": True},
        "export_attachments": {"note": 1, "identifiers": [IMAGE_UUID]},
    }

    async def run() -> set[str]:
        """Call every tool.

        Returns:
            Names of the tools the server offers.
        """
        parameters = StdioServerParameters(
            command=_COMMAND[0], args=_COMMAND[1:], env=_environment(home)
        )
        async with stdio_client(parameters) as streams, ClientSession(*streams) as session:
            await session.initialize()
            for name, arguments in calls.items():
                result = await session.call_tool(name, arguments)
                assert not result.is_error, (name, result.content)
            return {tool.name for tool in (await session.list_tools()).tools}

    assert asyncio.run(run()) == set(calls)
    assert fingerprint(notes_dir) == before
    assert len(list((home / "noted-exports").iterdir())) == 4


def test_stdout_carries_only_protocol_messages(tmp_path: Path) -> None:
    """Index building, exports and debug logs never reach stdout."""
    home = tmp_path / "home"
    make_world(home)
    messages: list[dict[str, object]] = [
        {
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        },
        {"method": "notifications/initialized"},
        {
            "id": 2,
            "method": "tools/call",
            "params": {"name": "search_notes", "arguments": {"query": "zebra"}},
        },
        {
            "id": 3,
            "method": "tools/call",
            "params": {"name": "export_notes", "arguments": {"all_notes": True, "zip": True}},
        },
    ]
    with subprocess.Popen(
        _COMMAND,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        env=_environment(home),
    ) as process:
        assert process.stdin is not None
        assert process.stdout is not None
        answered = []
        for message in messages:
            process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
            process.stdin.flush()
            if "id" in message:
                reply = json.loads(process.stdout.readline())
                answered.append(reply["id"])
                assert "result" in reply, reply
        process.stdin.close()
        assert process.stdout.read() == ""
    assert answered == [1, 2, 3]
