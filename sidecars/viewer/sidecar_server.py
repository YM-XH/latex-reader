"""Local HTTP sidecar server for the LaTeX Reader auxiliary pane."""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

try:
    import pymupdf
except ImportError:
    pymupdf = None

VIEWER_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = VIEWER_DIR.parent.parent
SERVER_DIR = PLUGIN_ROOT / "server"
APP_HTML_PATH = PLUGIN_ROOT / "ui" / "app.html"

if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from comment_store import (  # noqa: E402
    DEFAULT_DATA_DIR,
    add_comment,
    delete_comment,
    discover_default_tex,
    list_comments,
    load_app_state,
    save_app_state,
    update_comment,
)
from diff_tracker import (  # noqa: E402
    annotate_paper_diff,
    get_diff_revision,
    mark_reviewed,
    sync_latest_snapshots,
)
from latex_parser import (  # noqa: E402
    collect_paper_graphics_info,
    parse_latex_paper,
    resolve_main_tex,
)
from update_checker import (  # noqa: E402
    UpdateChecker,
    open_release_url,
    read_plugin_version,
)

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")

_FIG_BYTES_CACHE: dict[str, tuple[float, int, str, bytes]] = {}
_PYMUPDF_LOCK = threading.Lock()
_MAX_FIG_CACHE = 64
_SUPPORTED_FIG_EXTS = (".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg")

_SERVER_VERSION = read_plugin_version(PLUGIN_ROOT)
_WATCHED_BACKEND_FILES: tuple[Path, ...] = (
    VIEWER_DIR / "sidecar_server.py",
    SERVER_DIR / "latex_parser.py",
    SERVER_DIR / "diff_tracker.py",
    SERVER_DIR / "comment_store.py",
    SERVER_DIR / "update_checker.py",
    PLUGIN_ROOT / "plugin.json",
)


def _compute_backend_sig() -> str:
    parts: list[str] = []
    for p in _WATCHED_BACKEND_FILES:
        try:
            st = p.stat()
            parts.append(f"{p.name}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            parts.append(f"{p.name}:0:0")
    return "|".join(parts)


_BOOT_BACKEND_SIG = _compute_backend_sig()
_SERVER_BOOT_REV = f"{_SERVER_VERSION}:{os.getpid()}:{int(time.time() * 1000)}"
_ACTIVE_HTTP_SERVER: ThreadingHTTPServer | None = None
_RESTART_LOCK = threading.Lock()
_RESTART_SCHEDULED = False
_UPDATE_CHECKER_LOCK = threading.Lock()
_UPDATE_CHECKER: UpdateChecker | None = None
_UPDATE_CHECKER_DATA_DIR: Path | None = None


def _hot_restart_enabled() -> bool:
    return os.environ.get("LATEX_READER_DISABLE_HOT_RESTART", "").strip().lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }


def _get_update_checker() -> UpdateChecker:
    global _UPDATE_CHECKER, _UPDATE_CHECKER_DATA_DIR
    cur_dir = Path(DEFAULT_DATA_DIR).expanduser().resolve()
    with _UPDATE_CHECKER_LOCK:
        if _UPDATE_CHECKER is None or _UPDATE_CHECKER_DATA_DIR != cur_dir:
            _UPDATE_CHECKER = UpdateChecker(cur_dir, read_plugin_version(PLUGIN_ROOT))
            _UPDATE_CHECKER_DATA_DIR = cur_dir
        return _UPDATE_CHECKER


