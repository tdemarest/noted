"""A synthetic Apple Notes directory for the MCP tests."""

import gzip
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from noted.models import ParagraphType

NOTES_SUBDIR = "Library/Group Containers/group.com.apple.notes"
PLAN_UUID = "AAAAAAAA-0000-4000-8000-000000000001"
RECIPE_UUID = "AAAAAAAA-0000-4000-8000-000000000002"
IMAGE_UUID = "BBBBBBBB-0000-4000-8000-000000000001"
MEDIA_UUID = "CCCCCCCC-0000-4000-8000-000000000001"
IMAGE_BYTES = b"not really a jpeg"
LONG_LINES = 2000


@dataclass
class Run:
    """One formatted run of a synthetic note.

    Attributes:
        text: Run text.
        kind: Paragraph type, or None for body text.
        checked: Whether a checklist item is ticked.
        link: Link target.
        attachment: UUID of the attachment the run stands for.
    """

    text: str
    kind: int | None = None
    checked: bool = False
    link: str | None = None
    attachment: str | None = None


def _varint(value: int) -> bytes:
    """Encode a protobuf varint.

    Args:
        value: Non-negative number.

    Returns:
        Encoded bytes.
    """
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _number(field: int, value: int) -> bytes:
    """Encode a varint field.

    Args:
        field: Field number.
        value: Field value.

    Returns:
        Encoded field.
    """
    return _varint(field << 3) + _varint(value)


def _data(field: int, value: bytes) -> bytes:
    """Encode a length-delimited field.

    Args:
        field: Field number.
        value: Field content.

    Returns:
        Encoded field.
    """
    return _varint(field << 3 | 2) + _varint(len(value)) + value


def body(*runs: Run) -> bytes:
    """Build a note body the way Notes stores it.

    Args:
        *runs: The runs in order.

    Returns:
        Compressed protobuf.
    """
    note = _data(2, "".join(r.text for r in runs).encode())
    for run in runs:
        encoded = _number(1, len(run.text))
        if run.kind is not None:
            style = _number(1, run.kind)
            if run.kind == ParagraphType.CHECKLIST:
                style += _data(5, _data(1, b"x" * 16) + _number(2, int(run.checked)))
            encoded += _data(2, style)
        if run.link:
            encoded += _data(9, run.link.encode())
        if run.attachment:
            encoded += _data(12, _data(1, run.attachment.encode()) + _data(2, b"public.jpeg"))
        note += _data(5, encoded)
    return gzip.compress(_data(2, _data(3, note)))


