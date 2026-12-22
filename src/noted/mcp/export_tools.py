"""Tools that write copies of notes into the export directory.

Every call makes a new subdirectory, so nothing already there is ever replaced. The
write guard refuses a path anywhere else, whatever a note's title or folder is.
"""

import itertools
import shutil
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from noted import attachments, catalog, export, pdf
from noted.mcp.common import (
    Cursor,
    Folder,
    NoteItem,
    NoteRef,
    ToolSpec,
    check_folder,
    filter_folder,
    find_note,
    load_content,
    note_item,
    notes_db,
)
from noted.mcp.paging import page
from noted.models import Attachment

_SUFFIXES = {"markdown": ".md", "json": ".json", "html": ".html", "pdf": ".pdf"}

# Keeps a file name within the file system's 255 bytes, with room for a suffix
_NAME_BYTES = 180


class SkippedAttachment(BaseModel):
    """An attachment that was not written."""

    identifier: str
    type_uti: str
    reason: str | None


class NoteExport(BaseModel):
    """What export_note wrote."""

    note_id: int
    directory: str
    file: str = Field(description="The note, or the .7z archive when zip was asked for")
    attachments_exported: int
    attachments_skipped: list[SkippedAttachment]


class AttachmentExport(BaseModel):
    """What export_attachments wrote."""

    note_id: int
    directory: str
    files: list[str]
    skipped: list[SkippedAttachment]


class FailedNote(BaseModel):
    """A note that could not be exported."""

    note_id: int
    title: str
    error: str


class NotesExport(BaseModel):
    """What export_notes wrote, or would write."""

    dry_run: bool
    notes_matched: int
    folders: dict[str, int] = Field(description="Matched notes per folder")
    directory: str | None
    archive: str | None
    index: str | None = Field(description="JSON file listing every exported note and its path")
    exported: int
    locked: int = Field(description="Locked notes: each gets a placeholder file")
    failed: list[FailedNote]
    attachments_exported: int
    preview: list[NoteItem] = Field(description="Dry run only: one page of the matched notes")
    next_cursor: str | None


def _short_name(title: str) -> str:
    """Make a file name out of a title.

    Args:
        title: Note title.

    Returns:
        A name without separators or a leading dot, short enough for any suffix.
    """
    name = attachments.sanitize_filename(title).strip().lstrip(".")
    return name.encode()[:_NAME_BYTES].decode(errors="ignore").strip() or "note"


def _new_directory(export_dir: Path, name: str) -> Path:
    """Create a directory that did not exist.

    Args:
        export_dir: Export directory.
        name: What the export is of.

    Returns:
        The new directory.
    """
    export_dir.mkdir(parents=True, exist_ok=True)
    # No dot: create_full_archive replaces what follows one
    stem = f"{_short_name(name).replace('.', '_')} {datetime.now().astimezone():%Y-%m-%d %H%M%S}"
    for number in itertools.count(1):
        path = export_dir / (stem if number == 1 else f"{stem} {number}")
        try:
            path.mkdir()
        except FileExistsError:
            continue
        return path
    raise AssertionError("unreachable")


def _skipped(result: attachments.AttachmentExportResult) -> list[SkippedAttachment]:
    """List what an attachment export left out.

    Args:
        result: Export result.

    Returns:
        The skipped attachments with the reasons.
    """
    return [
        SkippedAttachment(identifier=a.identifier, type_uti=a.type_uti, reason=a.skip_reason)
        for a in result.skipped
    ]


