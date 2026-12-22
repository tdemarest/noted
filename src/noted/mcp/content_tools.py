"""Tools that read what is inside notes."""

import re
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from noted import catalog, display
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
from noted.mcp.paging import page, page_text
from noted.models import NoteContent
from noted.outline import Heading, split_urls

type LinkKind = Literal["link", "url", "note", "card"]

_NOTE_URL = re.compile(r"applenotes:.*?([0-9A-F]{8}(?:-[0-9A-F]{4}){3}-[0-9A-F]{12})", re.I)


class NoteText(BaseModel):
    """A note's content, or one part of it."""

    note: NoteItem
    format: Literal["markdown", "text", "html", "json"]
    content: str
    next_cursor: str | None = Field(
        description="Set when the note continues; the parts joined in order are the whole text"
    )


class OutlineItem(BaseModel):
    """One heading."""

    level: int
    text: str
    anchor: str = Field(description="Pass as section to get_note")


class NoteOutline(BaseModel):
    """A note's headings in order."""

    note_id: int
    title: str
    items: list[OutlineItem]


class TableItem(BaseModel):
    """One table."""

    identifier: str
    rows: list[list[str]]
    unavailable_reason: str | None = Field(description="Why the table could not be read")


class TablePage(BaseModel):
    """One page of a note's tables."""

    note_id: int
    items: list[TableItem]
    total: int
    next_cursor: str | None


class LinkItem(BaseModel):
    """One link target."""

    url: str
    text: str | None
    kind: LinkKind = Field(
        description="link: linked text, url: address typed as text, note: another note, "
        "card: web page preview"
    )
    target_note_id: int | None = Field(description="Id of the linked note, when it is here")


class LinkPage(BaseModel):
    """One page of a note's links."""

    note_id: int
    items: list[LinkItem]
    total: int
    next_cursor: str | None


class ChecklistRow(BaseModel):
    """One checklist item."""

    note_id: int
    note_title: str
    folder: str
    position: int = Field(description="Place among the checklist items of its note, from 1")
    text: str
    checked: bool
    indent: int


class ChecklistPage(BaseModel):
    """One page of checklist items."""

    items: list[ChecklistRow]
    total: int
    locked_notes_skipped: int
    unreadable_note_ids: list[int]
    next_cursor: str | None


def _cut_section(markdown: str, headings: list[Heading], section: str) -> str:
    """Cut one section out of a rendered note: its heading up to the next of its level.

    Args:
        markdown: The whole note.
        headings: Its headings in order.
        section: Anchor, or heading text.

    Returns:
        The section, with its subsections.

    Raises:
        ToolError: If there is no such heading.
    """
    wanted = section.lstrip("#").strip()
    index = next((i for i, h in enumerate(headings) if h.anchor == wanted), None)
    if index is None:
        index = next(
            (i for i, h in enumerate(headings) if h.text.casefold() == wanted.casefold()), None
        )
    if index is None:
        raise ToolError(f"No section '{section}'. get_note_outline lists the anchors")

    lines = markdown.split("\n")
    starts: list[int] = []
    fenced = False
    # Line 0 is the note title, which is not among the headings
    for number, line in enumerate(lines[1:], start=1):
        if line.startswith("```"):
            fenced = not fenced
        if fenced or len(starts) == len(headings):
            continue
        heading = headings[len(starts)]
        if line.rstrip() == f"{'#' * heading.level} {heading.text}".split("\n")[0].rstrip():
            starts.append(number)
    if len(starts) != len(headings):
        raise ToolError("The sections of this note cannot be told apart. Read it without section")
    end = next(
        (
            starts[i]
            for i in range(index + 1, len(headings))
            if headings[i].level <= headings[index].level
        ),
        len(lines),
    )
    return "\n".join(lines[starts[index] : end])


def get_note(
    *,
    note: NoteRef,
    format: Literal["markdown", "text", "html", "json"] = "markdown",  # noqa: A002 - the name the model sees
    section: Annotated[
        str | None,
        Field(description="Only this section (anchor or heading text). Markdown only"),
    ] = None,
    cursor: Cursor = None,
) -> NoteText:
    """Read a note.

    Args:
        note: Note id or UUID.
        format: Output format.
        section: Only this section.
        cursor: Cursor of the previous part.

    Returns:
        The content, or one part of it.

    Raises:
        ToolError: If the note cannot be read or the arguments do not fit together.
    """
    if section is not None and format != "markdown":
        raise ToolError("section works with format 'markdown' only")
    with notes_db() as conn:
        record = find_note(conn, note)
        content = load_content(conn, record)
    model = record.to_note()
    if format == "json":
        text = display.get_note_json(model, content)
    elif format == "html":
        text = display.get_note_html(model, content)
    elif format == "text":
        text = display.get_note_text(model, content)
    else:
        text = display.get_note_markdown(model, content)
        if section is not None:
            text = _cut_section(text, display.collect_headings(model, content), section)
    part, more = page_text(
        text,
        tool="get_note",
        # The change time makes a cursor stop working when the note is edited
        filters={
            "note": record.id,
            "format": format,
            "section": section,
            "modified": record.modified,
        },
        cursor=cursor,
    )
    return NoteText(note=note_item(record), format=format, content=part, next_cursor=more)


def get_note_outline(*, note: NoteRef) -> NoteOutline:
    """List a note's headings.

    Args:
        note: Note id or UUID.

    Returns:
        The headings.
    """
    with notes_db() as conn:
        record = find_note(conn, note)
        content = load_content(conn, record)
    return NoteOutline(
        note_id=record.id,
        title=record.title,
        items=[
            OutlineItem(level=h.level, text=h.text, anchor=h.anchor)
            for h in display.collect_headings(record.to_note(), content)
        ],
    )


