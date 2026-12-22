"""Tests for the MCP tools, run in process against a synthetic Notes directory."""

import asyncio
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from noted import db, search
from noted.mcp import paging
from noted.mcp.common import Settings
from noted.mcp.server import build_server, tool_specs
from notes_world import (
    IMAGE_BYTES,
    IMAGE_UUID,
    LONG_LINES,
    PLAN_UUID,
    fingerprint,
    make_world,
)

type Answer = dict[str, Any]


class World:
    """The server over a synthetic Notes directory."""

    def __init__(self, notes_dir: Path, export_dir: Path) -> None:
        """Build the server.

        Args:
            notes_dir: Synthetic Notes directory.
            export_dir: Export directory.
        """
        self.notes_dir = notes_dir
        self.export_dir = export_dir
        self.server = build_server(Settings(export_dir=export_dir))

    def call(self, tool: str, /, **arguments: object) -> Answer:
        """Call a tool that should answer.

        Args:
            tool: Tool name.
            **arguments: Tool arguments.

        Returns:
            The structured answer.
        """
        failed, text, data = self._send(tool, arguments)
        assert not failed, text
        return data

    def refusal(self, tool: str, /, **arguments: object) -> str:
        """Call a tool that should refuse.

        Args:
            tool: Tool name.
            **arguments: Tool arguments.

        Returns:
            The error text.
        """
        failed, text, _ = self._send(tool, arguments)
        assert failed
        return text

    def _send(self, tool: str, arguments: dict[str, object]) -> tuple[bool, str, Answer]:
        """Call a tool through an in-memory client.

        Args:
            tool: Tool name.
            arguments: Tool arguments.

        Returns:
            Whether it failed, the text and the structured answer.
        """

        async def run() -> tuple[bool, str, Answer]:
            """Make the call.

            Returns:
                Whether it failed, the text and the structured answer.
            """
            async with Client(self.server) as client:
                result = await client.call_tool(tool, arguments)
            text = "".join(getattr(c, "text", "") for c in result.content)
            return bool(result.is_error), text, result.structured_content or {}

        return asyncio.run(run())


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    """Serve a synthetic Notes directory, and check afterwards that nothing in it changed."""
    notes_dir = make_world(tmp_path / "home")
    cache = tmp_path / "home/.cache/noted"
    monkeypatch.setattr(db, "NOTES_DIR", notes_dir)
    monkeypatch.setattr(db, "CACHE_DIR", cache)
    monkeypatch.setattr(search, "FTS_INDEX_PATH", cache / "fts_index.sqlite")
    before = fingerprint(notes_dir)
    yield World(notes_dir, tmp_path / "exports")
    assert fingerprint(notes_dir) == before


def _titles(answer: Answer) -> list[str]:
    """List the titles of a page of notes.

    Args:
        answer: Answer of list_notes.

    Returns:
        The titles in order.
    """
    return [n["title"] for n in answer["items"]]


def test_status_and_stats(world: World) -> None:
    """The overview tools describe the synthetic database."""
    status = world.call("get_status")
    assert status["can_edit_notes"] is False
    assert status["export_dir"] == str(world.export_dir)
    assert status["note_count"] == 4
    stats = world.call("get_stats")
    assert (stats["notes"], stats["recently_deleted"], stats["locked"]) == (4, 1, 1)
    assert stats["attachments_by_kind"] == {"image": 1}
    assert [f["path"] for f in world.call("list_folders")["items"]] == [
        "Homework",
        "Work",
        "Work/Projects",
    ]
    assert world.call("list_tags")["items"] == [{"tag": "Zoo", "note_count": 1}]


@pytest.mark.parametrize(
    ("filters", "titles"),
    [
        ({}, ["Plan", "Recipe v1.2 / final", "Secret", "Long"]),
        ({"folder": "work"}, ["Plan", "Secret", "Long"]),
        ({"folder": "Work/Projects"}, ["Plan"]),
        ({"title_contains": "RECIPE"}, ["Recipe v1.2 / final"]),
        ({"tag": "#zoo"}, ["Plan"]),
        ({"pinned": True}, ["Plan"]),
        ({"locked": True}, ["Secret"]),
        ({"checklist": "open"}, ["Plan"]),
        ({"has_attachments": True}, ["Plan"]),
        ({"deleted": True}, ["Old"]),
        ({"modified_to": "2000-01-01"}, []),
        ({"created_from": "2000-01-01", "folder": "Homework"}, ["Recipe v1.2 / final"]),
    ],
)
def test_list_notes_filters(world: World, filters: dict[str, object], titles: list[str]) -> None:
    """Each filter keeps the right notes."""
    answer = world.call("list_notes", **filters)
    assert _titles(answer) == titles
    assert answer["total"] == len(titles)