def _schedule_hot_restart_if_changed() -> bool:
    """Exit cleanly after file-copy settle when backend files change on disk so host supervisor respawns us."""
    global _RESTART_SCHEDULED
    srv = _ACTIVE_HTTP_SERVER
    if srv is None or not _hot_restart_enabled():
        return False
    if _compute_backend_sig() == _BOOT_BACKEND_SIG:
        return False
    with _RESTART_LOCK:
        if _RESTART_SCHEDULED:
            return True
        _RESTART_SCHEDULED = True

    def _do_restart() -> None:
        # Wait briefly so in-place install / git pull finishes copying all files before exiting
        prev = _compute_backend_sig()
        for _ in range(4):
            time.sleep(0.4)
            cur = _compute_backend_sig()
            if cur == prev:
                break
            prev = cur
        try:
            srv.shutdown()
        except Exception:
            pass
        # Fallback exit if serve_forever() does not unwind promptly
        time.sleep(1.5)
        os._exit(0)

    threading.Thread(target=_do_restart, name="lr-hot-restart", daemon=True).start()
    return True


def _start_backend_watchdog() -> None:
    def _watch() -> None:
        while _ACTIVE_HTTP_SERVER is not None and not _RESTART_SCHEDULED:
            time.sleep(4.0)
            if _schedule_hot_restart_if_changed():
                return

    threading.Thread(target=_watch, name="lr-backend-watchdog", daemon=True).start()


def _try_resolve_in_root(
    root: Path,
    rel: str,
    exts: list[str],
    enforce_inside: bool = True,
) -> Path | None:
    try:
        base = root.resolve()
        cand = (base / rel).resolve()
    except OSError:
        return None
    if str(cand).startswith("\\\\"):
        return None
    if enforce_inside:
        try:
            if not cand.is_relative_to(base):
                return None
        except ValueError:
            return None
    if cand.is_file():
        return cand
    for ext in exts:
        try:
            alt = cand.with_name(cand.name + ext).resolve()
            if str(alt).startswith("\\\\"):
                continue
            if enforce_inside and not alt.is_relative_to(base):
                continue
            if alt.is_file():
                return alt
        except (OSError, ValueError):
            continue
    return None


def _resolve_figure_path(tex_path: str, rel_path: str) -> Path | None:
    raw = rel_path.strip()
    if not raw or "\x00" in raw or raw.startswith("\\\\") or raw.startswith("//"):
        return None
    cleaned = raw.replace("{", "").replace("}", "").replace('"', "").strip().replace("\\", "/")
    if not cleaned or cleaned.startswith("//"):
        return None

    main_tex = resolve_main_tex(tex_path)
    paper_dir = main_tex.parent.resolve()
    graphics_paths, graphics_exts, declared_images, subfile_dirs = collect_paper_graphics_info(main_tex)

    exts: list[str] = []
    for e in (*graphics_exts, *_SUPPORTED_FIG_EXTS):
        el = e.lower()
        if el in _SUPPORTED_FIG_EXTS and el not in exts:
            exts.append(el)

    # 1. Standard paper_dir lookup
    hit = _try_resolve_in_root(paper_dir, cleaned, exts, enforce_inside=True)
    if hit is not None:
        return hit

    # 2. Declared \graphicspath / \svgpath roots (supports relative subdirs & ../figures/)
    for gp in graphics_paths:
        if not gp or "\x00" in gp or gp.startswith("\\\\") or gp.startswith("//"):
            continue
        try:
            gp_root = (paper_dir / gp).resolve()
        except OSError:
            continue
        if str(gp_root).startswith("\\\\") or not gp_root.is_dir():
            continue
        hit = _try_resolve_in_root(gp_root, cleaned, exts, enforce_inside=True)
        if hit is not None:
            return hit

    # 3. Subdirectories of \input'd .tex files (strictly inside paper_dir)
    for sd in subfile_dirs:
        try:
            sub_root = (paper_dir / sd).resolve()
            if not sub_root.is_relative_to(paper_dir) or not sub_root.is_dir():
                continue
        except (OSError, ValueError):
            continue
        hit = _try_resolve_in_root(sub_root, cleaned, exts, enforce_inside=True)
        if hit is not None:
            return hit

    # 4. Direct relative-parent path ONLY if literally declared in the paper's \includegraphics
    if cleaned in declared_images:
        hit = _try_resolve_in_root(paper_dir, cleaned, exts, enforce_inside=False)
        if hit is not None:
            return hit

    return None


