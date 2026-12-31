"""Cached local TeX compilation for TikZ diagrams and generalized TeX block snippets."""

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
    "tikzcd",
    "forest",
    "pict2e",
    "chemfig",
    "nicematrix",
    "ebproof",
    "bussproofs",
    "quantikz",
    "xy",
    "esint",
    "stmaryrd",
    "cancel",
    "yhmath",
    "booktabs",
    "array",
    "multirow",
    "tabularx",
    "enumitem",
    "tcolorbox",
    "ulem",
    "amsthm",
    "thmtools",
    "empheq",
    "arydshln",
    "siunitx",
    "colortbl",
    "threeparttable",
    "makecell",
}
_PURE_TIKZ_ENV_RE = re.compile(
    r"^\s*\\begin\{(tikzpicture|pgfpicture|circuitikz)\}.*\\end\{\1\}\s*$",
    re.S,
)
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_THEOREM_DECL_LINE_RE = re.compile(
    r"^\s*\\(theoremstyle|newtheorem\*?|newtheoremstyle|declaretheorem\*?|declaretheoremstyle)\b"
)
_NEWENV_LINE_RE = re.compile(r"^\s*\\(newenvironment|renewenvironment)\*?\s*\{")
_NEWSAVEBOX_LINE_RE = re.compile(r"^\s*\\newsavebox\s*\{\\[A-Za-z]+\}\s*$")
_PREAMBLE_LINE_RE = re.compile(
    r"^\s*\\(?:definecolor|colorlet|usetikzlibrary|usepgfplotslibrary|pgfplotsset|DeclareMathOperator|newcommand|renewcommand|providecommand)\b"
)
_UNSAFE_CMD_RE = re.compile(
    r"(?:"
    r"\\(?:"
    r"write18|write|@@?input|input|include|includeonly|"
    r"InputIfFileExists|IfFileExists|openin|openout|read|readline|"
    r"catcode|directlua|luadirect|latelua|luaexec|ShellEscape|immediate|"
    r"csname|UseName|scantokens|pgfplotstableread|newwrite|newread|"
    r"verbatiminput|lstinputlisting|inputminted|import|subimport|subfile|"
    r"RequirePackage|LoadClass|special|pdfliteral|pdffiledump|pdfmatch|"
    r"pdfmdfivesum|pdffilesize|pdffilemoddate|pdfximage|pdfprimitive|primitive|"
    r"ExplSyntaxOn|makeatletter|XeTeXpicfile|XeTeXpdffile"
    r")(?![A-Za-z])"
    r"|\\(?:file_input|ior_|iow_|sys_)[A-Za-z_:]*"
    r"|\^\^"
    r")"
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
_SKIP_THEOREM_MACRO_NAMES = _SKIP_TIKZ_MACRO_NAMES - {"proofname", "qedsymbol"}
_SKIP_TIKZ_SNIPPET_RE = re.compile(
    r"\\(?:section|subsection|chapter|addcontentsline|markright|markboth|needspace|fancy|tcolorbox|solbox|"
    r"arraystretch|baselinestretch|headrule|footrule|theequation|thefigure|thetable|thesection|thechapter|thepage|"
    r"fontsize|selectfont|ctexset|pagestyle|labelenum|labelitem|titleformat|titlespacing|"
    r"qedsymbol|proofname|contentsname|figurename|tablename|bibname|refname|"
    r"topfraction|bottomfraction|textfraction|floatpagefraction|dblfloatpagefraction|"
    r"reflectbox|rotatebox|scalebox|resizebox|loop|repeat|linecnt|newtcolorbox|renewtcolorbox|DeclareTColorBox|"
    r"begin\{(?:tcolorbox|itemize|enumerate|description|table|figure))\b"
)
_SKIP_THEOREM_SNIPPET_RE = re.compile(
    r"\\(?:section|subsection|chapter|addcontentsline|markright|markboth|needspace|fancy|tcolorbox|solbox|"
    r"arraystretch|baselinestretch|headrule|footrule|theequation|thefigure|thetable|thesection|thechapter|thepage|"
    r"fontsize|selectfont|ctexset|pagestyle|labelenum|labelitem|titleformat|titlespacing|"
    r"contentsname|figurename|tablename|bibname|refname|"
    r"topfraction|bottomfraction|textfraction|floatpagefraction|dblfloatpagefraction|"
    r"reflectbox|rotatebox|scalebox|resizebox|loop|repeat|linecnt|newtcolorbox|renewtcolorbox|DeclareTColorBox|"
    r"begin\{(?:tcolorbox|itemize|enumerate|description|table|figure))\b"
)
_FORBIDDEN_REDEF_ENVS = {
    "document",
    "figure",
    "figure*",
    "table",
    "table*",
    "tabular",
    "tabular*",
    "tabularx",
    "tabulary",
    "equation",
    "equation*",
    "align",
    "align*",
    "gather",
    "gather*",
    "multline",
    "multline*",
    "itemize",
    "enumerate",
    "description",
    "abstract",
    "thebibliography",
    "titlepage",
    "minipage",
    "center",
    "flushleft",
    "flushright",
    "tikzpicture",
    "pgfpicture",
    "circuitikz",
    "tcolorbox",
    "lrbox",
}
_STD_ARTICLE_COUNTERS = {"part", "section", "subsection", "subsubsection", "paragraph", "subparagraph", "equation", "figure", "table"}
_COMMON_THEOREM_FALLBACKS_EN: dict[str, str] = {
    "theorem": "Theorem",
    "lemma": "Lemma",
    "proposition": "Proposition",
    "corollary": "Corollary",
    "definition": "Definition",
    "remark": "Remark",
    "example": "Example",
    "assumption": "Assumption",
    "conjecture": "Conjecture",
    "claim": "Claim",
    "fact": "Fact",
    "exercise": "Exercise",
    "exercises": "Exercises",
    "solution": "Solution",
    "axiom": "Axiom",
    "property": "Property",
    "notation": "Notation",
    "problem": "Problem",
    "note": "Note",
    "case": "Case",
    "errata": "Errata",
}
_COMMON_THEOREM_FALLBACKS_CJK: dict[str, str] = {
    "theorem": "定理",
    "lemma": "引理",
    "proposition": "命题",
    "corollary": "推论",
    "definition": "定义",
    "remark": "注",
    "example": "例",
    "assumption": "假设",
    "conjecture": "猜想",
    "claim": "断言",
    "fact": "事实",
    "exercise": "习题",
    "exercises": "习题",
    "solution": "解",
    "axiom": "公理",
    "property": "性质",
    "notation": "记号",
    "problem": "问题",
    "note": "注记",
    "case": "情形",
    "errata": "勘误注",
}
_UPRIGHT_THEOREM_FALLBACKS = {
    "definition",
    "remark",
    "example",
    "assumption",
    "exercise",
    "exercises",
    "solution",
    "notation",
    "problem",
    "note",
    "case",
    "errata",
}
_CMD_DEF_NAME_RE = re.compile(
    r"^\s*\\(newcommand|renewcommand|providecommand)\*?\s*(?:\{\\([A-Za-z]+)\}|\\([A-Za-z]+))"
)
_DEFINED_ENV_RE = re.compile(
    r"\\(?:newtheorem\*?|newenvironment\*?|renewenvironment\*?)\s*\{([^}]+)\}"
    r"|\\(?:declaretheorem\*?|newtcolorbox\*?|renewtcolorbox\*?|DeclareTColorBox\*?)\s*(?:\[[^\]]*\]\s*)*\{([^}]+)\}"
)
_BEGIN_ENV_SCAN_RE = re.compile(r"\\begin\{([A-Za-z0-9_*-]+)\}")


def _strip_tex_comment(line: str) -> str:
    if "%" not in line:
        return line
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


def _extract_balanced_braces(text: str, open_idx: int) -> tuple[str, int] | None:
    if open_idx < 0 or open_idx >= len(text) or text[open_idx] != "{":
        return None
    depth = 0
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1 : i], i + 1
        i += 1
    return None


