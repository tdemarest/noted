"""Process-wide block on writing to Apple's files.

A Python audit hook sees every file, directory and database operation Python code
makes, and cannot be removed once installed. Writes are refused anywhere outside the
allowed directories, and always inside the Apple Notes directory. Code in native
libraries is not seen, which is why starting another program is refused too.
"""

import fcntl
import os
import sys
from pathlib import Path

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

# Audit events that change a path, with the position of each path argument and of the
# directory descriptor a relative path starts from (None when the call takes none).
_PATH_EVENTS: dict[str, tuple[tuple[int, int | None], ...]] = {
    "os.chflags": ((0, None),),
    "os.chmod": ((0, 2),),
    "os.chown": ((0, 3),),
    "os.link": ((0, 2), (1, 3)),
    "os.mkdir": ((0, 2),),
    "os.remove": ((0, 1),),
    "os.removexattr": ((0, None),),
    "os.rename": ((0, 2), (1, 3)),
    "os.rmdir": ((0, 1),),
    "os.setxattr": ((0, None),),
    "os.symlink": ((1, 2),),
    "os.truncate": ((0, None),),
    "os.utime": ((0, 3),),
}

_PROCESS_EVENTS = frozenset(
    {"os.exec", "os.fork", "os.forkpty", "os.posix_spawn", "os.system", "subprocess.Popen"}
)


class WriteBlockedError(PermissionError):
    """Raised when code tries to write where the MCP server must not."""


class WriteGuard:
    """Decides which operations may run while the MCP server does."""

    def __init__(self, notes_dir: Path, allowed: list[Path]) -> None:
        """Set the directories.

        Args:
            notes_dir: Apple Notes directory, where nothing may be written.
            allowed: Directories that may be written to.
        """
        self._notes_dir = notes_dir.resolve()
        self._allowed = [path.resolve() for path in allowed]

    def install(self) -> None:
        """Enforce the guard for the rest of this process."""
        # Imports would otherwise try to write .pyc files beside the sources.
        sys.dont_write_bytecode = True
        sys.addaudithook(self.check)

    def check(self, event: str, args: tuple[object, ...]) -> None:
        """Refuse an operation the server must not make (an audit hook).

        Args:
            event: Audit event name.
            args: Arguments of the event.

        Raises:
            WriteBlockedError: If the operation is not allowed.
        """
        if event == "open":
            self._check_open(args)
        elif event == "sqlite3.connect":
            self._check_database(args[0])
        elif event in _PATH_EVENTS:
            for path_index, fd_index in _PATH_EVENTS[event]:
                dir_fd = args[fd_index] if fd_index is not None and fd_index < len(args) else -1
                self._check_write(args[path_index], dir_fd)
        elif event in _PROCESS_EVENTS:
            raise WriteBlockedError(f"The MCP server may not start other programs ({event})")

    def _check_open(self, args: tuple[object, ...]) -> None:
        """Check an ``open`` event, letting reads through.

        Args:
            args: Path, mode and flags.
        """
        path, mode, flags = args[0], args[1], args[2]
        writes = isinstance(mode, str) and any(char in mode for char in "wax+")
        if writes or (isinstance(flags, int) and flags & _WRITE_FLAGS):
            self._check_write(path, -1)

    def _check_database(self, database: object) -> None:
        """Refuse SQLite on Apple's files: even a read-only open can write a -shm file.

        Args:
            database: The path or ``file:`` URI given to ``sqlite3.connect``.
        """
        if not isinstance(database, (str, bytes, os.PathLike)):
            return
        name = os.fsdecode(database)
        path = Path(name.removeprefix("file:").partition("?")[0])
        if self._in_notes(path.resolve()):
            raise WriteBlockedError(f"SQLite may not open Apple's files: {path}")

    def _check_write(self, target: object, dir_fd: object) -> None:
        """Refuse a write outside the allowed directories.

        Args:
            target: Path written to, or a descriptor that is already open.
            dir_fd: Descriptor a relative path starts from, or -1.

        Raises:
            WriteBlockedError: If the path is not allowed.
        """
        if isinstance(target, int):
            # Opening the descriptor for writing was checked; its path was not if it was
            # opened for reading, so look it up unless it is a pipe or terminal.
            path = _descriptor_path(target)
            if path is None:
                return
        elif isinstance(target, (str, bytes, os.PathLike)):
            path = Path(os.fsdecode(target))
        else:
            return
        if not path.is_absolute() and isinstance(dir_fd, int) and dir_fd >= 0:
            path = (_descriptor_path(dir_fd) or Path("/")) / path
        # Both the name itself and what a symbolic link there points to
        for real in {path.parent.resolve() / path.name, path.resolve()}:
            if real == Path(os.devnull):
                continue
            if self._in_notes(real) or not any(real.is_relative_to(d) for d in self._allowed):
                raise WriteBlockedError(f"The MCP server may not write to {path}")

    def _in_notes(self, path: Path) -> bool:
        """Check for Apple's directory, ignoring case as the Mac file system does.

        Args:
            path: Resolved path.

        Returns:
            True if the path is the directory or inside it.
        """
        notes = Path(str(self._notes_dir).casefold())
        return Path(str(path).casefold()).is_relative_to(notes)


def _descriptor_path(descriptor: int) -> Path | None:
    """Find the path of an open file descriptor.

    Args:
        descriptor: Open file descriptor.

    Returns:
        Its path, or None for something without one, such as a pipe.
    """
    get_path = getattr(fcntl, "F_GETPATH", None)
    try:
        if get_path is None:
            path = Path(f"/proc/self/fd/{descriptor}").readlink()
        else:
            raw = fcntl.fcntl(descriptor, get_path, bytes(1024))
            path = Path(os.fsdecode(raw.rstrip(b"\0")))
    except OSError:
        return None
    return path if path.is_absolute() and not path.is_relative_to("/dev") else None
