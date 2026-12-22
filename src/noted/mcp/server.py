"""Builds the MCP server and runs it over stdin and stdout.

The only module that ``noted mcp`` imports; no other command loads the SDK.
"""

import importlib.resources
import tempfile
import time
import traceback
from collections.abc import Callable
from functools import wraps
from pathlib import Path

from loguru import logger
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools import Tool
from mcp.types import ToolAnnotations
from pydantic import BaseModel

from noted import __version__, db, search
from noted.mcp.browse_tools import browse_specs
from noted.mcp.common import Settings, ToolSpec
from noted.mcp.content_tools import CONTENT_SPECS
from noted.mcp.export_tools import export_specs
from noted.mcp.guard import WriteGuard

READ_ANNOTATIONS = ToolAnnotations(read_only_hint=True, open_world_hint=False)

# An export adds files and replaces none, but it does write, so a client may ask first.
EXPORT_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
)


def tool_specs(settings: Settings) -> list[ToolSpec]:
    """List the tools to serve.

    Args:
        settings: How the server was started.

    Returns:
        The read tools, and the export tools unless they are off.
    """
    specs = [*browse_specs(settings), *CONTENT_SPECS]
    if settings.export_dir is not None:
        specs += export_specs(settings.export_dir)
    return specs


def _logged(spec: ToolSpec) -> Callable[..., BaseModel]:
    """Wrap a handler so each call leaves a debug line, without note content.

    Args:
        spec: The tool.

    Returns:
        A function with the handler's signature.
    """

    # ``wraps`` keeps the signature and annotations the SDK builds the schemas from.
    @wraps(spec.handler)
    def call(**kwargs: object) -> BaseModel:
        """Run the handler.

        Args:
            **kwargs: The validated arguments.

        Returns:
            The handler's answer.
        """
        start = time.monotonic()
        outcome = "ok"
        try:
            return spec.handler(**kwargs)
        except ToolError:
            outcome = "refused"
            raise
        except Exception as e:
            outcome = f"failed ({type(e).__name__})"
            # Not logger.exception: it prints local variables, which hold note text
            logger.error(f"MCP tool {spec.name} failed\n{traceback.format_exc()}")
            raise
        finally:
            logger.debug(f"MCP {spec.name}: {outcome} in {time.monotonic() - start:.2f} s")

    return call


def _strict_tool(spec: ToolSpec) -> Tool:
    """Build the SDK tool, refusing arguments the handler does not take.

    The SDK ignores unknown arguments, so a misnamed filter would return the
    unfiltered list as if it were the answer.

    Args:
        spec: The tool.

    Returns:
        The SDK tool.
    """
    tool = Tool.from_function(
        _logged(spec),
        name=spec.name,
        description=spec.description,
        annotations=EXPORT_ANNOTATIONS if spec.exports else READ_ANNOTATIONS,
        structured_output=True,
    )
    arguments = tool.fn_metadata.arg_model
    arguments.model_config["extra"] = "forbid"
    arguments.model_rebuild(force=True)
    tool.parameters = arguments.model_json_schema(by_alias=True)
    return tool


def build_server(settings: Settings) -> MCPServer:
    """Build the server.

    Args:
        settings: How the server was started.

    Returns:
        A server with every tool registered.
    """
    text = importlib.resources.files("noted.mcp").joinpath("instructions.md").read_text("utf-8")
    return MCPServer(
        name="noted",
        version=__version__,
        instructions=text,
        tools=[_strict_tool(spec) for spec in tool_specs(settings)],
        log_level="WARNING",
    )


def checked_export_dir(path: Path) -> Path:
    """Resolve the export directory and refuse one that overlaps Apple's or the cache.

    Args:
        path: Directory asked for.

    Returns:
        Absolute path without symbolic links.

    Raises:
        ValueError: If the directory cannot be used.
    """
    resolved = path.expanduser().resolve()
    if resolved.exists() and not resolved.is_dir():
        raise ValueError(f"Not a directory: {resolved}")
    for name, reserved in (("Apple Notes", db.NOTES_DIR), ("noted cache", db.CACHE_DIR)):
        # Compared without case, as the Mac file system does
        mine = Path(str(resolved).casefold())
        theirs = Path(str(reserved.resolve()).casefold())
        if mine.is_relative_to(theirs) or theirs.is_relative_to(mine):
            raise ValueError(f"The export directory may not contain or be in the {name} directory")
    return resolved


def serve(export_dir: Path | None) -> None:
    """Run the server until the client closes the connection.

    Args:
        export_dir: Checked export directory, or None to leave the export tools out.
    """
    server = build_server(Settings(export_dir=export_dir))
    temp_dir = db.CACHE_DIR / "tmp"
    allowed = [db.CACHE_DIR, search.FTS_INDEX_PATH.parent]
    if export_dir is not None:
        allowed.append(export_dir)
    # mkdir reports the directory itself, so a missing parent has to be made beforehand
    for directory in (*allowed, temp_dir):
        directory.mkdir(parents=True, exist_ok=True)
    # WeasyPrint unpacks fonts into the temporary directory
    tempfile.tempdir = str(temp_dir)
    WriteGuard(db.NOTES_DIR, allowed).install()
    server.run("stdio")
