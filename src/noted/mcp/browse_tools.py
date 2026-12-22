"""Tools that describe the database and find notes."""

import sqlite3
from datetime import date, datetime
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from noted import __version__, catalog, db, search
from noted.catalog import AttachmentKind, ChecklistState, NoteRecord
from noted.mcp.common import (
    Cursor,
    Folder,
    NoteItem,
    Settings,
    ToolSpec,
    check_folder,
    filter_folder,
    find_note,
    note_item,
    notes_db,
)
from noted.mcp.paging import page

_FOLDER_TYPES: dict[int, Literal["folder", "system", "smart"]] = {1: "system", 2: "smart"}


class Status(BaseModel):
    """What the server reads and where it may write."""

    version: str
    notes_changed: datetime | None = Field(
        description="When Notes last wrote the database version being read"
    )
    note_count: int
    search_index_fresh: bool = Field(
        description="False: the next search_notes takes longer, as it updates the index first. "
        "Its results are current either way"
    )
    can_edit_notes: Literal[False] = False
    export_dir: str | None = Field(description="Where exports go; null when exports are off")


class Stats(BaseModel):
    """Counts over the whole database."""

    notes: int
    pinned: int
    locked: int
    recently_deleted: int
    with_checklist: int
    with_open_checklist_items: int
    folders: int
    tags: int
    attachments: int
    attachments_by_kind: dict[AttachmentKind, int]
    attachments_with_location: int
    database_size_bytes: int


class FolderItem(BaseModel):
    """One folder."""

    path: str
    identifier: str
    type: Literal["folder", "system", "smart"]
    note_count: int = Field(description="Notes directly in it; for a smart folder, matching notes")


class FolderPage(BaseModel):
    """One page of folders."""

    items: list[FolderItem]
    total: int
    next_cursor: str | None


class TagItem(BaseModel):
    """One hashtag."""

    tag: str
    note_count: int


class TagPage(BaseModel):
    """One page of hashtags."""

    items: list[TagItem]
    total: int
    next_cursor: str | None


class NotePage(BaseModel):
    """One page of notes."""

    items: list[NoteItem]
    total: int
    next_cursor: str | None


class SearchHit(BaseModel):
    """One search result."""

    note: NoteItem
    snippet: str = Field(description="Matching text, with matches between <<< and >>>")


class SearchPage(BaseModel):
    """One page of search results, best first."""

    items: list[SearchHit]
    total: int
    next_cursor: str | None


class AttachmentItem(BaseModel):
    """One attachment."""

    identifier: str
    note_id: int
    note_title: str
    folder: str
    title: str | None
    kind: AttachmentKind
    type_uti: str
    size_bytes: int | None


class AttachmentPage(BaseModel):
    """One page of attachments."""

    items: list[AttachmentItem]
    total: int
    next_cursor: str | None


def _live(conn: sqlite3.Connection) -> list[NoteRecord]:
    """List the notes that are not in Recently Deleted.

    Args:
        conn: Connection to the cached database.

    Returns:
        Note records, newest change first.
    """
    return [r for r in catalog.list_records(conn) if not r.deleted]


def get_stats() -> Stats:
    """Count what is in the database.

    Returns:
        The counts.
    """
    with notes_db() as conn:
        stats = db.get_database_stats(conn)
        kinds: dict[AttachmentKind, int] = {}
        for uti, count in stats.attachment_type_counts.items():
            kind = catalog.attachment_kind(uti)
            kinds[kind] = kinds.get(kind, 0) + count
        return Stats(
            notes=stats.total_notes,
            pinned=stats.pinned_notes,
            locked=stats.locked_notes,
            recently_deleted=stats.deleted_notes,
            with_checklist=stats.notes_with_checklists,
            with_open_checklist_items=stats.notes_with_incomplete_checklists,
            folders=len(db.get_folders(conn)),
            tags=len(_tag_counts(_live(conn))),
            attachments=stats.total_attachments,
            attachments_by_kind=kinds,
            attachments_with_location=stats.attachments_with_location,
            database_size_bytes=stats.database_size_bytes,
        )


def list_folders(*, cursor: Cursor = None) -> FolderPage:
    """List folders by path.

    Args:
        cursor: Cursor of the previous page.

    Returns:
        One page.
    """
    with notes_db() as conn:
        rows = [
            FolderItem(
                path=f.path,
                identifier=f.identifier,
                type=_FOLDER_TYPES.get(f.folder_type, "folder"),
                note_count=f.note_count,
            )
            for f in db.get_folders(conn)
        ]
    items, more = page(
        rows,
        tool="list_folders",
        filters={},
        cursor=cursor,
        key=lambda f: f"{f.path}|{f.identifier}",
    )
    return FolderPage(items=items, total=len(rows), next_cursor=more)


