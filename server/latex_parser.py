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
_INCLUDEGRAPHICS_RE = re.compile(r"\\includegraphics(?:\[[^\]]*\])?\{([^}]+)\}")
_MATH_OP_RE = re.compile(r"\\DeclareMathOperator(\*)?\{\\([A-Za-z]+)\}\{")
_NEWCMD_RE = re.compile(
    r"\\(?:newcommand|renewcommand|providecommand)(\*)?\{\\([A-Za-z]+)\}(?:\[(\d+)\])?(?:\[[^\]]*\])?\{"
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
    "proof": "证明",
}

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
        name = m.group(2)
        res = extract_balanced(clean, m.end() - 1)
        if not res:
            pos = m.end()
            continue
        body, next_pos = res
        pos = next_pos
        if name in _SKIP_MACRO_NAMES:
            continue
        body_s = body.strip()
        if not body_s or _NON_MATH_BODY_RE.search(body_s):
            continue
        macros["\\" + name] = body_s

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
    if re.match(r"^\\(label|setlength|setcounter|floatplacement|addtocontents|newgeometry|pagenumbering|ctexset|hypersetup)\b", stripped):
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


def _clean_math_tex(env: str, inner_lines: list[str]) -> tuple[str, list[str], bool]:
    joined = "\n".join(strip_tex_comment(x) for x in inner_lines)
    labels = _LABEL_RE.findall(joined)
    has_nonumber = bool(re.search(r"\\(?:nonumber|notag)\b", joined))
    cleaned = _LABEL_RE.sub("", joined)
    cleaned = re.sub(r"\\(?:nonumber|notag)\b", "", cleaned)
    cleaned = re.sub(r"\\tag\{[^}]*\}", "", cleaned)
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
    m_begin = re.search(r"\\begin\{(tabular\*?|tabularx)\}", block_text)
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

    # tabular* / tabularx have an extra width argument {width}
    if env_name in {"tabular*", "tabularx"}:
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

    # Replace \shortstack{...} before splitting on \\
    body = _replace_cmd_balanced(body, "shortstack", lambda inner: re.sub(r"\s*\\\\\s*", "\n", inner.strip()))

    has_midrule = "\\midrule" in body
    header_done = not has_midrule
    rows: list[dict[str, Any]] = []

    raw_rows = re.split(r"\\\\(?:\[[^\]]*\])?", body)
    for r in raw_rows:
        if "\\midrule" in r:
            # Lines before \midrule belong to header; strip rule macros and mark header done
            pass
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


def _parse_list_items(inner_lines: list[SourceLine]) -> list[str]:
    items: list[str] = []
    cur: list[str] = []
    for sl in inner_lines:
        txt = strip_tex_comment(sl.text).strip()
        if not txt:
            continue
        if txt.startswith("\\item"):
            if cur:
                items.append(_clean_outside_math(" ".join(cur).strip()))
                cur = []
            rest = re.sub(r"^\\item(?:\[[^\]]*\])?\s*", "", txt)
            if rest:
                cur.append(rest)
        else:
            cur.append(txt)
    if cur:
        items.append(_clean_outside_math(" ".join(cur).strip()))
    return items


class _CounterState:
    def __init__(self) -> None:
        self.chapter = 0
        self.section = 0
        self.subsection = 0
        self.subsubsection = 0
        self.equation = 0
        self.figure = 0
        self.table = 0
        self.algorithm = 0
        self.theorem: dict[str, int] = {}
        self.labels: dict[str, str] = {}
        self.label_targets: dict[str, str] = {}
        self.block_seq = 0

    def next_id(self) -> str:
        self.block_seq += 1
        return f"blk_{self.block_seq}"


