"""Local HTTP sidecar server for the LaTeX Reader auxiliary pane."""

from __future__ import annotations

import argparse
import base64
import binascii
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as _StdThreadingHTTPServer
import json
import locale
import mimetypes
import os
from pathlib import Path
import re
import select
import shutil
import socket
import subprocess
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
PDFJS_DIR = PLUGIN_ROOT / "ui" / "pdfjs"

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
    detect_figure_changes,
    get_content_diff_revision,
    get_diff_revision,
    mark_reviewed,
    revert_block_to_baseline,
    sync_latest_snapshots,
)
from latex_parser import (  # noqa: E402
    parse_latex_paper,
    resolve_figure_path,
    resolve_main_tex,
)
from render_cache import (  # noqa: E402
    MAX_HTML_GZ_BYTES,
    collect_paper_dep_entries,
    compute_figure_dep_sig,
    get_ram_cached_paper,
    get_render_html_gz,
    has_render_html_cache,
    load_cached_paper,
    save_cached_paper,
    save_render_html_cache,
)
from tikz_renderer import (  # noqa: E402
    PYMUPDF_LOCK,
    find_tex_engine,
    render_tikz_block,
)
from update_checker import (  # noqa: E402
    UpdateChecker,
    open_release_url,
    read_plugin_version,
)

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_ALLOWED_CUSTOM_ORIGIN_SCHEMES = {"vscode-webview", "antigravity"}
_MAX_TOOL_POST_BYTES = 2 * 1024 * 1024
_SIDECAR_HTML_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "worker-src 'self' blob:; "
    "object-src 'none'; "
    "base-uri 'self'"
)