def export_specs(export_dir: Path) -> list[ToolSpec]:
    """List this module's tools.

    Args:
        export_dir: The one directory they write to.

    Returns:
        The tool specs.
    """

    def export_note(
        *,
        note: NoteRef,
        format: Literal["markdown", "json", "html", "pdf"] = "markdown",  # noqa: A002 - the name the model sees
        toc: Annotated[bool, Field(description="Add a table of contents")] = False,
        zip: Annotated[bool, Field(description="Pack everything into one .7z file")] = False,  # noqa: A002 - the name the model sees
    ) -> NoteExport:
        """Export one note with its attachments.

        Args:
            note: Note id or UUID.
            format: File format.
            toc: Add a table of contents.
            zip: Pack the result.

        Returns:
            What was written.

        Raises:
            ToolError: If the note cannot be read or PDF output is not available.
        """
        with notes_db() as conn:
            record = find_note(conn, note)
            load_content(conn, record)  # Refuses a locked note before a directory is made
            if format == "pdf":
                try:
                    pdf.load_weasyprint()
                except pdf.PdfUnavailableError as e:
                    raise ToolError(str(e)) from e
            name = _short_name(record.title)
            directory = _new_directory(export_dir, record.title)
            try:
                result = export.export_note_file(
                    conn,
                    record.to_note(),
                    directory / f"{name}{_SUFFIXES[format]}",
                    name,
                    toc=toc,
                    create_archive=zip,
                    link_attachments=True,
                )
            except Exception:
                shutil.rmtree(directory, ignore_errors=True)
                raise
        return NoteExport(
            note_id=record.id,
            directory=str(directory),
            file=str(result.archive_path or result.note_path),
            attachments_exported=len(result.attachments.exported),
            attachments_skipped=_skipped(result.attachments),
        )

    def export_notes(
        *,
        folder: Folder = None,
        notes: Annotated[
            list[int | str] | None, Field(description="Only these notes (ids or UUIDs)")
        ] = None,
        all_notes: Annotated[bool, Field(description="Required to export everything")] = False,
        include_deleted: Annotated[
            bool, Field(description="Also export matching notes in Recently Deleted")
        ] = False,
        toc: Annotated[bool, Field(description="Add a table of contents to each note")] = False,
        zip: Annotated[bool, Field(description="Also pack everything into a .7z file")] = False,  # noqa: A002 - the name the model sees
        dry_run: Annotated[
            bool, Field(description="Write nothing; list what would be exported")
        ] = False,
        cursor: Cursor = None,
    ) -> NotesExport:
        """Export many notes as Markdown in their folder structure.

        Args:
            folder: Folder name or path.
            notes: Note ids or UUIDs.
            all_notes: Export everything.
            include_deleted: Include Recently Deleted.
            toc: Add a table of contents to each note.
            zip: Also pack the result.
            dry_run: Only list the matches.
            cursor: Cursor of the previous page of a dry run.

        Returns:
            What was, or would be, written.

        Raises:
            ToolError: If the arguments do not select notes one way.
        """
        if [folder is not None, notes is not None, all_notes].count(True) != 1:
            raise ToolError("Give exactly one of folder, notes or all_notes=true")
        if cursor and not dry_run:
            raise ToolError("cursor pages through a dry run only")
        with notes_db() as conn:
            check_folder(conn, folder)
            if notes is not None:
                found = {r.id: r for r in (find_note(conn, n) for n in notes)}
                records = list(found.values())
            else:
                records = [
                    r
                    for r in filter_folder(catalog.list_records(conn), folder)
                    if include_deleted or not r.deleted
                ]
            if not records:
                raise ToolError("No notes match, so nothing was exported")
            folders: dict[str, int] = {}
            for record in sorted(records, key=lambda r: r.folder.casefold()):
                folders[record.folder] = folders.get(record.folder, 0) + 1

            if dry_run:
                preview, more = page(
                    [note_item(r) for r in records],
                    tool="export_notes",
                    filters={
                        "folder": folder,
                        "notes": notes,
                        "all": all_notes,
                        "deleted": include_deleted,
                    },
                    cursor=cursor,
                    key=lambda n: n.id,
                )
                return NotesExport(
                    dry_run=True,
                    notes_matched=len(records),
                    folders=folders,
                    directory=None,
                    archive=None,
                    index=None,
                    exported=0,
                    locked=sum(r.locked for r in records),
                    failed=[],
                    attachments_exported=0,
                    preview=preview,
                    next_cursor=more,
                )

            directory = _new_directory(export_dir, folder or "Notes")
            result = export.export_notes(
                conn,
                [r.to_note() for r in records],
                export.ExportOptions(output_dir=directory, create_archive=zip, toc=toc, quiet=True),
            )
        return NotesExport(
            dry_run=False,
            notes_matched=len(records),
            folders=folders,
            directory=str(directory),
            archive=str(result.archive_path) if result.archive_path else None,
            index=str(directory / "index.json"),
            exported=result.exported_count,
            locked=result.locked_count,
            failed=[
                FailedNote(note_id=e.note_id, title=e.title, error=e.error) for e in result.errors
            ],
            attachments_exported=result.total_attachments,
            preview=[],
            next_cursor=None,
        )

    def export_attachments(
        *,
        note: NoteRef,
        identifiers: Annotated[
            list[str] | None,
            Field(description="Only these attachments (from list_attachments); all without it"),
        ] = None,
    ) -> AttachmentExport:
        """Export a note's attachment files without the note.

        Args:
            note: Note id or UUID.
            identifiers: Attachment UUIDs.

        Returns:
            What was written.

        Raises:
            ToolError: If an identifier is not in the note, or there is nothing to export.
        """
        with notes_db() as conn:
            record = find_note(conn, note)
            chosen: list[Attachment] = load_content(conn, record).attachments or []
            if identifiers is not None:
                by_id = {a.identifier.casefold(): a for a in chosen}
                unknown = [i for i in identifiers if i.casefold() not in by_id]
                if unknown:
                    raise ToolError(f"Not attachments of note {record.id}: {', '.join(unknown)}")
                chosen = [by_id[i.casefold()] for i in dict.fromkeys(identifiers)]
            if all(attachments.get_skip_reason(a.type_uti) for a in chosen):
                raise ToolError(f"Note {record.id} has no such attachments with files to export")
            directory = _new_directory(export_dir, record.title)
            result = attachments.export_attachments(
                conn, chosen, directory, _short_name(record.title), record.to_note()
            )
        base = result.attachments_dir or directory
        return AttachmentExport(
            note_id=record.id,
            directory=str(base),
            files=[str(base / a.filename) for a in result.exported if a.filename],
            skipped=_skipped(result),
        )

    return [
        ToolSpec(
            "export_note",
            "Write one note and its attachments to a new folder in the export directory, as "
            "Markdown, JSON, HTML or PDF. HEIC photos are not drawn in a PDF, only exported beside "
            "it. Changes nothing in Apple Notes.",
            export_note,
            exports=True,
        ),
        ToolSpec(
            "export_notes",
            "Write notes as Markdown to a new folder in the export directory. Give exactly one of "
            "folder, notes or all_notes. A locked note becomes a placeholder file. Use dry_run "
            "first to see what matches. All notes can take minutes. "
            "Changes nothing in Apple Notes.",
            export_notes,
            exports=True,
        ),
        ToolSpec(
            "export_attachments",
            "Write a note's attachment files to a new folder in the export directory. Changes "
            "nothing in Apple Notes.",
            export_attachments,
            exports=True,
        ),
    ]