def _extract_balanced_brackets(text: str, open_idx: int) -> tuple[str, int] | None:
    if open_idx < 0 or open_idx >= len(text) or text[open_idx] != "[":
        return None
    br_depth = 0
    cu_depth = 0
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "{":
            cu_depth += 1
        elif ch == "}":
            cu_depth = max(0, cu_depth - 1)
        elif cu_depth == 0:
            if ch == "[":
                br_depth += 1
            elif ch == "]":
                br_depth -= 1
                if br_depth == 0:
                    return text[open_idx + 1 : i], i + 1
        i += 1
    return None


def _capture_n_brace_groups(
    lines: list[str],
    start_idx: int,
    target_groups: int,
    *,
    allow_trailing_opt: bool = False,
    max_lines: int = 60,
) -> tuple[str | None, int]:
    """Capture a balanced multi-line TeX declaration containing `target_groups` top-level {...} args."""
    n = len(lines)
    buf: list[str] = []
    brace_depth = 0
    bracket_depth = 0
    completed = 0
    j = start_idx

    while j < n and (j - start_idx) < max_lines:
        raw = lines[j]
        if _UNSAFE_CMD_RE.search(raw):
            return None, j
        buf.append(raw)
        code = _strip_tex_comment(raw)
        k = 0
        ln = len(code)
        while k < ln:
            ch = code[k]
            if ch == "\\":
                k += 2
                continue
            if brace_depth == 0:
                if ch == "[":
                    bracket_depth += 1
                elif ch == "]":
                    bracket_depth = max(0, bracket_depth - 1)
                elif ch == "{":
                    brace_depth += 1
                elif ch == "}":
                    brace_depth = -999
                    break
            else:
                if ch == "{":
                    brace_depth += 1
                elif ch == "}":
                    brace_depth -= 1
                    if brace_depth == 0 and bracket_depth == 0:
                        completed += 1
            k += 1

        if brace_depth < 0:
            return None, j

        if brace_depth > 0 or bracket_depth > 0:
            j += 1
            continue

        if completed < target_groups:
            if j + 1 < n:
                nxt = _strip_tex_comment(lines[j + 1]).strip()
                if nxt.startswith("{") or nxt.startswith("["):
                    j += 1
                    continue
            break

        if allow_trailing_opt and j + 1 < n:
            nxt = _strip_tex_comment(lines[j + 1]).strip()
            if nxt.startswith("["):
                allow_trailing_opt = False
                j += 1
                continue
        break

    if brace_depth == 0 and bracket_depth == 0 and completed >= target_groups:
        snippet = "\n".join(buf)
        if _UNSAFE_CMD_RE.search(snippet):
            return None, j
        return snippet, j
    return None, j