def test_bad_arguments_are_refused(world: World) -> None:
    """A typo is an error, never an empty or unfiltered answer."""
    assert "Extra inputs" in world.refusal("list_notes", folders="Work")
    assert "No folder matches" in world.refusal("list_notes", folder="Wrok")
    assert "No note" in world.refusal("get_note", note=999)
    assert "not valid" in world.refusal("search_notes", query='"open')


def test_search(world: World) -> None:
    """Search finds text, honours the folder and leaves deleted notes out."""
    hits = world.call("search_notes", query="zebra")["items"]
    assert {h["note"]["title"] for h in hits} == {"Plan", "Recipe v1.2 / final"}
    assert all("<<<zebra>>>" in h["snippet"] for h in hits)
    assert world.call("search_notes", query="zebra", folder="Work")["total"] == 1


def test_get_note_formats_and_lookup(world: World) -> None:
    """A note reads by id, id text and UUID, in every format."""
    markdown = world.call("get_note", note=1)["content"]
    assert "## Goals" in markdown
    assert "- [x] Send invoice" in markdown
    assert world.call("get_note", note="1")["content"] == markdown
    assert world.call("get_note", note=PLAN_UUID.lower())["content"] == markdown
    assert json.loads(world.call("get_note", note=1, format="json")["content"])["id"] == 1
    assert "<html" in world.call("get_note", note=1, format="html")["content"]
    assert "Inside detail" in world.call("get_note", note=1, format="text")["content"]
    assert world.call("get_note", note=4)["note"]["deleted"] is True


def test_sections(world: World) -> None:
    """A section runs to the next heading of its level, and ignores code that looks like one."""
    outline = world.call("get_note_outline", note=1)["items"]
    assert [(h["level"], h["text"]) for h in outline] == [
        (2, "Goals"),
        (3, "Detail"),
        (2, "Tasks"),
    ]
    goals = world.call("get_note", note=1, section="goals")["content"]
    assert goals.startswith("## Goals")
    assert "Inside detail" in goals
    assert "Call Bob" not in goals
    detail = world.call("get_note", note=1, section="Detail")["content"]
    assert detail.startswith("### Detail")
    assert "Tasks" not in detail
    assert "Call Bob" in world.call("get_note", note=1, section="tasks")["content"]
    assert "No section" in world.refusal("get_note", note=1, section="nope")
    assert "markdown" in world.refusal("get_note", note=1, section="goals", format="html")


@pytest.mark.parametrize("note_format", ["markdown", "json"])
def test_long_note_parts_join_to_the_whole(world: World, note_format: str) -> None:
    """Paging loses nothing, whether the text has line ends or is one long line."""
    parts: list[str] = []
    cursor = None
    while True:
        answer = world.call("get_note", note=5, format=note_format, cursor=cursor)
        parts.append(answer["content"])
        cursor = answer["next_cursor"]
        if cursor is None:
            break
    assert len(parts) > 2
    assert all(len(p) <= paging.PAGE_BUDGET for p in parts)
    found = re.findall(r"line (\d+) of", "".join(parts))
    assert [int(n) for n in found] == list(range(LONG_LINES))