def get_note_tables(*, note: NoteRef, cursor: Cursor = None) -> TablePage:
    """Read a note's tables as rows of cells.

    Args:
        note: Note id or UUID.
        cursor: Cursor of the previous page.

    Returns:
        One page.
    """
    with notes_db() as conn:
        record = find_note(conn, note)
        content = load_content(conn, record)
    rows = [
        TableItem(
            identifier=a.identifier,
            rows=[
                [a.table.get_cell(r, c) for c in range(a.table.columns)]
                for r in range(a.table.rows)
            ]
            if a.table
            else [],
            unavailable_reason=a.unavailable_reason,
        )
        for a in content.attachments or []
        if catalog.attachment_kind(a.type_uti) == "table"
    ]
    items, more = page(
        rows,
        tool="get_note_tables",
        filters={"note": record.id},
        cursor=cursor,
        key=lambda t: t.identifier,
    )
    return TablePage(note_id=record.id, items=items, total=len(rows), next_cursor=more)


def _links(content: NoteContent, ids: dict[str, int]) -> list[LinkItem]:
    """Collect a note's link targets, each once.

    Args:
        content: Parsed note content.
        ids: Row IDs by lowercase note UUID.

    Returns:
        Linked text and typed addresses in order, then note links and page previews.
    """
    found: dict[str, LinkItem] = {}

    def add(url: str, text: str | None, kind: LinkKind) -> None:
        """Record a target the first time it is seen.

        Args:
            url: Link target.
            text: Linked text, if any.
            kind: Where the link came from.
        """
        match = _NOTE_URL.match(url)
        target = ids.get(match.group(1).casefold()) if match else None
        found.setdefault(
            url,
            LinkItem(url=url, text=text, kind="note" if match else kind, target_note_id=target),
        )

    linked: str | None = None
    label = ""
    plain = ""
    for run in content.formatted_runs or []:
        if run.link != linked:
            if linked:
                add(linked, label.strip() or None, "link")
            linked, label = run.link, ""
        if run.link:
            label += run.text
        # A break, so that text on both sides of a link is not read as one address
        plain += "\n" if run.link else run.text
    if linked:
        add(linked, label.strip() or None, "link")
    for piece, is_url in split_urls(plain if content.formatted_runs else content.text or ""):
        if is_url:
            add(piece, None, "url")
    for attachment in content.attachments or []:
        if attachment.url:
            add(attachment.url, attachment.title, "card")
    return list(found.values())


def get_note_links(*, note: NoteRef, cursor: Cursor = None) -> LinkPage:
    """List where a note links to.

    Args:
        note: Note id or UUID.
        cursor: Cursor of the previous page.

    Returns:
        One page.
    """
    with notes_db() as conn:
        record = find_note(conn, note)
        content = load_content(conn, record)
        ids = {r.identifier.casefold(): r.id for r in catalog.list_records(conn)}
    rows = _links(content, ids)
    items, more = page(
        rows,
        tool="get_note_links",
        filters={"note": record.id},
        cursor=cursor,
        key=lambda link: link.url,
    )
    return LinkPage(note_id=record.id, items=items, total=len(rows), next_cursor=more)


def list_checklist_items(
    *,
    state: Literal["open", "done", "all"] = "open",
    note: Annotated[int | str | None, Field(description="Only this note (id or UUID)")] = None,
    folder: Folder = None,
    cursor: Cursor = None,
) -> ChecklistPage:
    """List checklist items across notes, newest changed note first.

    Args:
        state: Unticked items, ticked items or both.
        note: Only the items of this note.
        folder: Folder name or path.
        cursor: Cursor of the previous page.

    Returns:
        One page.
    """
    rows: list[ChecklistRow] = []
    locked = 0
    unreadable: list[int] = []
    with notes_db() as conn:
        check_folder(conn, folder)
        if note is not None:
            records = [find_note(conn, note)]
        else:
            records = [r for r in catalog.list_records(conn) if not r.deleted]
        for record in filter_folder(records, folder):
            if record.checklist == "none":
                continue
            if record.locked:
                locked += 1
                continue
            try:
                found = catalog.checklist_items(load_content(conn, record))
            except ToolError:
                unreadable.append(record.id)
                continue
            rows += [
                ChecklistRow(
                    note_id=record.id,
                    note_title=record.title,
                    folder=record.folder,
                    position=position,
                    text=item.text,
                    checked=item.checked,
                    indent=item.indent,
                )
                for position, item in enumerate(found, start=1)
                if state == "all" or item.checked == (state == "done")
            ]
    items, more = page(
        rows,
        tool="list_checklist_items",
        filters={"state": state, "note": note, "folder": folder},
        cursor=cursor,
        key=lambda i: f"{i.note_id}:{i.position}",
    )
    return ChecklistPage(
        items=items,
        total=len(rows),
        locked_notes_skipped=locked,
        unreadable_note_ids=unreadable,
        next_cursor=more,
    )


CONTENT_SPECS = [
    ToolSpec(
        "get_note",
        "Read a note's content, whole or one section. A long note comes in parts: pass "
        "next_cursor back until it is null. Attachments show as markers.",
        get_note,
    ),
    ToolSpec(
        "get_note_outline",
        "A note's headings with the anchors get_note takes as section.",
        get_note_outline,
    ),
    ToolSpec("get_note_tables", "A note's tables as rows of cell text.", get_note_tables),
    ToolSpec(
        "get_note_links",
        "Where a note links to: web addresses, page previews and other notes.",
        get_note_links,
    ),
    ToolSpec(
        "list_checklist_items",
        "Checklist items across all notes, one folder or one note: open, done or all.",
        list_checklist_items,
    ),
]