def _tag_counts(records: list[NoteRecord]) -> list[TagItem]:
    """Count the notes per tag, ignoring case.

    Args:
        records: Notes to count over.

    Returns:
        Tags, most used first.
    """
    counts: dict[str, TagItem] = {}
    for record in records:
        for tag in record.tags:
            item = counts.setdefault(tag.casefold(), TagItem(tag=tag, note_count=0))
            item.note_count += 1
    return sorted(counts.values(), key=lambda t: (-t.note_count, t.tag.casefold()))


def list_tags(*, cursor: Cursor = None) -> TagPage:
    """List hashtags, most used first.

    Args:
        cursor: Cursor of the previous page.

    Returns:
        One page.
    """
    with notes_db() as conn:
        rows = _tag_counts(_live(conn))
    items, more = page(
        rows, tool="list_tags", filters={}, cursor=cursor, key=lambda t: t.tag.casefold()
    )
    return TagPage(items=items, total=len(rows), next_cursor=more)


def _local_day(moment: datetime | None) -> date:
    """Give the calendar day of a time on this Mac.

    Args:
        moment: Time in UTC, or None.

    Returns:
        The day, or the earliest possible date for None.
    """
    return moment.astimezone().date() if moment else date.min


def list_notes(
    *,
    folder: Folder = None,
    title_contains: str | None = None,
    tag: str | None = None,
    modified_from: Annotated[date | None, Field(description="First day, YYYY-MM-DD")] = None,
    modified_to: Annotated[date | None, Field(description="Last day, inclusive")] = None,
    created_from: Annotated[date | None, Field(description="First day, YYYY-MM-DD")] = None,
    created_to: Annotated[date | None, Field(description="Last day, inclusive")] = None,
    pinned: bool | None = None,
    locked: bool | None = None,
    checklist: Annotated[
        ChecklistState | None,
        Field(description="open: at least one item unticked, done: all ticked, none: no checklist"),
    ] = None,
    has_attachments: bool | None = None,
    deleted: Annotated[
        bool, Field(description="True lists Recently Deleted instead of the other notes")
    ] = False,
    cursor: Cursor = None,
) -> NotePage:
    """List notes that match every filter given, newest change first.

    Args:
        folder: Folder name or path.
        title_contains: Text in the title, any case.
        tag: Hashtag, with or without the ``#``.
        modified_from: First day of the last change.
        modified_to: Last day of the last change.
        created_from: First day of creation.
        created_to: Last day of creation.
        pinned: Only pinned, or only unpinned, notes.
        locked: Only locked, or only unlocked, notes.
        checklist: Only notes in this checklist state.
        has_attachments: Only notes with, or without, attachments.
        deleted: List Recently Deleted instead.
        cursor: Cursor of the previous page.

    Returns:
        One page.
    """
    filters: dict[str, object] = {k: v for k, v in locals().items() if k != "cursor"}
    wanted_tag = tag.lstrip("#").casefold() if tag else None
    with notes_db() as conn:
        check_folder(conn, folder)
        records = filter_folder(catalog.list_records(conn), folder)
    rows = [
        note_item(r)
        for r in records
        if r.deleted == deleted
        and (title_contains is None or title_contains.casefold() in r.title.casefold())
        and (wanted_tag is None or wanted_tag in [t.casefold() for t in r.tags])
        and (modified_from is None or _local_day(r.modified) >= modified_from)
        and (modified_to is None or _local_day(r.modified) <= modified_to)
        and (created_from is None or _local_day(r.created) >= created_from)
        and (created_to is None or _local_day(r.created) <= created_to)
        and (pinned is None or r.pinned == pinned)
        and (locked is None or r.locked == locked)
        and (checklist is None or r.checklist == checklist)
        and (has_attachments is None or bool(r.attachment_count) == has_attachments)
    ]
    items, more = page(rows, tool="list_notes", filters=filters, cursor=cursor, key=lambda n: n.id)
    return NotePage(items=items, total=len(rows), next_cursor=more)