def _render_figure_bytes(path: str, max_width: int = 1000) -> tuple[str, bytes] | None:
    fig_path = Path(path).expanduser().resolve()
    if not fig_path.is_file():
        return None

    mtime = fig_path.stat().st_mtime
    cache_key = str(fig_path)
    cached = _FIG_BYTES_CACHE.get(cache_key)
    if cached and cached[0] == mtime and cached[1] == max_width:
        return cached[2], cached[3]

    suffix = fig_path.suffix.lower()
    if suffix in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        mime = mimetypes.guess_type(fig_path.name)[0] or "image/png"
        raw_bytes = fig_path.read_bytes()
    elif suffix == ".svg":
        mime = "image/svg+xml"
        raw_bytes = fig_path.read_bytes()
    elif suffix == ".pdf":
        if pymupdf is None:
            return None
        with _PYMUPDF_LOCK:
            doc = pymupdf.open(str(fig_path))
            try:
                if doc.page_count == 0:
                    return None
                page = doc[0]
                width_pt = max(float(page.rect.width), 1.0)
                scale = min(2.2, max(1.0, float(max_width) / width_pt))
                pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
                raw_bytes = pix.tobytes("png")
            finally:
                doc.close()
        mime = "image/png"
    else:
        return None

    if len(_FIG_BYTES_CACHE) >= _MAX_FIG_CACHE:
        oldest_key = next(iter(_FIG_BYTES_CACHE), None)
        if oldest_key is not None:
            _FIG_BYTES_CACHE.pop(oldest_key, None)
    _FIG_BYTES_CACHE[cache_key] = (mtime, max_width, mime, raw_bytes)
    return mime, raw_bytes


