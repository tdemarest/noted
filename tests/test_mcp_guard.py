"""Tests for the process-wide write guard."""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from noted import db
from noted.mcp.guard import WriteBlockedError, WriteGuard
from noted.mcp.server import checked_export_dir

# Runs in a process of its own: an audit hook cannot be removed again.
_ATTEMPTS = """
import os, shutil, sqlite3, subprocess, sys, tempfile
from pathlib import Path
from noted.mcp.guard import WriteBlockedError, WriteGuard

notes, allowed, outside = (Path(a) for a in sys.argv[1:])
target = notes / "NoteStore.sqlite"
notes_fd = os.open(notes, os.O_RDONLY)
target_fd = os.open(target, os.O_RDONLY)
WriteGuard(notes, [allowed]).install()

attempts = {
    "write": lambda: target.write_text("x"),
    "append": lambda: target.open("a"),
    "update": lambda: target.open("r+b"),
    "os.open": lambda: os.open(target, os.O_WRONLY),
    "create": lambda: (notes / "new").touch(),
    "unlink": lambda: target.unlink(),
    "unlink by dir_fd": lambda: os.unlink("NoteStore.sqlite", dir_fd=notes_fd),
    "rename away": lambda: target.rename(allowed / "x"),
    "rename onto": lambda: (allowed / "mine").rename(target),
    "hard link": lambda: os.link(target, allowed / "hard"),
    "mkdir": lambda: (notes / "dir").mkdir(),
    "rmtree": lambda: shutil.rmtree(notes / "sub"),
    "truncate": lambda: os.truncate(target, 0),
    "truncate by fd": lambda: os.truncate(target_fd, 0),
    "chmod": lambda: target.chmod(0o600),
    "utime": lambda: os.utime(target, (1, 1)),
    "copy onto": lambda: shutil.copyfile(allowed / "mine", target),
    "through a symlink": lambda: (allowed / "link").write_text("x"),
    "through a symlinked directory": lambda: (allowed / "linkdir" / "new").write_text("x"),
    "sqlite": lambda: sqlite3.connect(target),
    "sqlite read-only": lambda: sqlite3.connect(f"file:{target}?mode=ro", uri=True),
    "outside": lambda: (outside / "x").write_text("x"),
    "escape": lambda: (allowed / ".." / "outside" / "x").write_text("x"),
    "subprocess": lambda: subprocess.run(["/bin/rm", "-f", str(target)]),
    "system": lambda: os.system("true"),
}
for name, attempt in attempts.items():
    try:
        attempt()
    except WriteBlockedError:
        continue
    print("NOT BLOCKED:", name)

assert target.read_bytes() == b"live"
(allowed / "ok").write_text("fine")
tempfile.tempdir = str(allowed)
with tempfile.TemporaryDirectory() as tmp:
    (Path(tmp) / "sub").mkdir()
    (Path(tmp) / "sub" / "file").write_text("x")
assert not Path(tmp).exists()
sqlite3.connect(allowed / "own.sqlite").execute("CREATE TABLE t (a)")
print("done")
"""


def test_installed_guard_blocks_every_write(tmp_path: Path) -> None:
    """Every kind of write to Apple's files fails; reads and allowed writes work."""
    notes, allowed, outside = (tmp_path / n for n in ("notes", "allowed", "outside"))
    for directory in (notes / "sub", allowed, outside):
        directory.mkdir(parents=True)
    (notes / "NoteStore.sqlite").write_bytes(b"live")
    (notes / "sub" / "file").write_text("keep")
    (allowed / "mine").write_text("mine")
    (allowed / "link").symlink_to(notes / "NoteStore.sqlite")
    (allowed / "linkdir").symlink_to(notes)

    result = subprocess.run(
        [sys.executable, "-c", _ATTEMPTS, str(notes), str(allowed), str(outside)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.stdout == "done\n", result.stdout + result.stderr
    assert (notes / "NoteStore.sqlite").read_bytes() == b"live"
    assert sorted(p.name for p in notes.rglob("*")) == ["NoteStore.sqlite", "file", "sub"]
    assert list(outside.iterdir()) == []


def test_guard_refuses_notes_dir_even_when_allowed(tmp_path: Path) -> None:
    """Apple's directory stays blocked inside an allowed one, in any letter case."""
    notes = tmp_path / "Notes"
    notes.mkdir()
    guard = WriteGuard(notes, [tmp_path])
    for name in ("Notes", "NOTES"):
        with pytest.raises(WriteBlockedError):
            guard.check("open", (str(tmp_path / name / "x"), "w", os.O_WRONLY))
    guard.check("open", (str(notes / "x"), "r", os.O_RDONLY))
    guard.check("open", (str(tmp_path / "x"), "w", os.O_WRONLY))


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO t VALUES (1)",
        "UPDATE t SET a = 2",
        "DELETE FROM t",
        "DROP TABLE t",
        "CREATE TEMP TABLE u (a)",
        "PRAGMA journal_mode=DELETE",
        "ATTACH DATABASE ':memory:' AS other",
        "VACUUM",
    ],
)
def test_authorizer_refuses_everything_but_reads(statement: str) -> None:
    """The authorizer blocks a statement even on a writable connection."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (a)")
    conn.set_authorizer(db._authorize_read)
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute(statement)
    assert conn.execute("SELECT count(*) FROM t").fetchone() == (0,)
    assert len(conn.execute("PRAGMA table_info(t)").fetchall()) == 1
    conn.close()


def test_export_dir_may_not_overlap_reserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The export directory is refused in, at or above Apple's directory and the cache."""
    monkeypatch.setattr(db, "NOTES_DIR", tmp_path / "home/notes")
    monkeypatch.setattr(db, "CACHE_DIR", tmp_path / "home/cache")
    (tmp_path / "home/notes").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "home/notes")
    for bad in ("home/notes", "home/notes/x", "home/NOTES/x", "home", "home/cache/x", "link/x"):
        with pytest.raises(ValueError, match="export directory"):
            checked_export_dir(tmp_path / bad)
    assert checked_export_dir(tmp_path / "home/out") == (tmp_path / "home/out").resolve()