def _sanitize_theorem_decl_for_standalone(
    kind: str,
    snippet: str,
    declared_envs: set[str],
) -> tuple[str | None, str | None]:
    """Sanitize \\newtheorem / \\declaretheorem declarations so standalone (article-based) never fails on missing counters."""
    if kind in {"theoremstyle", "newtheoremstyle", "declaretheoremstyle"}:
        return snippet, None

    clean = "\n".join(_strip_tex_comment(x) for x in snippet.splitlines()).strip()
    if kind.startswith("newtheorem"):
        m = re.match(r"^\\newtheorem(\*)?\s*\{", clean)
        if not m:
            return None, None
        star = "*" if m.group(1) else ""
        e_res = _extract_balanced_braces(clean, m.end() - 1)
        if not e_res:
            return None, None
        env_name, pos = e_res
        env_name = env_name.strip()
        if not env_name or env_name in declared_envs or env_name in _FORBIDDEN_REDEF_ENVS:
            return None, None
        ln = len(clean)
        shared = ""
        while pos < ln and clean[pos].isspace():
            pos += 1
        if pos < ln and clean[pos] == "[":
            s_res = _extract_balanced_brackets(clean, pos)
            if s_res:
                shared, pos = s_res[0].strip(), s_res[1]
                while pos < ln and clean[pos].isspace():
                    pos += 1
        if pos >= ln or clean[pos] != "{":
            return None, None
        t_res = _extract_balanced_braces(clean, pos)
        if not t_res:
            return None, None
        title, pos = t_res
        within = ""
        while pos < ln and clean[pos].isspace():
            pos += 1
        if not shared and pos < ln and clean[pos] == "[":
            w_res = _extract_balanced_brackets(clean, pos)
            if w_res:
                within, pos = w_res[0].strip(), w_res[1]
        keep_shared = shared if (shared and (shared in declared_envs or shared in _STD_ARTICLE_COUNTERS)) else ""
        keep_within = within if (within and within in {"section", "subsection", "subsubsection", "part"}) else ""
        shared_s = f"[{keep_shared}]" if keep_shared else ""
        within_s = f"[{keep_within}]" if keep_within else ""
        return f"\\newtheorem{star}{{{env_name}}}{shared_s}{{{title}}}{within_s}", env_name

    if kind.startswith("declaretheorem"):
        m = re.match(r"^\\declaretheorem(\*)?\s*", clean)
        if not m:
            return None, None
        star = "*" if m.group(1) else ""
        pos = m.end()
        ln = len(clean)
        opts = ""
        if pos < ln and clean[pos] == "[":
            o_res = _extract_balanced_brackets(clean, pos)
            if o_res:
                opts, pos = o_res
                while pos < ln and clean[pos].isspace():
                    pos += 1
        if pos >= ln or clean[pos] != "{":
            return None, None
        e_res = _extract_balanced_braces(clean, pos)
        if not e_res:
            return None, None
        env_name = e_res[0].strip()
        if not env_name or env_name in declared_envs or env_name in _FORBIDDEN_REDEF_ENVS:
            return None, None
        if opts:
            # Remove chapter-parent counter bindings unsupported in standalone
            opts_clean = re.sub(
                r"(?:^|,)\s*(?:parent|within|numberwithin)\s*=\s*chapter\b",
                "",
                opts,
            )
            opts_clean = re.sub(r"^\s*,\s*|\s*,\s*$", "", opts_clean).strip()
            opts_s = f"[{opts_clean}]" if opts_clean else ""
        else:
            opts_s = ""
        return f"\\declaretheorem{star}{opts_s}{{{env_name}}}", env_name

    return None, None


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