def _dispatch_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "app_load_paper":
        raw_tex = args.get("tex_path")
        target = raw_tex or discover_default_tex(DEFAULT_DATA_DIR)
        if not target:
            return {"ok": False, "error": "No active .tex file found."}
        main_tex = resolve_main_tex(target)
        if not main_tex.is_file():
            return {"ok": False, "error": f"File not found: {main_tex}"}
        save_app_state(DEFAULT_DATA_DIR, str(main_tex))
        parsed = parse_latex_paper(main_tex)
        annotate_paper_diff(
            DEFAULT_DATA_DIR,
            main_tex,
            parsed,
            requested_mode=args.get("diff_mode"),
        )
        sync_latest_snapshots(DEFAULT_DATA_DIR, main_tex)
        comments = list_comments(main_tex.parent)
        recent = load_app_state(DEFAULT_DATA_DIR).get("recent", [])
        return {
            "ok": True,
            "paper": parsed,
            "comments": comments,
            "recent": recent,
            "diffRev": get_diff_revision(DEFAULT_DATA_DIR, main_tex),
        }

    if name == "app_mark_reviewed":
        raw_tex = args.get("tex_path")
        target = raw_tex or discover_default_tex(DEFAULT_DATA_DIR)
        if not target:
            return {"ok": False, "error": "No active .tex file found."}
        main_tex = resolve_main_tex(target)
        if not main_tex.is_file():
            return {"ok": False, "error": f"File not found: {main_tex}"}
        mark_reviewed(DEFAULT_DATA_DIR, main_tex)
        parsed = parse_latex_paper(main_tex)
        annotate_paper_diff(DEFAULT_DATA_DIR, main_tex, parsed)
        comments = list_comments(main_tex.parent)
        recent = load_app_state(DEFAULT_DATA_DIR).get("recent", [])
        return {
            "ok": True,
            "paper": parsed,
            "comments": comments,
            "recent": recent,
            "diffRev": get_diff_revision(DEFAULT_DATA_DIR, main_tex),
        }

    if name == "app_check_mtime":
        raw_tex = args.get("tex_path")
        active_tex = discover_default_tex(DEFAULT_DATA_DIR)
        target = raw_tex or active_tex
        if not target:
            return {"ok": False, "texPath": None, "mtime": None, "activeTex": active_tex}
        p = Path(target).expanduser().resolve()
        if not p.is_file():
            return {"ok": False, "texPath": str(p), "mtime": None, "activeTex": active_tex}
        return {
            "ok": True,
            "texPath": str(p),
            "mtime": p.stat().st_mtime,
            "diffRev": get_diff_revision(DEFAULT_DATA_DIR, resolve_main_tex(p)),
            "activeTex": active_tex,
            "uiRev": _get_ui_rev(),
            "serverRev": _SERVER_BOOT_REV,
            "restarting": _RESTART_SCHEDULED,
        }

    if name == "app_check_update":
        force = bool(args.get("force"))
        return _get_update_checker().check(force=force)

    if name == "app_open_release":
        raw_url = str(args.get("url") or "").strip()
        try:
            opened = open_release_url(raw_url)
            return {"ok": True, "url": opened}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    if name == "app_add_comment":
        main_tex = resolve_main_tex(str(args["tex_path"]))
        paper_dir = main_tex.parent
        item = add_comment(
            paper_dir,
            file=str(args["file"]),
            line_start=int(args.get("lineStart") or args.get("line_start") or 1),
            line_end=int(args.get("lineEnd") or args.get("line_end") or 1),
            block_id=str(args.get("blockId") or args.get("block_id") or ""),
            quote=str(args.get("quote", "")),
            note=str(args["note"]),
            section_hint=str(args.get("sectionHint") or args.get("section_hint") or ""),
        )
        return {
            "ok": True,
            "comment": item,
            "comments": list_comments(paper_dir),
            "diffRev": get_diff_revision(DEFAULT_DATA_DIR, main_tex),
        }

    if name == "app_update_comment":
        main_tex = resolve_main_tex(str(args["tex_path"]))
        paper_dir = main_tex.parent
        cid = str(args.get("comment_id") or args.get("id") or "")
        item = update_comment(
            paper_dir,
            comment_id=cid,
            status=args.get("status"),
            note=args.get("note"),
        )
        if not item:
            return {"ok": False, "error": f"Comment not found: {cid}"}
        return {
            "ok": True,
            "comment": item,
            "comments": list_comments(paper_dir),
            "diffRev": get_diff_revision(DEFAULT_DATA_DIR, main_tex),
        }

    if name == "app_delete_comment":
        main_tex = resolve_main_tex(str(args["tex_path"]))
        paper_dir = main_tex.parent
        cid = str(args.get("comment_id") or args.get("id") or "")
        ok = delete_comment(paper_dir, comment_id=cid)
        return {
            "ok": ok,
            "comments": list_comments(paper_dir),
            "diffRev": get_diff_revision(DEFAULT_DATA_DIR, main_tex),
        }

    return {"ok": False, "error": f"Unknown tool: {name}"}


def _read_host_surface_bg() -> str | None:
    appdata = os.environ.get("APPDATA", "").strip()
    if not appdata:
        return None
    cfg_path = Path(appdata) / "Antigravity" / "app_storage.json"
    if not cfg_path.is_file():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        bg = str(data.get("hubSurfaceBackgroundColor") or "").strip()
        if _HEX_COLOR_RE.match(bg):
            return bg
    except Exception:
        pass
    return None


def _get_ui_rev() -> str:
    try:
        st = APP_HTML_PATH.stat()
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return ""


