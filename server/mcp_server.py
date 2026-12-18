"""FastMCP tool-only stdio server for LaTeX Reader comments and active paper state."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations

SERVER_DIR = Path(__file__).resolve().parent

if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from comment_store import (  # noqa: E402
    discover_default_tex,
    list_comments,
    reply_comment,
    save_app_state,
)
from latex_parser import resolve_main_tex  # noqa: E402


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="LaTeX Reader MCP Server")
    parser.add_argument(
        "--data-dir",
        default=str(Path.home() / ".local" / "share" / "latex-reader"),
        help="Persistent plugin data directory",
    )
    return parser.parse_args()


ARGS = _parse_args()
DATA_DIR = Path(ARGS.data_dir).expanduser().resolve()

mcp = FastMCP("latex-reader")

# These tools maintain local reader state or append replies. None edits the
# manuscript, deletes user content, or communicates with an external service.
LOCAL_UPDATE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)


def _result(text: str, structured: dict[str, Any], is_error: bool = False) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structuredContent=structured,
        isError=is_error,
    )


def _resolve_target_tex(tex_path: str | None) -> Path | None:
    if tex_path and tex_path.strip():
        return resolve_main_tex(tex_path.strip())
    default_tex = discover_default_tex(DATA_DIR, remember=False)
    if default_tex:
        return resolve_main_tex(default_tex)
    return None


@mcp.tool(
    name="set_active_latex_paper",
    annotations=LOCAL_UPDATE,
    title="Set Active LaTeX Paper",
    description="Set the active .tex paper tracked by the LaTeX Reader sidecar panel.",
    structured_output=False,
)
def set_active_latex_paper(tex_path: str) -> CallToolResult:
    try:
        resolved = resolve_main_tex(tex_path.strip())
    except (FileNotFoundError, ValueError) as exc:
        return _result(str(exc), {"ok": False, "error": str(exc)}, is_error=True)

    save_app_state(DATA_DIR, str(resolved))
    try:
        open_count = len(list_comments(resolved.parent, status="open"))
    except ValueError as exc:
        return _result(
            f"Active LaTeX paper set to {resolved}, but failed to read comments: {exc}",
            {"ok": False, "texPath": str(resolved), "error": str(exc)},
            is_error=True,
        )
    return _result(
        f"Active LaTeX paper set to {resolved} ({open_count} open comments).",
        {"ok": True, "texPath": str(resolved), "openComments": open_count},
    )


@mcp.tool(
    name="read_latex_comments",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
    title="Read LaTeX Reader Comments",
    description="Read review comments left in the LaTeX Reader panel with exact .tex file paths, line numbers, quotes, and surrounding source lines.",
    structured_output=False,
)
def read_latex_comments(tex_path: str | None = None, status: str = "open") -> CallToolResult:
    try:
        resolved = _resolve_target_tex(tex_path)
    except (FileNotFoundError, ValueError) as exc:
        return _result(str(exc), {"ok": False, "error": str(exc)}, is_error=True)

    if resolved is None:
        return _result("No active LaTeX paper found.", {"ok": False, "error": "no active paper"}, is_error=True)

    paper_dir = resolved.parent
    try:
        comments = list_comments(paper_dir, status=status if status in {"open", "resolved"} else None)
    except ValueError as exc:
        return _result(str(exc), {"ok": False, "error": str(exc)}, is_error=True)
    enriched: list[dict[str, Any]] = []
    for c in comments:
        src_file = (paper_dir / c["file"]).resolve()
        snippet = ""
        if src_file.is_relative_to(paper_dir) and src_file.suffix.lower() == ".tex" and src_file.is_file():
            try:
                all_lines = src_file.read_text(encoding="utf-8", errors="replace").splitlines()
                s_idx = max(0, int(c["lineStart"]) - 3)
                e_idx = min(len(all_lines), int(c["lineEnd"]) + 2)
                snippet = "\n".join(f"{k + 1}: {all_lines[k]}" for k in range(s_idx, e_idx))
            except OSError:
                pass
        enriched.append({**c, "sourceSnippet": snippet})

    payload = {"ok": True, "texPath": str(resolved), "paperDir": str(paper_dir), "comments": enriched}
    return _result(json.dumps(payload, ensure_ascii=False, indent=2), payload)


@mcp.tool(
    name="reply_latex_comment",
    annotations=LOCAL_UPDATE,
    title="Reply to LaTeX Comment",
    description="Add an AI reply to a LaTeX Reader comment and optionally mark it resolved.",
    structured_output=False,
)
def reply_latex_comment(
    comment_id: str,
    reply: str,
    resolve: bool = False,
    tex_path: str | None = None,
) -> CallToolResult:
    try:
        resolved = _resolve_target_tex(tex_path)
        if resolved is None:
            return _result("No active LaTeX paper found.", {"ok": False, "error": "no active paper"}, is_error=True)
        updated = reply_comment(resolved.parent, comment_id, reply, author="agent", resolve=resolve)
        return _result(
            f"Replied to {comment_id} (status={updated['status']}).",
            {"ok": True, "comment": updated},
        )
    except (FileNotFoundError, KeyError, ValueError) as exc:
        return _result(str(exc), {"ok": False, "error": str(exc)}, is_error=True)


if __name__ == "__main__":
    mcp.run(transport="stdio")