def test_list_paging_and_foreign_cursor(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pages cover every row once, and a cursor works only for its own query."""
    monkeypatch.setattr(paging, "PAGE_BUDGET", 10)
    seen: list[str] = []
    answer = world.call("list_notes")
    first_cursor = answer["next_cursor"]
    while True:
        seen += _titles(answer)
        if answer["next_cursor"] is None:
            break
        answer = world.call("list_notes", cursor=answer["next_cursor"])
    assert seen == ["Plan", "Recipe v1.2 / final", "Secret", "Long"]
    assert "another query" in world.refusal("list_notes", folder="Work", cursor=first_cursor)
    assert "Invalid cursor" in world.refusal("list_notes", cursor="junk")


def test_links_checklists_and_attachments(world: World) -> None:
    """The structured readers return what the note holds."""
    links = {link["url"]: link for link in world.call("get_note_links", note=1)["items"]}
    assert links["https://example.com/a"]["kind"] == "url"
    note_link = next(link for link in links.values() if link["kind"] == "note")
    assert (note_link["text"], note_link["target_note_id"]) == ("the recipe", 2)

    assert [i["text"] for i in world.call("list_checklist_items")["items"]] == ["Call Bob"]
    done = world.call("list_checklist_items", state="done")["items"]
    assert [(i["text"], i["position"]) for i in done] == [("Send invoice", 2)]
    assert world.call("list_checklist_items", folder="Homework")["total"] == 0

    (image,) = world.call("list_attachments", kind="image")["items"]
    assert (image["identifier"], image["note_id"], image["title"]) == (IMAGE_UUID, 1, "photo.jpg")
    assert world.call("list_attachments", kind="pdf")["total"] == 0
    assert world.call("get_note_tables", note=1)["total"] == 0


def test_locked_note_gives_metadata_only(world: World) -> None:
    """Every tool that needs the text of a locked note refuses it and writes nothing."""
    assert world.call("list_notes", locked=True)["total"] == 1
    for tool in ("get_note", "get_note_outline", "get_note_tables", "get_note_links",
                 "export_note", "export_attachments"):  # fmt: skip
        assert "locked" in world.refusal(tool, note=3)
    assert not world.export_dir.exists()


def test_export_note(world: World) -> None:
    """Each export gets a new directory, a full file name and linked attachments."""
    first = world.call("export_note", note=1)
    second = world.call("export_note", note=1)
    assert first["directory"] != second["directory"]
    text = Path(first["file"]).read_text(encoding="utf-8")
    assert "](Plan_attachments/photo.jpg)" in text
    assert (Path(first["directory"]) / "Plan_attachments/photo.jpg").read_bytes() == IMAGE_BYTES
    dotted = Path(world.call("export_note", note=2, format="html")["file"])
    assert dotted.name == "Recipe v1.2  final.html"
    assert dotted.is_relative_to(world.export_dir)
    archive = Path(world.call("export_note", note=2, zip=True)["file"])
    assert archive.suffix == ".7z"
    assert [p.name for p in archive.parent.iterdir()] == [archive.name]


def test_export_notes(world: World) -> None:
    """A bulk export follows the folder rule, and a dry run writes nothing."""
    dry = world.call("export_notes", folder="Work", dry_run=True)
    assert dry["folders"] == {"Work": 2, "Work/Projects": 1}
    assert dry["locked"] == 1
    assert _titles({"items": dry["preview"]}) == ["Plan", "Secret", "Long"]
    assert not world.export_dir.exists()

    done = world.call("export_notes", folder="Work", zip=True)
    assert (done["exported"], done["locked"], done["failed"]) == (2, 1, [])
    assert (Path(done["directory"]) / "Work/Projects/Plan/Plan.md").is_file()
    assert Path(done["archive"]).is_file()
    assert Path(done["index"]).is_file()

    assert world.call("export_notes", notes=[1, PLAN_UUID])["notes_matched"] == 1
    assert world.call("export_notes", all_notes=True)["notes_matched"] == 4
    assert "exactly one" in world.refusal("export_notes")
    assert "exactly one" in world.refusal("export_notes", folder="Work", all_notes=True)


def test_export_attachments(world: World) -> None:
    """Attachment files are written on their own."""
    result = world.call("export_attachments", note=1, identifiers=[IMAGE_UUID])
    (file,) = result["files"]
    assert Path(file).read_bytes() == IMAGE_BYTES
    assert "Not attachments" in world.refusal("export_attachments", note=1, identifiers=["x"])
    assert "no such attachments" in world.refusal("export_attachments", note=2)


def test_tool_list_is_what_was_planned() -> None:
    """The tools, their hints and the switch that leaves exports out."""
    read = {
        "get_status", "get_stats", "list_folders", "list_tags", "list_notes", "search_notes",
        "list_attachments", "get_note", "get_note_outline", "get_note_tables", "get_note_links",
        "list_checklist_items",
    }  # fmt: skip
    exports = {"export_note", "export_notes", "export_attachments"}
    assert {s.name for s in tool_specs(Settings())} == read
    server = build_server(Settings(export_dir=Path("/nonexistent")))
    tools = asyncio.run(server.list_tools())
    assert {t.name for t in tools} == read | exports
    for tool in tools:
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is (tool.name in read)
        assert tool.input_schema["additionalProperties"] is False