def extract_tikz_preamble_subset(preamble: str, *, include_theorems: bool = False) -> str:
    """Extract safe colors, packages, tikz styles, math macros, and (optionally) theorem/env definitions."""
    if not preamble:
        return ""
    lines = preamble.splitlines()
    kept: list[str] = []
    seen_pkgs: set[str] = set()
    declared_envs: set[str] = set()
    skip_snippet_re = _SKIP_THEOREM_SNIPPET_RE if include_theorems else _SKIP_TIKZ_SNIPPET_RE
    skip_macro_names = _SKIP_THEOREM_MACRO_NAMES if include_theorems else _SKIP_TIKZ_MACRO_NAMES

    def ensure_pkg(pkg: str, line: str | None = None) -> None:
        if pkg not in seen_pkgs:
            seen_pkgs.add(pkg)
            kept.append(line or f"\\usepackage{{{pkg}}}")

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
                # Re-emit only whitelisted packages (without raw arbitrary options except xcolor/xy/ulem)
                for p in pkgs:
                    norm_p = "tikz-cd" if p == "tikzcd" else p
                    if norm_p in seen_pkgs:
                        continue
                    seen_pkgs.add(norm_p)
                    if norm_p == "xcolor":
                        kept.append("\\usepackage[dvipsnames,svgnames,table]{xcolor}")
                    elif norm_p == "xy":
                        kept.append("\\usepackage[all]{xy}")
                    elif norm_p == "ulem":
                        kept.append("\\usepackage[normalem]{ulem}")
                    elif norm_p not in {"tikz", "amsmath", "amssymb", "bm"}:
                        kept.append(f"\\usepackage{{{norm_p}}}")
            i += 1
            continue

        if include_theorems and _NEWSAVEBOX_LINE_RE.match(stripped):
            kept.append(raw)
            i += 1
            continue

        if include_theorems:
            m_thm = _THEOREM_DECL_LINE_RE.match(stripped)
            if m_thm:
                kind = m_thm.group(1)
                if kind == "newtheoremstyle":
                    target_g = 9
                elif kind.startswith("newtheorem"):
                    target_g = 2
                else:
                    target_g = 1
                snippet, end_j = _capture_n_brace_groups(
                    lines,
                    i,
                    target_g,
                    allow_trailing_opt=kind.startswith("newtheorem") and kind != "newtheoremstyle",
                    max_lines=40,
                )
                if snippet is not None:
                    snippet_code = "\n".join(_strip_tex_comment(x) for x in snippet.splitlines())
                    if not skip_snippet_re.search(snippet_code):
                        sanitized, env_name = _sanitize_theorem_decl_for_standalone(kind, snippet, declared_envs)
                        if sanitized is not None:
                            ensure_pkg("amsthm")
                            if kind.startswith("declaretheorem"):
                                ensure_pkg("thmtools")
                            if env_name:
                                declared_envs.add(env_name)
                            kept.append(sanitized)
                i = end_j + 1
                continue

            m_ne = _NEWENV_LINE_RE.match(stripped)
            if m_ne:
                snippet, end_j = _capture_n_brace_groups(lines, i, 3, max_lines=60)
                if snippet is not None:
                    snippet_code = "\n".join(_strip_tex_comment(x) for x in snippet.splitlines())
                    if not skip_snippet_re.search(snippet_code):
                        m_name = _NEWENV_LINE_RE.match(snippet_code)
                        e_res = _extract_balanced_braces(snippet_code, m_name.end() - 1) if m_name else None
                        env_name = e_res[0].strip() if e_res else ""
                        if env_name and env_name not in _FORBIDDEN_REDEF_ENVS and env_name not in declared_envs:
                            if env_name == "proof":
                                ensure_pkg("amsthm")
                                snippet = re.sub(
                                    r"^(\s*)\\newenvironment(\*?)",
                                    r"\1\\renewenvironment\2",
                                    snippet,
                                    count=1,
                                )
                            declared_envs.add(env_name)
                            kept.append(snippet)
                i = end_j + 1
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
                if not _UNSAFE_CMD_RE.search(snippet):
                    snippet_code = "\n".join(_strip_tex_comment(x) for x in buf)
                    if not skip_snippet_re.search(snippet_code):
                        m_def = _CMD_DEF_NAME_RE.match(stripped)
                        if stripped.startswith("\\renewcommand"):
                            if m_def:
                                tname = m_def.group(2) or m_def.group(3)
                                if tname and tname not in skip_macro_names:
                                    if tname in {"proofname", "qedsymbol"}:
                                        ensure_pkg("amsthm")
                                    kept.append(f"\\ifdefined\\{tname}\n{snippet}\n\\fi")
                        elif m_def:
                            kind_cmd = m_def.group(1)
                            tname = m_def.group(2) or m_def.group(3)
                            if tname and tname not in skip_macro_names:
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
    payload = f"v2\0{preamble_subset.strip()}\0{tikz_code.strip()}"
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def _build_fallback_theorem_decls(tex_code: str, preamble_subset: str, has_cjk: bool) -> str:
    """Auto-inject clean fallback amsthm definitions for theorem/callout envs used in tex_code but missing from preamble."""
    if "\\begin{" not in tex_code:
        return ""
    clean_pre = "\n".join(_strip_tex_comment(x) for x in preamble_subset.splitlines())
    defined: set[str] = set()
    for m in _DEFINED_ENV_RE.finditer(clean_pre):
        nm = (m.group(1) or m.group(2) or "").strip()
        if nm:
            defined.add(nm)

    clean_code = "\n".join(_strip_tex_comment(x) for x in tex_code.splitlines())
    decls: list[str] = []
    seen_missing: set[str] = set()
    for m in _BEGIN_ENV_SCAN_RE.finditer(clean_code):
        env = m.group(1).strip()
        if not env or env == "proof" or env in defined or env in seen_missing:
            continue
        base = env.rstrip("*")
        if base not in _COMMON_THEOREM_FALLBACKS_EN:
            continue
        seen_missing.add(env)
        if env == "solution":
            sol_lbl = "解" if has_cjk else "Solution"
            decls.append(f"\\newenvironment{{solution}}[1][{sol_lbl}]{{\\begin{{proof}}[#1]}}{{\\end{{proof}}}}")
            continue
        title = _COMMON_THEOREM_FALLBACKS_CJK[base] if has_cjk else _COMMON_THEOREM_FALLBACKS_EN[base]
        style = "definition" if base in _UPRIGHT_THEOREM_FALLBACKS else "plain"
        star = "*" if env.endswith("*") else ""
        decls.append(f"\\theoremstyle{{{style}}}\n\\newtheorem{star}{{{env}}}{{{title}}}")
    return "\n".join(decls)