def _build_sidecar_html() -> bytes:
    html = APP_HTML_PATH.read_text(encoding="utf-8")
    host_bg = _read_host_surface_bg()
    ui_rev = _get_ui_rev()
    seed_style = f'<style id="ag-host-theme-seed">:root{{--background:{host_bg};}}</style>\n' if host_bg else ""
    bootstrap = (
        f"{seed_style}<script>"
        f"window.__LATEX_READER_HOST_BG__ = {json.dumps(host_bg)};"
        f"window.__LATEX_READER_UI_REV__ = {json.dumps(ui_rev)};"
        f"window.__LATEX_READER_SERVER_REV__ = {json.dumps(_SERVER_BOOT_REV)};"
        f"window.__LATEX_READER_VERSION__ = {json.dumps(_SERVER_VERSION)};"
        f"</script>"
    )
    if "</head>" in html:
        html = html.replace("</head>", f"{bootstrap}\n</head>", 1)
    else:
        html = f"{bootstrap}\n{html}"
    return html.encode("utf-8")


class SidecarHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        body: bytes,
        cache_control: str = "no-store",
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", raw)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/health":
            self._send_json(200, {"ok": True, "version": _SERVER_VERSION, "serverRev": _SERVER_BOOT_REV})
            return
        if path == "/api/update-check":
            qs = parse_qs(parsed.query)
            force_raw = ((qs.get("force") or [""])[0]).strip().lower()
            force = force_raw in {"1", "true", "yes"}
            self._send_json(200, _get_update_checker().check(force=force))
            return
        if path == "/api/figure":
            qs = parse_qs(parsed.query)
            tex = (qs.get("tex") or [""])[0]
            rel = (qs.get("rel") or [""])[0]
            w_raw = (qs.get("w") or ["1000"])[0]
            try:
                max_width = max(200, min(1600, int(w_raw)))
            except ValueError:
                max_width = 1000
            fig_path = _resolve_figure_path(tex, rel) if (tex and rel) else None
            if fig_path is None:
                self._send_json(404, {"ok": False, "error": "Figure not found"})
                return
            try:
                rendered = _render_figure_bytes(str(fig_path), max_width=max_width)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
                return
            if rendered is None:
                self._send_json(415, {"ok": False, "error": "Unsupported figure"})
                return
            self._send_bytes(200, rendered[0], rendered[1], cache_control="private, max-age=300")
            return
        if path in {"/", "/index.html", "/ui.html"}:
            if not APP_HTML_PATH.is_file():
                self._send_json(500, {"ok": False, "error": "ui/app.html not built"})
                return
            self._send_bytes(200, "text/html; charset=utf-8", _build_sidecar_html())
            _schedule_hot_restart_if_changed()
            return
        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path != "/api/tool":
            self._send_json(404, {"ok": False, "error": "Not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            req = json.loads(raw.decode("utf-8"))
            name = str(req.get("name") or "")
            args = req.get("arguments") or {}
            if not isinstance(args, dict):
                args = {}
            result = _dispatch_tool(name, args)
            self._send_json(200, result)
            if name == "app_check_mtime":
                _schedule_hot_restart_if_changed()
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": str(exc)})


def main() -> None:
    global _ACTIVE_HTTP_SERVER
    parser = argparse.ArgumentParser(description="LaTeX Reader local HTTP viewer server")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default: env or ephemeral)")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    args, _ = parser.parse_known_args()

    if args.port is not None:
        port = args.port
    else:
        port_raw = (
            os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT")
            or os.environ.get("ANTIGRAVITY_SIDECAR_PORT")
            or os.environ.get("PORT")
            or "0"
        )
        try:
            port = int(port_raw)
        except ValueError:
            port = 0

    server = ThreadingHTTPServer((args.host, port), SidecarHandler)
    _ACTIVE_HTTP_SERVER = server
    actual_port = server.server_address[1]
    _start_backend_watchdog()
    def _prewarm_update() -> None:
        time.sleep(3.5)
        try:
            _get_update_checker().check(force=False)
        except Exception:
            pass
    threading.Thread(target=_prewarm_update, name="lr-update-prewarm", daemon=True).start()
    print(f"READY http://{args.host}:{actual_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _ACTIVE_HTTP_SERVER = None
        server.server_close()


if __name__ == "__main__":
    main()