class ThreadingHTTPServer(_StdThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._lr_stop = threading.Event()
        super().__init__(*args, **kwargs)

    def shutdown(self) -> None:
        self._lr_stop.set()
        super().shutdown()

    def server_close(self) -> None:
        self._lr_stop.set()
        super().server_close()


_FIG_BYTES_CACHE: dict[str, tuple[int, int, str, int, str, bytes]] = {}
_FIG_CACHE_LOCK = threading.Lock()
_TIKZ_META_CACHE: dict[str, tuple[str, str]] = {}
_PAPER_PREAMBLE_CACHE: dict[str, tuple[float, str, bool]] = {}
_TIKZ_META_LOCK = threading.Lock()
_PYMUPDF_LOCK = PYMUPDF_LOCK
_MAX_FIG_CACHE = 64
_MAX_TIKZ_META = 512
_MAX_PAPER_PREAMBLE_CACHE = 64

_SERVER_VERSION = read_plugin_version(PLUGIN_ROOT)
_WATCHED_BACKEND_FILES: tuple[Path, ...] = (
    VIEWER_DIR / "sidecar_server.py",
    SERVER_DIR / "latex_parser.py",
    SERVER_DIR / "diff_tracker.py",
    SERVER_DIR / "comment_store.py",
    SERVER_DIR / "render_cache.py",
    SERVER_DIR / "tikz_renderer.py",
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
        stop_ev = getattr(srv, "_lr_stop", None)
        if stop_ev is not None:
            stop_ev.set()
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


def _resolve_figure_path(tex_path: str, rel_path: str) -> Path | None:
    return resolve_figure_path(tex_path, rel_path)


def _render_figure_bytes(
    path: str,
    max_width: int = 1000,
    rev_hint: str = "",
) -> tuple[str, bytes] | None:
    fig_path = Path(path).expanduser().resolve()
    if not fig_path.is_file():
        return None

    st = fig_path.stat()
    mtime_ns = st.st_mtime_ns
    size = st.st_size
    cache_key = f"{fig_path}|{max_width}"
    with _FIG_CACHE_LOCK:
        cached = _FIG_BYTES_CACHE.get(cache_key)
    if (
        cached
        and cached[0] == mtime_ns
        and cached[1] == size
        and cached[2] == rev_hint
        and cached[3] == max_width
    ):
        return cached[4], cached[5]

    suffix = fig_path.suffix.lower()
    if suffix in {".png", ".jpg", ".jpeg", ".webp"}:
        mime = mimetypes.guess_type(fig_path.name)[0] or "image/png"
        raw_bytes: bytes | None = None
        if max_width > 0 and pymupdf is not None:
            try:
                with _PYMUPDF_LOCK:
                    src_pix = pymupdf.Pixmap(str(fig_path))
                    src_w = int(src_pix.width)
                    has_alpha = bool(src_pix.alpha)
                    del src_pix
                    if src_w > max_width:
                        doc = pymupdf.open(str(fig_path))
                        try:
                            if doc.page_count > 0:
                                page = doc[0]
                                width_pt = max(float(page.rect.width), 1.0)
                                scale = float(max_width) / width_pt
                                out_pix = page.get_pixmap(
                                    matrix=pymupdf.Matrix(scale, scale),
                                    alpha=has_alpha,
                                )
                                if out_pix.width > max_width:
                                    scale = float(max(1, max_width - 0.5)) / width_pt
                                    out_pix = page.get_pixmap(
                                        matrix=pymupdf.Matrix(scale, scale),
                                        alpha=has_alpha,
                                    )
                                raw_bytes = out_pix.tobytes("png")
                                mime = "image/png"
                        finally:
                            doc.close()
            except Exception:
                raw_bytes = None
        if raw_bytes is None:
            raw_bytes = fig_path.read_bytes()
    elif suffix == ".gif":
        mime = mimetypes.guess_type(fig_path.name)[0] or "image/gif"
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

    with _FIG_CACHE_LOCK:
        if len(_FIG_BYTES_CACHE) >= _MAX_FIG_CACHE:
            oldest_key = next(iter(_FIG_BYTES_CACHE), None)
            if oldest_key is not None:
                _FIG_BYTES_CACHE.pop(oldest_key, None)
        _FIG_BYTES_CACHE[cache_key] = (mtime_ns, size, rev_hint, max_width, mime, raw_bytes)
    return mime, raw_bytes


def _norm_tex_cache_key(tex_path: str | Path) -> str:
    try:
        return os.path.normcase(str(Path(tex_path).expanduser().resolve()))
    except Exception:
        return os.path.normcase(str(tex_path))


def _find_block_raw_tex(blocks: list[dict[str, Any]], block_id: str) -> str | None:
    for blk in blocks:
        if not isinstance(blk, dict):
            continue
        if str(blk.get("id") or "") == block_id:
            raw = blk.get("rawTex")
            return str(raw) if raw is not None else ""
        children = blk.get("children")
        if isinstance(children, list) and children:
            found = _find_block_raw_tex(children, block_id)
            if found is not None:
                return found
        rich_items = blk.get("richItems")
        if isinstance(rich_items, list) and rich_items:
            for item in rich_items:
                if isinstance(item, dict) and isinstance(item.get("children"), list):
                    found = _find_block_raw_tex(item["children"], block_id)
                    if found is not None:
                        return found
    return None


_ORIG_FIND_TEX_ENGINE = find_tex_engine
_TEX_ENGINE_AVAIL_LOCK = threading.Lock()
_TEX_ENGINE_AVAIL_CACHE: tuple[str, float, tuple[bool, bool]] | None = None
_TEX_ENGINE_AVAIL_TTL = 30.0


def _get_tex_engine_availability() -> tuple[bool, bool]:
    global _TEX_ENGINE_AVAIL_CACHE
    if find_tex_engine is not _ORIG_FIND_TEX_ENGINE:
        return (bool(find_tex_engine(prefer_cjk=True)[0]), bool(find_tex_engine(prefer_cjk=False)[0]))
    path_env = os.environ.get("PATH", "")
    now = time.monotonic()
    with _TEX_ENGINE_AVAIL_LOCK:
        cached = _TEX_ENGINE_AVAIL_CACHE
        if cached is not None and cached[0] == path_env and (now - cached[1]) < _TEX_ENGINE_AVAIL_TTL:
            return cached[2]
    pair = (bool(find_tex_engine(prefer_cjk=True)[0]), bool(find_tex_engine(prefer_cjk=False)[0]))
    with _TEX_ENGINE_AVAIL_LOCK:
        _TEX_ENGINE_AVAIL_CACHE = (path_env, now, pair)
    return pair


def _is_pdfjs_available() -> bool:
    return (PDFJS_DIR / "pdf.min.mjs").is_file() and (PDFJS_DIR / "pdf.worker.min.mjs").is_file()


def _get_diff_flavor() -> str:
    manual_git = False
    kw = getattr(annotate_paper_diff, "keywords", None)
    if isinstance(kw, dict):
        manual_git = bool(kw.get("manual_git"))
    import diff_tracker as _dt  # noqa: E402

    turn_label = str(getattr(_dt, "_MODE_LABELS", {}).get("turn", ""))
    return f"mg{int(manual_git)}:{turn_label}"


def _has_path_traversal(raw: str) -> bool:
    if not isinstance(raw, str):
        return True
    s = raw.strip()
    return (
        not s
        or "\x00" in s
        or s.replace("\\", "/").startswith("//")
        or any(part == ".." for part in Path(s).parts)
        or ".." in s.replace("\\", "/").split("/")
    )


def _populate_tikz_meta(
    tex_path: str | Path | None,
    mtime_val: float,
    is_cjk: bool,
    tikz_preamble: str,
    block_preamble: str,
    sources: dict[str, Any] | None,
) -> None:
    effective_block_preamble = block_preamble or tikz_preamble
    with _TIKZ_META_LOCK:
        if tex_path:
            pkey = _norm_tex_cache_key(str(tex_path))
            if pkey in _PAPER_PREAMBLE_CACHE:
                _PAPER_PREAMBLE_CACHE.pop(pkey, None)
            elif len(_PAPER_PREAMBLE_CACHE) >= _MAX_PAPER_PREAMBLE_CACHE:
                oldest_pkey = next(iter(_PAPER_PREAMBLE_CACHE), None)
                if oldest_pkey is not None:
                    _PAPER_PREAMBLE_CACHE.pop(oldest_pkey, None)
            _PAPER_PREAMBLE_CACHE[pkey] = (mtime_val, effective_block_preamble, bool(is_cjk))
        if isinstance(sources, dict) and sources:
            for h, code in sources.items():
                h_key = str(h)
                if h_key in _TIKZ_META_CACHE:
                    _TIKZ_META_CACHE.pop(h_key, None)
                elif len(_TIKZ_META_CACHE) >= _MAX_TIKZ_META:
                    oldest_key = next(iter(_TIKZ_META_CACHE), None)
                    if oldest_key is not None:
                        _TIKZ_META_CACHE.pop(oldest_key, None)
                _TIKZ_META_CACHE[h_key] = (tikz_preamble, str(code))


def _cache_tikz_meta(parsed: dict[str, Any]) -> dict[str, Any]:
    tikz_preamble = str(parsed.pop("tikzPreamble", "") or "")
    block_preamble = str(parsed.pop("blockTexPreamble", "") or "") or tikz_preamble
    sources = parsed.pop("tikzSources", None)
    sources_clean = {str(h): str(code) for h, code in sources.items()} if isinstance(sources, dict) else {}
    tex_path_raw = parsed.get("texPath")
    mtime_raw = parsed.get("mtime")
    try:
        mtime_val = float(mtime_raw) if mtime_raw is not None else 0.0
    except (TypeError, ValueError):
        mtime_val = 0.0
    is_cjk = bool(parsed.get("isCjk"))
    _populate_tikz_meta(
        tex_path_raw,
        mtime_val,
        is_cjk,
        tikz_preamble,
        block_preamble,
        sources_clean,
    )
    cjk_avail, std_avail = _get_tex_engine_availability()
    parsed["texEngineAvailable"] = bool(cjk_avail if is_cjk else std_avail)
    parsed["pdfJsAvailable"] = _is_pdfjs_available()
    return {
        "tikzPreamble": tikz_preamble,
        "blockTexPreamble": block_preamble,
        "tikzSources": sources_clean,
    }


def _resolve_tikz_source(tex_path: str, tikz_hash: str) -> tuple[str, str] | None:
    with _TIKZ_META_LOCK:
        hit = _TIKZ_META_CACHE.get(tikz_hash)
    if hit is not None:
        return hit
    if not tex_path:
        return None
    try:
        main_tex = resolve_main_tex(tex_path)
        parsed = parse_latex_paper(main_tex)
        _cache_tikz_meta(parsed)
    except Exception:
        return None
    with _TIKZ_META_LOCK:
        return _TIKZ_META_CACHE.get(tikz_hash)


def _decode_synctex_stdout(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        fallback_enc = "mbcs" if os.name == "nt" else (locale.getpreferredencoding(False) or "utf-8")
        return raw.decode(fallback_enc, errors="replace")


def _synctex_reverse_lookup(main_tex: Path, page: int, x: float, y: float) -> dict[str, Any]:
    synctex_exe = shutil.which("synctex")
    if not synctex_exe:
        return {"ok": False, "error": "本机未找到 synctex 工具"}
    pdf_path = main_tex.with_suffix(".pdf")
    if not pdf_path.is_file():
        return {"ok": False, "error": "未找到对应的编译 PDF 文件"}
    paper_dir = main_tex.parent.resolve()
    try:
        proc = subprocess.run(
            [synctex_exe, "edit", "-o", f"{int(page)}:{float(x):.2f}:{float(y):.2f}:{pdf_path.name}"],
            cwd=paper_dir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=3.5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    out_txt = _decode_synctex_stdout(proc.stdout).replace("\r\n", "\n").replace("\r", "\n")
    m_in = re.search(r"^Input:(.+)$", out_txt, re.M)
    m_ln = re.search(r"^Line:(\d+)$", out_txt, re.M)
    m_col = re.search(r"^Column:(-?\d+)$", out_txt, re.M)
    if not m_in or not m_ln:
        return {"ok": False, "error": "SyncTeX 未定位到源码行"}
    raw_in = m_in.group(1).strip()
    try:
        in_cand = Path(raw_in)
        in_path = (paper_dir / in_cand).resolve() if not in_cand.is_absolute() else in_cand.resolve()
        if not in_path.is_relative_to(paper_dir):
            return {"ok": False, "error": "定位文件不在论文目录内"}
        rel = in_path.relative_to(paper_dir).as_posix()
    except Exception:
        return {"ok": False, "error": "无法解析 SyncTeX 目标路径"}
    return {
        "ok": True,
        "file": rel,
        "line": int(m_ln.group(1)),
        "column": int(m_col.group(1)) if m_col else 0,
    }


def _is_client_socket_closed(sock: Any) -> bool:
    """Non-blocking EOF check so abandoned SSE threads exit within <=1s instead of waiting for keepalive."""
    if sock is None:
        return True
    try:
        readable, _, errored = select.select([sock], [], [sock], 0.0)
        if errored:
            return True
        if readable:
            data = sock.recv(1, socket.MSG_PEEK)
            return len(data) == 0
    except (BlockingIOError, InterruptedError):
        return False
    except OSError:
        return True
    return False


def _dispatch_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        return _dispatch_tool_inner(name, args)
    except (FileNotFoundError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}


def _dispatch_tool_inner(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "app_load_paper":
        raw_tex = args.get("tex_path")
        target = raw_tex or discover_default_tex(DEFAULT_DATA_DIR)
        if not target:
            return {"ok": False, "error": "No active .tex file found."}
        main_tex = resolve_main_tex(target)
        if not main_tex.is_file():
            return {"ok": False, "error": f"File not found: {main_tex}"}
        save_app_state(DEFAULT_DATA_DIR, str(main_tex))
        detect_figure_changes(DEFAULT_DATA_DIR, main_tex)
        req_mode_raw = args.get("diff_mode")
        req_mode = (
            req_mode_raw.strip().lower()
            if isinstance(req_mode_raw, str) and req_mode_raw.strip()
            else None
        )
        diff_rev = get_diff_revision(DEFAULT_DATA_DIR, main_tex)
        content_diff_rev = get_content_diff_revision(DEFAULT_DATA_DIR, main_tex)
        fig_sig = compute_figure_dep_sig(main_tex)
        tex_eng_pair = _get_tex_engine_availability()
        pdf_js_avail = _is_pdfjs_available()
        diff_flavor = _get_diff_flavor()

        skip_cache = req_mode == "auto" and ":auto:" not in f":{content_diff_rev}:"
        cached = (
            None
            if skip_cache
            else load_cached_paper(
                DEFAULT_DATA_DIR,
                main_tex,
                requested_mode=req_mode,
                diff_rev=content_diff_rev,
                fig_sig=fig_sig,
                tex_engine_available=tex_eng_pair,
                pdf_js_available=pdf_js_avail,
                diff_flavor=diff_flavor,
            )
        )
        if cached is not None:
            parsed, tikz_meta, render_key, cache_hit = cached
            mtime_raw = parsed.get("mtime")
            try:
                mtime_val = float(mtime_raw) if mtime_raw is not None else 0.0
            except (TypeError, ValueError):
                mtime_val = 0.0
            is_cjk = bool(parsed.get("isCjk"))
            _populate_tikz_meta(
                parsed.get("texPath") or str(main_tex),
                mtime_val,
                is_cjk,
                str(tikz_meta.get("tikzPreamble") or ""),
                str(tikz_meta.get("blockTexPreamble") or ""),
                tikz_meta.get("tikzSources") if isinstance(tikz_meta.get("tikzSources"), dict) else None,
            )
            parsed["texEngineAvailable"] = bool(tex_eng_pair[0] if is_cjk else tex_eng_pair[1])
            parsed["pdfJsAvailable"] = pdf_js_avail
        else:
            parsed = parse_latex_paper(main_tex)
            extra_bib_files = parsed.pop("bibFiles", [])
            tikz_meta = _cache_tikz_meta(parsed)
            annotate_paper_diff(
                DEFAULT_DATA_DIR,
                main_tex,
                parsed,
                requested_mode=req_mode,
            )
            sync_latest_snapshots(DEFAULT_DATA_DIR, main_tex)
            diff_rev = get_diff_revision(DEFAULT_DATA_DIR, main_tex)
            content_diff_rev = get_content_diff_revision(DEFAULT_DATA_DIR, main_tex)
            fig_sig = compute_figure_dep_sig(main_tex)
            deps = collect_paper_dep_entries(main_tex, extra_bib_files=extra_bib_files)
            active_diff_mode = str((parsed.get("diff") or {}).get("mode") or "none")
            render_key = save_cached_paper(
                DEFAULT_DATA_DIR,
                main_tex,
                requested_mode=req_mode,
                diff_rev=content_diff_rev,
                active_diff_mode=active_diff_mode,
                fig_sig=fig_sig,
                tex_engine_available=tex_eng_pair,
                pdf_js_available=pdf_js_avail,
                deps=deps,
                tikz_meta=tikz_meta,
                paper=parsed,
                diff_flavor=diff_flavor,
            )
            cache_hit = "miss"

        ui_rev = _get_ui_rev()
        has_render_cache = has_render_html_cache(
            DEFAULT_DATA_DIR,
            main_tex,
            render_key=render_key,
            ui_rev=ui_rev,
        )
        comments = list_comments(main_tex.parent)
        recent = load_app_state(DEFAULT_DATA_DIR).get("recent", [])
        return {
            "ok": True,
            "paper": parsed,
            "comments": comments,
            "recent": recent,
            "diffRev": diff_rev,
            "renderKey": render_key,
            "uiRev": ui_rev,
            "hasRenderCache": has_render_cache,
            "paperCacheHit": cache_hit,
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
        extra_bib_files = parsed.pop("bibFiles", [])
        tikz_meta = _cache_tikz_meta(parsed)
        annotate_paper_diff(DEFAULT_DATA_DIR, main_tex, parsed)
        diff_rev = get_diff_revision(DEFAULT_DATA_DIR, main_tex)
        content_diff_rev = get_content_diff_revision(DEFAULT_DATA_DIR, main_tex)
        fig_sig = compute_figure_dep_sig(main_tex)
        deps = collect_paper_dep_entries(main_tex, extra_bib_files=extra_bib_files)
        active_diff_mode = str((parsed.get("diff") or {}).get("mode") or "none")
        render_key = save_cached_paper(
            DEFAULT_DATA_DIR,
            main_tex,
            requested_mode=None,
            diff_rev=content_diff_rev,
            active_diff_mode=active_diff_mode,
            fig_sig=fig_sig,
            tex_engine_available=_get_tex_engine_availability(),
            pdf_js_available=_is_pdfjs_available(),
            deps=deps,
            tikz_meta=tikz_meta,
            paper=parsed,
            diff_flavor=_get_diff_flavor(),
        )
        comments = list_comments(main_tex.parent)
        recent = load_app_state(DEFAULT_DATA_DIR).get("recent", [])
        return {
            "ok": True,
            "paper": parsed,
            "comments": comments,
            "recent": recent,
            "diffRev": diff_rev,
            "renderKey": render_key,
            "uiRev": _get_ui_rev(),
            "hasRenderCache": False,
            "paperCacheHit": "miss",
        }

    if name == "app_revert_block":
        raw_tex = args.get("tex_path")
        target = raw_tex or discover_default_tex(DEFAULT_DATA_DIR)
        if not target:
            return {"ok": False, "error": "No active .tex file found."}
        main_tex = resolve_main_tex(target)
        if not main_tex.is_file():
            return {"ok": False, "error": f"File not found: {main_tex}"}
        block_id = str(args.get("block_id") or args.get("blockId") or "").strip()
        if not block_id:
            return {"ok": False, "error": "Missing block_id"}
        req_mode_raw = args.get("diff_mode")
        req_mode = (
            req_mode_raw.strip().lower()
            if isinstance(req_mode_raw, str) and req_mode_raw.strip()
            else None
        )
        cur_parsed = parse_latex_paper(main_tex)
        rev_res = revert_block_to_baseline(
            DEFAULT_DATA_DIR,
            main_tex,
            cur_parsed,
            block_id=block_id,
            requested_mode=req_mode,
            expected_raw_tex=args.get("expected_raw_tex"),
        )
        if not rev_res.get("ok"):
            return rev_res
        parsed = parse_latex_paper(main_tex)
        extra_bib_files = parsed.pop("bibFiles", [])
        tikz_meta = _cache_tikz_meta(parsed)
        annotate_paper_diff(
            DEFAULT_DATA_DIR,
            main_tex,
            parsed,
            requested_mode=req_mode,
        )
        diff_rev = get_diff_revision(DEFAULT_DATA_DIR, main_tex)
        content_diff_rev = get_content_diff_revision(DEFAULT_DATA_DIR, main_tex)
        fig_sig = compute_figure_dep_sig(main_tex)
        deps = collect_paper_dep_entries(main_tex, extra_bib_files=extra_bib_files)
        active_diff_mode = str((parsed.get("diff") or {}).get("mode") or "none")
        render_key = save_cached_paper(
            DEFAULT_DATA_DIR,
            main_tex,
            requested_mode=req_mode,
            diff_rev=content_diff_rev,
            active_diff_mode=active_diff_mode,
            fig_sig=fig_sig,
            tex_engine_available=_get_tex_engine_availability(),
            pdf_js_available=_is_pdfjs_available(),
            deps=deps,
            tikz_meta=tikz_meta,
            paper=parsed,
            diff_flavor=_get_diff_flavor(),
        )
        comments = list_comments(main_tex.parent)
        recent = load_app_state(DEFAULT_DATA_DIR).get("recent", [])
        return {
            **rev_res,
            "paper": parsed,
            "comments": comments,
            "recent": recent,
            "diffRev": diff_rev,
            "renderKey": render_key,
            "uiRev": _get_ui_rev(),
            "hasRenderCache": False,
            "paperCacheHit": "miss",
        }

    if name == "app_synctex_edit":
        raw_tex = args.get("tex_path")
        target = raw_tex or discover_default_tex(DEFAULT_DATA_DIR)
        if not target:
            return {"ok": False, "error": "No active .tex file found."}
        main_tex = resolve_main_tex(target)
        return _synctex_reverse_lookup(
            main_tex,
            page=int(args.get("page") or 1),
            x=float(args.get("x") or 0.0),
            y=float(args.get("y") or 0.0),
        )

    if name == "app_get_figure":
        tex = str(args.get("tex_path") or args.get("tex") or "")
        rel = str(args.get("rel") or "")
        try:
            max_width = max(200, min(2000, int(args.get("w") or 1000)))
        except (TypeError, ValueError):
            max_width = 1000
        v_tok = str(args.get("v") or "")
        b_tok = str(args.get("b") or "")
        fig_path = _resolve_figure_path(tex, rel) if (tex and rel) else None
        if fig_path is None:
            return {"ok": False, "error": "Figure not found"}
        rendered = _render_figure_bytes(str(fig_path), max_width=max_width, rev_hint=f"{v_tok}|{b_tok}")
        if rendered is None:
            return {"ok": False, "error": "Unsupported figure"}
        mime, raw_bytes = rendered
        if len(raw_bytes) > 6 * 1024 * 1024:
            return {"ok": False, "error": "Figure exceeds 6 MiB MCP App transfer limit"}
        return {
            "ok": True,
            "mime": mime,
            "dataUrl": f"data:{mime};base64,{base64.b64encode(raw_bytes).decode('ascii')}",
        }

    if name == "app_get_tikz":
        tex = str(args.get("tex_path") or args.get("tex") or "")
        h = str(args.get("hash") or "").strip()
        if not re.fullmatch(r"[0-9a-f]{8,32}", h):
            return {"ok": False, "error": "Invalid TikZ hash"}
        src = _resolve_tikz_source(tex, h)
        if src is None:
            return {"ok": False, "error": "TikZ block not found"}
        res = render_tikz_block(DEFAULT_DATA_DIR, src[0], src[1], tikz_hash=h)
        if not res.get("ok"):
            return {"ok": False, "available": bool(res.get("available")), "error": str(res.get("error") or "render failed")}
        raw_bytes = res["bytes"]
        return {
            "ok": True,
            "mime": "image/png",
            "cached": bool(res.get("cached")),
            "dataUrl": f"data:image/png;base64,{base64.b64encode(raw_bytes).decode('ascii')}",
        }

    if name == "app_render_block_tex":
        raw_target = args.get("tex_path")
        if raw_target is None or (isinstance(raw_target, str) and not raw_target.strip()):
            raw_target = args.get("tex")
        if raw_target is not None and not isinstance(raw_target, str):
            return {"ok": False, "error": "Invalid tex_path"}
        if isinstance(raw_target, str) and raw_target.strip():
            raw_str = raw_target.strip()
            if (
                "\x00" in raw_str
                or any(part == ".." for part in Path(raw_str).parts)
                or ".." in raw_str.replace("\\", "/").split("/")
            ):
                return {"ok": False, "error": "Invalid tex_path: path traversal is not allowed"}
            target = raw_str
        else:
            target = discover_default_tex(DEFAULT_DATA_DIR)
        if not target:
            return {"ok": False, "error": "No active .tex file found."}
        if any(part == ".." for part in Path(str(target)).parts):
            return {"ok": False, "error": "Invalid tex_path: path traversal is not allowed"}
        main_tex = resolve_main_tex(target)
        if main_tex.suffix.lower() != ".tex" or not main_tex.is_file():
            return {"ok": False, "error": f"File not found or not a .tex file: {main_tex}"}
        block_id = str(args.get("block_id") or args.get("blockId") or "").strip()
        try:
            max_width = max(400, min(2000, int(args.get("w") or 1200)))
        except (TypeError, ValueError):
            max_width = 1200

        raw_tex_arg = args.get("raw_tex")
        if raw_tex_arg is None and "rawTex" in args:
            raw_tex_arg = args.get("rawTex")
        if raw_tex_arg is not None and not isinstance(raw_tex_arg, str):
            return {"ok": False, "error": "Invalid raw_tex"}
        snippet_tex = raw_tex_arg if (raw_tex_arg is not None and raw_tex_arg.strip()) else ""
        if not block_id and not snippet_tex:
            return {"ok": False, "error": "Missing block_id or raw_tex"}
        if snippet_tex and len(snippet_tex) > 32768:
            return {"ok": False, "error": "TeX snippet exceeds 32 KiB limit"}

        pkey = _norm_tex_cache_key(main_tex)
        try:
            cur_mtime = main_tex.stat().st_mtime
        except OSError:
            cur_mtime = 0.0
        cached_entry: tuple[float, str, bool] | None = None
        with _TIKZ_META_LOCK:
            hit = _PAPER_PREAMBLE_CACHE.get(pkey)
            if hit is not None and (cur_mtime == 0.0 or hit[0] == cur_mtime):
                cached_entry = hit

        if cached_entry is not None and not snippet_tex and block_id:
            ram_paper = get_ram_cached_paper(DEFAULT_DATA_DIR, main_tex)
            if ram_paper is not None:
                found_ram = _find_block_raw_tex(ram_paper.get("blocks") or [], block_id)
                if found_ram is not None:
                    if not found_ram.strip():
                        return {"ok": False, "error": f"Block has no raw TeX source: {block_id}"}
                    if len(found_ram) > 32768:
                        return {"ok": False, "error": "TeX snippet exceeds 32 KiB limit"}
                    snippet_tex = found_ram

        if cached_entry is not None and snippet_tex:
            preamble, is_cjk = cached_entry[1], cached_entry[2]
        else:
            parsed = parse_latex_paper(main_tex)
            preamble = str(parsed.get("blockTexPreamble") or parsed.get("tikzPreamble") or "")
            is_cjk = bool(parsed.get("isCjk"))
            _cache_tikz_meta(parsed)
            if not snippet_tex:
                found = _find_block_raw_tex(parsed.get("blocks") or [], block_id)
                if found is None:
                    return {"ok": False, "error": f"Block not found: {block_id}"}
                if not found.strip():
                    return {"ok": False, "error": f"Block has no raw TeX source: {block_id}"}
                if len(found) > 32768:
                    return {"ok": False, "error": "TeX snippet exceeds 32 KiB limit"}
                snippet_tex = found

        import tikz_renderer as _tikz_mod  # noqa: E402

        render_fn = getattr(_tikz_mod, "render_tex_snippet", None)
        if callable(render_fn):
            res = render_fn(
                DEFAULT_DATA_DIR,
                preamble,
                snippet_tex,
                prefer_cjk=is_cjk,
                max_width=max_width,
            )
        else:
            res = _tikz_mod.render_tikz_block(
                DEFAULT_DATA_DIR,
                preamble,
                snippet_tex,
                max_width=max_width,
            )
        if not res.get("ok"):
            return {
                "ok": False,
                "available": bool(res.get("available")),
                "error": str(res.get("error") or "render failed"),
            }
        raw_bytes = res["bytes"]
        if len(raw_bytes) > 6 * 1024 * 1024:
            return {
                "ok": False,
                "available": True,
                "error": "Rendered block exceeds 6 MiB transfer limit",
            }
        mime = str(res.get("mime") or "image/png")
        return {
            "ok": True,
            "mime": mime,
            "cached": bool(res.get("cached")),
            "dataUrl": f"data:{mime};base64,{base64.b64encode(raw_bytes).decode('ascii')}",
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
        resolved_main = resolve_main_tex(p)
        pdf_p = resolved_main.with_suffix(".pdf")
        pdf_mtime_ns = 0
        if pdf_p.is_file():
            try:
                pdf_mtime_ns = pdf_p.stat().st_mtime_ns
            except OSError:
                pdf_mtime_ns = 0
        return {
            "ok": True,
            "texPath": str(p),
            "mtime": p.stat().st_mtime,
            "diffRev": get_diff_revision(DEFAULT_DATA_DIR, resolved_main),
            "pdfMtimeNs": pdf_mtime_ns,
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

    if name == "app_get_render_cache":
        raw_tex = args.get("tex_path")
        if raw_tex is None or (isinstance(raw_tex, str) and not raw_tex.strip()):
            raw_tex = args.get("tex")
        if not isinstance(raw_tex, str) or _has_path_traversal(raw_tex):
            return {"ok": False, "error": "Invalid tex_path"}
        main_tex = resolve_main_tex(raw_tex.strip())
        if main_tex.suffix.lower() != ".tex" or not main_tex.is_file():
            return {"ok": False, "error": f"File not found: {main_tex}"}
        render_key = str(args.get("render_key") or args.get("key") or "").strip()
        ui_rev = str(args.get("ui_rev") or args.get("uiRev") or "").strip()
        gz_bytes = get_render_html_gz(
            DEFAULT_DATA_DIR,
            main_tex,
            render_key=render_key,
            ui_rev=ui_rev,
        )
        if gz_bytes is None or len(gz_bytes) > 3_500_000:
            return {"ok": True, "miss": True}
        return {
            "ok": True,
            "encoding": "gzip+base64",
            "data": base64.b64encode(gz_bytes).decode("ascii"),
        }

    if name == "app_save_render_cache":
        raw_tex = args.get("tex_path")
        if raw_tex is None or (isinstance(raw_tex, str) and not raw_tex.strip()):
            raw_tex = args.get("tex")
        if not isinstance(raw_tex, str) or _has_path_traversal(raw_tex):
            return {"ok": False, "error": "Invalid tex_path"}
        main_tex = resolve_main_tex(raw_tex.strip())
        if main_tex.suffix.lower() != ".tex" or not main_tex.is_file():
            return {"ok": False, "error": f"File not found: {main_tex}"}
        render_key = str(args.get("render_key") or args.get("key") or "").strip()
        ui_rev = str(args.get("ui_rev") or args.get("uiRev") or "").strip()
        encoding = str(args.get("encoding") or "gzip+base64").strip().lower()
        data_val = args.get("data")
        if not isinstance(data_val, str) or not data_val:
            return {"ok": False, "error": "Missing data"}
        max_mcp_bytes = 4 * 1024 * 1024
        if encoding == "gzip+base64":
            if len(data_val) > 6_000_000:
                return {"ok": False, "error": "Render cache payload exceeds 4 MiB MCP limit"}
            try:
                raw_bytes = base64.b64decode(data_val, validate=True)
            except (binascii.Error, ValueError) as exc:
                return {"ok": False, "error": f"Invalid base64 data: {exc}"}
            if len(raw_bytes) == 0 or len(raw_bytes) > max_mcp_bytes:
                return {"ok": False, "error": "Render cache payload exceeds 4 MiB MCP limit"}
            is_gzipped = True
        elif encoding == "json":
            raw_bytes = data_val.encode("utf-8")
            if len(raw_bytes) == 0 or len(raw_bytes) > max_mcp_bytes:
                return {"ok": False, "error": "Render cache payload exceeds 4 MiB MCP limit"}
            is_gzipped = False
        else:
            return {"ok": False, "error": f"Unsupported encoding: {encoding}"}
        try:
            saved = save_render_html_cache(
                DEFAULT_DATA_DIR,
                main_tex,
                render_key=render_key,
                ui_rev=ui_rev,
                raw_bytes=raw_bytes,
                is_gzipped=is_gzipped,
            )
            return {"ok": True, "gzBytes": saved["gzBytes"]}
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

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


def _is_loopback_host(host_header: str | None) -> bool:
    if not host_header:
        return False
    raw = host_header.strip()
    if not raw or any(ch.isspace() for ch in raw):
        return False
    try:
        parsed = urlparse(f"http://{raw}")
        _ = parsed.port
    except ValueError:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.path or parsed.query or parsed.fragment:
        return False
    hostname = (parsed.hostname or "").lower()
    return hostname in _LOOPBACK_HOSTS


def _is_allowed_origin(origin_header: str | None) -> bool:
    if origin_header is None:
        return True
    raw = origin_header.strip()
    if not raw or raw.lower() == "null":
        return True
    try:
        parsed = urlparse(raw)
        _ = parsed.port
    except ValueError:
        return False
    scheme = (parsed.scheme or "").lower()
    if scheme in _ALLOWED_CUSTOM_ORIGIN_SCHEMES:
        return True
    if scheme in {"http", "https"}:
        if parsed.username is not None or parsed.password is not None:
            return False
        hostname = (parsed.hostname or "").lower()
        return hostname in _LOOPBACK_HOSTS
    return False


class SidecarHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _has_queued_header(self, name: str) -> bool:
        prefix = f"{name.lower()}:".encode("latin-1")
        for item in getattr(self, "_headers_buffer", ()):
            if item.lower().startswith(prefix):
                return True
        return False

    def end_headers(self) -> None:
        if not self._has_queued_header("X-Content-Type-Options"):
            self.send_header("X-Content-Type-Options", "nosniff")
        if not self._has_queued_header("Referrer-Policy"):
            self.send_header("Referrer-Policy", "no-referrer")
        if getattr(self, "_lr_is_html", False) and not self._has_queued_header("Content-Security-Policy"):
            self.send_header("Content-Security-Policy", _SIDECAR_HTML_CSP)
        self._lr_is_html = False
        super().end_headers()

    def _check_request_security(self) -> bool:
        if not _is_loopback_host(self.headers.get("Host")):
            self._send_json(403, {"ok": False, "error": "Forbidden host"})
            return False
        if not _is_allowed_origin(self.headers.get("Origin")):
            self._send_json(403, {"ok": False, "error": "Forbidden origin"})
            return False
        return True

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        body: bytes,
        cache_control: str = "no-store",
    ) -> None:
        self._lr_is_html = content_type.lower().startswith("text/html")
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
        if not self._check_request_security():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            return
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
            v_tok = (qs.get("v") or [""])[0]
            b_tok = (qs.get("b") or [""])[0]
            try:
                max_width = max(200, min(2000, int(w_raw)))
            except ValueError:
                max_width = 1000
            fig_path = _resolve_figure_path(tex, rel) if (tex and rel) else None
            if fig_path is None:
                self._send_json(404, {"ok": False, "error": "Figure not found"})
                return
            try:
                rendered = _render_figure_bytes(
                    str(fig_path),
                    max_width=max_width,
                    rev_hint=f"{v_tok}|{b_tok}",
                )
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
                return
            if rendered is None:
                self._send_json(415, {"ok": False, "error": "Unsupported figure"})
                return
            cache_hdr = "private, max-age=300" if v_tok else "no-cache"
            self._send_bytes(200, rendered[0], rendered[1], cache_control=cache_hdr)
            return
        if path == "/api/tikz":
            qs = parse_qs(parsed.query)
            tex = (qs.get("tex") or [""])[0]
            h = ((qs.get("hash") or [""])[0]).strip()
            w_raw = (qs.get("w") or ["1200"])[0]
            try:
                max_width = max(400, min(2000, int(w_raw)))
            except ValueError:
                max_width = 1200
            if not re.fullmatch(r"[0-9a-f]{8,32}", h):
                self._send_json(400, {"ok": False, "error": "Invalid TikZ hash"})
                return
            src = _resolve_tikz_source(tex, h)
            if src is None:
                self._send_json(404, {"ok": False, "error": "TikZ block not found"})
                return
            res = render_tikz_block(DEFAULT_DATA_DIR, src[0], src[1], tikz_hash=h, max_width=max_width)
            if not res.get("ok"):
                status = 503 if not res.get("available") else 422
                self._send_json(status, {"ok": False, "available": bool(res.get("available")), "error": str(res.get("error") or "compile failed")})
                return
            self._send_bytes(200, "image/png", res["bytes"], cache_control="private, max-age=86400")
            return
        if path == "/api/render-cache":
            qs = parse_qs(parsed.query)
            tex = ((qs.get("tex") or [""])[0]).strip()
            key = ((qs.get("key") or [""])[0]).strip()
            ui_rev = ((qs.get("uiRev") or [""])[0]).strip()
            if not tex or not key or not ui_rev:
                self._send_json(400, {"ok": False, "error": "Missing tex, key, or uiRev"})
                return
            if _has_path_traversal(tex):
                self._send_json(400, {"ok": False, "error": "Invalid tex parameter"})
                return
            try:
                main_tex = resolve_main_tex(tex)
                if main_tex.suffix.lower() != ".tex" or not main_tex.is_file():
                    self._send_json(404, {"ok": False, "error": "Paper not found"})
                    return
            except Exception as exc:
                self._send_json(404, {"ok": False, "error": str(exc)})
                return
            gz_bytes = get_render_html_gz(
                DEFAULT_DATA_DIR,
                main_tex,
                render_key=key,
                ui_rev=ui_rev,
            )
            if gz_bytes is None:
                self._send_json(404, {"ok": False, "error": "Cache miss"})
                return
            accept_enc = (self.headers.get("Accept-Encoding") or "").lower()
            if "gzip" in accept_enc:
                self._lr_is_html = False
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
                self.send_header("Content-Length", str(len(gz_bytes)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(gz_bytes)
                return
            try:
                plain_bytes = gzip.decompress(gz_bytes)
            except Exception:
                self._send_json(404, {"ok": False, "error": "Cache miss"})
                return
            self._lr_is_html = False
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(plain_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(plain_bytes)
            return
        if path == "/api/pdf":
            qs = parse_qs(parsed.query)
            tex = (qs.get("tex") or [""])[0]
            if not tex:
                self._send_json(400, {"ok": False, "error": "Missing tex parameter"})
                return
            try:
                main_tex = resolve_main_tex(tex)
                pdf_path = main_tex.with_suffix(".pdf").resolve()
                if not pdf_path.is_relative_to(main_tex.parent.resolve()) or not pdf_path.is_file():
                    self._send_json(404, {"ok": False, "error": "Compiled PDF not found"})
                    return
                body = pdf_path.read_bytes()
            except Exception as exc:
                self._send_json(404, {"ok": False, "error": str(exc)})
                return
            self._send_bytes(200, "application/pdf", body, cache_control="no-cache")
            return
        if path.startswith("/pdfjs/"):
            fname = path[len("/pdfjs/") :]
            if fname not in {"pdf.min.mjs", "pdf.worker.min.mjs"}:
                self._send_json(404, {"ok": False, "error": "Asset not found"})
                return
            asset = PDFJS_DIR / fname
            if not asset.is_file():
                self._send_json(404, {"ok": False, "error": "Offline PDF.js not bundled"})
                return
            self._send_bytes(200, "application/javascript; charset=utf-8", asset.read_bytes(), cache_control="private, max-age=86400")
            return
        if path == "/api/events":
            qs = parse_qs(parsed.query)
            tex = (qs.get("tex") or [""])[0]
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            stop_ev = getattr(self.server, "_lr_stop", None)
            tick_fn = getattr(self.server, "_lr_tick_fn", None)
            started = time.monotonic()
            last_sig = ""
            last_ping = started
            try:
                first = True
                while (
                    not (stop_ev is not None and stop_ev.is_set())
                    and (stop_ev is not None or _ACTIVE_HTTP_SERVER is not None or first)
                    and (time.monotonic() - started < 60.0)
                ):
                    tick = (
                        tick_fn(tex)
                        if callable(tick_fn)
                        else _dispatch_tool("app_check_mtime", {"tex_path": tex} if tex else {})
                    )
                    sig = json.dumps(
                        [
                            tick.get("diffRev"),
                            tick.get("mtime"),
                            tick.get("pdfMtimeNs"),
                            tick.get("activeTex"),
                            tick.get("uiRev"),
                            tick.get("serverRev"),
                            tick.get("restarting"),
                        ],
                        ensure_ascii=False,
                    )
                    now_m = time.monotonic()
                    if first or sig != last_sig:
                        last_sig = sig
                        chunk = f"event: tick\ndata: {json.dumps(tick, ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        last_ping = now_m
                    elif now_m - last_ping >= 15.0:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        last_ping = now_m
                    first = False
                    if _RESTART_SCHEDULED:
                        break
                    if stop_ev is None and _ACTIVE_HTTP_SERVER is None:
                        break
                    remaining = 60.0 - (time.monotonic() - started)
                    if remaining <= 0.0:
                        break
                    wait_s = min(1.0, remaining)
                    if stop_ev is not None:
                        if stop_ev.wait(wait_s):
                            break
                    else:
                        time.sleep(wait_s)
                    if _is_client_socket_closed(getattr(self, "connection", None)):
                        break
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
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
        if not self._check_request_security():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/render-cache":
            qs = parse_qs(parsed.query)
            tex = ((qs.get("tex") or [""])[0]).strip()
            key = ((qs.get("key") or [""])[0]).strip()
            ui_rev = ((qs.get("uiRev") or [""])[0]).strip()
            if not tex or not key or not ui_rev:
                self._send_json(400, {"ok": False, "error": "Missing tex, key, or uiRev"})
                return
            if _has_path_traversal(tex):
                self._send_json(400, {"ok": False, "error": "Invalid tex parameter"})
                return
            try:
                main_tex = resolve_main_tex(tex)
                if main_tex.suffix.lower() != ".tex" or not main_tex.is_file():
                    self._send_json(404, {"ok": False, "error": "Paper not found"})
                    return
            except Exception as exc:
                self._send_json(404, {"ok": False, "error": str(exc)})
                return
            ctype = (self.headers.get("Content-Type") or "").strip().lower()
            media_type = ctype.split(";", 1)[0].strip()
            if media_type not in {"application/json", "application/octet-stream"}:
                self._send_json(415, {"ok": False, "error": "Content-Type must be application/json or application/octet-stream"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except (TypeError, ValueError):
                self._send_json(400, {"ok": False, "error": "Invalid Content-Length"})
                return
            if length <= 0:
                self._send_json(400, {"ok": False, "error": "Invalid Content-Length"})
                return
            if length > MAX_HTML_GZ_BYTES:
                self.close_connection = True
                self._send_json(413, {"ok": False, "error": "Payload too large"})
                return
            try:
                raw_body = self.rfile.read(length)
                cenc = (self.headers.get("Content-Encoding") or "").lower()
                is_gzipped = ("gzip" in cenc) or (len(raw_body) >= 2 and raw_body[:2] == b"\x1f\x8b")
                saved = save_render_html_cache(
                    DEFAULT_DATA_DIR,
                    main_tex,
                    render_key=key,
                    ui_rev=ui_rev,
                    raw_bytes=raw_body,
                    is_gzipped=is_gzipped,
                )
                self._send_json(200, {"ok": True, "gzBytes": saved["gzBytes"]})
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return
        if path != "/api/tool":
            self._send_json(404, {"ok": False, "error": "Not found"})
            return
        ctype = (self.headers.get("Content-Type") or "").strip().lower()
        media_type = ctype.split(";", 1)[0].strip()
        if media_type != "application/json":
            self._send_json(415, {"ok": False, "error": "Content-Type must be application/json"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except (TypeError, ValueError):
            self._send_json(400, {"ok": False, "error": "Invalid Content-Length"})
            return
        if length < 0:
            self._send_json(400, {"ok": False, "error": "Invalid Content-Length"})
            return
        if length > _MAX_TOOL_POST_BYTES:
            self.close_connection = True
            self._send_json(413, {"ok": False, "error": "Payload too large"})
            return
        try:
            raw = self.rfile.read(length) if length > 0 else b"{}"
            req = json.loads(raw.decode("utf-8"))
            if not isinstance(req, dict):
                self._send_json(400, {"ok": False, "error": "JSON payload must be an object"})
                return
            name = str(req.get("name") or "")
            args = req.get("arguments") or {}
            if not isinstance(args, dict):
                args = {}
            result = _dispatch_tool(name, args)
            self._send_json(200, result)
            if name == "app_check_mtime":
                _schedule_hot_restart_if_changed()
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(400, {"ok": False, "error": f"Invalid JSON: {exc}"})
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
        stop_ev = getattr(server, "_lr_stop", None)
        if stop_ev is not None:
            stop_ev.set()
        _ACTIVE_HTTP_SERVER = None
        server.server_close()


if __name__ == "__main__":
    main()