def _auto_packages_for_code(code: str, preamble_subset: str) -> str:
    """Auto-inject safe standard packages required by environments/macros present in code or preamble_subset."""
    existing = set(re.findall(r"\\usepackage(?:\[[^\]]*\])?\{([^}]+)\}", preamble_subset))
    loaded: set[str] = {"tikz", "amsmath", "amssymb", "bm", "xcolor"}
    for grp in existing:
        for p in grp.split(","):
            loaded.add(p.strip())

    both = f"{code}\n{preamble_subset}"
    additions: list[str] = []

    def need(pkg: str, line: str | None = None) -> None:
        if pkg not in loaded:
            loaded.add(pkg)
            additions.append(line or f"\\usepackage{{{pkg}}}")

    if "\\begin{tikzcd}" in code:
        need("tikz-cd")
    if "\\begin{forest}" in code:
        need("forest")
    if "\\begin{circuitikz}" in code:
        need("circuitikz")
    if "\\begin{quantikz}" in code:
        need("quantikz")
    if "\\begin{chemfig}" in code or "\\chemfig" in code or "\\begin{schemestart}" in code or "\\schemestart" in code:
        need("chemfig")
    if "\\begin{prooftree}" in code:
        if "\\AxiomC" in code or "\\UnaryInfC" in code or "\\BinaryInfC" in code:
            need("bussproofs")
        else:
            need("ebproof")
    if "\\begin{bprooftree}" in code:
        need("bussproofs")
    if re.search(r"\\begin\{(?:p|b|B|v|V)?Nice(?:Matrix|Tabular|Array)\}", code):
        need("nicematrix")
    if "\\xymatrix" in code or "\\begin{xy}" in code:
        need("xy", "\\usepackage[all]{xy}")
    if re.search(r"\\(?:begin\{proof\}|newtheorem\*?|newtheoremstyle|theoremstyle|proofname|qedsymbol)(?![A-Za-z])", both):
        need("amsthm")
    if re.search(r"\\(?:declaretheorem\*?|declaretheoremstyle)(?![A-Za-z])", both):
        need("thmtools")
    if "\\begin{empheq}" in code or "\\begin{empheq*}" in code:
        need("empheq")
    if "\\begin{tcolorbox}" in code:
        need("tcolorbox")
    if "\\begin{tabularx}" in code:
        need("tabularx")
    if "\\toprule" in code or "\\midrule" in code or "\\bottomrule" in code:
        need("booktabs")
    if "\\multirow" in code:
        need("multirow")
    if "\\hdashline" in code or "\\cdashline" in code:
        need("arydshln")
    if "\\cancel" in code or "\\bcancel" in code or "\\xcancel" in code or "\\cancelto" in code:
        need("cancel")
    if re.search(r"\\(?:fint|varointclockwise|ointctrclockwise|sqint|landupint|landdownint)\b", both):
        need("esint")
    if re.search(r"\\(?:sout|uline|uuline|uwave|xout)\b", both):
        need("ulem", "\\usepackage[normalem]{ulem}")
    if re.search(r"\\(?:SI|qty|num|unit|si|ang)\b", both):
        need("siunitx")
    if re.search(r"\\(?:prescript|smashoperator|underbracket|overbracket|dcases|rcases|drcases|psmallmatrix|bsmallmatrix|multlined)\b", both):
        need("mathtools")
    if "\\begin{enumerate}[" in code or "\\begin{itemize}[" in code:
        need("enumitem")
    return "\n".join(additions)


