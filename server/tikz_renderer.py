"""Cached local TeX compilation for inline \\begin{tikzpicture} / \\begin{pgfpicture} blocks."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any

try:
    import pymupdf
except ImportError:
    pymupdf = None

_COMPILE_SEM = threading.Semaphore(2)
PYMUPDF_LOCK = threading.Lock()
_HASH_LOCKS_GUARD = threading.Lock()
_HASH_LOCKS: dict[str, threading.Lock] = {}

_SAFE_TIKZ_PKG_RE = re.compile(
    r"^\s*\\usepackage(?:\[[^\]]*\])?\{([^}]+)\}",
)
_ALLOWED_TIKZ_PKGS = {
    "tikz",
    "pgfplots",
    "xcolor",
    "color",
    "amsmath",
    "amssymb",
    "amsfonts",
    "mathtools",
    "bm",
    "mathrsfs",
    "dsfont",
    "bbm",
    "circuitikz",
    "tikz-cd",
}
_PREAMBLE_LINE_RE = re.compile(
    r"^\s*\\(?:definecolor|colorlet|usetikzlibrary|usepgfplotslibrary|pgfplotsset|DeclareMathOperator|newcommand|renewcommand|providecommand)\b"
)
_UNSAFE_CMD_RE = re.compile(
    r"\\(?:write18|@@input|input|include|openin|openout|read|catcode|directlua|ShellEscape|immediate|csname|pgfplotstableread|newwrite|newread)\b"
)
_SKIP_TIKZ_MACRO_NAMES = {
    "qedsymbol",
    "proofname",
    "contentsname",
    "figurename",
    "tablename",
    "bibname",
    "refname",
    "arraystretch",
    "baselinestretch",
    "headrulewidth",
    "footrulewidth",
    "headrule",
    "footrule",
    "sectionmark",
    "chaptermark",
    "theequation",
    "thefigure",
    "thetable",
    "thesection",
    "thechapter",
    "thesubsection",
    "thepage",
    "labelenumi",
    "labelenumii",
    "labelenumiii",
    "labelitemi",
    "labelitemii",
    "topfraction",
    "bottomfraction",
    "textfraction",
    "floatpagefraction",
    "dblfloatpagefraction",
}
_SKIP_TIKZ_SNIPPET_RE = re.compile(
    r"\\(?:section|subsection|chapter|addcontentsline|markright|markboth|needspace|fancy|tcolorbox|solbox|"
    r"arraystretch|baselinestretch|headrule|footrule|theequation|thefigure|thetable|thesection|thechapter|thepage|"
    r"fontsize|selectfont|ctexset|pagestyle|labelenum|labelitem|titleformat|titlespacing|"
    r"qedsymbol|proofname|contentsname|figurename|tablename|bibname|refname|"
    r"topfraction|bottomfraction|textfraction|floatpagefraction|dblfloatpagefraction|"
    r"reflectbox|rotatebox|scalebox|resizebox|loop|repeat|linecnt|newtcolorbox|renewtcolorbox|DeclareTColorBox|"
    r"begin\{(?:tcolorbox|itemize|enumerate|description|table|figure))\b"
)
_CMD_DEF_NAME_RE = re.compile(
    r"^\s*\\(newcommand|renewcommand|providecommand)\*?\s*(?:\{\\([A-Za-z]+)\}|\\([A-Za-z]+))"
)


def _strip_tex_comment(line: str) -> str:
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "%":
            return line[:i]
        i += 1
    return line


def _brace_stats(line: str) -> tuple[int, int]:
    """Return (net_brace_delta, open_brace_count) ignoring % comments and escaped \\{ / \\}."""
    code = _strip_tex_comment(line)
    delta = 0
    opens = 0
    i = 0
    n = len(code)
    while i < n:
        ch = code[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "{":
            delta += 1
            opens += 1
        elif ch == "}":
            delta -= 1
        i += 1
    return delta, opens


def _get_hash_lock(key: str) -> threading.Lock:
    with _HASH_LOCKS_GUARD:
        lk = _HASH_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            if len(_HASH_LOCKS) > 256:
                _HASH_LOCKS.clear()
            _HASH_LOCKS[key] = lk
        return lk


def find_tex_engine(prefer_cjk: bool = False) -> tuple[str | None, str]:
    """Return (executable_path, engine_name) preferring xelatex for CJK documents."""
    order = ("xelatex", "lualatex", "pdflatex") if prefer_cjk else ("pdflatex", "xelatex", "lualatex")
    for name in order:
        exe = shutil.which(name)
        if exe:
            return exe, name
    return None, ""


def extract_tikz_preamble_subset(preamble: str) -> str:
    """Extract safe colors, tikz libraries/styles, and math macros needed to compile a TikZ block."""
    if not preamble:
        return ""
    lines = preamble.splitlines()
    kept: list[str] = []
    seen_pkgs: set[str] = set()
    i = 0
    n = len(lines)
    while i < n:
        raw = lines[i]
        code = _strip_tex_comment(raw)
        stripped = code.strip()
        if not stripped:
            i += 1
            continue
        if _UNSAFE_CMD_RE.search(raw):
            i += 1
            continue

        m_pkg = _SAFE_TIKZ_PKG_RE.match(stripped)
        if m_pkg:
            pkgs = [p.strip() for p in m_pkg.group(1).split(",") if p.strip() in _ALLOWED_TIKZ_PKGS]
            if pkgs:
                # Re-emit only whitelisted packages (without raw arbitrary options except xcolor)
                for p in pkgs:
                    if p in seen_pkgs:
                        continue
                    seen_pkgs.add(p)
                    if p == "xcolor":
                        kept.append("\\usepackage[dvipsnames,svgnames,table]{xcolor}")
                    elif p not in {"tikz", "amsmath", "amssymb", "bm"}:
                        kept.append(f"\\usepackage{{{p}}}")
            i += 1
            continue

        if stripped.startswith("\\tikzset") or stripped.startswith("\\pgfplotsset") or _PREAMBLE_LINE_RE.match(stripped):
            # Capture balanced multi-line definition using comment-aware, escape-aware brace counting
            buf = [raw]
            depth, opens = _brace_stats(raw)
            is_cmd_def = bool(re.match(r"^\\(?:newcommand|renewcommand|providecommand|DeclareMathOperator)\b", stripped))
            j = i
            while j + 1 < n and (j - i) < 40:
                need_more = depth > 0
                if not need_more and depth == 0:
                    nxt_strip = _strip_tex_comment(lines[j + 1]).strip()
                    if opens == 0 and nxt_strip.startswith("{"):
                        need_more = True
                    elif is_cmd_def and opens <= 1 and (nxt_strip.startswith("{") or nxt_strip.startswith("[")):
                        need_more = True
                if not need_more:
                    break
                j += 1
                if _UNSAFE_CMD_RE.search(lines[j]):
                    depth = -999
                    break
                buf.append(lines[j])
                d_ln, o_ln = _brace_stats(lines[j])
                depth += d_ln
                opens += o_ln
            if depth == 0 and opens > 0:
                snippet = "\n".join(buf)
                snippet_code = "\n".join(_strip_tex_comment(x) for x in buf)
                if not _SKIP_TIKZ_SNIPPET_RE.search(snippet_code):
                    m_def = _CMD_DEF_NAME_RE.match(stripped)
                    if stripped.startswith("\\renewcommand"):
                        if m_def:
                            tname = m_def.group(2) or m_def.group(3)
                            if tname and tname not in _SKIP_TIKZ_MACRO_NAMES:
                                kept.append(f"\\ifdefined\\{tname}\n{snippet}\n\\fi")
                    elif m_def:
                        kind_cmd = m_def.group(1)
                        tname = m_def.group(2) or m_def.group(3)
                        if tname and tname not in _SKIP_TIKZ_MACRO_NAMES:
                            if kind_cmd == "newcommand":
                                snippet = re.sub(r"^(\s*)\\newcommand(\*?)", r"\1\\providecommand\2", snippet, count=1)
                            kept.append(snippet)
                    elif not re.match(r"^\\(?:newcommand|renewcommand|providecommand)\b", stripped):
                        kept.append(snippet)
            i = j + 1
            continue
        i += 1

    return "\n".join(kept)


def compute_tikz_hash(preamble_subset: str, tikz_code: str) -> str:
    payload = f"v1\0{preamble_subset.strip()}\0{tikz_code.strip()}"
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def _build_standalone_tex(preamble_subset: str, tikz_code: str, use_xelatex: bool, has_cjk: bool) -> str:
    cjk_setup = ""
    if has_cjk and use_xelatex:
        cjk_setup = (
            "\\usepackage{xeCJK}\n"
            "\\IfFontExistsTF{Microsoft YaHei}{\\setCJKmainfont{Microsoft YaHei}}{"
            "\\IfFontExistsTF{SimSun}{\\setCJKmainfont{SimSun}}{"
            "\\IfFontExistsTF{PingFang SC}{\\setCJKmainfont{PingFang SC}}{"
            "\\IfFontExistsTF{Noto Sans CJK SC}{\\setCJKmainfont{Noto Sans CJK SC}}{}}}}\n"
        )
    elif has_cjk:
        cjk_setup = "\\usepackage{CJKutf8}\n"

    body = tikz_code.strip()
    if has_cjk and not use_xelatex:
        body = f"\\begin{{CJK*}}{{UTF8}}{{gbsn}}\n{body}\n\\end{{CJK*}}"

    return (
        "\\documentclass[tikz,border=6pt]{standalone}\n"
        "\\usepackage{amsmath,amssymb,bm}\n"
        "\\usepackage[dvipsnames,svgnames,table]{xcolor}\n"
        "\\usepackage{tikz}\n"
        "\\usetikzlibrary{arrows.meta,positioning,calc,shapes,shapes.geometric,fit,backgrounds,decorations.pathreplacing}\n"
        f"{cjk_setup}"
        f"{preamble_subset}\n"
        "\\begin{document}\n"
        f"{body}\n"
        "\\end{document}\n"
    )


def render_tikz_block(
    data_dir: Path,
    preamble_subset: str,
    tikz_code: str,
    tikz_hash: str | None = None,
    max_width: int = 1200,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Compile (with on-disk SHA-1 cache) a single tikzpicture block to PNG bytes."""
    if pymupdf is None:
        return {"ok": False, "available": False, "error": "pymupdf not installed"}

    if _UNSAFE_CMD_RE.search(tikz_code):
        return {"ok": False, "available": True, "error": "Unsafe TeX primitive in TikZ block"}

    h = tikz_hash or compute_tikz_hash(preamble_subset, tikz_code)
    cache_dir = data_dir.expanduser().resolve() / "tikz_cache"
    cache_png = cache_dir / f"{h}.png"
    if cache_png.is_file():
        try:
            return {"ok": True, "mime": "image/png", "bytes": cache_png.read_bytes(), "cached": True}
        except OSError:
            pass

    has_cjk = bool(re.search(r"[\u4e00-\u9fff]", tikz_code + preamble_subset))
    engine_exe, engine_name = find_tex_engine(prefer_cjk=has_cjk)
    if not engine_exe:
        return {"ok": False, "available": False, "error": "No local TeX engine (xelatex/pdflatex) found"}

    lock = _get_hash_lock(h)
    with lock:
        if cache_png.is_file():
            try:
                return {"ok": True, "mime": "image/png", "bytes": cache_png.read_bytes(), "cached": True}
            except OSError:
                pass

        tex_src = _build_standalone_tex(
            preamble_subset,
            tikz_code,
            use_xelatex=(engine_name in {"xelatex", "lualatex"}),
            has_cjk=has_cjk,
        )

        with _COMPILE_SEM:
            with tempfile.TemporaryDirectory(prefix="lr-tikz-") as tmp:
                tmp_dir = Path(tmp)
                tex_file = tmp_dir / "diagram.tex"
                pdf_file = tmp_dir / "diagram.pdf"
                tex_file.write_text(tex_src, encoding="utf-8")
                cmd = [
                    engine_exe,
                    "-interaction=nonstopmode",
                    "-halt-on-error",
                    "-no-shell-escape",
                    "-output-directory",
                    str(tmp_dir),
                    str(tex_file),
                ]
                try:
                    proc = subprocess.run(
                        cmd,
                        cwd=tmp_dir,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=timeout,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except subprocess.TimeoutExpired:
                    return {"ok": False, "available": True, "error": f"{engine_name} compilation timed out"}
                except OSError as exc:
                    return {"ok": False, "available": False, "error": str(exc)}

                if proc.returncode != 0 or not pdf_file.is_file():
                    log_tail = ""
                    log_file = tmp_dir / "diagram.log"
                    if log_file.is_file():
                        try:
                            lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
                            err_lines = [ln for ln in lines if ln.startswith("!") or "Error" in ln]
                            log_tail = " | ".join(err_lines[:3]) or "\n".join(lines[-8:])
                        except OSError:
                            pass
                    return {
                        "ok": False,
                        "available": True,
                        "error": f"{engine_name} failed: {log_tail[:240] or 'compile error'}",
                    }

                try:
                    with PYMUPDF_LOCK:
                        doc = pymupdf.open(str(pdf_file))
                        try:
                            if doc.page_count == 0:
                                return {"ok": False, "available": True, "error": "Empty compiled PDF"}
                            page = doc[0]
                            width_pt = max(float(page.rect.width), 1.0)
                            scale = min(3.0, max(1.8, float(max_width) / width_pt))
                            pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
                            png_bytes = pix.tobytes("png")
                        finally:
                            doc.close()
                except Exception as exc:
                    return {"ok": False, "available": True, "error": str(exc)}

                try:
                    cache_dir.mkdir(parents=True, exist_ok=True)
                    tmp_out = cache_png.with_name(
                        f"{cache_png.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
                    )
                    try:
                        tmp_out.write_bytes(png_bytes)
                        for attempt in range(5):
                            try:
                                os.replace(tmp_out, cache_png)
                                break
                            except PermissionError:
                                if attempt == 4:
                                    raise
                                time.sleep(0.025 * (attempt + 1))
                    finally:
                        try:
                            if tmp_out.exists():
                                tmp_out.unlink()
                        except OSError:
                            pass
                except OSError:
                    pass

                return {"ok": True, "mime": "image/png", "bytes": png_bytes, "cached": False}
