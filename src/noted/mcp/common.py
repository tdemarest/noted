"""What every tool needs: its spec, the settings, the database and the note lookup."""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from noted import catalog, db, export
from noted.catalog import ChecklistState, NoteRecord
from noted.models import NoteContent


@dataclass(frozen=True)
class Settings:
    """How the server was started.

    Attributes:
        export_dir: The one directory exports go into, or None when they are off.
    """

    export_dir: Path | None = None


@dataclass(frozen=True)
class ToolSpec:
    """One tool.

    Attributes:
        name: Tool name.
        description: What the model reads about it.
        handler: Function taking keyword arguments and returning a model.
        exports: Whether it writes files to the export directory.
    """

    name: str
    description: str
    handler: Callable[..., BaseModel]
    exports: bool = False


type NoteRef = Annotated[int | str, Field(description="Note id (a number) or its UUID identifier")]
type Folder = Annotated[
    str | None,
    Field(
        description="Folder name or path, subfolders included. Whole names, any case: "
        "'work' matches Work, Work/Projects and Personal/Work, not Homework"
    ),
]
type Cursor = Annotated[
    str | None, Field(description="next_cursor of the previous page, with the same arguments")
]


class NoteItem(BaseModel):
    """A note's metadata as the tools return it."""

    id: int
    identifier: str
    title: str
    folder: str
    created: datetime | None
    modified: datetime | None
    pinned: bool
    locked: bool
    deleted: bool
    checklist: ChecklistState
    attachment_count: int
    tags: list[str]


def note_item(record: NoteRecord) -> NoteItem:
    """Convert a record for output.

    Args:
        record: Note record.

    Returns:
        The same data as a model.
    """
    return NoteItem.model_validate(record, from_attributes=True)


@contextmanager
def notes_db() -> Iterator[sqlite3.Connection]:
    """Open the cached copy, refreshed if Notes changed, for one tool call.

    Yields:
        Read-only connection.

    Raises:
        ToolError: If the Notes database cannot be found, read or copied.
    """
    try:
        conn = db.get_connection()
    except (db.DatabaseNotFoundError, PermissionError) as e:
        raise ToolError(
            f"{e}. If Apple Notes is set up on this Mac, the app that started this server "
            "probably lacks Full Disk Access (System Settings > Privacy & Security)."
        ) from e
    except db.DatabaseBusyError as e:
        raise ToolError(str(e)) from e
    try:
        yield conn
    finally:
        conn.close()


def find_note(conn: sqlite3.Connection, note: int | str) -> NoteRecord:
    """Look a note up by row ID or UUID, deleted ones included.

    Args:
        conn: Connection to the cached database.
        note: Row ID or UUID.

    Returns:
        The note's record.

    Raises:
        ToolError: If there is no such note.
    """
    wanted = str(note).strip().casefold()
    for record in catalog.list_records(conn):
        if wanted in (str(record.id), record.identifier.casefold()):
            return record
    raise ToolError(f"No note '{note}'. Find ids with list_notes or search_notes")


def load_content(conn: sqlite3.Connection, record: NoteRecord) -> NoteContent:
    """Parse a note's body.

    Args:
        conn: Connection to the cached database.
        record: The note.

    Returns:
        Parsed content.

    Raises:
        ToolError: If the note is locked or empty.
    """
    try:
        return export.load_note(conn, record.to_note())
    except export.NoteUnreadableError as e:
        if record.locked or "locked" in str(e):
            raise ToolError(
                f"Note {record.id} is locked. Its content is encrypted; only its metadata is "
                "available until it is unlocked in Apple Notes"
            ) from e
        raise ToolError(f"Note {record.id}: {e}") from e


def filter_folder(records: list[NoteRecord], folder: str | None) -> list[NoteRecord]:
    """Keep the notes in a folder and its subfolders.

    Args:
        records: Notes to filter.
        folder: Folder name or path, or None for all.

    Returns:
        The matching notes.
    """
    if folder is None:
        return records
    return [r for r in records if catalog.in_folder(r.folder, folder)]


def check_folder(conn: sqlite3.Connection, folder: str | None) -> None:
    """Refuse a folder that does not exist, so a typo does not read as an empty folder.

    Args:
        conn: Connection to the cached database.
        folder: Folder name or path, or None.

    Raises:
        ToolError: If no folder matches.
    """
    if folder is None:
        return
    known = [f.path for f in db.get_folders(conn)] + [catalog.NO_FOLDER, "Recently Deleted"]
    if not any(catalog.in_folder(path, folder) for path in known):
        raise ToolError(f"No folder matches '{folder}'. See list_folders")
