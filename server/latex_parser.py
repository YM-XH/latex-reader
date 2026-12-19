"""Fast structured LaTeX parser with BibTeX resolution, source line mapping, and KaTeX macros."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class SourceLine:
    file: str
    line: int
    text: str


_DOCCLASS_RE = re.compile(r"\\documentclass\b")
_BEGIN_DOC_RE = re.compile(r"\\begin\{document\}")
_END_DOC_RE = re.compile(r"\\end\{document\}")
_INPUT_RE = re.compile(r"^\s*\\(?:input|include)\{([^}]+)\}\s*(?:%.*)?$")
_HEADING_RE = re.compile(
    r"^\s*\\(chapter|section|subsection|subsubsection|paragraph)(\*)?(?:\[[^\]]*\])?\{"
)
_BEGIN_ENV_RE = re.compile(r"^\s*\\begin\{([A-Za-z0-9_*]+)\}(.*)$")
_LABEL_RE = re.compile(r"\\label\{([^}]+)\}")
_INCLUDEGRAPHICS_RE = re.compile(r"\\(?:includegraphics|includesvg)\*?(?:\[[^\]]*\])?\{([^}]+)\}")
_MATH_OP_RE = re.compile(r"\\DeclareMathOperator(\*)?\{\\([A-Za-z]+)\}\{")
_NEWCMD_RE = re.compile(
    r"\\(?:newcommand|renewcommand|providecommand)(\*)?(?:\{\\([A-Za-z]+)\}|\\([A-Za-z]+))(?:\[(\d+)\])?(?:\[[^\]]*\])?\{"
)
_CITE_KEYS_RE = re.compile(
    r"\\(?:citeauthor|citeyear|cite|citep|citet|autocite|parencite|textcite)\*?(?:\[[^\]]*\])*\{([^}]+)\}"
)

_SKIP_DIRECTIVES = {
    "maketitle",
    "tableofcontents",
    "listoffigures",
    "listoftables",
    "clearpage",
    "cleardoublepage",
    "newpage",
    "pagebreak",
    "frontmatter",
    "mainmatter",
    "backmatter",
    "appendix",
    "centering",
    "raggedright",
    "raggedleft",
    "noindent",
    "sloppy",
    "fussy",
    "printbibliography",
    "bibliography",
    "bibliographystyle",
    "pagestyle",
    "thispagestyle",
    "vspace",
    "hspace",
    "smallskip",
    "medskip",
    "bigskip",
    "allowdisplaybreaks",
    "FloatBarrier",
    "floatplacement",
    "setlength",
    "setcounter",
    "addtocontents",
    "phantomsection",
    "markboth",
    "linespread",
    "newgeometry",
    "restoregeometry",
    "pagenumbering",
    "null",
    "begingroup",
    "endgroup",
    "ctexset",
    "makeatletter",
    "makeatother",
    "hypersetup",
    "geometry",
    "fancyhf",
    "fancyhead",
    "fancyfoot",
    "lhead",
    "rhead",
    "chead",
    "lfoot",
    "rfoot",
    "cfoot",
    "graphicspath",
    "svgpath",
    "DeclareGraphicsExtensions",
    "includeonly",
    "newtheorem",
    "newtheoremstyle",
    "theoremstyle",
    "declaretheorem",
    "numberwithin",
    "counterwithin",
    "counterwithout",
    "crefname",
    "Crefname",
    "labelformat",
    "captionsetup",
    "subcaptionsetup",
    "lstset",
    "tcbset",
    "tikzset",
    "pgfplotsset",
    "newcommand",
    "renewcommand",
    "providecommand",
    "DeclareMathOperator",
    "DeclarePairedDelimiter",
    "AtBeginDocument",
    "AtEndDocument",
}

_SKIP_MACRO_NAMES = {
    "chaptermark",
    "sectionmark",
    "headrulewidth",
    "theequation",
    "thefigure",
    "thetable",
    "thechapter",
    "thesection",
    "proofname",
    "contentsname",
    "figurename",
    "tablename",
    "bibname",
    "refname",
    "ynhei",
    "ynli",
    "ynsong",
    "ynxin",
    "ynarial",
}

_NON_MATH_BODY_RE = re.compile(
    r"\\(?:fontsize|selectfont|setCJK|setmainfont|setsansfont|setmonofont|fancy|markboth|ctexset|renewcommand|newcommand|hspace|vspace|rule|makebox|parbox|ifdefined)"
)

_MATH_ENVS = {
    "equation",
    "equation*",
    "align",
    "align*",
    "gather",
    "gather*",
    "multline",
    "multline*",
    "flalign",
    "flalign*",
    "alignat",
    "alignat*",
    "eqnarray",
    "eqnarray*",
}

_THEOREM_ENVS = {
    "theorem": "定理",
    "lemma": "引理",
    "proposition": "命题",
    "corollary": "推论",
    "definition": "定义",
    "assumption": "假设",
    "remark": "注",
    "example": "例",
    "claim": "断言",
    "fact": "事实",
    "conjecture": "猜想",
    "observation": "观察",
    "property": "性质",
    "problem": "问题",
    "proof": "证明",
}

_FIGURE_ENVS = {"figure", "figure*", "wrapfigure", "sidewaysfigure", "SCfigure"}
_TABLE_ENVS = {"table", "table*", "wraptable", "sidewaystable", "SCtable", "longtable"}
_LIST_ENVS = {"itemize", "enumerate", "description"}
_VERBATIM_ENVS = {"verbatim", "verbatim*", "lstlisting", "minted"}
_MULTIROW_MATH_ENVS = {"align", "gather", "flalign", "alignat", "eqnarray"}
_DEFAULT_GRAPHICS_EXTS = (".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg")
_GRAPHICS_INFO_CACHE: dict[tuple[str, float], tuple[list[str], list[str], set[str], list[str]]] = {}
_SKIP_BRACE_BLOCK_RE = re.compile(
    r"^\{?\s*\\(?:ctexset|hypersetup|geometry|fancyhf|graphicspath|svgpath|DeclareGraphicsExtensions|captionsetup|subcaptionsetup|lstset|tcbset|tikzset|pgfplotsset|crefname|Crefname)\b"
)

_PREFERRED_MAINS = ("main.tex", "paper.tex", "manuscript.tex")


def resolve_main_tex(target: str | Path) -> Path:
    path = Path(target).expanduser().resolve()
    if path.is_file():
        return path
    if not path.is_dir():
        raise FileNotFoundError(f"LaTeX path not found: {path}")

    tex_files = sorted(path.glob("*.tex"))
    with_doc = []
    for p in tex_files:
        try:
            head = p.read_text(encoding="utf-8", errors="replace")[:8192]
        except OSError:
            continue
        if _DOCCLASS_RE.search(head):
            with_doc.append(p)
    candidates = with_doc or tex_files
    if not candidates:
        raise FileNotFoundError(f"No .tex files found in directory: {path}")
    by_name = {p.name.lower(): p for p in candidates}
    for name in _PREFERRED_MAINS:
        if name in by_name:
            return by_name[name]
    return candidates[0]


def strip_tex_comment(line: str) -> str:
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


def extract_balanced(text: str, open_brace_idx: int) -> tuple[str, int] | None:
    if open_brace_idx < 0 or open_brace_idx >= len(text) or text[open_brace_idx] != "{":
        return None
    depth = 0
    i = open_brace_idx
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
                return text[open_brace_idx + 1 : i], i + 1
        i += 1
    return None


def _extract_balanced_bracket(text: str, open_idx: int) -> tuple[str, int] | None:
    if open_idx < 0 or open_idx >= len(text) or text[open_idx] != "[":
        return None
    depth_br = 0
    depth_cu = 0
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "{":
            depth_cu += 1
        elif ch == "}":
            depth_cu = max(0, depth_cu - 1)
        elif depth_cu == 0:
            if ch == "[":
                depth_br += 1
            elif ch == "]":
                depth_br -= 1
                if depth_br == 0:
                    return text[open_idx + 1 : i], i + 1
        i += 1
    return None


def _normalize_graphics_arg(raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    s = s.replace("{", "").replace("}", "").replace('"', "").strip()
    s = s.replace("\\", "/")
    return s


def _extract_includegraphics(text: str) -> list[str]:
    """Extract normalized image paths from \\includegraphics / \\includesvg with nested [...] and {...}."""
    out: list[str] = []
    pos = 0
    n = len(text)
    cmd_re = re.compile(r"\\(?:includegraphics|includesvg)\*?")
    while pos < n:
        m = cmd_re.search(text, pos)
        if not m:
            break
        i = m.end()
        while i < n and text[i].isspace():
            i += 1
        while i < n and text[i] == "[":
            bres = _extract_balanced_bracket(text, i)
            if not bres:
                break
            _, i = bres
            while i < n and text[i].isspace():
                i += 1
        if i < n and text[i] == "{":
            cres = extract_balanced(text, i)
            if cres:
                path_val, i = cres
                norm = _normalize_graphics_arg(path_val)
                if norm:
                    out.append(norm)
        pos = max(i, m.end())
    return out


def _is_standalone_graphics_line(stripped: str) -> bool:
    if not stripped or ("\\includegraphics" not in stripped and "\\includesvg" not in stripped):
        return False
    # Strip known wrappers/spacing and all \includegraphics/\includesvg invocations
    cleaned = stripped
    for wrapper in ("centerline", "fbox", "framebox", "makebox", "scalebox", "resizebox"):
        cleaned = _replace_cmd_balanced(cleaned, wrapper, lambda inner: inner)
    pos = 0
    n = len(cleaned)
    cmd_re = re.compile(r"\\(?:includegraphics|includesvg)\*?")
    pieces: list[str] = []
    found = False
    while pos < n:
        m = cmd_re.search(cleaned, pos)
        if not m:
            pieces.append(cleaned[pos:])
            break
        pieces.append(cleaned[pos : m.start()])
        i = m.end()
        while i < n and cleaned[i].isspace():
            i += 1
        while i < n and cleaned[i] == "[":
            bres = _extract_balanced_bracket(cleaned, i)
            if not bres:
                break
            _, i = bres
            while i < n and cleaned[i].isspace():
                i += 1
        if i < n and cleaned[i] == "{":
            cres = extract_balanced(cleaned, i)
            if cres:
                found = True
                _, i = cres
        pos = max(i, m.end())
    if not found:
        return False
    rem = "".join(pieces)
    rem = re.sub(
        r"\\(?:noindent|centering|hfill|quad|qquad|hspace\*?\{[^}]*\}|vspace\*?\{[^}]*\}|par|newline|linebreak(?:\[[^\]]*\])?)\b",
        "",
        rem,
    )
    rem = re.sub(r"\\\\(?:\[[^\]]*\])?", "", rem)
    rem = re.sub(r"[\s~{}]+", "", rem)
    return not rem


def extract_graphics_paths(preamble: str, body_text: str = "") -> list[str]:
    """Extract search directories declared via \\graphicspath{{a/}{b/}} or \\svgpath{{...}}."""
    combined = "\n".join(strip_tex_comment(ln) for ln in (preamble + "\n" + body_text).splitlines())
    blocks: list[list[str]] = []
    pos = 0
    cmd_re = re.compile(r"\\(?:graphicspath|svgpath)\s*\{")
    while pos < len(combined):
        m = cmd_re.search(combined, pos)
        if not m:
            break
        outer = extract_balanced(combined, m.end() - 1)
        if not outer:
            pos = m.end()
            continue
        inner, pos = outer
        cur_dirs: list[str] = []
        j = 0
        while j < len(inner):
            brace = inner.find("{", j)
            if brace == -1:
                break
            sub = extract_balanced(inner, brace)
            if not sub:
                break
            d_raw, j = sub
            d_norm = _normalize_graphics_arg(d_raw)
            if d_norm:
                cur_dirs.append(d_norm)
        if cur_dirs:
            blocks.append(cur_dirs)

    # Latest \graphicspath overrides earlier ones in graphicx, keep earlier as fallback
    ordered: list[str] = []
    seen: set[str] = set()
    for grp in reversed(blocks):
        for d in grp:
            key = d.rstrip("/").lower()
            if key not in seen:
                seen.add(key)
                ordered.append(d)
    return ordered


def extract_graphics_extensions(preamble: str, body_text: str = "") -> list[str]:
    combined = "\n".join(strip_tex_comment(ln) for ln in (preamble + "\n" + body_text).splitlines())
    exts: list[str] = []
    for m in re.finditer(r"\\DeclareGraphicsExtensions\s*\{", combined):
        res = extract_balanced(combined, m.end() - 1)
        if not res:
            continue
        for part in res[0].split(","):
            e = part.strip().lower()
            if e and not e.startswith("."):
                e = "." + e
            if e and e not in exts:
                exts.append(e)
    return exts


def _expand_preamble_text(
    paper_dir: Path,
    raw_preamble: str,
    depth: int = 0,
    seen: set[Path] | None = None,
) -> str:
    if depth > 6 or not raw_preamble:
        return raw_preamble
    if seen is None:
        seen = set()
    out_lines: list[str] = []
    for ln in raw_preamble.splitlines():
        m_in = _INPUT_RE.match(ln)
        if m_in:
            inc = m_in.group(1).strip()
            if not inc.replace("\\", "/").startswith("//"):
                cand = (paper_dir / inc)
                if not cand.suffix:
                    cand = cand.with_suffix(".tex")
                try:
                    resolved = cand.resolve()
                except OSError:
                    resolved = None
                if (
                    resolved is not None
                    and resolved.is_file()
                    and resolved not in seen
                    and not str(resolved).startswith("\\\\")
                ):
                    try:
                        sub_text = resolved.read_text(encoding="utf-8", errors="replace")
                        nxt_seen = set(seen)
                        nxt_seen.add(resolved)
                        out_lines.append(_expand_preamble_text(paper_dir, sub_text, depth + 1, nxt_seen))
                        continue
                    except OSError:
                        pass
        out_lines.append(ln)
    return "\n".join(out_lines)


def collect_paper_graphics_info(main_path: str | Path) -> tuple[list[str], list[str], set[str], list[str]]:
    """Return cached (graphics_paths, graphics_exts, declared_images, subfile_dirs) for a paper."""
    resolved_main = resolve_main_tex(main_path)
    paper_dir = resolved_main.parent.resolve()
    rels = collect_paper_tex_files(resolved_main)
    max_mtime = 0.0
    for rel in rels:
        p = (paper_dir / rel).resolve()
        if p.is_file():
            try:
                mt = p.stat().st_mtime
                if mt > max_mtime:
                    max_mtime = mt
            except OSError:
                pass
    cache_key = (str(resolved_main), max_mtime)
    cached = _GRAPHICS_INFO_CACHE.get(cache_key)
    if cached is not None:
        return cached

    raw_main = resolved_main.read_text(encoding="utf-8", errors="replace")
    m_doc = _BEGIN_DOC_RE.search(raw_main)
    preamble = _expand_preamble_text(paper_dir, raw_main[: m_doc.start()] if m_doc else "")
    body_parts: list[str] = []
    sub_dirs: list[str] = []
    seen_dirs: set[str] = set()
    for rel in rels:
        p = (paper_dir / rel).resolve()
        if not p.is_file():
            continue
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        body_parts.append(txt)
        rel_parent = Path(rel).parent.as_posix()
        if rel_parent and rel_parent != "." and rel_parent not in seen_dirs:
            seen_dirs.add(rel_parent)
            sub_dirs.append(rel_parent)

    body_joined = "\n".join(body_parts)
    gpaths = extract_graphics_paths(preamble, body_joined)
    gexts = extract_graphics_extensions(preamble, body_joined)
    clean_body = "\n".join(strip_tex_comment(ln) for ln in body_joined.splitlines())
    declared = set(_extract_includegraphics(clean_body))

    result = (gpaths, gexts, declared, sub_dirs)
    if len(_GRAPHICS_INFO_CACHE) >= 16:
        _GRAPHICS_INFO_CACHE.pop(next(iter(_GRAPHICS_INFO_CACHE)))
    _GRAPHICS_INFO_CACHE[cache_key] = result
    return result


def _clean_aux_value(val: str) -> str:
    s = val.strip()
    if not s:
        return ""
    s = re.sub(r"\\(?:relax|protect|ignorespaces)\b\s*", "", s)
    for cmd in ("mbox", "hbox", "textup", "textnormal", "textbf", "textrm", "textsc", "textsf", "text"):
        s = _replace_cmd_balanced(s, cmd, lambda inner: inner)
    # Handle \hyperlink{target}{text} -> text
    pos = 0
    while True:
        m = re.search(r"\\hyperlink\s*\{", s[pos:])
        if not m:
            break
        start = pos + m.start()
        first = extract_balanced(s, pos + m.end() - 1)
        if not first:
            break
        _, after_first = first
        while after_first < len(s) and s[after_first].isspace():
            after_first += 1
        second = extract_balanced(s, after_first) if after_first < len(s) and s[after_first] == "{" else None
        if not second:
            pos = after_first
            continue
        inner, end_pos = second
        s = s[:start] + inner + s[end_pos:]
        pos = start + len(inner)
    for _ in range(3):
        t = s.strip()
        if t.startswith("{") and t.endswith("}"):
            res = extract_balanced(t, 0)
            if res and res[1] == len(t):
                s = res[0].strip()
                continue
        break
    return re.sub(r"\s+", " ", s).strip()


def _normalize_ref_type(raw_type: str) -> str:
    t = raw_type.strip().lower()
    if not t:
        return ""
    mapping = {
        "equation": "equation",
        "ams": "equation",
        "figure": "figure",
        "table": "table",
        "algorithm": "algorithm",
        "chapter": "chapter",
        "section": "section",
        "subsection": "subsection",
        "subsubsection": "subsubsection",
        "appendix": "appendix",
        "theorem": "theorem",
        "thm": "theorem",
        "lemma": "lemma",
        "lem": "lemma",
        "proposition": "proposition",
        "prop": "proposition",
        "corollary": "corollary",
        "cor": "corollary",
        "definition": "definition",
        "defn": "definition",
        "assumption": "assumption",
        "assump": "assumption",
        "remark": "remark",
        "rem": "remark",
        "example": "example",
        "claim": "claim",
        "fact": "fact",
        "conjecture": "conjecture",
        "observation": "observation",
        "problem": "problem",
        "item": "item",
    }
    return mapping.get(t, t)


def _parse_aux_labels(
    paper_dir: Path,
    main_path: Path,
) -> tuple[dict[str, str], dict[str, str], dict[str, str], dict[str, str]]:
    """Read TeX-generated .aux file(s) for authoritative label numbers, types, pages, and names."""
    candidates = [
        paper_dir / f"{main_path.stem}.aux",
        paper_dir / "build" / f"{main_path.stem}.aux",
        paper_dir / "out" / f"{main_path.stem}.aux",
        paper_dir / ".aux" / f"{main_path.stem}.aux",
    ]
    root_aux = next((c for c in candidates if c.is_file()), None)
    if root_aux is None:
        return {}, {}, {}, {}

    aux_base = root_aux.parent.resolve()
    aux_labels: dict[str, str] = {}
    aux_types: dict[str, str] = {}
    aux_pages: dict[str, str] = {}
    aux_names: dict[str, str] = {}
    cref_types: dict[str, str] = {}
    seen: set[Path] = set()

    def _walk_aux(aux_path: Path, depth: int) -> None:
        if depth > 6:
            return
        try:
            resolved = aux_path.resolve()
            if not resolved.is_relative_to(aux_base) or resolved in seen or not resolved.is_file():
                return
            seen.add(resolved)
            text = resolved.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            return

        for m_in in re.finditer(r"\\@input\{([^}]+)\}", text):
            sub_name = m_in.group(1).strip()
            if sub_name:
                _walk_aux(aux_base / sub_name, depth + 1)

        pos = 0
        nl_re = re.compile(r"\\newlabel\{")
        while pos < len(text):
            m = nl_re.search(text, pos)
            if not m:
                break
            k_res = extract_balanced(text, m.end() - 1)
            if not k_res:
                pos = m.end()
                continue
            key, p1 = k_res
            key = key.strip()
            while p1 < len(text) and text[p1].isspace():
                p1 += 1
            if p1 >= len(text) or text[p1] != "{":
                pos = p1
                continue
            v_res = extract_balanced(text, p1)
            if not v_res:
                pos = p1 + 1
                continue
            payload, pos = v_res

            fields: list[str] = []
            fp = 0
            while fp < len(payload):
                while fp < len(payload) and payload[fp].isspace():
                    fp += 1
                if fp >= len(payload):
                    break
                if payload[fp] == "{":
                    f_res = extract_balanced(payload, fp)
                    if not f_res:
                        break
                    fields.append(f_res[0])
                    fp = f_res[1]
                else:
                    fp += 1

            if not key or not fields:
                continue
            if key.endswith("@cref"):
                base_key = key[:-5]
                m_ct = re.match(r"^\[([A-Za-z_]+)\]", fields[0].strip())
                if m_ct:
                    cref_types[base_key] = _normalize_ref_type(m_ct.group(1))
                continue

            num = _clean_aux_value(fields[0])
            if num:
                aux_labels[key] = num
            if len(fields) >= 2:
                pg = _clean_aux_value(fields[1])
                if pg:
                    aux_pages[key] = pg
            if len(fields) >= 3:
                nm = _clean_aux_value(fields[2])
                if nm:
                    aux_names[key] = nm
            if len(fields) >= 4:
                anchor = fields[3].strip()
                if anchor:
                    prefix = anchor.split(".", 1)[0]
                    nt = _normalize_ref_type(prefix)
                    if nt:
                        aux_types[key] = nt

    _walk_aux(root_aux, 0)
    aux_types.update(cref_types)
    return aux_labels, aux_types, aux_pages, aux_names


def extract_theorem_envs(preamble: str) -> dict[str, dict[str, Any]]:
    """Build theorem environment definitions from built-ins + preamble \\newtheorem/\\declaretheorem."""
    envs: dict[str, dict[str, Any]] = {
        k: {"title": v, "counter": k, "numbered": k != "proof"}
        for k, v in _THEOREM_ENVS.items()
    }
    clean = "\n".join(strip_tex_comment(ln) for ln in preamble.splitlines())

    # \newtheorem(*)?{env}([shared])?{Title}([parent])?
    pos = 0
    nt_re = re.compile(r"\\newtheorem(\*)?\s*\{")
    while pos < len(clean):
        m = nt_re.search(clean, pos)
        if not m:
            break
        starred = bool(m.group(1))
        e_res = extract_balanced(clean, m.end() - 1)
        if not e_res:
            pos = m.end()
            continue
        env_name, i = e_res
        env_name = env_name.strip()
        shared: str | None = None
        while i < len(clean) and clean[i].isspace():
            i += 1
        if i < len(clean) and clean[i] == "[":
            b_res = _extract_balanced_bracket(clean, i)
            if b_res:
                shared = b_res[0].strip() or None
                i = b_res[1]
                while i < len(clean) and clean[i].isspace():
                    i += 1
        if i < len(clean) and clean[i] == "{":
            t_res = extract_balanced(clean, i)
            if t_res:
                title, i = t_res
                title_clean = _clean_outside_math(title.strip()) or env_name
                if env_name:
                    envs[env_name] = {
                        "title": title_clean,
                        "counter": shared or env_name,
                        "numbered": not starred and env_name != "proof",
                    }
        pos = max(i, m.end())

    # \declaretheorem[name=..., sibling=..., numbered=no]{env}
    dt_re = re.compile(r"\\declaretheorem(?:\*)?\s*")
    pos = 0
    while pos < len(clean):
        m = dt_re.search(clean, pos)
        if not m:
            break
        i = m.end()
        opts = ""
        if i < len(clean) and clean[i] == "[":
            b_res = _extract_balanced_bracket(clean, i)
            if b_res:
                opts, i = b_res
                while i < len(clean) and clean[i].isspace():
                    i += 1
        if i < len(clean) and clean[i] == "{":
            e_res = extract_balanced(clean, i)
            if e_res:
                env_name, i = e_res
                env_name = env_name.strip()
                if env_name:
                    m_name = re.search(r"name\s*=\s*(?:\{([^}]*)\}|([^,\]]+))", opts)
                    title = (m_name.group(1) or m_name.group(2)).strip() if m_name else env_name.capitalize()
                    m_sib = re.search(r"(?:sibling|numberlike|sharenumber)\s*=\s*([A-Za-z0-9_]+)", opts)
                    shared = m_sib.group(1).strip() if m_sib else env_name
                    numbered = not bool(re.search(r"numbered\s*=\s*(?:no|false|unless unique)", opts, re.I))
                    envs[env_name] = {
                        "title": _clean_outside_math(title) or env_name,
                        "counter": shared,
                        "numbered": numbered and env_name != "proof",
                    }
        pos = max(i, m.end())

    return envs


def _extract_cmd_arg(text: str, cmd: str) -> str | None:
    m = re.search(rf"\\{re.escape(cmd)}\*?(?:\[[^\]]*\])?\{{", text)
    if not m:
        return None
    res = extract_balanced(text, m.end() - 1)
    return res[0] if res else None


def _format_short_author(raw_author: str) -> str:
    if not raw_author:
        return ""
    cleaned = re.sub(r"[{}]", "", raw_author).strip()
    parts = [p.strip() for p in re.split(r"\s+and\s+", cleaned, flags=re.I) if p.strip()]
    if not parts:
        return ""
    is_cjk = bool(re.search(r"[\u4e00-\u9fff]", cleaned))

    def surname(one: str) -> str:
        if "," in one:
            return one.split(",", 1)[0].strip()
        if re.search(r"[\u4e00-\u9fff]", one):
            return one.replace(" ", "")
        tokens = one.split()
        return tokens[-1] if tokens else one

    names = [surname(p) for p in parts]
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]}、{names[1]}" if is_cjk else f"{names[0]} & {names[1]}"
    return f"{names[0]} 等" if is_cjk else f"{names[0]} et al."


def _parse_single_bib(bib_text: str) -> dict[str, dict[str, str]]:
    entries: dict[str, dict[str, str]] = {}
    pos = 0
    n = len(bib_text)
    entry_re = re.compile(r"@([A-Za-z]+)\s*\{")
    while pos < n:
        m = entry_re.search(bib_text, pos)
        if not m:
            break
        etype = m.group(1).lower()
        open_idx = m.end() - 1
        res = extract_balanced(bib_text, open_idx)
        if not res:
            pos = m.end()
            continue
        body, pos = res
        if etype in {"comment", "preamble", "string"}:
            continue
        comma_idx = body.find(",")
        if comma_idx == -1:
            continue
        key = body[:comma_idx].strip()
        fields_str = body[comma_idx + 1 :]
        fields: dict[str, str] = {}
        fi = 0
        fn = len(fields_str)
        while fi < fn:
            mf = re.search(r"([A-Za-z][A-Za-z0-9_-]*)\s*=\s*", fields_str[fi:])
            if not mf:
                break
            fname = mf.group(1).lower()
            val_start = fi + mf.end()
            while val_start < fn and fields_str[val_start].isspace():
                val_start += 1
            if val_start >= fn:
                break
            if fields_str[val_start] == "{":
                fres = extract_balanced(fields_str, val_start)
                if not fres:
                    break
                val, fi = fres
            elif fields_str[val_start] == '"':
                qi = val_start + 1
                while qi < fn:
                    if fields_str[qi] == "\\":
                        qi += 2
                        continue
                    if fields_str[qi] == '"':
                        break
                    qi += 1
                val = fields_str[val_start + 1 : qi]
                fi = qi + 1
            else:
                mj = re.search(r"[,}\n]", fields_str[val_start:])
                end_v = val_start + mj.start() if mj else fn
                val = fields_str[val_start:end_v]
                fi = end_v + 1
            fields[fname] = re.sub(r"\s+", " ", val).strip()

        author_raw = fields.get("author") or fields.get("editor") or ""
        year = fields.get("year") or ""
        if not year and fields.get("date"):
            ym = re.match(r"(\d{4})", fields["date"])
            if ym:
                year = ym.group(1)
        title = re.sub(r"[{}]", "", fields.get("title") or "").strip()
        venue = re.sub(
            r"[{}]",
            "",
            fields.get("journaltitle")
            or fields.get("journal")
            or fields.get("booktitle")
            or fields.get("publisher")
            or "",
        ).strip()
        entries[key] = {
            "key": key,
            "author": _format_short_author(author_raw) or key,
            "authorsFull": re.sub(r"[{}]", "", author_raw),
            "year": year,
            "title": title,
            "venue": venue,
        }
    return entries


def parse_bib_files(paper_dir: Path, preamble: str, body_text: str) -> dict[str, dict[str, str]]:
    bib_names: list[str] = []
    combined = preamble + "\n" + body_text
    for m in re.finditer(r"\\(?:addbibresource|bibliography)\{([^}]+)\}", combined):
        for part in m.group(1).split(","):
            name = part.strip()
            if name and name not in bib_names:
                bib_names.append(name)

    bib_paths: list[Path] = []
    for name in bib_names:
        p = paper_dir / name
        if not p.suffix:
            p = p.with_suffix(".bib")
        if p.is_file() and p not in bib_paths:
            bib_paths.append(p)
    if not bib_paths:
        bib_paths = sorted(paper_dir.glob("*.bib"))

    merged: dict[str, dict[str, str]] = {}
    for bp in bib_paths:
        try:
            merged.update(_parse_single_bib(bp.read_text(encoding="utf-8", errors="replace")))
        except OSError:
            continue
    return merged


def extract_macros(preamble: str) -> dict[str, str]:
    macros: dict[str, str] = {
        "\\bm": "\\boldsymbol{#1}",
        "\\eqref": "\\text{(#1)}",
        "\\xspace": "",
    }
    clean = "\n".join(strip_tex_comment(ln) for ln in preamble.splitlines())

    for m in _MATH_OP_RE.finditer(clean):
        starred = bool(m.group(1))
        name = "\\" + m.group(2)
        res = extract_balanced(clean, m.end() - 1)
        if not res:
            continue
        body = res[0].strip()
        op = "\\operatorname*" if starred else "\\operatorname"
        macros[name] = f"{op}{{{body}}}"

    pos = 0
    while True:
        m = _NEWCMD_RE.search(clean, pos)
        if not m:
            break
        name = m.group(2) or m.group(3)
        res = extract_balanced(clean, m.end() - 1)
        if not res:
            pos = m.end()
            continue
        body, next_pos = res
        pos = next_pos
        if not name or name in _SKIP_MACRO_NAMES:
            continue
        body_s = body.strip()
        if not body_s or _NON_MATH_BODY_RE.search(body_s):
            continue
        macros["\\" + name] = body_s

    # \DeclarePairedDelimiter{\norm}{\lVert}{\rVert} -> \norm{#1} = \lVert #1 \rVert
    dp_re = re.compile(r"\\DeclarePairedDelimiter\s*\{\\([A-Za-z]+)\}\s*\{")
    pos = 0
    while pos < len(clean):
        m = dp_re.search(clean, pos)
        if not m:
            break
        name = m.group(1)
        l_res = extract_balanced(clean, m.end() - 1)
        if not l_res:
            pos = m.end()
            continue
        left_d, i = l_res
        while i < len(clean) and clean[i].isspace():
            i += 1
        if i < len(clean) and clean[i] == "{":
            r_res = extract_balanced(clean, i)
            if r_res:
                right_d, i = r_res
                if name not in _SKIP_MACRO_NAMES:
                    macros["\\" + name] = f"{left_d.strip()} #1 {right_d.strip()}"
        pos = max(i, m.end())

    return macros


def _expand_body_lines(
    paper_dir: Path,
    tex_path: Path,
    depth: int = 0,
    seen: set[Path] | None = None,
    overrides: dict[str, str] | None = None,
) -> list[SourceLine]:
    if depth > 8:
        return []
    if seen is None:
        seen = set()
    resolved = tex_path.resolve()
    if resolved in seen:
        return []
    seen = set(seen)
    seen.add(resolved)

    try:
        rel_file = resolved.relative_to(paper_dir).as_posix()
    except ValueError:
        rel_file = resolved.name

    if overrides is not None and rel_file in overrides:
        raw_lines = overrides[rel_file].splitlines()
    else:
        try:
            raw_lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []

    start_idx = 0
    end_idx = len(raw_lines)
    if depth == 0:
        for i, ln in enumerate(raw_lines):
            if _BEGIN_DOC_RE.search(strip_tex_comment(ln)):
                start_idx = i + 1
                break
        for i in range(start_idx, len(raw_lines)):
            if _END_DOC_RE.search(strip_tex_comment(raw_lines[i])):
                end_idx = i
                break

    out: list[SourceLine] = []
    for idx in range(start_idx, end_idx):
        ln_text = raw_lines[idx]
        m_in = _INPUT_RE.match(ln_text)
        if m_in:
            inc = m_in.group(1).strip()
            inc_path = paper_dir / inc
            if not inc_path.suffix:
                inc_path = inc_path.with_suffix(".tex")
            if not inc_path.is_file():
                alt = resolved.parent / inc
                if not alt.suffix:
                    alt = alt.with_suffix(".tex")
                if alt.is_file():
                    inc_path = alt
            try:
                inc_rel = inc_path.resolve().relative_to(paper_dir).as_posix()
            except ValueError:
                inc_rel = inc_path.name
            if (overrides is not None and inc_rel in overrides) or inc_path.is_file():
                out.extend(_expand_body_lines(paper_dir, inc_path, depth + 1, seen, overrides=overrides))
                continue
        out.append(SourceLine(file=rel_file, line=idx + 1, text=ln_text))
    return out


def _is_skippable_line(stripped: str) -> bool:
    if not stripped:
        return True
    m = re.match(r"^\\([A-Za-z]+)(?:\*?)(?:\[[^\]]*\])?(?:\{[^}]*\})*\s*$", stripped)
    if m and m.group(1) in _SKIP_DIRECTIVES:
        return True
    if re.match(
        r"^\\(label|setlength|setcounter|floatplacement|addtocontents|newgeometry|pagenumbering|ctexset|hypersetup|graphicspath|svgpath|DeclareGraphicsExtensions|newtheorem|theoremstyle|declaretheorem|numberwithin|counterwithin|counterwithout|crefname|Crefname)\b",
        stripped,
    ):
        return True
    return False


def _replace_cmd_balanced(text: str, cmd: str, transform) -> str:
    pattern = re.compile(rf"\\{re.escape(cmd)}\b(?:\[[^\]]*\])?\s*\{{")
    out: list[str] = []
    pos = 0
    while pos < len(text):
        m = pattern.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        out.append(text[pos : m.start()])
        res = extract_balanced(text, m.end() - 1)
        if not res:
            out.append(text[m.start() : m.end()])
            pos = m.end()
            continue
        inner, next_pos = res
        out.append(transform(inner))
        pos = next_pos
    return "".join(out)


def _clean_outside_math(text: str) -> str:
    if not text:
        return ""
    placeholders: list[str] = []

    def stash_math(m: re.Match[str]) -> str:
        idx = len(placeholders)
        placeholders.append(m.group(0))
        return f"\uE000M{idx}\uE001"

    # Protect $$...$$, $...$, \(...\)
    s = re.sub(r"\$\$.*?\$\$|\\\(.*?\\\)|(?<!\\)\$.*?(?<!\\)\$", stash_math, text, flags=re.S)

    # Convert font switches inside braces like {\bfseries text} -> \textbf{text}
    s = re.sub(
        r"\{(?:\\(?:linespread\{[^}]*\}|selectfont|zihao\{[^}]*\}|ynhei|ynsong|ynarial|ynli|ynxin|centering|noindent|small|large|Large|normalsize|footnotesize|scriptsize|tiny)\s*)*\\bfseries\s+([^{}]*)\}",
        r"\\textbf{\1}",
        s,
    )
    # Strip formatting-only switches
    s = re.sub(r"\\(?:zihao|linespread)\{[^}]*\}", "", s)
    s = re.sub(
        r"\\(?:noindent|centering|raggedright|raggedleft|selectfont|ynhei|ynsong|ynarial|ynli|ynxin|normalsize|small|large|Large|LARGE|huge|Huge|footnotesize|scriptsize|tiny|smallskip|medskip|bigskip|hfill|vfill|relax|bfseries|mdseries|rmfamily|sffamily|ttfamily)\b\s*",
        "",
        s,
    )
    s = re.sub(r"\\par\b\s*", " ", s)
    s = _replace_cmd_balanced(s, "shortstack", lambda inner: re.sub(r"\s*\\\\\s*", "\n", inner.strip()))

    # Unwrap simple standalone brace groups created after stripping switches: {text} -> text
    for _ in range(3):
        prev = s
        s = re.sub(r"(?:(?<=^)|(?<=\s))\{([^{}\\]+)\}", r"\1", s)
        if s == prev:
            break

    s = re.sub(r"[ \t]{2,}", " ", s).strip()

    def restore_math(m: re.Match[str]) -> str:
        return placeholders[int(m.group(1))]

    return re.sub(r"\uE000M(\d+)\uE001", restore_math, s)


def _extract_explicit_tag(text: str) -> tuple[str | None, bool, str]:
    """Extract \\tag{...} or \\tag*{...} from math text and return (tag, starred, cleaned)."""
    m = re.search(r"\\tag(\*)?\s*\{", text)
    if not m:
        return None, False, text
    res = extract_balanced(text, m.end() - 1)
    if not res:
        return None, False, text
    tag_val, end_pos = res
    cleaned = text[: m.start()] + text[end_pos:]
    return tag_val.strip(), bool(m.group(1)), cleaned


def _split_math_rows(body: str) -> list[str]:
    """Split a multi-row math body on top-level \\\\ (outside nested environments and braces)."""
    rows: list[str] = []
    buf_start = 0
    env_depth = 0
    brace_depth = 0
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch == "\\":
            if body.startswith("\\begin{", i):
                res = extract_balanced(body, i + 6)
                if res:
                    env_depth += 1
                    i = res[1]
                    continue
            elif body.startswith("\\end{", i):
                res = extract_balanced(body, i + 4)
                if res:
                    env_depth = max(0, env_depth - 1)
                    i = res[1]
                    continue
            elif i + 1 < n and body[i + 1] == "\\":
                if env_depth == 0 and brace_depth == 0:
                    rows.append(body[buf_start:i])
                    j = i + 2
                    if j < n and body[j] == "*":
                        j += 1
                    while j < n and body[j] in " \t":
                        j += 1
                    if j < n and body[j] == "[":
                        bres = _extract_balanced_bracket(body, j)
                        if bres:
                            j = bres[1]
                    buf_start = j
                    i = j
                    continue
                i += 2
                continue
            i += 2
            continue
        if ch == "{":
            brace_depth += 1
        elif ch == "}":
            brace_depth = max(0, brace_depth - 1)
        i += 1
    rows.append(body[buf_start:])
    return rows


def _clean_math_tex(env: str, inner_lines: list[str]) -> tuple[str, list[str], bool]:
    joined = "\n".join(strip_tex_comment(x) for x in inner_lines)
    labels = _LABEL_RE.findall(joined)
    has_nonumber = bool(re.search(r"\\(?:nonumber|notag)\b", joined))
    cleaned = _LABEL_RE.sub("", joined)
    cleaned = re.sub(r"\\(?:nonumber|notag)\b", "", cleaned)
    _, _, cleaned = _extract_explicit_tag(cleaned)
    cleaned = cleaned.strip()

    base = env.rstrip("*")
    numbered = not env.endswith("*") and not has_nonumber
    if base in {"align", "flalign", "alignat", "eqnarray"}:
        if base == "eqnarray":
            cleaned = re.sub(r"\s*&\s*=\s*&\s*", " &= ", cleaned)
        cleaned = f"\\begin{{aligned}}\n{cleaned}\n\\end{{aligned}}"
    elif base in {"gather", "multline"}:
        cleaned = f"\\begin{{gathered}}\n{cleaned}\n\\end{{gathered}}"
    return cleaned, labels, numbered


def _count_preceding_backslashes(s: str, idx: int) -> int:
    c = 0
    j = idx - 1
    while j >= 0 and s[j] == "\\":
        c += 1
        j -= 1
    return c


def _split_inline_display_math(lines: list[SourceLine]) -> list[SourceLine]:
    """Split mid-line \\begin{math_env}, \\end{math_env}, \\[, \\], and $$ onto dedicated SourceLines."""
    out: list[SourceLine] = []
    verbatim_env: str | None = None
    in_dollar_display = False
    math_names = "|".join(sorted((re.escape(e) for e in (_MATH_ENVS | {"subequations"})), key=len, reverse=True))
    token_re = re.compile(
        rf"(?P<mbegin>\\begin\{{(?:{math_names})\}}(?:\s*\{{[^}}]*\}})?)"
        rf"|(?P<mend>\\end\{{(?:{math_names})\}})"
        rf"|(?P<bopen>\\\[)"
        rf"|(?P<bclose>\\\])"
        rf"|(?P<dd>\$\$)"
    )

    for sl in lines:
        code = strip_tex_comment(sl.text)
        stripped = code.strip()
        if verbatim_env is not None:
            out.append(sl)
            if re.search(rf"\\end\{{{re.escape(verbatim_env)}\}}", code):
                verbatim_env = None
            continue
        mv = re.match(r"^\s*\\begin\{([A-Za-z0-9_*]+)\}", stripped)
        if mv and mv.group(1) in _VERBATIM_ENVS:
            out.append(sl)
            if not re.search(rf"\\end\{{{re.escape(mv.group(1))}\}}", code):
                verbatim_env = mv.group(1)
            continue

        # Fast path: no potential display math delimiter on this line
        if (
            "\\begin{" not in code
            and "\\end{" not in code
            and "\\[" not in code
            and "\\]" not in code
            and "$$" not in code
        ):
            out.append(sl)
            continue

        cuts: list[int] = [0]
        for m in token_re.finditer(code):
            pos = m.start()
            # Ensure backslash before \[ or \] or \begin or \end is not escaped (e.g. \\[6pt])
            if m.lastgroup in {"bopen", "bclose", "mbegin", "mend"}:
                if _count_preceding_backslashes(code, pos) % 2 == 1:
                    continue
            elif m.lastgroup == "dd":
                if _count_preceding_backslashes(code, pos) % 2 == 1:
                    continue
                if not in_dollar_display:
                    cuts.append(pos)
                    in_dollar_display = True
                else:
                    cuts.append(m.end())
                    in_dollar_display = False
                continue

            if m.lastgroup in {"mbegin", "bopen"}:
                cuts.append(pos)
            elif m.lastgroup in {"mend", "bclose"}:
                cuts.append(m.end())

        cuts.append(len(code))
        uniq_cuts = sorted(set(cuts))
        pieces = [code[uniq_cuts[k] : uniq_cuts[k + 1]].strip() for k in range(len(uniq_cuts) - 1)]
        pieces = [p for p in pieces if p]
        if len(pieces) <= 1:
            out.append(sl)
        else:
            for p in pieces:
                out.append(SourceLine(file=sl.file, line=sl.line, text=p))
    return out


def _find_matching_end(lines: list[SourceLine], start_idx: int, env: str) -> int:
    open_re = re.compile(rf"\\begin\{{{re.escape(env)}\}}")
    close_re = re.compile(rf"\\end\{{{re.escape(env)}\}}")
    depth = 0
    for i in range(start_idx, len(lines)):
        txt = strip_tex_comment(lines[i].text)
        depth += len(open_re.findall(txt))
        depth -= len(close_re.findall(txt))
        if depth <= 0:
            return i
    return len(lines) - 1


def _find_brace_block_end(lines: list[SourceLine], start_idx: int) -> int:
    depth = 0
    for i in range(start_idx, len(lines)):
        txt = strip_tex_comment(lines[i].text)
        k = 0
        while k < len(txt):
            ch = txt[k]
            if ch == "\\":
                k += 2
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            k += 1
        if depth <= 0:
            return i
    return start_idx


def _parse_cell_value(raw_cell: str) -> dict[str, Any]:
    s = raw_cell.strip()
    colspan = 1
    m = re.match(r"^\\multicolumn\{(\d+)\}\{", s)
    if m:
        colspan = max(1, int(m.group(1)))
        spec_res = extract_balanced(s, m.end() - 1)
        if spec_res:
            _, after_spec = spec_res
            while after_spec < len(s) and s[after_spec].isspace():
                after_spec += 1
            if after_spec < len(s) and s[after_spec] == "{":
                body_res = extract_balanced(s, after_spec)
                if body_res:
                    s = body_res[0].strip()
    s = _clean_outside_math(s)
    return {"text": s, "colspan": colspan}


def _parse_tabular(block_text: str) -> list[dict[str, Any]]:
    m_begin = re.search(r"\\begin\{(tabular\*?|tabularx|tabulary|longtable)\}", block_text)
    if not m_begin:
        return []
    env_name = m_begin.group(1)
    pos = m_begin.end()
    n = len(block_text)

    # Skip optional [pos]
    while pos < n and block_text[pos].isspace():
        pos += 1
    if pos < n and block_text[pos] == "[":
        close_br = block_text.find("]", pos)
        if close_br != -1:
            pos = close_br + 1

    # tabular* / tabularx / tabulary have an extra width argument {width}
    if env_name in {"tabular*", "tabularx", "tabulary"}:
        while pos < n and block_text[pos].isspace():
            pos += 1
        if pos < n and block_text[pos] == "{":
            w_res = extract_balanced(block_text, pos)
            if w_res:
                pos = w_res[1]

    # Skip column spec { ... } using balanced brace extraction
    while pos < n and block_text[pos].isspace():
        pos += 1
    if pos < n and block_text[pos] == "{":
        col_res = extract_balanced(block_text, pos)
        if col_res:
            pos = col_res[1]

    m_end = re.search(rf"\\end\{{{re.escape(env_name)}\}}", block_text[pos:])
    body = block_text[pos : pos + m_end.start()] if m_end else block_text[pos:]

    # Strip longtable metadata directives (\caption, \label, \endfirsthead, etc.)
    if env_name == "longtable":
        body = _replace_cmd_balanced(body, "caption", lambda _inner: "")
        body = _LABEL_RE.sub("", body)
        body = re.sub(r"\\(?:endfirsthead|endhead|endfoot|endlastfoot|kill)\b", "", body)

    # Replace \shortstack{...} before splitting on \\
    body = _replace_cmd_balanced(body, "shortstack", lambda inner: re.sub(r"\s*\\\\\s*", "\n", inner.strip()))

    has_midrule = "\\midrule" in body
    header_done = not has_midrule
    rows: list[dict[str, Any]] = []

    raw_rows = re.split(r"\\\\(?:\[[^\]]*\])?", body)
    for r in raw_rows:
        if r.lstrip().startswith("\\midrule"):
            header_done = True
        r_clean = re.sub(r"\\(?:toprule|midrule|bottomrule|hline)\b", "", r)
        r_clean = re.sub(r"\\cline\{[^}]*\}", "", r_clean)
        r_clean = re.sub(r"\\cmidrule(?:\([^)]*\))?\{[^}]*\}", "", r_clean)
        r_clean = r_clean.strip()
        if r_clean:
            cells = [_parse_cell_value(c) for c in r_clean.split("&")]
            if any(c["text"] for c in cells):
                rows.append({"isHeader": not header_done, "cells": cells})
        if "\\midrule" in r:
            header_done = True

    return rows


def _parse_algorithm_lines(block_text: str) -> list[dict[str, Any]]:
    m = re.search(r"\\begin\{algorithmic\}(?:\[\d+\])?(.*?)\\end\{algorithmic\}", block_text, re.S)
    if not m:
        return []
    out: list[dict[str, Any]] = []
    indent = 0
    for raw in m.group(1).splitlines():
        s = strip_tex_comment(raw).strip()
        if not s:
            continue
        if s.startswith("\\EndFor") or s.startswith("\\EndWhile") or s.startswith("\\EndIf"):
            indent = max(0, indent - 1)
            kw = "end for" if s.startswith("\\EndFor") else ("end while" if s.startswith("\\EndWhile") else "end if")
            out.append({"indent": indent, "keyword": kw, "text": ""})
        elif s.startswith("\\ElsIf"):
            indent = max(0, indent - 1)
            arg = _extract_cmd_arg(s, "ElsIf") or s[6:].strip()
            out.append({"indent": indent, "keyword": "else if", "text": _clean_outside_math(arg)})
            indent += 1
        elif s.startswith("\\Else"):
            indent = max(0, indent - 1)
            out.append({"indent": indent, "keyword": "else", "text": ""})
            indent += 1
        elif s.startswith("\\For"):
            arg = _extract_cmd_arg(s, "For") or s[4:].strip()
            out.append({"indent": indent, "keyword": "for", "text": _clean_outside_math(arg)})
            indent += 1
        elif s.startswith("\\While"):
            arg = _extract_cmd_arg(s, "While") or s[6:].strip()
            out.append({"indent": indent, "keyword": "while", "text": _clean_outside_math(arg)})
            indent += 1
        elif s.startswith("\\If"):
            arg = _extract_cmd_arg(s, "If") or s[3:].strip()
            out.append({"indent": indent, "keyword": "if", "text": _clean_outside_math(arg)})
            indent += 1
        elif s.startswith("\\Require"):
            out.append({"indent": indent, "keyword": "Require", "text": _clean_outside_math(s[8:].strip())})
        elif s.startswith("\\Ensure"):
            out.append({"indent": indent, "keyword": "Ensure", "text": _clean_outside_math(s[7:].strip())})
        elif s.startswith("\\Return"):
            out.append({"indent": indent, "keyword": "return", "text": _clean_outside_math(s[7:].strip())})
        elif s.startswith("\\State"):
            out.append({"indent": indent, "keyword": "", "text": _clean_outside_math(s[6:].strip())})
        else:
            out.append({"indent": indent, "keyword": "", "text": _clean_outside_math(s)})
    return out


def _subeq_suffix(idx: int) -> str:
    if idx <= 0:
        return ""
    out = ""
    n = idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(ord("a") + rem) + out
    return out


class _CounterState:
    def __init__(
        self,
        aux_labels: dict[str, str] | None = None,
        aux_types: dict[str, str] | None = None,
        aux_pages: dict[str, str] | None = None,
        aux_names: dict[str, str] | None = None,
        theorem_envs: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.chapter = 0
        self.section = 0
        self.subsection = 0
        self.subsubsection = 0
        self.equation = 0
        self.subeq_parent: int | None = None
        self.subeq_letter = 0
        self.figure = 0
        self.table = 0
        self.algorithm = 0
        self.theorem: dict[str, int] = {}
        self.labels: dict[str, str] = {}
        self.label_types: dict[str, str] = {}
        self.label_pages: dict[str, str] = {}
        self.label_names: dict[str, str] = {}
        self.label_targets: dict[str, str] = {}
        self.aux_labels: dict[str, str] = dict(aux_labels or {})
        self.aux_types: dict[str, str] = dict(aux_types or {})
        self.aux_pages: dict[str, str] = dict(aux_pages or {})
        self.aux_names: dict[str, str] = dict(aux_names or {})
        self.theorem_envs: dict[str, dict[str, Any]] = theorem_envs or {
            k: {"title": v, "counter": k, "numbered": k != "proof"}
            for k, v in _THEOREM_ENVS.items()
        }
        self.block_seq = 0

    def next_id(self) -> str:
        self.block_seq += 1
        return f"blk_{self.block_seq}"

    def aux_num_for(self, labels: list[str]) -> str | None:
        for lb in labels:
            val = self.aux_labels.get(lb)
            if val:
                return val
        return None

    def next_equation_number(self, labels: list[str] | None = None, explicit_tag: str | None = None) -> str:
        if explicit_tag:
            return explicit_tag
        if self.subeq_parent is not None:
            self.subeq_letter += 1
            fallback = f"{self.subeq_parent}{_subeq_suffix(self.subeq_letter)}"
        else:
            self.equation += 1
            fallback = str(self.equation)
        aux_num = self.aux_num_for(labels or [])
        return aux_num or fallback

    def register_label(
        self,
        lb: str,
        num: str,
        ref_type: str,
        target: str,
        name: str = "",
    ) -> None:
        key = lb.strip()
        if not key:
            return
        resolved_num = self.aux_labels.get(key) or num
        if resolved_num:
            self.labels[key] = resolved_num
        resolved_type = self.aux_types.get(key) or ref_type
        if resolved_type:
            self.label_types[key] = resolved_type
        if key in self.aux_pages:
            self.label_pages[key] = self.aux_pages[key]
        resolved_name = self.aux_names.get(key) or name
        if resolved_name:
            self.label_names[key] = resolved_name
        if target:
            self.label_targets[key] = target


def _process_math_env(
    env: str,
    inner_lines: list[str],
    counters: _CounterState,
    block_id: str,
    alignat_cols: str = "",
) -> tuple[str, str, list[str], bool]:
    """Clean a display math environment, number rows/labels, and return (tex, display_num, labels, inline_tagged)."""
    joined = "\n".join(strip_tex_comment(x) for x in inner_lines).strip()
    base = env.rstrip("*")
    starred = env.endswith("*") or env in {"\\[", "$$"}

    # Strip leading {cols} for alignat if still present in joined
    if base == "alignat" and not alignat_cols and joined.startswith("{"):
        cres = extract_balanced(joined, 0)
        if cres:
            alignat_cols, end_pos = cres
            joined = joined[end_pos:].strip()

    is_multirow = (
        base in _MULTIROW_MATH_ENVS
        and not starred
        and "\\begin{split}" not in joined
    )

    if is_multirow:
        raw_rows = _split_math_rows(joined)
        while len(raw_rows) > 1 and not raw_rows[-1].strip():
            raw_rows.pop()
        row_items: list[tuple[str, str | None, bool]] = []
        all_labels: list[str] = []
        for row in raw_rows:
            row_labels = [lb.strip() for lb in _LABEL_RE.findall(row) if lb.strip()]
            all_labels.extend(row_labels)
            row_tag, row_tag_star, row_clean = _extract_explicit_tag(row)
            has_no = bool(re.search(r"\\(?:nonumber|notag)\b", row_clean))
            row_clean = _LABEL_RE.sub("", row_clean)
            row_clean = re.sub(r"\\(?:nonumber|notag)\b", "", row_clean).strip()
            if base == "eqnarray":
                row_clean = re.sub(r"\s*&\s*([^&\n]{1,16}?)\s*&\s*", r" &\1 ", row_clean)
            if not row_clean and not row_labels:
                continue
            if (not has_no) or row_tag:
                num = counters.next_equation_number(labels=row_labels, explicit_tag=row_tag)
                for lb in row_labels:
                    counters.register_label(lb, num, "equation", block_id)
                row_items.append((row_clean, num, row_tag_star))
            else:
                for lb in row_labels:
                    counters.register_label(lb, "", "equation", block_id)
                row_items.append((row_clean, None, False))

        numbered_rows = [(t, nm, st) for (t, nm, st) in row_items if nm]
        if len(numbered_rows) >= 2:
            katex_env = "gather" if base == "gather" else ("alignat" if base == "alignat" else "align")
            header = f"\\begin{{{katex_env}}}{{{alignat_cols or '2'}}}" if katex_env == "alignat" else f"\\begin{{{katex_env}}}"
            rendered_rows: list[str] = []
            for r_tex, r_num, r_star in row_items:
                if r_num:
                    tag_cmd = "\\tag*" if r_star else "\\tag"
                    rendered_rows.append(f"{r_tex} {tag_cmd}{{{r_num}}}")
                else:
                    rendered_rows.append(f"{r_tex} \\notag")
            tex_out = f"{header}\n" + " \\\\\n".join(rendered_rows) + f"\n\\end{{{katex_env}}}"
            return tex_out, "", all_labels, True

        wrap = "gathered" if base == "gather" else "aligned"
        body_clean = " \\\\\n".join(r_tex for r_tex, _, _ in row_items)
        tex_out = f"\\begin{{{wrap}}}\n{body_clean}\n\\end{{{wrap}}}"
        if len(numbered_rows) == 1:
            only_num, only_star = numbered_rows[0][1], numbered_rows[0][2]
            disp = only_num if (only_star or str(only_num).startswith("(")) else f"({only_num})"
            return tex_out, disp, all_labels, False
        return tex_out, "", all_labels, False

    # Single-equation or starred math environment
    labels = [lb.strip() for lb in _LABEL_RE.findall(joined) if lb.strip()]
    exp_tag, exp_star, cleaned = _extract_explicit_tag(joined)
    has_nonumber = bool(re.search(r"\\(?:nonumber|notag)\b", cleaned))
    cleaned = _LABEL_RE.sub("", cleaned)
    cleaned = re.sub(r"\\(?:nonumber|notag)\b", "", cleaned).strip()
    if base in {"align", "flalign", "alignat", "eqnarray"}:
        if base == "eqnarray":
            cleaned = re.sub(r"\s*&\s*([^&\n]{1,16}?)\s*&\s*", r" &\1 ", cleaned)
        cleaned = f"\\begin{{aligned}}\n{cleaned}\n\\end{{aligned}}"
    elif base in {"gather", "multline"}:
        cleaned = f"\\begin{{gathered}}\n{cleaned}\n\\end{{gathered}}"

    numbered = (not starred and not has_nonumber) or bool(exp_tag)
    display_num = ""
    if numbered:
        num = counters.next_equation_number(labels=labels, explicit_tag=exp_tag)
        for lb in labels:
            counters.register_label(lb, num, "equation", block_id)
        display_num = num if (exp_star or str(num).startswith("(")) else f"({num})"
    else:
        for lb in labels:
            counters.register_label(lb, "", "equation", block_id)
    return cleaned, display_num, labels, False


def _extract_direct_labels(lines: list[SourceLine]) -> tuple[list[str], list[SourceLine]]:
    """Extract top-level \\label{...} outside nested environments/math, returning (labels, remaining_lines)."""
    found: list[str] = []
    out: list[SourceLine] = []
    env_depth = 0
    in_bmath = False
    in_dmath = False
    begin_re = re.compile(r"\\begin\{([A-Za-z0-9_*]+)\}")
    end_re = re.compile(r"\\end\{([A-Za-z0-9_*]+)\}")

    for sl in lines:
        code = strip_tex_comment(sl.text)
        stripped = code.strip()
        if env_depth == 0 and not in_bmath and not in_dmath:
            # Check if this line starts an inner environment or display math
            if _BEGIN_ENV_RE.match(stripped):
                env_depth += len(begin_re.findall(code)) - len(end_re.findall(code))
                env_depth = max(0, env_depth)
                out.append(sl)
                continue
            if stripped.startswith("\\["):
                if "\\]" not in stripped[2:]:
                    in_bmath = True
                out.append(sl)
                continue
            if stripped.startswith("$$"):
                if "$$" not in stripped[2:]:
                    in_dmath = True
                out.append(sl)
                continue
            lbs = [lb.strip() for lb in _LABEL_RE.findall(code) if lb.strip()]
            if lbs:
                found.extend(lbs)
                rem = _LABEL_RE.sub("", code).strip()
                if rem:
                    out.append(SourceLine(sl.file, sl.line, rem))
                continue
            out.append(sl)
        else:
            if env_depth > 0:
                env_depth += len(begin_re.findall(code)) - len(end_re.findall(code))
                env_depth = max(0, env_depth)
            if in_bmath and "\\]" in code:
                in_bmath = False
            if in_dmath and "$$" in code:
                in_dmath = False
            out.append(sl)
    return found, out


def _render_list_item_lines(
    item_lines: list[SourceLine],
    counters: _CounterState,
    block_id: str,
    item_prefix: str = "",
    item_index: int = 0,
    ordered: bool = False,
    depth: int = 0,
) -> str:
    """Render lines inside a single \\item, properly parsing display math, subequations, and nested lists."""
    norm_lines = _split_inline_display_math(item_lines)
    parts: list[str] = []
    if item_prefix:
        parts.append(f"\\textbf{{{_clean_outside_math(item_prefix)}}}")
    text_buf: list[str] = []

    def flush_text() -> None:
        if not text_buf:
            return
        joined = " ".join(text_buf).strip()
        text_buf.clear()
        lbs = [lb.strip() for lb in _LABEL_RE.findall(joined) if lb.strip()]
        for lb in lbs:
            num = str(item_index) if ordered and item_index > 0 else ""
            counters.register_label(lb, num, "item", block_id)
        joined = _LABEL_RE.sub("", joined).strip()
        cleaned = _clean_outside_math(joined)
        if cleaned:
            parts.append(cleaned)

    i = 0
    n = len(norm_lines)
    while i < n:
        sl = norm_lines[i]
        cleaned = strip_tex_comment(sl.text)
        stripped = cleaned.strip()
        if not stripped:
            i += 1
            continue

        # Display math \[ ... \] or $$ ... $$
        if stripped.startswith("\\[") or stripped.startswith("$$"):
            flush_text()
            delim_open = "\\[" if stripped.startswith("\\[") else "$$"
            delim_close = "\\]" if delim_open == "\\[" else "$$"
            end_i = i
            collected = [cleaned]
            if delim_close not in stripped[2:]:
                while end_i + 1 < n:
                    end_i += 1
                    nxt = strip_tex_comment(norm_lines[end_i].text)
                    collected.append(nxt)
                    if delim_close in nxt:
                        break
            joined = "\n".join(collected)
            start_pos = joined.find(delim_open) + 2
            end_pos = joined.rfind(delim_close)
            inner = joined[start_pos:end_pos] if end_pos > start_pos else joined[start_pos:]
            m_tex, disp_num, _, inline_tagged = _process_math_env(delim_open, [inner], counters, block_id)
            if disp_num and not inline_tagged:
                tag_num = disp_num[1:-1] if (disp_num.startswith("(") and disp_num.endswith(")")) else disp_num
                parts.append(f"$$ \\tag{{{tag_num}}} {m_tex} $$")
            else:
                parts.append(f"$$ {m_tex} $$")
            i = end_i + 1
            continue

        me = _BEGIN_ENV_RE.match(stripped)
        if me:
            env = me.group(1)
            end_i = _find_matching_end(norm_lines, i, env)
            if env == "subequations":
                flush_text()
                prev_parent, prev_letter = counters.subeq_parent, counters.subeq_letter
                counters.equation += 1
                counters.subeq_parent = counters.equation
                counters.subeq_letter = 0
                sub_inner = [norm_lines[k] for k in range(i + 1, end_i)]
                sub_labels, sub_inner = _extract_direct_labels(sub_inner)
                for lb in sub_labels:
                    counters.register_label(lb, str(counters.subeq_parent), "equation", block_id)
                sub_rendered = _render_list_item_lines(
                    sub_inner, counters, block_id, item_prefix="", item_index=0, ordered=False, depth=depth
                )
                if sub_rendered:
                    parts.append(sub_rendered)
                counters.subeq_parent, counters.subeq_letter = prev_parent, prev_letter
                i = end_i + 1
                continue

            if env in _MATH_ENVS:
                flush_text()
                inner_texts: list[str] = []
                alignat_cols = ""
                for k in range(i, end_i + 1):
                    t = strip_tex_comment(norm_lines[k].text)
                    if k == i:
                        t = re.sub(rf"^\s*\\begin\{{{re.escape(env)}\}}", "", t)
                        if env.rstrip("*") == "alignat":
                            ts = t.lstrip()
                            if ts.startswith("{"):
                                cres = extract_balanced(ts, 0)
                                if cres:
                                    alignat_cols, ep = cres
                                    t = ts[ep:]
                    if k == end_i:
                        t = re.sub(rf"\\end\{{{re.escape(env)}\}}\s*$", "", t)
                    inner_texts.append(t)
                m_tex, disp_num, _, inline_tagged = _process_math_env(
                    env, inner_texts, counters, block_id, alignat_cols=alignat_cols
                )
                if disp_num and not inline_tagged:
                    tag_num = disp_num[1:-1] if (disp_num.startswith("(") and disp_num.endswith(")")) else disp_num
                    parts.append(f"$$ \\tag{{{tag_num}}} {m_tex} $$")
                else:
                    parts.append(f"$$ {m_tex} $$")
                i = end_i + 1
                continue

            if env in _LIST_ENVS and depth < 4:
                flush_text()
                sub_inner = [norm_lines[k] for k in range(i + 1, end_i)]
                sub_items = _parse_list_items(sub_inner, counters, block_id, env=env, depth=depth + 1)
                if sub_items:
                    bullet_lines = [
                        f"\\quad {idx + 1}. {st}" if env == "enumerate" else f"\\quad • {st}"
                        for idx, st in enumerate(sub_items)
                    ]
                    parts.append("\n" + "\n".join(bullet_lines))
                i = end_i + 1
                continue

        if _is_skippable_line(stripped):
            i += 1
            continue
        text_buf.append(stripped)
        i += 1

    flush_text()
    return " ".join(p for p in parts if p).strip()


def _parse_list_items(
    inner_lines: list[SourceLine],
    counters: _CounterState | None = None,
    block_id: str = "",
    env: str = "itemize",
    depth: int = 0,
) -> list[str]:
    if counters is None:
        counters = _CounterState()
    ordered = env == "enumerate"
    items_raw: list[tuple[str, list[SourceLine]]] = []
    cur_label = ""
    cur_lines: list[SourceLine] = []
    nested_list_depth = 0
    started = False
    open_list_re = re.compile(r"\\begin\{(?:itemize|enumerate|description)\}")
    close_list_re = re.compile(r"\\end\{(?:itemize|enumerate|description)\}")

    for sl in inner_lines:
        code = strip_tex_comment(sl.text)
        txt = code.strip()
        if not txt:
            continue
        # Strip leading enumitem option like [label=(\roman*)] before first \item
        if not started and txt.startswith("["):
            bres = _extract_balanced_bracket(txt, 0)
            if bres:
                rem = txt[bres[1] :].strip()
                if not rem:
                    continue
                txt = rem
                sl = SourceLine(sl.file, sl.line, rem)

        if nested_list_depth == 0 and re.match(r"^\\item(?:\b|\[)", txt):
            if started:
                items_raw.append((cur_label, cur_lines))
            started = True
            cur_label = ""
            cur_lines = []
            rest_pos = 5  # len("\\item")
            while rest_pos < len(txt) and txt[rest_pos].isspace():
                rest_pos += 1
            if rest_pos < len(txt) and txt[rest_pos] == "[":
                bres = _extract_balanced_bracket(txt, rest_pos)
                if bres:
                    cur_label = bres[0].strip()
                    rest_pos = bres[1]
            rest = txt[rest_pos:].strip()
            if rest:
                cur_lines.append(SourceLine(sl.file, sl.line, rest))
                nested_list_depth += len(open_list_re.findall(rest)) - len(close_list_re.findall(rest))
                nested_list_depth = max(0, nested_list_depth)
        else:
            if not started:
                # Lines before first \item (e.g. \setlength{\itemsep}{...})
                if _is_skippable_line(txt):
                    continue
                started = True
            cur_lines.append(sl)
            nested_list_depth += len(open_list_re.findall(code)) - len(close_list_re.findall(code))
            nested_list_depth = max(0, nested_list_depth)

    if started and (cur_lines or cur_label):
        items_raw.append((cur_label, cur_lines))

    rendered: list[str] = []
    for idx, (lbl, lines_grp) in enumerate(items_raw, start=1):
        txt_item = _render_list_item_lines(
            lines_grp,
            counters,
            block_id,
            item_prefix=lbl,
            item_index=idx,
            ordered=ordered,
            depth=depth,
        )
        if txt_item:
            rendered.append(txt_item)
    return rendered


def _parse_block_sequence(
    lines: list[SourceLine],
    counters: _CounterState,
    toc: list[dict[str, Any]],
    allow_headings: bool = True,
    _pre_split: bool = True,
) -> list[dict[str, Any]]:
    if _pre_split:
        lines = _split_inline_display_math(lines)
    blocks: list[dict[str, Any]] = []
    i = 0
    n = len(lines)

    while i < n:
        sl = lines[i]
        cleaned = strip_tex_comment(sl.text)
        stripped = cleaned.strip()

        if _is_skippable_line(stripped):
            i += 1
            continue

        # Multi-line {\ctexset{...}} or \graphicspath{...} config blocks
        if _SKIP_BRACE_BLOCK_RE.match(stripped):
            end_i = _find_brace_block_end(lines, i)
            i = end_i + 1
            continue

        # Standalone \includegraphics / \includesvg (e.g. cover/declaration PDFs or centerlined figures)
        if _is_standalone_graphics_line(stripped):
            imgs = _extract_includegraphics(stripped)
            if imgs:
                bid = counters.next_id()
                blocks.append(
                    {
                        "id": bid,
                        "kind": "figure",
                        "number": "",
                        "caption": "",
                        "images": imgs,
                        "labels": [],
                        "isCover": True,
                        "file": sl.file,
                        "lineStart": sl.line,
                        "lineEnd": sl.line,
                        "rawTex": sl.text,
                    }
                )
                i += 1
                continue

        # 1. Headings
        if allow_headings:
            mh = _HEADING_RE.match(cleaned)
            if mh:
                cmd = mh.group(1)
                starred = bool(mh.group(2))
                res = extract_balanced(cleaned, mh.end() - 1)
                end_i = i
                buf = cleaned
                while res is None and end_i + 1 < n:
                    end_i += 1
                    buf += "\n" + strip_tex_comment(lines[end_i].text)
                    res = extract_balanced(buf, mh.end() - 1)
                title = _clean_outside_math(res[0].strip() if res else stripped)
                labels = [lb.strip() for lb in _LABEL_RE.findall(buf) if lb.strip()]
                while end_i + 1 < n and re.match(r"^\s*\\label\{[^}]+\}\s*$", strip_tex_comment(lines[end_i + 1].text)):
                    end_i += 1
                    labels.extend(lb.strip() for lb in _LABEL_RE.findall(lines[end_i].text) if lb.strip())

                level_map = {"chapter": 1, "section": 2, "subsection": 3, "subsubsection": 4, "paragraph": 5}
                level = level_map[cmd]
                num_str = ""
                bare_num = ""
                if not starred and cmd != "paragraph":
                    if cmd == "chapter":
                        counters.chapter += 1
                        counters.section = counters.subsection = counters.subsubsection = 0
                        bare_num = str(counters.chapter)
                        num_str = f"第 {counters.chapter} 章"
                    elif cmd == "section":
                        counters.section += 1
                        counters.subsection = counters.subsubsection = 0
                        bare_num = f"{counters.chapter}.{counters.section}" if counters.chapter else f"{counters.section}"
                        num_str = bare_num
                    elif cmd == "subsection":
                        counters.subsection += 1
                        counters.subsubsection = 0
                        bare_num = (
                            f"{counters.chapter}.{counters.section}.{counters.subsection}"
                            if counters.chapter
                            else f"{counters.section}.{counters.subsection}"
                        )
                        num_str = bare_num
                    elif cmd == "subsubsection":
                        counters.subsubsection += 1
                        bare_num = (
                            f"{counters.chapter}.{counters.section}.{counters.subsection}.{counters.subsubsection}"
                            if counters.chapter
                            else f"{counters.section}.{counters.subsection}.{counters.subsubsection}"
                        )
                        num_str = bare_num
                bid = counters.next_id()
                anchor_id = f"sec_{bid}"
                for lb in labels:
                    counters.register_label(lb, bare_num or title, cmd, anchor_id, name=title)

                raw_tex = "\n".join(lines[k].text for k in range(i, end_i + 1))
                blocks.append(
                    {
                        "id": bid,
                        "kind": "heading",
                        "level": level,
                        "number": num_str,
                        "title": title,
                        "anchorId": anchor_id,
                        "file": sl.file,
                        "lineStart": sl.line,
                        "lineEnd": lines[end_i].line,
                        "rawTex": raw_tex,
                    }
                )
                if level <= 3:
                    toc.append({"id": anchor_id, "level": level, "number": num_str, "title": title})
                i = end_i + 1
                continue

        # 2. Display math \[ ... \] or $$ ... $$
        if stripped.startswith("\\[") or stripped.startswith("$$"):
            delim_open = "\\[" if stripped.startswith("\\[") else "$$"
            delim_close = "\\]" if delim_open == "\\[" else "$$"
            end_i = i
            collected = [cleaned]
            if delim_close not in stripped[2:]:
                while end_i + 1 < n:
                    end_i += 1
                    nxt = strip_tex_comment(lines[end_i].text)
                    collected.append(nxt)
                    if delim_close in nxt:
                        break
            joined = "\n".join(collected)
            start_pos = joined.find(delim_open) + 2
            end_pos = joined.rfind(delim_close)
            inner = joined[start_pos:end_pos] if end_pos > start_pos else joined[start_pos:]
            bid = counters.next_id()
            cleaned_math, disp_num, labels, _ = _process_math_env(delim_open, [inner], counters, bid)
            raw_tex = "\n".join(lines[k].text for k in range(i, end_i + 1))
            blocks.append(
                {
                    "id": bid,
                    "kind": "math",
                    "tex": cleaned_math,
                    "number": disp_num,
                    "labels": labels,
                    "file": sl.file,
                    "lineStart": sl.line,
                    "lineEnd": lines[end_i].line,
                    "rawTex": raw_tex,
                }
            )
            i = end_i + 1
            continue

        # 3. Environments \begin{env}
        me = _BEGIN_ENV_RE.match(stripped)
        if me:
            env = me.group(1)
            end_i = _find_matching_end(lines, i, env)
            raw_tex = "\n".join(lines[k].text for k in range(i, end_i + 1))
            if len(raw_tex) > 4000:
                raw_tex = raw_tex[:4000] + "\n... (truncated)"

            if env in _VERBATIM_ENVS:
                i = end_i + 1
                continue

            if env == "subequations":
                prev_parent, prev_letter = counters.subeq_parent, counters.subeq_letter
                counters.equation += 1
                counters.subeq_parent = counters.equation
                counters.subeq_letter = 0
                rest_first = me.group(2).strip()
                sub_lines: list[SourceLine] = []
                if rest_first:
                    sub_lines.append(SourceLine(sl.file, sl.line, rest_first))
                for k in range(i + 1, end_i):
                    sub_lines.append(lines[k])
                if end_i > i:
                    tail = re.sub(r"\\end\{subequations\}.*$", "", strip_tex_comment(lines[end_i].text)).strip()
                    if tail:
                        sub_lines.append(SourceLine(lines[end_i].file, lines[end_i].line, tail))
                parent_labels, sub_lines = _extract_direct_labels(sub_lines)
                sub_blocks = _parse_block_sequence(sub_lines, counters, toc, allow_headings=False, _pre_split=False)
                first_target = sub_blocks[0]["id"] if sub_blocks else ""
                for lb in parent_labels:
                    counters.register_label(lb, str(counters.subeq_parent), "equation", first_target)
                blocks.extend(sub_blocks)
                counters.subeq_parent, counters.subeq_letter = prev_parent, prev_letter
                i = end_i + 1
                continue

            if env in _MATH_ENVS:
                inner_texts: list[str] = []
                alignat_cols = ""
                for k in range(i, end_i + 1):
                    t = strip_tex_comment(lines[k].text)
                    if k == i:
                        t = re.sub(rf"^\s*\\begin\{{{re.escape(env)}\}}", "", t)
                        if env.rstrip("*") == "alignat":
                            ts = t.lstrip()
                            if ts.startswith("{"):
                                cres = extract_balanced(ts, 0)
                                if cres:
                                    alignat_cols, ep = cres
                                    t = ts[ep:]
                    if k == end_i:
                        t = re.sub(rf"\\end\{{{re.escape(env)}\}}\s*$", "", t)
                    inner_texts.append(t)
                bid = counters.next_id()
                cleaned_math, num_str, labels, _ = _process_math_env(
                    env, inner_texts, counters, bid, alignat_cols=alignat_cols
                )
                blocks.append(
                    {
                        "id": bid,
                        "kind": "math",
                        "tex": cleaned_math,
                        "number": num_str,
                        "labels": labels,
                        "file": sl.file,
                        "lineStart": sl.line,
                        "lineEnd": lines[end_i].line,
                        "rawTex": raw_tex,
                    }
                )
                i = end_i + 1
                continue

            if env in counters.theorem_envs:
                spec = counters.theorem_envs[env]
                rest_first = me.group(2).strip()
                opt_title = ""
                if rest_first.startswith("["):
                    b_opt = _extract_balanced_bracket(rest_first, 0)
                    if b_opt:
                        opt_title = _clean_outside_math(b_opt[0].strip())
                        rest_first = rest_first[b_opt[1] :].strip()
                inner_lines: list[SourceLine] = []
                if rest_first:
                    inner_lines.append(SourceLine(sl.file, sl.line, rest_first))
                for k in range(i + 1, end_i):
                    inner_lines.append(lines[k])
                if end_i > i:
                    tail = re.sub(rf"\\end\{{{re.escape(env)}\}}.*$", "", strip_tex_comment(lines[end_i].text)).strip()
                    if tail:
                        inner_lines.append(SourceLine(lines[end_i].file, lines[end_i].line, tail))

                direct_labels, body_inner = _extract_direct_labels(inner_lines)
                label_name = str(spec["title"])
                bid = counters.next_id()
                if spec["numbered"]:
                    ctr_key = str(spec["counter"])
                    counters.theorem[ctr_key] = counters.theorem.get(ctr_key, 0) + 1
                    aux_num = counters.aux_num_for(direct_labels)
                    thm_num = aux_num or str(counters.theorem[ctr_key])
                    num_str = f"{label_name} {thm_num}"
                    for lb in direct_labels:
                        counters.register_label(lb, thm_num, env, bid, name=opt_title or num_str)
                else:
                    num_str = label_name
                    for lb in direct_labels:
                        counters.register_label(lb, "", env, bid, name=opt_title or num_str)
                if opt_title:
                    num_str = f"{num_str}（{opt_title}）"

                sub_blocks = _parse_block_sequence(body_inner, counters, toc, allow_headings=False, _pre_split=False)
                blocks.append(
                    {
                        "id": bid,
                        "kind": "theorem",
                        "env": env,
                        "title": num_str,
                        "children": sub_blocks,
                        "file": sl.file,
                        "lineStart": sl.line,
                        "lineEnd": lines[end_i].line,
                        "rawTex": raw_tex,
                    }
                )
                i = end_i + 1
                continue

            if env in _FIGURE_ENVS:
                joined = "\n".join(strip_tex_comment(lines[k].text) for k in range(i, end_i + 1))
                caption = _clean_outside_math(_extract_cmd_arg(joined, "caption") or "")
                labels = [lb.strip() for lb in _LABEL_RE.findall(joined) if lb.strip()]
                images = _extract_includegraphics(joined)
                counters.figure += 1
                fig_num = counters.aux_num_for(labels) or str(counters.figure)
                num_str = f"图 {fig_num}"
                bid = counters.next_id()
                for lb in labels:
                    counters.register_label(lb, fig_num, "figure", bid, name=caption)
                blocks.append(
                    {
                        "id": bid,
                        "kind": "figure",
                        "number": num_str,
                        "caption": caption,
                        "images": images,
                        "labels": labels,
                        "isCover": False,
                        "file": sl.file,
                        "lineStart": sl.line,
                        "lineEnd": lines[end_i].line,
                        "rawTex": raw_tex,
                    }
                )
                i = end_i + 1
                continue

            if env in _TABLE_ENVS:
                joined = "\n".join(strip_tex_comment(lines[k].text) for k in range(i, end_i + 1))
                caption = _clean_outside_math(_extract_cmd_arg(joined, "caption") or "")
                labels = [lb.strip() for lb in _LABEL_RE.findall(joined) if lb.strip()]
                rows = _parse_tabular(joined)
                counters.table += 1
                tab_num = counters.aux_num_for(labels) or str(counters.table)
                num_str = f"表 {tab_num}"
                bid = counters.next_id()
                for lb in labels:
                    counters.register_label(lb, tab_num, "table", bid, name=caption)
                blocks.append(
                    {
                        "id": bid,
                        "kind": "table",
                        "number": num_str,
                        "caption": caption,
                        "rows": rows,
                        "labels": labels,
                        "file": sl.file,
                        "lineStart": sl.line,
                        "lineEnd": lines[end_i].line,
                        "rawTex": raw_tex,
                    }
                )
                i = end_i + 1
                continue

            if env in {"algorithm", "algorithm*"}:
                joined = "\n".join(strip_tex_comment(lines[k].text) for k in range(i, end_i + 1))
                caption = _clean_outside_math(_extract_cmd_arg(joined, "caption") or "")
                labels = [lb.strip() for lb in _LABEL_RE.findall(joined) if lb.strip()]
                algo_lines = _parse_algorithm_lines(joined)
                counters.algorithm += 1
                alg_num = counters.aux_num_for(labels) or str(counters.algorithm)
                num_str = f"算法 {alg_num}"
                bid = counters.next_id()
                for lb in labels:
                    counters.register_label(lb, alg_num, "algorithm", bid, name=caption)
                blocks.append(
                    {
                        "id": bid,
                        "kind": "algorithm",
                        "number": num_str,
                        "caption": caption,
                        "lines": algo_lines,
                        "labels": labels,
                        "file": sl.file,
                        "lineStart": sl.line,
                        "lineEnd": lines[end_i].line,
                        "rawTex": raw_tex,
                    }
                )
                i = end_i + 1
                continue

            if env in _LIST_ENVS:
                rest_first = me.group(2).strip()
                inner_lines = []
                if rest_first:
                    inner_lines.append(SourceLine(sl.file, sl.line, rest_first))
                for k in range(i + 1, end_i):
                    inner_lines.append(lines[k])
                if end_i > i:
                    tail = re.sub(rf"\\end\{{{re.escape(env)}\}}.*$", "", strip_tex_comment(lines[end_i].text)).strip()
                    if tail:
                        inner_lines.append(SourceLine(lines[end_i].file, lines[end_i].line, tail))
                bid = counters.next_id()
                items = _parse_list_items(inner_lines, counters, bid, env=env)
                blocks.append(
                    {
                        "id": bid,
                        "kind": "list",
                        "ordered": env == "enumerate",
                        "items": items,
                        "file": sl.file,
                        "lineStart": sl.line,
                        "lineEnd": lines[end_i].line,
                        "rawTex": raw_tex,
                    }
                )
                i = end_i + 1
                continue

            if env == "abstract":
                inner_lines = [lines[k] for k in range(i + 1, end_i)]
                sub_blocks = _parse_block_sequence(inner_lines, counters, toc, allow_headings=False, _pre_split=False)
                bid = counters.next_id()
                blocks.append(
                    {
                        "id": bid,
                        "kind": "abstract",
                        "title": "摘要",
                        "children": sub_blocks,
                        "file": sl.file,
                        "lineStart": sl.line,
                        "lineEnd": lines[end_i].line,
                        "rawTex": raw_tex,
                    }
                )
                i = end_i + 1
                continue

            if env == "titlepage":
                i = end_i + 1
                continue
            inner_lines = [lines[k] for k in range(i + 1, end_i)]
            sub_blocks = _parse_block_sequence(inner_lines, counters, toc, allow_headings=allow_headings, _pre_split=False)
            blocks.extend(sub_blocks)
            i = end_i + 1
            continue

        # 4. Normal paragraph
        para_lines: list[SourceLine] = []
        end_i = i
        while end_i < n:
            cur_sl = lines[end_i]
            cur_clean = strip_tex_comment(cur_sl.text)
            cur_strip = cur_clean.strip()
            if not cur_strip:
                break
            if end_i > i:
                if _is_skippable_line(cur_strip):
                    break
                if _SKIP_BRACE_BLOCK_RE.match(cur_strip):
                    break
                if _is_standalone_graphics_line(cur_strip):
                    break
                if allow_headings and _HEADING_RE.match(cur_clean):
                    break
                if _BEGIN_ENV_RE.match(cur_strip):
                    break
                if cur_strip.startswith("\\[") or cur_strip.startswith("$$"):
                    break
            para_lines.append(SourceLine(cur_sl.file, cur_sl.line, cur_clean))
            end_i += 1

        if para_lines:
            text_joined = " ".join(p.text.strip() for p in para_lines).strip()
            labels = [lb.strip() for lb in _LABEL_RE.findall(text_joined) if lb.strip()]
            text_joined = _LABEL_RE.sub("", text_joined).strip()
            text_joined = _clean_outside_math(text_joined)
            if text_joined:
                bid = counters.next_id()
                for lb in labels:
                    counters.register_label(lb, "", "", bid)
                raw_tex = "\n".join(lines[k].text for k in range(i, i + len(para_lines)))
                blocks.append(
                    {
                        "id": bid,
                        "kind": "paragraph",
                        "text": text_joined,
                        "labels": labels,
                        "file": sl.file,
                        "lineStart": sl.line,
                        "lineEnd": lines[i + len(para_lines) - 1].line,
                        "rawTex": raw_tex,
                    }
                )
            i += len(para_lines)
        else:
            i += 1

    return blocks


def _collect_cited_keys(body_text: str) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for m in _CITE_KEYS_RE.finditer(body_text):
        for k in m.group(1).split(","):
            key = k.strip()
            if key and key not in seen:
                seen.add(key)
                ordered.append(key)
    return ordered


def collect_paper_tex_files(main_path: str | Path) -> list[str]:
    """Resolve main_path and traverse \\input/\\include directives to collect unique relative POSIX .tex paths."""
    resolved_main = resolve_main_tex(main_path)
    paper_dir = resolved_main.parent.resolve()
    collected: set[str] = {resolved_main.name}
    seen_paths: set[Path] = set()

    def _walk(tex_path: Path, depth: int) -> None:
        if depth > 8:
            return
        cur = tex_path.resolve()
        if cur in seen_paths or not cur.is_file():
            return
        seen_paths.add(cur)
        try:
            rel_file = cur.relative_to(paper_dir).as_posix()
        except ValueError:
            rel_file = cur.name
        collected.add(rel_file)
        try:
            raw_lines = cur.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return
        for ln_text in raw_lines:
            m_in = _INPUT_RE.match(ln_text)
            if not m_in:
                continue
            inc = m_in.group(1).strip()
            inc_path = paper_dir / inc
            if not inc_path.suffix:
                inc_path = inc_path.with_suffix(".tex")
            if not inc_path.is_file():
                alt = cur.parent / inc
                if not alt.suffix:
                    alt = alt.with_suffix(".tex")
                if alt.is_file():
                    inc_path = alt
            if inc_path.is_file():
                _walk(inc_path, depth + 1)

    _walk(resolved_main, 0)
    return sorted(collected)


def parse_blocks_with_overrides(main_path: Path, overrides: dict[str, str]) -> list[dict[str, Any]]:
    """Parse LaTeX body blocks using overrides mapping relative POSIX file paths to raw text."""
    resolved_main = main_path.resolve()
    paper_dir = resolved_main.parent.resolve()
    raw_main = overrides.get(resolved_main.name)
    if raw_main is None:
        try:
            raw_main = resolved_main.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raw_main = ""
    m_doc = _BEGIN_DOC_RE.search(raw_main)
    preamble = _expand_preamble_text(paper_dir, raw_main[: m_doc.start()] if m_doc else "")
    theorem_envs = extract_theorem_envs(preamble)
    body_lines = _expand_body_lines(paper_dir, resolved_main, overrides=overrides)
    counters = _CounterState(theorem_envs=theorem_envs)
    toc: list[dict[str, Any]] = []
    return _parse_block_sequence(body_lines, counters, toc, allow_headings=True)


def parse_latex_paper(target: str | Path) -> dict[str, Any]:
    main_path = resolve_main_tex(target)
    paper_dir = main_path.parent.resolve()
    raw_text = main_path.read_text(encoding="utf-8", errors="replace")

    m_doc = _BEGIN_DOC_RE.search(raw_text)
    raw_preamble = raw_text[: m_doc.start()] if m_doc else ""
    preamble = _expand_preamble_text(paper_dir, raw_preamble)
    macros = extract_macros(preamble)
    theorem_envs = extract_theorem_envs(preamble)
    title = (_extract_cmd_arg(preamble + raw_text[:4000], "title") or main_path.stem).strip()
    title = re.sub(r"\\\\", " ", title)

    body_lines = _expand_body_lines(paper_dir, main_path)
    body_joined = "\n".join(sl.text for sl in body_lines)
    bib_map = parse_bib_files(paper_dir, preamble, body_joined)
    graphics_paths = extract_graphics_paths(preamble, body_joined)
    aux_labels, aux_types, aux_pages, aux_names = _parse_aux_labels(paper_dir, main_path)

    counters = _CounterState(
        aux_labels=aux_labels,
        aux_types=aux_types,
        aux_pages=aux_pages,
        aux_names=aux_names,
        theorem_envs=theorem_envs,
    )
    toc: list[dict[str, Any]] = []
    blocks = _parse_block_sequence(body_lines, counters, toc, allow_headings=True)

    # Merge any remaining authoritative .aux labels (e.g. from custom macros or skipped sections)
    for k, v in aux_labels.items():
        if k not in counters.labels:
            counters.labels[k] = v
    for k, v in aux_types.items():
        if k not in counters.label_types:
            counters.label_types[k] = v
    for k, v in aux_pages.items():
        if k not in counters.label_pages:
            counters.label_pages[k] = v
    for k, v in aux_names.items():
        if k not in counters.label_names:
            counters.label_names[k] = v

    cited_keys = _collect_cited_keys(body_joined)
    bib_entries = [bib_map[k] for k in cited_keys if k in bib_map]
    if bib_entries:
        bid = counters.next_id()
        anchor_id = f"sec_{bid}"
        blocks.append(
            {
                "id": bid,
                "kind": "bibliography",
                "title": "参考文献",
                "anchorId": anchor_id,
                "entries": bib_entries,
                "file": main_path.name,
                "lineStart": body_lines[-1].line if body_lines else 1,
                "lineEnd": body_lines[-1].line if body_lines else 1,
                "rawTex": "\\printbibliography",
            }
        )
        toc.append({"id": anchor_id, "level": 1, "number": "", "title": "参考文献"})

    is_cjk = bool(re.search(r"[\u4e00-\u9fff]", title + body_joined[:3000]))

    return {
        "texPath": str(main_path),
        "paperDir": str(paper_dir),
        "mainFile": main_path.name,
        "title": title,
        "mtime": main_path.stat().st_mtime,
        "isCjk": is_cjk,
        "macros": macros,
        "graphicsPaths": graphics_paths,
        "labels": counters.labels,
        "labelTypes": counters.label_types,
        "labelPages": counters.label_pages,
        "labelNames": counters.label_names,
        "labelTargets": counters.label_targets,
        "bib": bib_map,
        "toc": toc,
        "blocks": blocks,
        "stats": {
            "lines": len(body_lines),
            "blocks": len(blocks),
            "headings": len(toc),
            "equations": counters.equation,
            "figures": counters.figure,
            "tables": counters.table,
            "algorithms": counters.algorithm,
            "bib": len(bib_map),
        },
    }