def _build_standalone_tex(
    preamble_subset: str,
    tex_code: str,
    use_xelatex: bool,
    has_cjk: bool,
    *,
    force_varwidth: bool = False,
) -> str:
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

    body = tex_code.strip()
    is_pure_tikz = (not force_varwidth) and bool(_PURE_TIKZ_ENV_RE.match(body))
    doc_opts = "tikz,border=6pt" if is_pure_tikz else "border=6pt,varwidth=16cm"
    fallback_decls = _build_fallback_theorem_decls(body, preamble_subset, has_cjk)
    combined_preamble = f"{preamble_subset}\n{fallback_decls}".strip() if fallback_decls else preamble_subset
    auto_pkgs = _auto_packages_for_code(body, combined_preamble)

    if has_cjk and not use_xelatex:
        body = f"\\begin{{CJK*}}{{UTF8}}{{gbsn}}\n{body}\n\\end{{CJK*}}"

    return (
        f"\\documentclass[{doc_opts}]{{standalone}}\n"
        "\\usepackage{amsmath,amssymb,bm}\n"
        "\\usepackage[dvipsnames,svgnames,table]{xcolor}\n"
        "\\usepackage{tikz}\n"
        "\\usetikzlibrary{arrows.meta,positioning,calc,shapes,shapes.geometric,fit,backgrounds,decorations.pathreplacing}\n"
        f"{auto_pkgs + chr(10) if auto_pkgs else ''}"
        f"{cjk_setup}"
        f"{combined_preamble}\n"
        "\\begin{document}\n"
        f"{body}\n"
        "\\end{document}\n"
    )