def make_world(home: Path) -> Path:
    """Create the Notes directory under a home directory.

    Folders: Work, Work/Projects, Homework. Notes: 1 Plan (pinned, tagged, with
    headings, checklist, links and an image), 2 Recipe, 3 locked, 4 deleted, 5 long.

    Args:
        home: Home directory.

    Returns:
        The Notes directory.
    """
    notes_dir = home / NOTES_SUBDIR
    media = notes_dir / "Accounts/ACCOUNT/Media" / MEDIA_UUID / "1_x"
    media.mkdir(parents=True)
    (media / "photo.jpg").write_bytes(IMAGE_BYTES)

    conn = sqlite3.connect(notes_dir / "NoteStore.sqlite")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
            Z_PK INTEGER PRIMARY KEY, ZIDENTIFIER TEXT, ZTITLE TEXT, ZTITLE1 TEXT, ZTITLE2 TEXT,
            ZFOLDER INTEGER, ZPARENT INTEGER, ZFOLDERTYPE INTEGER, ZSMARTFOLDERQUERYJSON TEXT,
            ZCREATIONDATE3 REAL, ZMODIFICATIONDATE1 REAL, ZMARKEDFORDELETION INTEGER,
            ZISPINNED INTEGER, ZISPASSWORDPROTECTED INTEGER, ZHASCHECKLIST INTEGER,
            ZHASCHECKLISTINPROGRESS INTEGER, ZNOTE INTEGER, ZNOTE1 INTEGER, ZTYPEUTI TEXT,
            ZTYPEUTI1 TEXT, ZALTTEXT TEXT, ZTOKENCONTENTIDENTIFIER TEXT, ZMEDIA INTEGER,
            ZFILENAME TEXT, ZFILESIZE INTEGER, ZURLSTRING TEXT, ZMERGEABLEDATA1 BLOB
        )
    """)
    conn.execute("CREATE TABLE ZICNOTEDATA (Z_PK INTEGER PRIMARY KEY, ZNOTE INTEGER, ZDATA BLOB)")
    conn.execute("CREATE TABLE ZICLOCATION (Z_PK INTEGER PRIMARY KEY)")

    def insert(**values: object) -> None:
        """Add one row to the main table.

        Args:
            **values: Column values.
        """
        marks = ", ".join("?" * len(values))
        conn.execute(
            f"INSERT INTO ZICCLOUDSYNCINGOBJECT ({', '.join(values)}) VALUES ({marks})",
            list(values.values()),
        )

    insert(Z_PK=100, ZIDENTIFIER="F1", ZTITLE2="Work")
    insert(Z_PK=101, ZIDENTIFIER="F2", ZTITLE2="Projects", ZPARENT=100)
    insert(Z_PK=102, ZIDENTIFIER="F3", ZTITLE2="Homework")

    plan = body(
        Run("Plan\n", ParagraphType.TITLE),
        Run("Goals\n", ParagraphType.HEADING),
        Run("Ship the zebra. See https://example.com/a and "),
        Run("the recipe", link=f"applenotes:note/{RECIPE_UUID}"),
        Run("\n"),
        Run("Detail\n", ParagraphType.SUBHEADING),
        Run("Inside detail\n"),
        Run("Tasks\n", ParagraphType.HEADING),
        Run("Call Bob\n", ParagraphType.CHECKLIST),
        Run("Send invoice\n", ParagraphType.CHECKLIST, checked=True),
        Run("## Goals\n", ParagraphType.MONOSPACE),
        Run("\ufffc", attachment=IMAGE_UUID),
    )
    long_text = "".join(f"line {n} of the long note\n" for n in range(LONG_LINES))
    notes: list[tuple[int, str, str, int, bytes, dict[str, object]]] = [
        (
            1,
            PLAN_UUID,
            "Plan",
            101,
            plan,
            {"ZISPINNED": 1, "ZHASCHECKLIST": 1, "ZHASCHECKLISTINPROGRESS": 1},
        ),
        (2, RECIPE_UUID, "Recipe v1.2 / final", 102, body(Run("Flour and zebra stripes\n")), {}),
        (3, "N3", "Secret", 100, b"\x00\x00encrypted", {"ZISPASSWORDPROTECTED": 1}),
        (4, "N4", "Old", 100, body(Run("Deleted zebra\n")), {"ZMARKEDFORDELETION": 1}),
        (5, "N5", "Long", 100, body(Run(long_text)), {}),
    ]
    for pk, uuid, title, folder, data, extra in notes:
        insert(
            Z_PK=pk,
            ZIDENTIFIER=uuid,
            ZTITLE1=title,
            ZFOLDER=folder,
            ZCREATIONDATE3=700000000.0,
            ZMODIFICATIONDATE1=790000000.0 - pk * 86400 * 30,
            **extra,
        )
        conn.execute("INSERT INTO ZICNOTEDATA VALUES (?, ?, ?)", (pk, pk, data))
    insert(
        Z_PK=200, ZIDENTIFIER=IMAGE_UUID, ZTITLE="photo.jpg", ZTYPEUTI="public.jpeg",
        ZNOTE=1, ZMEDIA=201, ZFILESIZE=len(IMAGE_BYTES),
    )  # fmt: skip
    insert(Z_PK=201, ZIDENTIFIER=MEDIA_UUID, ZFILENAME="photo.jpg")
    insert(
        Z_PK=202, ZIDENTIFIER="T1", ZNOTE1=1, ZALTTEXT="#Zoo", ZTOKENCONTENTIDENTIFIER="ZOO",
        ZTYPEUTI1="com.apple.notes.inlinetextattachment.hashtag",
    )  # fmt: skip
    conn.commit()
    conn.close()
    return notes_dir


def fingerprint(directory: Path) -> dict[str, tuple[bytes, int]]:
    """Record every path below a directory with its content and modification time.

    Args:
        directory: Directory to record.

    Returns:
        Content (empty for directories) and mtime by path.
    """
    return {
        str(p.relative_to(directory)): (
            p.read_bytes() if p.is_file() else b"",
            p.stat().st_mtime_ns,
        )
        for p in [directory, *directory.rglob("*")]
    }