def search_notes(
    *,
    query: Annotated[
        str,
        Field(
            min_length=1,
            description='SQLite FTS5 query: words (all required), "exact phrase", OR, NOT, '
            "prefix*, title:word, folder:word, content:word. Put words with punctuation in quotes",
        ),
    ],
    folder: Folder = None,
    cursor: Cursor = None,
) -> SearchPage:
    """Search titles, folders and text.

    Args:
        query: FTS5 query.
        folder: Folder name or path.
        cursor: Cursor of the previous page.

    Returns:
        One page, best match first.

    Raises:
        ToolError: If FTS5 rejects the query.
    """
    with notes_db() as conn:
        check_folder(conn, folder)
        try:
            hits = search.query_index(conn, query, show_progress=False)
        except search.SearchQueryError as e:
            raise ToolError(
                f"The search query is not valid ({e}). Put words that contain punctuation in "
                'double quotes, such as "follow-up", and write AND, OR and NOT in capitals'
            ) from e
        records = {r.id: r for r in filter_folder(_live(conn), folder)}
    rows = [
        SearchHit(note=note_item(records[hit.note_id]), snippet=hit.snippet)
        for hit in hits
        if hit.note_id in records
    ]
    items, more = page(
        rows,
        tool="search_notes",
        filters={"query": query, "folder": folder},
        cursor=cursor,
        key=lambda h: h.note.id,
    )
    return SearchPage(items=items, total=len(rows), next_cursor=more)


def list_attachments(
    *,
    note: Annotated[int | str | None, Field(description="Only this note (id or UUID)")] = None,
    folder: Folder = None,
    kind: AttachmentKind | None = None,
    title_contains: str | None = None,
    cursor: Cursor = None,
) -> AttachmentPage:
    """List attachments that match every filter given, newest changed note first.

    Args:
        note: Only the attachments of this note.
        folder: Folder name or path.
        kind: Only this kind.
        title_contains: Text in the attachment's name, any case.
        cursor: Cursor of the previous page.

    Returns:
        One page.
    """
    with notes_db() as conn:
        check_folder(conn, folder)
        records = [find_note(conn, note)] if note is not None else _live(conn)
        records = filter_folder(records, folder)
        by_note: dict[int, list[AttachmentItem]] = {r.id: [] for r in records}
        parents = {r.id: r for r in records}
        for a in catalog.list_attachment_records(conn):
            parent = parents.get(a.note_id)
            if (
                parent is None
                or (kind is not None and a.kind != kind)
                or (title_contains and title_contains.casefold() not in (a.title or "").casefold())
            ):
                continue
            by_note[a.note_id].append(
                AttachmentItem(
                    identifier=a.identifier,
                    note_id=a.note_id,
                    note_title=parent.title,
                    folder=parent.folder,
                    title=a.title,
                    kind=a.kind,
                    type_uti=a.type_uti,
                    size_bytes=a.size_bytes,
                )
            )
    rows = [item for items in by_note.values() for item in items]
    items, more = page(
        rows,
        tool="list_attachments",
        filters={"note": note, "folder": folder, "kind": kind, "title": title_contains},
        cursor=cursor,
        key=lambda a: a.identifier,
    )
    return AttachmentPage(items=items, total=len(rows), next_cursor=more)


def browse_specs(settings: Settings) -> list[ToolSpec]:
    """List this module's tools.

    Args:
        settings: How the server was started.

    Returns:
        The tool specs.
    """

    def get_status() -> Status:
        """Describe the server and the copy it reads.

        Returns:
            The status.
        """
        with notes_db() as conn:
            stats = db.get_database_stats(conn)
        return Status(
            version=__version__,
            notes_changed=stats.cache_modified,
            note_count=stats.total_notes,
            search_index_fresh=stats.fts_index_fresh,
            export_dir=str(settings.export_dir) if settings.export_dir else None,
        )

    return [
        ToolSpec(
            "get_status",
            "Server version, how current the notes are, and where exports go.",
            get_status,
        ),
        ToolSpec(
            "get_stats",
            "Totals for the whole database: notes, folders, tags, checklists, attachments by kind.",
            get_stats,
        ),
        ToolSpec(
            "list_folders", "Every folder with its full path, type and note count.", list_folders
        ),
        ToolSpec("list_tags", "Every hashtag and how many notes use it.", list_tags),
        ToolSpec(
            "list_notes",
            "Find notes by metadata: folder, title, tag, dates, pinned, locked, checklist state, "
            "attachments. Newest change first. To search the text of notes, use search_notes.",
            list_notes,
        ),
        ToolSpec(
            "search_notes",
            "Full-text search over note text, titles and folders, best match first, with "
            "snippets. Text inside locked notes and attachments is not searched.",
            search_notes,
        ),
        ToolSpec(
            "list_attachments",
            "Find attachments by note, folder, kind or name. Metadata only; export_attachments "
            "writes the files.",
            list_attachments,
        ),
    ]