def _compile_standalone_to_png(
    data_dir: Path,
    cache_key: str,
    preamble_subset: str,
    tex_code: str,
    *,
    prefer_cjk: bool = False,
    force_varwidth: bool = False,
    max_width: int = 1200,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Shared safe local TeX -> PDF -> PyMuPDF PNG pipeline with SHA-1 disk cache."""
    if pymupdf is None:
        return {"ok": False, "available": False, "error": "pymupdf not installed"}

    if _UNSAFE_CMD_RE.search(tex_code):
        return {"ok": False, "available": True, "error": "Unsafe TeX primitive in block"}
    if preamble_subset and _UNSAFE_CMD_RE.search(preamble_subset):
        return {"ok": False, "available": True, "error": "Unsafe TeX primitive in preamble"}

    cache_dir = data_dir.expanduser().resolve() / "tikz_cache"
    cache_png = cache_dir / f"{cache_key}.png"
    if cache_png.is_file():
        try:
            return {"ok": True, "mime": "image/png", "bytes": cache_png.read_bytes(), "cached": True, "hash": cache_key}
        except OSError:
            pass

    has_cjk = bool(prefer_cjk or _CJK_CHAR_RE.search(tex_code) or _CJK_CHAR_RE.search(preamble_subset))
    engine_exe, engine_name = find_tex_engine(prefer_cjk=has_cjk)
    if not engine_exe:
        return {"ok": False, "available": False, "error": "No local TeX engine (xelatex/pdflatex) found"}

    lock = _get_hash_lock(cache_key)
    with lock:
        if cache_png.is_file():
            try:
                return {"ok": True, "mime": "image/png", "bytes": cache_png.read_bytes(), "cached": True, "hash": cache_key}
            except OSError:
                pass

        tex_src = _build_standalone_tex(
            preamble_subset,
            tex_code,
            use_xelatex=(engine_name in {"xelatex", "lualatex"}),
            has_cjk=has_cjk,
            force_varwidth=force_varwidth,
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
                    ".",
                    "diagram.tex",
                ]
                tex_env = os.environ.copy()
                tex_env["openin_any"] = "p"
                tex_env["openout_any"] = "p"
                tex_env["shell_escape"] = "f"
                try:
                    proc = subprocess.run(
                        cmd,
                        cwd=tmp_dir,
                        env=tex_env,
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

                return {"ok": True, "mime": "image/png", "bytes": png_bytes, "cached": False, "hash": cache_key}


def render_tikz_block(
    data_dir: Path,
    preamble_subset: str,
    tikz_code: str,
    tikz_hash: str | None = None,
    max_width: int = 1200,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Compile (with on-disk SHA-1 cache) a single TikZ / diagram block to PNG bytes."""
    h = tikz_hash or compute_tikz_hash(preamble_subset, tikz_code)
    return _compile_standalone_to_png(
        data_dir=data_dir,
        cache_key=h,
        preamble_subset=preamble_subset,
        tex_code=tikz_code,
        prefer_cjk=False,
        force_varwidth=False,
        max_width=max_width,
        timeout=timeout,
    )


def render_tex_snippet(
    data_dir: Path,
    preamble: str,
    raw_tex: str,
    *,
    prefer_cjk: bool = False,
    max_width: int = 1200,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Compile an arbitrary safe LaTeX block snippet via local TeX engine with SHA-1 PNG caching."""
    code = (raw_tex or "").strip()
    if not code:
        return {"ok": False, "available": True, "error": "Empty TeX snippet"}
    if _UNSAFE_CMD_RE.search(code):
        return {"ok": False, "available": True, "error": "Unsafe TeX primitive in snippet"}
    preamble_subset = extract_tikz_preamble_subset(preamble, include_theorems=True)
    payload = f"snip_v2\0{int(bool(prefer_cjk))}\0{preamble_subset.strip()}\0{code}"
    h = "snip_" + hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]
    return _compile_standalone_to_png(
        data_dir=data_dir,
        cache_key=h,
        preamble_subset=preamble_subset,
        tex_code=code,
        prefer_cjk=prefer_cjk,
        force_varwidth=not bool(_PURE_TIKZ_ENV_RE.match(code)),
        max_width=max_width,
        timeout=timeout,
    )
