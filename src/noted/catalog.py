"""Note and attachment records with everything a caller may filter on.

Used by the MCP tools. Unlike ``db.Note``, a record always carries the full folder
path, tags, and the pinned, locked, checklist and deleted state.
"""

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from noted import db, display
from noted.models import FormattedRun, Note, NoteContent, ParagraphType

HASHTAG_UTI = "com.apple.notes.inlinetextattachment.hashtag"
NO_FOLDER = "(No Folder)"

type ChecklistState = Literal["none", "open", "done"]
type AttachmentKind = Literal[
    "image", "pdf", "video", "office", "table", "link", "email", "drawing", "other"
]

_GROUP_KINDS: dict[str, AttachmentKind] = {
    "Images": "image",
    "PDFs": "pdf",
    "Videos": "video",
    "Office": "office",
    "Tables": "table",
    "Links": "link",
    "Emails": "email",
    "Drawings": "drawing",
}


@dataclass
class NoteRecord:
    """A note's metadata.

    Attributes:
        id: Row ID in the database.
        identifier: Note UUID.
        title: Note title.
        folder: Full folder path.
        created: When the note was created.
        modified: When the note was last modified.
        pinned: Whether the note is pinned.
        locked: Whether the note is password-protected.
        deleted: Whether the note is in Recently Deleted.
        checklist: Whether the note has a checklist, and if any item is open.
        attachment_count: Attachments, not counting inline text such as tags.
        tags: Hashtags without the ``#``, sorted.
    """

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
    tags: list[str] = field(default_factory=list)

    def to_note(self) -> Note:
        """Build the model the renderers and exporters take.

        Returns:
            Note with the full folder path.
        """
        return Note(
            id=self.id,
            identifier=self.identifier,
            title=self.title,
            folder=self.folder,
            created=self.created,
            modified=self.modified,
            has_checklist=self.checklist != "none",
            checklist_complete=self.checklist == "done",
            is_locked=self.locked,
        )


@dataclass
class AttachmentRecord:
    """An attachment's metadata.

    Attributes:
        identifier: Attachment UUID.
        note_id: Row ID of the note holding it.
        title: Display name, if known.
        type_uti: Uniform Type Identifier.
        kind: Broad type.
        size_bytes: File size, if recorded.
    """

    identifier: str
    note_id: int
    title: str | None
    type_uti: str
    kind: AttachmentKind
    size_bytes: int | None


@dataclass
class ChecklistItem:
    """One checklist line.

    Attributes:
        text: Item text.
        checked: Whether it is ticked.
        indent: Nesting depth.
    """

    text: str
    checked: bool
    indent: int


def attachment_kind(uti: str) -> AttachmentKind:
    """Sort a UTI into a broad type.

    Args:
        uti: Uniform Type Identifier.

    Returns:
        The kind, ``other`` when unknown.
    """
    return _GROUP_KINDS.get(display._UTI_TO_GROUP.get(uti, ""), "other")


def in_folder(path: str, folder: str) -> bool:
    """Check whether a folder path is a folder, or lies below it.

    Whole names are compared, ignoring case: ``work`` matches ``Work``,
    ``Work/Projects`` and ``Personal/Work``, but not ``Homework``.

    Args:
        path: Full folder path.
        folder: Folder name or path.

    Returns:
        True if it matches.
    """
    wanted = folder.strip("/").casefold()
    return bool(wanted) and f"/{wanted}/" in f"/{path.casefold()}/"