def _parse_block_sequence(
    lines: list[SourceLine],
    counters: _CounterState,
    toc: list[dict[str, Any]],
    allow_headings: bool = True,
) -> list[dict[str, Any]]:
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

        # Multi-line {\ctexset{...}} or \ctexset{...} style-config blocks
        if re.match(r"^\{?\s*\\(?:ctexset|hypersetup|geometry|fancyhf)\b", stripped):
            end_i = _find_brace_block_end(lines, i)
            i = end_i + 1
            continue

        # Standalone \includegraphics (e.g. cover/declaration PDFs)
        if re.match(r"^(?:\\noindent\s*)?\\includegraphics(?:\[[^\]]*\])?\{[^}]+\}\s*$", stripped):
            imgs = _INCLUDEGRAPHICS_RE.findall(stripped)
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
                labels = _LABEL_RE.findall(buf)
                if end_i + 1 < n and _LABEL_RE.match(strip_tex_comment(lines[end_i + 1].text).strip()):
                    end_i += 1
                    labels.extend(_LABEL_RE.findall(lines[end_i].text))

                level_map = {"chapter": 1, "section": 2, "subsection": 3, "subsubsection": 4, "paragraph": 5}
                level = level_map[cmd]
                num_str = ""
                if not starred and cmd != "paragraph":
                    if cmd == "chapter":
                        counters.chapter += 1
                        counters.section = counters.subsection = counters.subsubsection = 0
                        num_str = f"第 {counters.chapter} 章"
                    elif cmd == "section":
                        counters.section += 1
                        counters.subsection = counters.subsubsection = 0
                        num_str = f"{counters.chapter}.{counters.section}" if counters.chapter else f"{counters.section}"
                    elif cmd == "subsection":
                        counters.subsection += 1
                        counters.subsubsection = 0
                        num_str = (
                            f"{counters.chapter}.{counters.section}.{counters.subsection}"
                            if counters.chapter
                            else f"{counters.section}.{counters.subsection}"
                        )
                    elif cmd == "subsubsection":
                        counters.subsubsection += 1
                        num_str = (
                            f"{counters.chapter}.{counters.section}.{counters.subsection}.{counters.subsubsection}"
                            if counters.chapter
                            else f"{counters.section}.{counters.subsection}.{counters.subsubsection}"
                        )
                bid = counters.next_id()
                anchor_id = f"sec_{bid}"
                for lb in labels:
                    counters.labels[lb] = num_str or title
                    counters.label_targets[lb] = anchor_id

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
            cleaned_math, labels, _ = _clean_math_tex("equation*", [inner])
            bid = counters.next_id()
            for lb in labels:
                counters.label_targets[lb] = bid
            raw_tex = "\n".join(lines[k].text for k in range(i, end_i + 1))
            blocks.append(
                {
                    "id": bid,
                    "kind": "math",
                    "tex": cleaned_math,
                    "number": "",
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

            if env in _MATH_ENVS:
                inner_texts: list[str] = []
                for k in range(i, end_i + 1):
                    t = strip_tex_comment(lines[k].text)
                    if k == i:
                        t = re.sub(rf"^\s*\\begin\{{{re.escape(env)}\}}", "", t)
                    if k == end_i:
                        t = re.sub(rf"\\end\{{{re.escape(env)}\}}\s*$", "", t)
                    inner_texts.append(t)
                cleaned_math, labels, numbered = _clean_math_tex(env, inner_texts)
                bid = counters.next_id()
                num_str = ""
                if numbered:
                    counters.equation += 1
                    num_str = f"({counters.equation})"
                    for lb in labels:
                        counters.labels[lb] = f"式 ({counters.equation})"
                for lb in labels:
                    counters.label_targets[lb] = bid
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

            if env in _THEOREM_ENVS:
                rest_first = me.group(2).strip()
                opt_title = ""
                if rest_first.startswith("["):
                    m_opt = re.match(r"^\[([^\]]*)\](.*)$", rest_first)
                    if m_opt:
                        opt_title = m_opt.group(1).strip()
                        rest_first = m_opt.group(2).strip()
                inner_lines: list[SourceLine] = []
                if rest_first:
                    inner_lines.append(SourceLine(sl.file, sl.line, rest_first))
                for k in range(i + 1, end_i):
                    inner_lines.append(lines[k])
                if end_i > i:
                    tail = re.sub(rf"\\end\{{{re.escape(env)}\}}.*$", "", strip_tex_comment(lines[end_i].text)).strip()
                    if tail:
                        inner_lines.append(SourceLine(lines[end_i].file, lines[end_i].line, tail))

                env_body = "\n".join(strip_tex_comment(x.text) for x in inner_lines)
                labels = _LABEL_RE.findall(env_body)
                label_name = _THEOREM_ENVS[env]
                num_str = ""
                if env != "proof":
                    counters.theorem[env] = counters.theorem.get(env, 0) + 1
                    num_str = f"{label_name} {counters.theorem[env]}"
                    for lb in labels:
                        counters.labels[lb] = num_str
                else:
                    num_str = label_name
                if opt_title:
                    num_str = f"{num_str}（{opt_title}）"

                bid = counters.next_id()
                for lb in labels:
                    counters.label_targets[lb] = bid

                sub_blocks = _parse_block_sequence(inner_lines, counters, toc, allow_headings=False)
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

            if env in {"figure", "figure*"}:
                joined = "\n".join(strip_tex_comment(lines[k].text) for k in range(i, end_i + 1))
                caption = _clean_outside_math(_extract_cmd_arg(joined, "caption") or "")
                labels = _LABEL_RE.findall(joined)
                images = _INCLUDEGRAPHICS_RE.findall(joined)
                counters.figure += 1
                num_str = f"图 {counters.figure}"
                bid = counters.next_id()
                for lb in labels:
                    counters.labels[lb] = num_str
                    counters.label_targets[lb] = bid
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

            if env in {"table", "table*"}:
                joined = "\n".join(strip_tex_comment(lines[k].text) for k in range(i, end_i + 1))
                caption = _clean_outside_math(_extract_cmd_arg(joined, "caption") or "")
                labels = _LABEL_RE.findall(joined)
                rows = _parse_tabular(joined)
                counters.table += 1
                num_str = f"表 {counters.table}"
                bid = counters.next_id()
                for lb in labels:
                    counters.labels[lb] = num_str
                    counters.label_targets[lb] = bid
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
                labels = _LABEL_RE.findall(joined)
                algo_lines = _parse_algorithm_lines(joined)
                counters.algorithm += 1
                num_str = f"算法 {counters.algorithm}"
                bid = counters.next_id()
                for lb in labels:
                    counters.labels[lb] = num_str
                    counters.label_targets[lb] = bid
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

            if env in {"itemize", "enumerate"}:
                inner_lines = [lines[k] for k in range(i + 1, end_i)]
                items = _parse_list_items(inner_lines)
                bid = counters.next_id()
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
                sub_blocks = _parse_block_sequence(inner_lines, counters, toc, allow_headings=False)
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
            sub_blocks = _parse_block_sequence(inner_lines, counters, toc, allow_headings=allow_headings)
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
                if re.match(r"^\{?\s*\\(?:ctexset|hypersetup|geometry|fancyhf)\b", cur_strip):
                    break
                if re.match(r"^(?:\\noindent\s*)?\\includegraphics(?:\[[^\]]*\])?\{[^}]+\}\s*$", cur_strip):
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
            labels = _LABEL_RE.findall(text_joined)
            text_joined = _LABEL_RE.sub("", text_joined).strip()
            text_joined = _clean_outside_math(text_joined)
            if text_joined:
                bid = counters.next_id()
                for lb in labels:
                    counters.label_targets[lb] = bid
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
    body_lines = _expand_body_lines(paper_dir, resolved_main, overrides=overrides)
    counters = _CounterState()
    toc: list[dict[str, Any]] = []
    return _parse_block_sequence(body_lines, counters, toc, allow_headings=True)


def parse_latex_paper(target: str | Path) -> dict[str, Any]:
    main_path = resolve_main_tex(target)
    paper_dir = main_path.parent.resolve()
    raw_text = main_path.read_text(encoding="utf-8", errors="replace")

    m_doc = _BEGIN_DOC_RE.search(raw_text)
    preamble = raw_text[: m_doc.start()] if m_doc else ""
    macros = extract_macros(preamble)
    title = (_extract_cmd_arg(preamble + raw_text[:4000], "title") or main_path.stem).strip()
    title = re.sub(r"\\\\", " ", title)

    body_lines = _expand_body_lines(paper_dir, main_path)
    body_joined = "\n".join(sl.text for sl in body_lines)
    bib_map = parse_bib_files(paper_dir, preamble, body_joined)

    counters = _CounterState()
    toc: list[dict[str, Any]] = []
    blocks = _parse_block_sequence(body_lines, counters, toc, allow_headings=True)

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

    return {
        "texPath": str(main_path),
        "paperDir": str(paper_dir),
        "mainFile": main_path.name,
        "title": title,
        "mtime": main_path.stat().st_mtime,
        "macros": macros,
        "labels": counters.labels,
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
