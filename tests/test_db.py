"""Tests for noted.db."""

import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from noted.db import (
    DatabaseBusyError,
    DatabaseNotFoundError,
    _cache_is_fresh,
    _source_db_path,
    apple_timestamp_to_datetime,
    attachment_unavailable_reason,
    clear_cache,
    count_notes,
    deleted_note_sql,
    ensure_cached_db,
    get_attachment_data,
    get_connection,
    get_note_by_id,
    get_note_content,
    get_table_data,
    load_attachment_content,
)
from noted.models import Attachment


def test_apple_timestamp_to_datetime() -> None:
    """Test conversion of Apple Core Data timestamp to datetime.

    Apple timestamps are seconds since 2001-01-01 00:00:00 UTC.
    """
    # 2025-01-15 10:30:00 UTC
    # Seconds from 2001-01-01 to 2025-01-15 10:30:00
    apple_ts = 758629800.0
    result = apple_timestamp_to_datetime(apple_ts)
    expected = datetime(2025, 1, 15, 10, 30, 0, tzinfo=UTC)
    assert result == expected


def test_apple_timestamp_none() -> None:
    """Test that None timestamp returns None."""
    result = apple_timestamp_to_datetime(None)
    assert result is None


def test_source_db_path() -> None:
    """Test that source DB path is correct."""
    path = _source_db_path()
    assert path.name == "NoteStore.sqlite"
    assert "group.com.apple.notes" in str(path)


def test_cache_is_fresh_no_cache(tmp_path: Path) -> None:
    """Test cache freshness when no cache exists."""
    with patch("noted.db.CACHE_DIR", tmp_path):
        assert _cache_is_fresh() is False


def test_ensure_cached_db_missing_source_no_cache(tmp_path: Path) -> None:
    """Test that a missing source DB raises when no cache exists."""
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    cache_dir = tmp_path / "cache"
    with (
        patch("noted.db.NOTES_DIR", source_dir),
        patch("noted.db.CACHE_DIR", cache_dir),
        pytest.raises(DatabaseNotFoundError, match=r"NoteStore\.sqlite") as exc_info,
    ):
        ensure_cached_db()
    assert str(source_dir / "NoteStore.sqlite") in str(exc_info.value)


def test_ensure_cached_db_missing_source_with_cache(tmp_path: Path) -> None:
    """Test that a missing source DB raises even when a stale cache exists."""
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "NoteStore.sqlite").write_bytes(b"cached")
    with (
        patch("noted.db.NOTES_DIR", source_dir),
        patch("noted.db.CACHE_DIR", cache_dir),
        pytest.raises(DatabaseNotFoundError) as exc_info,
    ):
        ensure_cached_db()
    assert str(source_dir / "NoteStore.sqlite") in str(exc_info.value)


def _write_marker(path: Path, value: str) -> None:
    """Create a one-row database.

    Args:
        path: File to create.
        value: The row's value.
    """
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE marker (value TEXT)")
    conn.execute("INSERT INTO marker VALUES (?)", (value,))
    conn.commit()
    conn.close()


def _read_marker(path: Path) -> list[str]:
    """Read the rows ``_write_marker`` and the WAL test write.

    Args:
        path: Database to read.

    Returns:
        The values in insertion order.
    """
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    values = [row[0] for row in conn.execute("SELECT value FROM marker")]
    conn.close()
    return values


def test_ensure_cached_db_copies_without_wal_shm(tmp_path: Path) -> None:
    """Test that the -wal and -shm files remain optional when caching."""
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    _write_marker(source_dir / "NoteStore.sqlite", "source")
    cache_dir = tmp_path / "cache"
    with patch("noted.db.NOTES_DIR", source_dir), patch("noted.db.CACHE_DIR", cache_dir):
        cached = ensure_cached_db()
    assert cached == cache_dir / "NoteStore.sqlite"
    assert _read_marker(cached) == ["source"]
    assert [p.name for p in cache_dir.iterdir()] == ["NoteStore.sqlite"]