def list_records(conn: sqlite3.Connection) -> list[NoteRecord]:
    """Read every note, deleted ones included, newest change first.

    Args:
        conn: Connection to the cached database.

    Returns:
        All note records.
    """
    paths = db.get_folder_paths(conn)
    tags = _tags_by_note(conn)
    counts = {
        note_id: sum(types.values()) for note_id, types in db.get_all_attachment_types(conn).items()
    }
    rows = conn.execute(f"""
        SELECT n.Z_PK AS id, n.ZIDENTIFIER AS identifier, n.ZTITLE1 AS title,
               n.ZFOLDER AS folder_id, n.ZCREATIONDATE3 AS created,
               n.ZMODIFICATIONDATE1 AS modified, n.ZISPINNED AS pinned,
               n.ZISPASSWORDPROTECTED AS locked, n.ZHASCHECKLIST AS has_checklist,
               n.ZHASCHECKLISTINPROGRESS AS open_items, {db.deleted_note_sql(conn)} AS deleted
        FROM ZICCLOUDSYNCINGOBJECT n
        WHERE n.ZTITLE1 IS NOT NULL
        ORDER BY n.ZMODIFICATIONDATE1 DESC, n.Z_PK
    """)
    records = []
    for row in rows:
        checklist: ChecklistState = "none"
        if row["has_checklist"]:
            checklist = "open" if row["open_items"] else "done"
        records.append(
            NoteRecord(
                id=row["id"],
                identifier=row["identifier"] or "",
                title=row["title"] or "(Untitled)",
                folder="Recently Deleted"
                if row["deleted"]
                else paths.get(row["folder_id"], NO_FOLDER),
                created=db.apple_timestamp_to_datetime(row["created"]),
                modified=db.apple_timestamp_to_datetime(row["modified"]),
                pinned=bool(row["pinned"]),
                locked=bool(row["locked"]),
                deleted=bool(row["deleted"]),
                checklist=checklist,
                attachment_count=counts.get(row["id"], 0),
                tags=tags.get(row["id"], []),
            )
        )
    return records


def _tags_by_note(conn: sqlite3.Connection) -> dict[int, list[str]]:
    """Read the hashtags of every note.

    Args:
        conn: Connection to the cached database.

    Returns:
        Mapping of note row ID to its tags.
    """
    rows = conn.execute(
        """
        SELECT ZNOTE1 AS note_id, COALESCE(ZALTTEXT, ZTOKENCONTENTIDENTIFIER) AS tag
        FROM ZICCLOUDSYNCINGOBJECT
        WHERE ZTYPEUTI1 = ? AND ZNOTE1 IS NOT NULL
        """,
        (HASHTAG_UTI,),
    )
    found: dict[int, dict[str, str]] = {}
    for row in rows:
        tag = (row["tag"] or "").lstrip("#")
        if tag:
            found.setdefault(row["note_id"], {}).setdefault(tag.casefold(), tag)
    return {note_id: sorted(by_key.values()) for note_id, by_key in found.items()}


def list_attachment_records(conn: sqlite3.Connection) -> list[AttachmentRecord]:
    """Read every attachment that belongs to a note.

    Args:
        conn: Connection to the cached database.

    Returns:
        All attachment records, in database order.
    """
    rows = conn.execute("""
        SELECT a.ZIDENTIFIER AS identifier, a.ZNOTE AS note_id, a.ZTYPEUTI AS uti,
               COALESCE(a.ZTITLE, m.ZFILENAME) AS title, a.ZFILESIZE AS size
        FROM ZICCLOUDSYNCINGOBJECT a
        LEFT JOIN ZICCLOUDSYNCINGOBJECT m ON a.ZMEDIA = m.Z_PK
        WHERE a.ZNOTE IS NOT NULL AND a.ZTYPEUTI IS NOT NULL AND a.ZIDENTIFIER IS NOT NULL
        ORDER BY a.Z_PK
    """)
    return [
        AttachmentRecord(
            identifier=row["identifier"],
            note_id=row["note_id"],
            title=row["title"],
            type_uti=row["uti"],
            kind=attachment_kind(row["uti"]),
            size_bytes=row["size"] or None,
        )
        for row in rows
    ]


def checklist_items(content: NoteContent) -> list[ChecklistItem]:
    """List a note's checklist lines in order.

    Args:
        content: Parsed note content.

    Returns:
        The items, without empty lines.
    """
    names = {a.identifier: a.title or "" for a in content.attachments or []}
    items: list[ChecklistItem] = []
    text = ""
    last: FormattedRun | None = None

    def finish() -> None:
        """Store the line collected so far."""
        nonlocal text
        if text.strip() and last is not None and last.paragraph_style is not None:
            style = last.paragraph_style
            items.append(ChecklistItem(text.strip(), style.is_checked, style.indent_level))
        text = ""

    for run in content.formatted_runs or []:
        style = run.paragraph_style
        if style is None or style.paragraph_type != ParagraphType.CHECKLIST:
            finish()
            continue
        parts = run.text.replace("\ufffc", names.get(run.attachment_identifier or "", "")).split(
            "\n"
        )
        for index, part in enumerate(parts):
            if index:
                finish()
            if part:
                text += part
                last = run
    finish()
    return items
