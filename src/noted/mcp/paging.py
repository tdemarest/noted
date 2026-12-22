"""Pages and opaque cursors for the tools that return lists or long text.

A page holds the rows that fit in ``PAGE_BUDGET``. The cursor names the last row sent
and carries a digest of the tool and its filters, so rows added between two calls
shift nothing, and a cursor sent with other filters is refused instead of misread.
"""

import base64
import binascii
import hashlib
import json
from collections.abc import Callable, Sequence

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel

# Characters of indented JSON per page. Claude Code warns at 10,000 tokens of output.
PAGE_BUDGET = 20_000

START_OVER = "call the tool again without a cursor to start from the top"


def _digest(tool: str, filters: dict[str, object]) -> str:
    """Identify one query.

    Args:
        tool: Tool name.
        filters: Arguments that select the rows.

    Returns:
        Short hexadecimal digest.
    """
    raw = json.dumps([tool, filters], sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def encode(tool: str, filters: dict[str, object], key: str) -> str:
    """Build the cursor that continues after a row.

    Args:
        tool: Tool name.
        filters: Arguments that select the rows.
        key: Key of the last row sent.

    Returns:
        Opaque cursor.
    """
    raw = json.dumps([_digest(tool, filters), key])
    return base64.urlsafe_b64encode(raw.encode()).decode()


def decode(tool: str, filters: dict[str, object], cursor: str) -> str:
    """Read the row key out of a cursor.

    Args:
        tool: Tool name.
        filters: Arguments that select the rows.
        cursor: Cursor from the previous page.

    Returns:
        Key of the last row sent.

    Raises:
        ToolError: If the cursor is malformed or belongs to another query.
    """
    try:
        digest, key = json.loads(base64.urlsafe_b64decode(cursor))
    except (binascii.Error, ValueError, TypeError) as e:
        raise ToolError(f"Invalid cursor: {START_OVER}") from e
    if digest != _digest(tool, filters) or not isinstance(key, str):
        raise ToolError(
            "This cursor belongs to another query: send it with the tool and filters that "
            f"returned it, or {START_OVER}"
        )
    return key


def page[T: BaseModel](
    rows: Sequence[T],
    *,
    tool: str,
    filters: dict[str, object],
    cursor: str | None,
    key: Callable[[T], object],
) -> tuple[list[T], str | None]:
    """Cut one page out of the rows.

    A row is never cut, so a single row over the budget makes a page of its own.

    Args:
        rows: Every row the query matches, in order.
        tool: Tool name.
        filters: Arguments that select the rows.
        cursor: Cursor from the previous page, or None for the first.
        key: Gives a key no other row has.

    Returns:
        The page and the cursor of the next one, None on the last page.

    Raises:
        ToolError: If the cursor is unusable or its row is gone.
    """
    start = 0
    if cursor:
        after = decode(tool, filters, cursor)
        position = next((i for i, row in enumerate(rows) if str(key(row)) == after), None)
        if position is None:
            raise ToolError(f"The list changed since that page: {START_OVER}")
        start = position + 1
    items: list[T] = []
    used = 0
    for row in rows[start:]:
        used += len(row.model_dump_json(indent=2))
        if items and used > PAGE_BUDGET:
            break
        items.append(row)
    more = start + len(items) < len(rows)
    return items, encode(tool, filters, str(key(items[-1]))) if more else None


def page_text(
    text: str, *, tool: str, filters: dict[str, object], cursor: str | None
) -> tuple[str, str | None]:
    """Cut one part out of a long text, at a line end where there is one.

    Args:
        text: The whole text.
        tool: Tool name.
        filters: Arguments that select the text, including its version.
        cursor: Cursor from the previous part, or None for the first.

    Returns:
        The part and the cursor of the next one, None on the last part. The parts
        joined together are the text.

    Raises:
        ToolError: If the cursor is unusable.
    """
    start = int(decode(tool, filters, cursor)) if cursor else 0
    end = start + PAGE_BUDGET
    if end >= len(text):
        return text[start:], None
    # Only in the second half: a short line before a very long one would make a tiny part
    line_end = text.rfind("\n", start + PAGE_BUDGET // 2, end)
    if line_end > start:
        end = line_end + 1
    return text[start:end], encode(tool, filters, str(end))