def test_ensure_cached_db_picks_up_wal_only_edit(tmp_path: Path) -> None:
    """Test that an edit still in the -wal file refreshes the cache and is readable."""
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    source = source_dir / "NoteStore.sqlite"
    writer = sqlite3.connect(source)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE marker (value TEXT)")
    writer.execute("INSERT INTO marker VALUES ('old')")
    writer.commit()
    writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    with (
        patch("noted.db.NOTES_DIR", source_dir),
        patch("noted.db.CACHE_DIR", tmp_path / "cache"),
    ):
        cached = ensure_cached_db()
        assert _cache_is_fresh()
        reader = sqlite3.connect(f"file:{cached}?mode=ro", uri=True)
        main_before = source.read_bytes()

        writer.execute("INSERT INTO marker VALUES ('new')")
        writer.commit()
        wal = source_dir / "NoteStore.sqlite-wal"
        later = source.stat().st_mtime_ns + 1_000_000_000
        os.utime(wal, ns=(later, later))

        assert source.read_bytes() == main_before
        assert not _cache_is_fresh()
        assert _read_marker(ensure_cached_db()) == ["old", "new"]
        # The connection opened before the refresh still reads its own copy
        assert reader.execute("SELECT value FROM marker").fetchall() == [("old",)]
        reader.close()
    writer.close()


def test_ensure_cached_db_retries_then_reports_busy(tmp_path: Path) -> None:
    """Test that a source rewritten during every copy is refused, keeping the old cache."""
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    _write_marker(source_dir / "NoteStore.sqlite", "source")
    signatures = iter([(n, n, b"") for n in range(20)])
    with (
        patch("noted.db.NOTES_DIR", source_dir),
        patch("noted.db.CACHE_DIR", tmp_path / "cache"),
        patch("noted.db.COPY_RETRY_SECONDS", 0),
        patch("noted.db._source_signature", side_effect=lambda: next(signatures)),
        pytest.raises(DatabaseBusyError),
    ):
        ensure_cached_db()
    assert list((tmp_path / "cache").iterdir()) == []


def test_clear_cache(tmp_path: Path) -> None:
    """Test clearing the cache directory."""
    with patch("noted.db.CACHE_DIR", tmp_path):
        # Create fake cached files
        (tmp_path / "NoteStore.sqlite").write_text("fake")
        (tmp_path / "NoteStore.sqlite-wal").write_text("fake")

        clear_cache()

        assert not (tmp_path / "NoteStore.sqlite").exists()
        assert not (tmp_path / "NoteStore.sqlite-wal").exists()


def test_clear_cache_no_dir(tmp_path: Path) -> None:
    """Test clearing cache when directory doesn't exist."""
    nonexistent = tmp_path / "nonexistent"
    with patch("noted.db.CACHE_DIR", nonexistent):
        # Should not raise
        clear_cache()


def test_get_connection(tmp_path: Path) -> None:
    """Test getting a read-only database connection."""
    # Create a minimal SQLite database for testing
    test_db = tmp_path / "NoteStore.sqlite"
    conn = sqlite3.connect(test_db)
    conn.execute("CREATE TABLE test (id INTEGER)")
    conn.close()

    with patch("noted.db.ensure_cached_db", return_value=test_db):
        conn = get_connection()
        assert conn is not None
        # Verify it's read-only by trying to write
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            conn.execute("INSERT INTO test VALUES (1)")
            conn.commit()
        conn.close()


