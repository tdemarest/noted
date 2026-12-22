# Read-only MCP server for noted

Status: built 2026-12-22. Approved as written; a raw SQL tool was considered and left out. One change: the cache refresh merges the copy into a single file and swaps it in, instead of keeping snapshot directories.

Same shape as Vouch and Riskwell: official `mcp` SDK 2.x, `ToolSpec` rows behind one guard, strict arguments, 20 KB pages with cursors, `instructions.md`.

## Decisions
- **Transport: stdio**, started by the client as `noted mcp`. Vouch and Riskwell use HTTP because they already run a web API; noted has none, and stdio opens no port.
- **Export writes files, but never to Apple Notes.** Exports go only into a new subfolder of one export folder, default `~/noted-exports`, set at launch with `--export-dir`. The model cannot choose another location or overwrite anything. `--no-export` removes these tools.
- **noted's own cache stays writable** (`~/.cache/noted`): the database copy and search index live there.

## Blocking writes
- SQLite never opens Apple's files. They are only copied, and attachments only read.
- Connections to the copy use `mode=ro`, plus a SQLite authorizer that denies everything except reads.
- A Python audit hook, installed before any tool runs, refuses to write, rename, delete or `sqlite3.connect` anything under Apple's Notes folder (symlinks resolved). Other writes are allowed only in the cache and export folders. It covers Python code, not native libraries or subprocesses, so tools start no subprocesses.
- No raw SQL, cache-delete or note-editing tools, and no write switch.

## Tools (15)
- **Status:** `get_status` (copy age, index state, export folder), `get_stats`
- **Browse:** `list_folders`, `list_tags`, `list_notes` (filter by folder, title, dates, tag, pinned, locked, checklist, attachments, deleted)
- **Search:** `search_notes` (full text with snippets; a bad query returns an error, not zero results)
- **Read:** `get_note` (Markdown, text, HTML or JSON; whole note or one section; long notes paged), `get_note_outline`, `get_note_tables`, `get_note_links`
- **Across notes:** `list_checklist_items` (open or done, by folder), `list_attachments` (by note, folder or type)
- **Export:** `export_note` (Markdown, JSON, HTML, PDF; optional zip), `export_notes` (folder, list of IDs or all; Markdown; `dry_run` lists matches), `export_attachments`
- Locked notes show metadata only. Export tools are not labelled read-only, so clients can ask first.

## Existing code to fix first
- `_source_mtime` ignores the `-wal` file, so recent edits can be missed. Check both files, for the search index too.
- Refresh overwrites the copy in place, which is unsafe with a long-running server. Copy to a new snapshot, retry if the source changed meanwhile, then switch. Build the index the same way.
- Progress bars print to stdout, which would corrupt stdio. Add a quiet mode to export, archive and indexing.
- Single-note export lives inside the CLI command. Move it to `export.py` so CLI and MCP share it.

## Steps
1. Make the four fixes above, with regression tests and unchanged CLI output.
2. Add `src/noted/mcp/` (server, guard, paging, tools by group) and the `noted mcp` command. Load the SDK only there.
3. Add the read tools, then the export tools, then the instructions. Note text is treated as data, never as instructions.
4. Test on a synthetic Notes folder: call every tool and assert that no file's bytes or modification time changed; attempt each blocked write; reject path escapes; check stdout carries only protocol messages.
5. Run the full gate, then try every tool from Claude Code against the real database.
6. Update USAGE.md, tech-stack, todo and session log, and save this plan in `docs/plans/`. Document `claude mcp add noted -- uv run --directory <repo> noted mcp` and the Full Disk Access the client app may need.

## Privacy
- Anything a tool returns goes to the model provider. An optional `--exclude-folder` could hide private folders; it was not asked for.
