"""FastMCP tool-only stdio server for LaTeX Reader comments and active paper state."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations

SERVER_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SERVER_DIR.parent
VIEWER_DIR = PLUGIN_ROOT / "sidecars" / "viewer"
APP_HTML_PATH = PLUGIN_ROOT / "ui" / "app.html"
APP_URI = "ui://latex-reader/app.html"

if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))
if str(VIEWER_DIR) not in sys.path:
    sys.path.insert(0, str(VIEWER_DIR))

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
# These tools modify/revert manuscript files on disk or delete user comments.
LOCAL_DESTRUCTIVE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=False,
)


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


def _dispatch_viewer_app(tool_name: str, tool_args: dict[str, Any]) -> CallToolResult:
    import sidecar_server as viewer  # noqa: E402

    viewer.DEFAULT_DATA_DIR = DATA_DIR
    res = viewer._dispatch_tool(tool_name, tool_args)
    ok = bool(res.get("ok"))
    summary = (
        f"{tool_name} ok"
        if ok
        else str(res.get("error") or f"{tool_name} failed")
    )
    return _result(summary, res, is_error=not ok)


def _register_antigravity_mcp_app() -> None:
    """Register Antigravity v2.43+ MCP App (aux_pane + global) and app-only UI helpers."""
    from update_checker import read_plugin_version  # noqa: E402

    _APP_ONLY = {"ui": {"visibility": ["app"]}}
    _READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    _PANE_META = {
        "ui": {"resourceUri": APP_URI},
        "com.google.antigravity/ui": {
            "entrypoints": [
                {
                    "type": "aux_pane",
                    "title": "LaTeX Reader",
                    "tabKey": "resourceUri",
                    "hideFloatingComposer": True,
                },
                {
                    "type": "global",
                    "title": "LaTeX Reader",
                },
            ]
        },
    }

    @mcp.resource(
        APP_URI,
        name="LaTeX Reader",
        description="Interactive KaTeX & PDF dual-view LaTeX manuscript reader.",
        mime_type="text/html;profile=mcp-app",
        meta={"ui": {"prefersBorder": False}},
    )
    def latex_reader_app_html() -> str:
        html = APP_HTML_PATH.read_text(encoding="utf-8")
        ver = read_plugin_version(PLUGIN_ROOT)
        bootstrap = (
            "<script>"
            "window.__LATEX_READER_MCP_APP__ = true;"
            f"window.__LATEX_READER_VERSION__ = {json.dumps(ver)};"
            "</script>"
        )
        if "</head>" in html:
            return html.replace("</head>", f"{bootstrap}\n</head>", 1)
        return f"{bootstrap}\n{html}"

    @mcp.tool(
        name="open_latex_reader",
        annotations=LOCAL_UPDATE,
        title="LaTeX Reader",
        description="Open or focus the interactive LaTeX Reader pane (side panel or full-page view) for the active or specified .tex manuscript.",
        meta=_PANE_META,
        structured_output=False,
    )
    def open_latex_reader(tex_path: str = "") -> CallToolResult:
        try:
            resolved = _resolve_target_tex(tex_path or None)
        except (FileNotFoundError, ValueError) as exc:
            return _result(str(exc), {"ok": False, "error": str(exc)}, is_error=True)
        if resolved is None:
            return _result(
                "Opened LaTeX Reader (no active paper yet; select a .tex path in the panel).",
                {"ok": True, "texPath": ""},
            )
        save_app_state(DATA_DIR, str(resolved))
        return _result(
            f"Opened LaTeX Reader for {resolved.name}.",
            {"ok": True, "texPath": str(resolved)},
        )

    @mcp.tool(name="app_load_paper", annotations=LOCAL_UPDATE, meta=_APP_ONLY, structured_output=False)
    def app_load_paper(tex_path: str = "", diff_mode: str = "") -> CallToolResult:
        a: dict[str, Any] = {}
        if tex_path:
            a["tex_path"] = tex_path
        if diff_mode:
            a["diff_mode"] = diff_mode
        return _dispatch_viewer_app("app_load_paper", a)

    @mcp.tool(name="app_check_mtime", annotations=_READ_ONLY, meta=_APP_ONLY, structured_output=False)
    def app_check_mtime(tex_path: str = "") -> CallToolResult:
        return _dispatch_viewer_app("app_check_mtime", {"tex_path": tex_path} if tex_path else {})

    @mcp.tool(name="app_mark_reviewed", annotations=LOCAL_UPDATE, meta=_APP_ONLY, structured_output=False)
    def app_mark_reviewed(tex_path: str = "") -> CallToolResult:
        return _dispatch_viewer_app("app_mark_reviewed", {"tex_path": tex_path} if tex_path else {})

    @mcp.tool(name="app_revert_block", annotations=LOCAL_DESTRUCTIVE, meta=_APP_ONLY, structured_output=False)
    def app_revert_block(
        tex_path: str = "",
        block_id: str = "",
        diff_mode: str = "",
        expected_raw_tex: str | None = None,
    ) -> CallToolResult:
        a: dict[str, Any] = {"tex_path": tex_path, "block_id": block_id}
        if diff_mode:
            a["diff_mode"] = diff_mode
        if expected_raw_tex is not None:
            a["expected_raw_tex"] = expected_raw_tex
        return _dispatch_viewer_app("app_revert_block", a)

    @mcp.tool(name="app_add_comment", annotations=LOCAL_UPDATE, meta=_APP_ONLY, structured_output=False)
    def app_add_comment(
        tex_path: str,
        file: str,
        note: str,
        lineStart: int = 1,
        lineEnd: int = 1,
        blockId: str = "",
        quote: str = "",
        sectionHint: str = "",
    ) -> CallToolResult:
        return _dispatch_viewer_app(
            "app_add_comment",
            {
                "tex_path": tex_path,
                "file": file,
                "note": note,
                "lineStart": lineStart,
                "lineEnd": lineEnd,
                "blockId": blockId,
                "quote": quote,
                "sectionHint": sectionHint,
            },
        )

    @mcp.tool(name="app_update_comment", annotations=LOCAL_UPDATE, meta=_APP_ONLY, structured_output=False)
    def app_update_comment(
        tex_path: str,
        comment_id: str = "",
        id: str = "",
        status: str | None = None,
        note: str | None = None,
    ) -> CallToolResult:
        return _dispatch_viewer_app(
            "app_update_comment",
            {"tex_path": tex_path, "comment_id": comment_id or id, "status": status, "note": note},
        )

    @mcp.tool(name="app_delete_comment", annotations=LOCAL_DESTRUCTIVE, meta=_APP_ONLY, structured_output=False)
    def app_delete_comment(tex_path: str, comment_id: str = "", id: str = "") -> CallToolResult:
        return _dispatch_viewer_app(
            "app_delete_comment",
            {"tex_path": tex_path, "comment_id": comment_id or id},
        )

    @mcp.tool(name="app_get_figure", annotations=_READ_ONLY, meta=_APP_ONLY, structured_output=False)
    def app_get_figure(tex_path: str, rel: str, w: int = 1000, v: str = "", b: str = "") -> CallToolResult:
        try:
            clamped_w = max(200, min(2000, int(w)))
        except (TypeError, ValueError):
            clamped_w = 1000
        return _dispatch_viewer_app(
            "app_get_figure",
            {"tex_path": tex_path, "rel": rel, "w": clamped_w, "v": v, "b": b},
        )

    @mcp.tool(name="app_get_tikz", annotations=_READ_ONLY, meta=_APP_ONLY, structured_output=False)
    def app_get_tikz(tex_path: str, hash: str) -> CallToolResult:
        return _dispatch_viewer_app("app_get_tikz", {"tex_path": tex_path, "hash": hash})

    @mcp.tool(name="app_render_block_tex", annotations=_READ_ONLY, meta=_APP_ONLY, structured_output=False)
    def app_render_block_tex(tex_path: str, block_id: str = "", raw_tex: str = "", w: int = 1200) -> CallToolResult:
        try:
            clamped_w = max(400, min(2000, int(w)))
        except (TypeError, ValueError):
            clamped_w = 1200
        a: dict[str, Any] = {"tex_path": tex_path, "block_id": block_id, "w": clamped_w}
        if raw_tex:
            a["raw_tex"] = raw_tex
        return _dispatch_viewer_app("app_render_block_tex", a)

    @mcp.tool(name="app_synctex_edit", annotations=_READ_ONLY, meta=_APP_ONLY, structured_output=False)
    def app_synctex_edit(tex_path: str, page: int, x: float, y: float) -> CallToolResult:
        return _dispatch_viewer_app("app_synctex_edit", {"tex_path": tex_path, "page": page, "x": x, "y": y})

    @mcp.tool(name="app_check_update", annotations=_READ_ONLY, meta=_APP_ONLY, structured_output=False)
    def app_check_update(force: bool = False) -> CallToolResult:
        return _dispatch_viewer_app("app_check_update", {"force": force})

    @mcp.tool(name="app_open_release", annotations=LOCAL_UPDATE, meta=_APP_ONLY, structured_output=False)
    def app_open_release(url: str) -> CallToolResult:
        return _dispatch_viewer_app("app_open_release", {"url": url})

    @mcp.tool(name="app_get_render_cache", annotations=_READ_ONLY, meta=_APP_ONLY, structured_output=False)
    def app_get_render_cache(tex_path: str, render_key: str, ui_rev: str) -> CallToolResult:
        return _dispatch_viewer_app(
            "app_get_render_cache",
            {"tex_path": tex_path, "render_key": render_key, "ui_rev": ui_rev},
        )

    @mcp.tool(name="app_save_render_cache", annotations=LOCAL_UPDATE, meta=_APP_ONLY, structured_output=False)
    def app_save_render_cache(
        tex_path: str,
        render_key: str,
        ui_rev: str,
        encoding: str = "gzip+base64",
        data: str = "",
    ) -> CallToolResult:
        return _dispatch_viewer_app(
            "app_save_render_cache",
            {
                "tex_path": tex_path,
                "render_key": render_key,
                "ui_rev": ui_rev,
                "encoding": encoding,
                "data": data,
            },
        )


if os.environ.get("LATEX_READER_NO_MCP_APP") != "1":
    _register_antigravity_mcp_app()


if __name__ == "__main__":
    mcp.run(transport="stdio")