def test_get_note_content(tmp_path: Path) -> None:
    """Test fetching raw note content bytes."""
    test_db = tmp_path / "NoteStore.sqlite"
    conn = sqlite3.connect(test_db)

    # Create minimal schema matching Apple Notes
    conn.execute("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
            Z_PK INTEGER PRIMARY KEY,
            ZTITLE1 TEXT,
            ZMARKEDFORDELETION INTEGER DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE ZICNOTEDATA (
            Z_PK INTEGER PRIMARY KEY,
            ZNOTE INTEGER,
            ZDATA BLOB
        )
    """)

    # Insert test note
    conn.execute("INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK, ZTITLE1) VALUES (1, 'Test')")
    test_data = b"\x1f\x8b\x08\x00test"  # Fake gzip-like data
    conn.execute("INSERT INTO ZICNOTEDATA (Z_PK, ZNOTE, ZDATA) VALUES (1, 1, ?)", (test_data,))
    conn.commit()
    conn.close()

    # Reopen read-only
    conn = sqlite3.connect(f"file:{test_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    result = get_note_content(conn, 1)
    assert result == test_data
    conn.close()


def test_get_note_content_not_found(tmp_path: Path) -> None:
    """Test fetching content for non-existent note."""
    test_db = tmp_path / "NoteStore.sqlite"
    conn = sqlite3.connect(test_db)
    conn.execute("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
            Z_PK INTEGER PRIMARY KEY,
            ZTITLE1 TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE ZICNOTEDATA (
            Z_PK INTEGER PRIMARY KEY,
            ZNOTE INTEGER,
            ZDATA BLOB
        )
    """)
    conn.commit()
    conn.close()

    conn = sqlite3.connect(f"file:{test_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    result = get_note_content(conn, 999)
    assert result is None
    conn.close()


def test_get_note_by_id(tmp_path: Path) -> None:
    """Test fetching a single note by ID."""
    test_db = tmp_path / "NoteStore.sqlite"
    conn = sqlite3.connect(test_db)

    conn.execute("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
            Z_PK INTEGER PRIMARY KEY,
            ZIDENTIFIER TEXT,
            ZTITLE1 TEXT,
            ZTITLE2 TEXT,
            ZFOLDER INTEGER,
            ZCREATIONDATE3 REAL,
            ZMODIFICATIONDATE1 REAL,
            ZMARKEDFORDELETION INTEGER DEFAULT 0
        )
    """)

    # Insert folder and note
    conn.execute("""
        INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK, ZTITLE2)
        VALUES (1, 'Work')
    """)
    conn.execute("""
        INSERT INTO ZICCLOUDSYNCINGOBJECT
        (Z_PK, ZIDENTIFIER, ZTITLE1, ZFOLDER, ZCREATIONDATE3, ZMODIFICATIONDATE1)
        VALUES (2, 'AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE', 'Test Note', 1, 758629800.0, 758629900.0)
    """)
    conn.commit()
    conn.close()

    conn = sqlite3.connect(f"file:{test_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    note = get_note_by_id(conn, 2)
    assert note is not None
    assert note.id == 2
    assert note.identifier == "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"
    assert note.title == "Test Note"
    assert note.folder == "Work"
    conn.close()


def test_get_note_by_id_not_found(tmp_path: Path) -> None:
    """Test fetching non-existent note."""
    test_db = tmp_path / "NoteStore.sqlite"
    conn = sqlite3.connect(test_db)
    conn.execute("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
            Z_PK INTEGER PRIMARY KEY,
            ZIDENTIFIER TEXT,
            ZTITLE1 TEXT,
            ZTITLE2 TEXT,
            ZFOLDER INTEGER,
            ZCREATIONDATE3 REAL,
            ZMODIFICATIONDATE1 REAL,
            ZMARKEDFORDELETION INTEGER DEFAULT 0
        )
    """)
    conn.commit()
    conn.close()

    conn = sqlite3.connect(f"file:{test_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    note = get_note_by_id(conn, 999)
    assert note is None
    conn.close()


def test_get_table_data(tmp_path: Path) -> None:
    """Test fetching table data by identifier."""
    test_db = tmp_path / "NoteStore.sqlite"
    conn = sqlite3.connect(test_db)

    conn.execute("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
            Z_PK INTEGER PRIMARY KEY,
            ZIDENTIFIER TEXT,
            ZTYPEUTI TEXT,
            ZMERGEABLEDATA1 BLOB,
            ZSUMMARY TEXT
        )
    """)

    test_data = b"\x1f\x8b\x08\x00table_data"
    test_summary = "Header1\nHeader2\nData"
    conn.execute(
        """INSERT INTO ZICCLOUDSYNCINGOBJECT
           (Z_PK, ZIDENTIFIER, ZTYPEUTI, ZMERGEABLEDATA1, ZSUMMARY)
           VALUES (?, ?, ?, ?, ?)""",
        (1, "test-uuid", "com.apple.notes.table", test_data, test_summary),
    )
    conn.commit()
    conn.close()

    conn = sqlite3.connect(f"file:{test_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    result = get_table_data(conn, "test-uuid")
    assert result is not None
    assert result[0] == test_data
    assert result[1] == test_summary
    conn.close()


def test_get_table_data_not_found(tmp_path: Path) -> None:
    """Test fetching table data for non-existent identifier."""
    test_db = tmp_path / "NoteStore.sqlite"
    conn = sqlite3.connect(test_db)
    conn.execute("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
            Z_PK INTEGER PRIMARY KEY,
            ZIDENTIFIER TEXT,
            ZMERGEABLEDATA1 BLOB,
            ZSUMMARY TEXT
        )
    """)
    conn.commit()
    conn.close()

    conn = sqlite3.connect(f"file:{test_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    result = get_table_data(conn, "nonexistent")
    assert result is None
    conn.close()


def test_get_attachment_data(tmp_path: Path) -> None:
    """Test fetching attachment binary data by identifier.

    Apple Notes stores attachments on disk. This test creates:
    - Database with attachment and media records
    - Mock file system structure
    """
    # Create database with attachment -> media relationship
    test_db = tmp_path / "NoteStore.sqlite"
    conn = sqlite3.connect(test_db)

    conn.execute("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
            Z_PK INTEGER PRIMARY KEY,
            ZIDENTIFIER TEXT,
            ZTYPEUTI TEXT,
            ZTITLE TEXT,
            ZMEDIA INTEGER,
            ZFILENAME TEXT
        )
    """)

    # Insert media record (Z_PK=100) with identifier and filename
    conn.execute(
        """INSERT INTO ZICCLOUDSYNCINGOBJECT
           (Z_PK, ZIDENTIFIER, ZFILENAME)
           VALUES (?, ?, ?)""",
        (100, "media-uuid-456", "photo.png"),
    )

    # Insert attachment record (Z_PK=1) pointing to media
    conn.execute(
        """INSERT INTO ZICCLOUDSYNCINGOBJECT
           (Z_PK, ZIDENTIFIER, ZTYPEUTI, ZTITLE, ZMEDIA)
           VALUES (?, ?, ?, ?, ?)""",
        (1, "test-uuid-123", "public.png", "My Photo", 100),
    )
    conn.commit()
    conn.close()

    # Create mock file system structure
    # NOTES_DIR/Accounts/<account>/Media/<media_id>/<subfolder>/<filename>
    notes_dir = tmp_path / "notes"
    media_path = (
        notes_dir / "Accounts" / "test-account" / "Media" / "media-uuid-456" / "1_subfolder"
    )
    media_path.mkdir(parents=True)
    test_data = b"\x89PNG\r\n\x1a\nfake_image_data"
    (media_path / "photo.png").write_bytes(test_data)

    conn = sqlite3.connect(f"file:{test_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    from noted.db import get_attachment_data

    with patch("noted.db.NOTES_DIR", notes_dir):
        result = get_attachment_data(conn, "test-uuid-123")

    assert result is not None
    assert result[0] == test_data
    assert result[1] == "public.png"
    assert result[2] == "My Photo"
    conn.close()


def test_get_attachment_data_not_found(tmp_path: Path) -> None:
    """Test fetching attachment data for non-existent identifier."""
    test_db = tmp_path / "NoteStore.sqlite"
    conn = sqlite3.connect(test_db)
    conn.execute("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
            Z_PK INTEGER PRIMARY KEY,
            ZIDENTIFIER TEXT,
            ZTYPEUTI TEXT,
            ZTITLE TEXT,
            ZMEDIA INTEGER,
            ZFILENAME TEXT
        )
    """)
    conn.commit()
    conn.close()

    conn = sqlite3.connect(f"file:{test_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    from noted.db import get_attachment_data

    result = get_attachment_data(conn, "nonexistent")
    assert result is None
    conn.close()


def test_get_attachment_data_no_media(tmp_path: Path) -> None:
    """Test that attachments without media record return None."""
    test_db = tmp_path / "NoteStore.sqlite"
    conn = sqlite3.connect(test_db)

    conn.execute("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
            Z_PK INTEGER PRIMARY KEY,
            ZIDENTIFIER TEXT,
            ZTYPEUTI TEXT,
            ZTITLE TEXT,
            ZMEDIA INTEGER,
            ZFILENAME TEXT
        )
    """)

    # Insert attachment without media link (like a table)
    conn.execute(
        """INSERT INTO ZICCLOUDSYNCINGOBJECT
           (Z_PK, ZIDENTIFIER, ZTYPEUTI, ZTITLE, ZMEDIA)
           VALUES (?, ?, ?, ?, ?)""",
        (1, "table-uuid", "com.apple.notes.table", None, None),
    )
    conn.commit()
    conn.close()

    conn = sqlite3.connect(f"file:{test_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    from noted.db import get_attachment_data

    result = get_attachment_data(conn, "table-uuid")
    assert result is None
    conn.close()


def test_get_all_notes_includes_deleted(tmp_path: Path) -> None:
    """Test get_all_notes includes notes marked for deletion when requested."""
    test_db = tmp_path / "NoteStore.sqlite"
    conn = sqlite3.connect(test_db)
    conn.execute("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
            Z_PK INTEGER PRIMARY KEY,
            ZIDENTIFIER TEXT,
            ZTITLE1 TEXT,
            ZTITLE2 TEXT,
            ZFOLDER INTEGER,
            ZPARENT INTEGER,
            ZCREATIONDATE3 REAL,
            ZMODIFICATIONDATE1 REAL,
            ZMARKEDFORDELETION INTEGER DEFAULT 0
        )
    """)
    # Regular note
    conn.execute(
        """INSERT INTO ZICCLOUDSYNCINGOBJECT
           (Z_PK, ZIDENTIFIER, ZTITLE1, ZMARKEDFORDELETION)
           VALUES (?, ?, ?, ?)""",
        (1, "uuid-1", "Active Note", 0),
    )
    # Deleted note
    conn.execute(
        """INSERT INTO ZICCLOUDSYNCINGOBJECT
           (Z_PK, ZIDENTIFIER, ZTITLE1, ZMARKEDFORDELETION)
           VALUES (?, ?, ?, ?)""",
        (2, "uuid-2", "Deleted Note", 1),
    )
    conn.commit()
    conn.close()

    conn = sqlite3.connect(f"file:{test_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    from noted.db import get_all_notes

    # Without deleted
    notes = get_all_notes(conn, include_deleted=False)
    assert len(notes) == 1
    assert notes[0].title == "Active Note"

    # With deleted
    notes = get_all_notes(conn, include_deleted=True)
    assert len(notes) == 2

    conn.close()


def test_get_all_notes_with_folder_filter(tmp_path: Path) -> None:
    """Test get_all_notes filters by folder."""
    test_db = tmp_path / "NoteStore.sqlite"
    conn = sqlite3.connect(test_db)
    conn.execute("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
            Z_PK INTEGER PRIMARY KEY,
            ZIDENTIFIER TEXT,
            ZTITLE1 TEXT,
            ZTITLE2 TEXT,
            ZFOLDER INTEGER,
            ZPARENT INTEGER,
            ZCREATIONDATE3 REAL,
            ZMODIFICATIONDATE1 REAL,
            ZMARKEDFORDELETION INTEGER DEFAULT 0
        )
    """)
    # Create folders
    conn.execute(
        """INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK, ZTITLE2) VALUES (?, ?)""",
        (1, "Work"),
    )
    conn.execute(
        """INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK, ZTITLE2) VALUES (?, ?)""",
        (2, "Personal"),
    )
    # Create notes
    conn.execute(
        """INSERT INTO ZICCLOUDSYNCINGOBJECT
           (Z_PK, ZIDENTIFIER, ZTITLE1, ZFOLDER, ZMARKEDFORDELETION)
           VALUES (?, ?, ?, ?, ?)""",
        (3, "uuid-1", "Work Note", 1, 0),
    )
    conn.execute(
        """INSERT INTO ZICCLOUDSYNCINGOBJECT
           (Z_PK, ZIDENTIFIER, ZTITLE1, ZFOLDER, ZMARKEDFORDELETION)
           VALUES (?, ?, ?, ?, ?)""",
        (4, "uuid-2", "Personal Note", 2, 0),
    )
    conn.commit()
    conn.close()

    conn = sqlite3.connect(f"file:{test_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    from noted.db import get_all_notes

    # Filter by Work folder
    notes = get_all_notes(conn, folder="Work")
    assert len(notes) == 1
    assert notes[0].title == "Work Note"

    conn.close()


def test_get_folders(tmp_path: Path) -> None:
    """Test get_folders returns folder names and note counts."""
    test_db = tmp_path / "NoteStore.sqlite"
    conn = sqlite3.connect(test_db)
    conn.execute("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
            Z_PK INTEGER PRIMARY KEY,
            ZIDENTIFIER TEXT,
            ZTITLE1 TEXT,
            ZTITLE2 TEXT,
            ZFOLDER INTEGER,
            ZPARENT INTEGER,
            ZMARKEDFORDELETION INTEGER DEFAULT 0
        )
    """)
    # Folder
    conn.execute(
        """INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK, ZIDENTIFIER, ZTITLE2)
           VALUES (?, ?, ?)""",
        (1, "folder-1", "Work"),
    )
    # Notes in folder
    conn.execute(
        """INSERT INTO ZICCLOUDSYNCINGOBJECT
           (Z_PK, ZIDENTIFIER, ZTITLE1, ZFOLDER, ZMARKEDFORDELETION)
           VALUES (?, ?, ?, ?, ?)""",
        (2, "uuid-1", "Note 1", 1, 0),
    )
    conn.execute(
        """INSERT INTO ZICCLOUDSYNCINGOBJECT
           (Z_PK, ZIDENTIFIER, ZTITLE1, ZFOLDER, ZMARKEDFORDELETION)
           VALUES (?, ?, ?, ?, ?)""",
        (3, "uuid-2", "Note 2", 1, 0),
    )
    conn.commit()
    conn.close()

    conn = sqlite3.connect(f"file:{test_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    from noted.db import get_folders

    folders = get_folders(conn)
    assert len(folders) == 1
    assert folders[0].name == "Work"
    assert folders[0].note_count == 2

    conn.close()


def test_recently_deleted_folder_counts_as_deleted(tmp_path: Path) -> None:
    """Notes in the Recently Deleted folder (ZFOLDERTYPE 1) are treated as deleted."""
    test_db = tmp_path / "NoteStore.sqlite"
    conn = sqlite3.connect(test_db)
    conn.execute("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
            Z_PK INTEGER PRIMARY KEY,
            ZIDENTIFIER TEXT,
            ZTITLE1 TEXT,
            ZTITLE2 TEXT,
            ZFOLDER INTEGER,
            ZFOLDERTYPE INTEGER,
            ZCREATIONDATE3 REAL,
            ZMODIFICATIONDATE1 REAL,
            ZMARKEDFORDELETION INTEGER DEFAULT 0
        )
    """)
    conn.executemany(
        "INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK, ZTITLE1, ZTITLE2, ZFOLDER, ZFOLDERTYPE,"
        " ZMARKEDFORDELETION) VALUES (?, ?, ?, ?, ?, ?)",
        [
            (1, None, "Notes", None, 0, 0),
            (2, None, "Recently Deleted", None, 1, 0),
            (3, "Kept", None, 1, None, 0),
            (4, "Trashed", None, 2, None, 0),
            (5, "Flagged", None, 1, None, 1),
        ],
    )
    conn.commit()
    conn.close()

    conn = sqlite3.connect(f"file:{test_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    assert count_notes(conn) == 1
    assert get_note_by_id(conn, 4) is None
    deleted = conn.execute(
        f"SELECT Z_PK FROM ZICCLOUDSYNCINGOBJECT n WHERE {deleted_note_sql(conn)}"
    )
    assert sorted(row[0] for row in deleted) == [4, 5]
    conn.close()


def test_get_attachment_data_marked_up_pdf(tmp_path: Path) -> None:
    """A marked-up PDF (no media row) is read from its FallbackPDFs copy."""
    test_db = tmp_path / "NoteStore.sqlite"
    conn = sqlite3.connect(test_db)
    conn.execute("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
            Z_PK INTEGER PRIMARY KEY,
            ZIDENTIFIER TEXT,
            ZTYPEUTI TEXT,
            ZTITLE TEXT,
            ZMEDIA INTEGER,
            ZFILENAME TEXT,
            ZFALLBACKPDFGENERATION TEXT
        )
    """)
    conn.execute(
        "INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK, ZIDENTIFIER, ZTYPEUTI, ZFALLBACKPDFGENERATION)"
        " VALUES (1, 'ATT-1', 'com.apple.paper.doc.pdf', 'GEN-1')"
    )
    conn.commit()
    conn.close()

    notes_dir = tmp_path / "notes"
    pdf_dir = notes_dir / "Accounts" / "ACCOUNT" / "FallbackPDFs" / "ATT-1" / "GEN-1"
    pdf_dir.mkdir(parents=True)
    (pdf_dir / "FallbackPDF.pdf").write_bytes(b"%PDF-1.7 test")

    conn = sqlite3.connect(f"file:{test_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    with patch("noted.db.NOTES_DIR", notes_dir):
        result = get_attachment_data(conn, "ATT-1")
    conn.close()

    assert result == (b"%PDF-1.7 test", "com.apple.paper.doc.pdf", "Marked-up PDF.pdf")


def test_attachment_unavailable_reason(tmp_path: Path) -> None:
    """Reasons distinguish missing records, unfetched rows and missing files."""
    test_db = tmp_path / "NoteStore.sqlite"
    conn = sqlite3.connect(test_db)
    conn.execute("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
            Z_PK INTEGER PRIMARY KEY,
            ZIDENTIFIER TEXT,
            ZTYPEUTI TEXT,
            ZMERGEABLEDATA1 BLOB,
            ZSUMMARY TEXT,
            ZNEEDSINITIALFETCHFROMCLOUD INTEGER DEFAULT 0
        )
    """)
    conn.executemany(
        "INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK, ZIDENTIFIER, ZTYPEUTI,"
        " ZNEEDSINITIALFETCHFROMCLOUD) VALUES (?, ?, ?, ?)",
        [(1, "UNFETCHED", None, 1), (2, "PDF", "com.adobe.pdf", 0)],
    )
    conn.commit()
    conn.close()

    conn = sqlite3.connect(f"file:{test_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    assert attachment_unavailable_reason(conn, "GONE") == "record missing"
    assert attachment_unavailable_reason(conn, "UNFETCHED") == "not downloaded from iCloud"
    assert attachment_unavailable_reason(conn, "PDF") == "file missing on disk"

    dangling = Attachment(identifier="GONE", type_uti="com.apple.notes.table")
    load_attachment_content(conn, [dangling])
    assert dangling.table is None
    assert dangling.unavailable_reason == "record missing"
    conn.close()


def test_load_attachment_content_sets_urls(tmp_path: Path) -> None:
    """Note link and URL card rows supply Attachment.url."""
    test_db = tmp_path / "NoteStore.sqlite"
    conn = sqlite3.connect(test_db)
    conn.execute("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
            Z_PK INTEGER PRIMARY KEY,
            ZIDENTIFIER TEXT,
            ZTOKENCONTENTIDENTIFIER TEXT,
            ZURLSTRING TEXT
        )
    """)
    conn.executemany(
        "INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK, ZIDENTIFIER, ZTOKENCONTENTIDENTIFIER,"
        " ZURLSTRING) VALUES (?, ?, ?, ?)",
        [(1, "L-1", "applenotes:note/X", None), (2, "U-1", None, "https://example.com")],
    )
    conn.commit()
    conn.close()

    conn = sqlite3.connect(f"file:{test_db}?mode=ro", uri=True)
    atts = [
        Attachment(identifier="L-1", type_uti="com.apple.notes.inlinetextattachment.link"),
        Attachment(identifier="U-1", type_uti="public.url"),
        Attachment(identifier="NONE", type_uti="com.adobe.pdf"),
    ]
    load_attachment_content(conn, atts)
    conn.close()

    assert [a.url for a in atts] == ["applenotes:note/X", "https://example.com", None]
