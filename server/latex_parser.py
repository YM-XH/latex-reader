"""Fast structured LaTeX parser with BibTeX resolution, source line mapping, and KaTeX macros."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat
import threading
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from tikz_renderer import compute_tikz_hash, extract_tikz_preamble_subset


@dataclass(frozen=True)
class SourceLine:
    file: str
    line: int
    text: str


@dataclass
class MathContext:
    paired_delims: dict[str, tuple[str, str]] = field(default_factory=dict)
    opt_math_macros: dict[str, dict[str, Any]] = field(default_factory=dict)
    palette: dict[str, str] = field(default_factory=dict)
    symbol_math_macros: dict[str, str] = field(default_factory=dict)


_DOCCLASS_RE = re.compile(r"\\documentclass\b")
_BEGIN_DOC_RE = re.compile(r"\\begin\{document\}")
_END_DOC_RE = re.compile(r"\\end\{document\}")
_INPUT_RE = re.compile(r"^\s*\\(?:input|include)\{([^}]+)\}\s*(?:%.*)?$")
_INPUT_MULTILINE_RE = re.compile(r"(?m)^\s*\\(?:input|include)\{([^}]+)\}\s*(?:%.*)?$")
_HEADING_RE = re.compile(
    r"^\s*(?:\\(?:phantomsection|refstepcounter\{[^}]*\})\s*)*\\(part|chapter|section|subsection|subsubsection|paragraph|subparagraph)(\*)?(?:\[[^\]]*\])?\{"
)
_BEGIN_ENV_RE = re.compile(r"^\s*\\begin\{([A-Za-z0-9_*-]+)\}(.*)$")
_BEGIN_ENV_PREFIX_RE = re.compile(r"^\s*\\begin\{([A-Za-z0-9_*-]+)\}")
_LABEL_RE = re.compile(r"\\label\{([^}]+)\}")
_INCLUDEGRAPHICS_CMD_RE = re.compile(r"\\(?:includegraphics|includesvg)\*?")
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
    "listofalgorithms",
    "lstlistoflistings",
    "printindex",
    "makeindex",
    "printglossary",
    "printglossaries",
    "printnomenclature",
    "makenomenclature",
    "clearpage",
    "cleardoublepage",
    "newpage",
    "pagebreak",
    "frontmatter",
    "mainmatter",
    "backmatter",
    "appendix",
    "appendices",
    "centering",
    "raggedright",
    "raggedleft",
    "raggedbottom",
    "flushbottom",
    "onecolumn",
    "twocolumn",
    "noindent",
    "indent",
    "leavevmode",
    "sloppy",
    "fussy",
    "frenchspacing",
    "nonfrenchspacing",
    "printbibliography",
    "bibliography",
    "bibliographystyle",
    "addbibresource",
    "nocite",
    "bibsetup",
    "ExecuteBibliographyOptions",
    "DeclareBibliographyDriver",
    "DeclareFieldFormat",
    "DeclareNameAlias",
    "DefineBibliographyStrings",
    "pagestyle",
    "thispagestyle",
    "fancypagestyle",
    "fancyhf",
    "fancyhead",
    "fancyfoot",
    "fancyhfoffset",
    "headrule",
    "footrule",
    "lhead",
    "rhead",
    "chead",
    "lfoot",
    "rfoot",
    "cfoot",
    "vspace",
    "hspace",
    "vfill",
    "hfill",
    "needspace",
    "nopagebreak",
    "nolinebreak",
    "allowbreak",
    "samepage",
    "goodbreak",
    "filbreak",
    "eject",
    "enlargethispage",
    "suppressfloats",
    "markright",
    "markboth",
    "addcontentsline",
    "addtocontents",
    "selectfont",
    "smallskip",
    "medskip",
    "bigskip",
    "allowdisplaybreaks",
    "displaybreak",
    "FloatBarrier",
    "floatplacement",
    "floatstyle",
    "restylefloat",
    "newfloat",
    "floatname",
    "listof",
    "setlength",
    "addtolength",
    "settowidth",
    "settoheight",
    "settodepth",
    "setcounter",
    "addtocounter",
    "stepcounter",
    "refstepcounter",
    "phantomsection",
    "linespread",
    "setstretch",
    "singlespacing",
    "onehalfspacing",
    "doublespacing",
    "newgeometry",
    "restoregeometry",
    "geometry",
    "pagenumbering",
    "null",
    "begingroup",
    "endgroup",
    "ctexset",
    "xeCJKsetup",
    "xeCJKDeclareCharClass",
    "setmainfont",
    "setsansfont",
    "setmonofont",
    "setCJKmainfont",
    "setCJKsansfont",
    "setCJKmonofont",
    "newfontfamily",
    "newCJKfontfamily",
    "defaultfontfeatures",
    "CJKfamily",
    "CJKfontspec",
    "usefont",
    "fontencoding",
    "fontfamily",
    "fontseries",
    "fontshape",
    "fontsize",
    "makeatletter",
    "makeatother",
    "ExplSyntaxOn",
    "ExplSyntaxOff",
    "hypersetup",
    "urlstyle",
    "bookmarksetup",
    "pdfbookmark",
    "microtypesetup",
    "DisableLigatures",
    "SetProtrusion",
    "SetExpansion",
    "SetTracking",
    "graphicspath",
    "svgpath",
    "DeclareGraphicsExtensions",
    "includeonly",
    "includepdf",
    "IEEEpubidadjcol",
    "newtheorem",
    "newtheoremstyle",
    "theoremstyle",
    "declaretheorem",
    "declaretheoremstyle",
    "numberwithin",
    "counterwithin",
    "counterwithout",
    "crefname",
    "Crefname",
    "crefrangelabelformat",
    "crefmultiformat",
    "labelformat",
    "captionsetup",
    "subcaptionsetup",
    "DeclareCaptionFormat",
    "DeclareCaptionStyle",
    "DeclareCaptionLabelFormat",
    "DeclareCaptionLabelSeparator",
    "DeclareCaptionFont",
    "lstset",
    "lstdefinestyle",
    "lstdefinelanguage",
    "setminted",
    "usemintedstyle",
    "newminted",
    "tcbset",
    "tcbuselibrary",
    "newtcolorbox",
    "renewtcolorbox",
    "DeclareTColorBox",
    "tikzset",
    "pgfplotsset",
    "usetikzlibrary",
    "usepgfplotslibrary",
    "pgfdeclarelayer",
    "pgfsetlayers",
    "definecolor",
    "colorlet",
    "providecolor",
    "colorseries",
    "pagecolor",
    "nopagecolor",
    "newcommand",
    "renewcommand",
    "providecommand",
    "newenvironment",
    "renewenvironment",
    "DeclareRobustCommand",
    "NewDocumentCommand",
    "RenewDocumentCommand",
    "ProvideDocumentCommand",
    "DeclareMathOperator",
    "DeclarePairedDelimiter",
    "AtBeginDocument",
    "AtEndDocument",
    "AtBeginEnvironment",
    "AtEndEnvironment",
    "BeforeBeginEnvironment",
    "AfterEndEnvironment",
    "pretocmd",
    "apptocmd",
    "patchcmd",
    "xpatchcmd",
    "newcount",
    "newsavebox",
    "newlength",
    "newcounter",
    "newboolean",
    "setboolean",
    "newtoggle",
    "toggletrue",
    "togglefalse",
    "setlist",
    "setlistdepth",
    "renewlist",
    "newlist",
    "restartlist",
    "titleformat",
    "titlespacing",
    "titlecontents",
    "contentsmargin",
    "selectlanguage",
    "otherlanguage",
    "hyphenation",
    "normalmarginpar",
    "reversemarginpar",
    "index",
    "glossary",
    "nomenclature",
}

_FRONTMATTER_CMDS: dict[str, int] = {
    "title": 1,
    "subtitle": 1,
    "author": 1,
    "date": 1,
    "thanks": 1,
    "markboth": 2,
    "IEEEpubid": 1,
    "affil": 1,
    "affiliation": 1,
    "institute": 1,
    "keywords": 1,
    "keyword": 1,
}

_SKIP_MACRO_NAMES = {
    "chaptermark",
    "sectionmark",
    "headrulewidth",
    "footrulewidth",
    "headrule",
    "footrule",
    "arraystretch",
    "baselinestretch",
    "qedsymbol",
    "theequation",
    "thefigure",
    "thetable",
    "thechapter",
    "thesection",
    "thesubsection",
    "thepage",
    "proofname",
    "contentsname",
    "figurename",
    "tablename",
    "bibname",
    "refname",
    "topfraction",
    "bottomfraction",
    "textfraction",
    "floatpagefraction",
    "dblfloatpagefraction",
    "labelenumi",
    "labelenumii",
    "labelenumiii",
    "labelitemi",
    "labelitemii",
    "ynhei",
    "ynli",
    "ynsong",
    "ynxin",
    "ynarial",
}

_NON_MATH_BODY_RE = re.compile(
    r"\\(?:fontsize|selectfont|setCJK|setmainfont|setsansfont|setmonofont|fancy|markboth|ctexset|renewcommand|newcommand|hspace|vspace|rule|makebox|parbox|ifdefined|reflectbox|rotatebox|scalebox|resizebox|loop|repeat|foreach|leaders|offinterlineskip|linecnt|advance|newtcolorbox|makecell)\b"
)

_MATH_INNER_ENVS = {
    "matrix",
    "matrix*",
    "pmatrix",
    "pmatrix*",
    "bmatrix",
    "bmatrix*",
    "Bmatrix",
    "Bmatrix*",
    "vmatrix",
    "vmatrix*",
    "Vmatrix",
    "Vmatrix*",
    "smallmatrix",
    "smallmatrix*",
    "psmallmatrix",
    "psmallmatrix*",
    "bsmallmatrix",
    "bsmallmatrix*",
    "Bsmallmatrix",
    "Bsmallmatrix*",
    "vsmallmatrix",
    "vsmallmatrix*",
    "Vsmallmatrix",
    "Vsmallmatrix*",
    "cases",
    "dcases",
    "dcases*",
    "rcases",
    "rcases*",
    "drcases",
    "drcases*",
    "aligned",
    "alignedat",
    "gathered",
    "split",
    "array",
    "subarray",
    "multlined",
}

_NON_FI_IF_CMDS = {
    "iff",
    "ifthenelse",
    "ifdef",
    "ifundef",
    "ifcsdef",
    "ifcsundef",
    "ifstrempty",
    "ifstrequal",
    "ifblank",
    "ifnotblank",
    "ifnumcomp",
    "ifdimcomp",
    "ifboolexpr",
    "ifbool",
    "ifnumequal",
    "ifnumgreater",
    "ifnumless",
    "ifdimequal",
    "ifdimgreater",
    "ifdimless",
    "ifpatchable",
}

_TEX_PRIMITIVE_IFS = {
    "if",
    "ifnum",
    "ifdim",
    "ifodd",
    "ifvmode",
    "ifhmode",
    "ifmmode",
    "ifinner",
    "ifcat",
    "ifx",
    "ifvoid",
    "ifhbox",
    "ifvbox",
    "ifeof",
    "ifcase",
    "ifdefined",
    "ifcsname",
    "iffontchar",
}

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
    "empheq",
    "empheq*",
}

_UNNUMBERED_PROOF_LIKE_ENVS = {"proof", "solution"}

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
    "axiom": "公理",
    "notation": "记号",
    "proof": "证明",
    "solution": "解",
}

_THEOREM_ENVS_EN = {
    "theorem": "Theorem",
    "lemma": "Lemma",
    "proposition": "Proposition",
    "corollary": "Corollary",
    "definition": "Definition",
    "assumption": "Assumption",
    "remark": "Remark",
    "example": "Example",
    "claim": "Claim",
    "fact": "Fact",
    "conjecture": "Conjecture",
    "observation": "Observation",
    "property": "Property",
    "problem": "Problem",
    "axiom": "Axiom",
    "notation": "Notation",
    "proof": "Proof",
    "solution": "Solution",
}

_THEOREM_UPRIGHT_ENVS = {
    "definition",
    "assumption",
    "remark",
    "example",
    "problem",
    "proof",
    "observation",
    "notation",
    "solution",
    "exercise",
    "exercises",
    "errata",
    "note",
    "hint",
    "answer",
    "question",
}

_FIGURE_ENVS = {"figure", "figure*", "wrapfigure", "sidewaysfigure", "SCfigure"}
_TABLE_ENVS = {"table", "table*", "wraptable", "sidewaystable", "SCtable", "longtable"}
_STANDALONE_TABLE_ENVS = {"tabular", "tabular*", "tabularx", "tabulary"}
_TIKZ_ENVS = {
    "tikzpicture",
    "pgfpicture",
    "circuitikz",
    "tikzcd",
    "forest",
    "picture",
    "pspicture",
    "chemfig",
    "schemestart",
    "quantikz",
    "karnaugh-map",
    "bytefield",
    "ganttchart",
    "prooftree",
    "bprooftree",
    "NiceMatrix",
    "pNiceMatrix",
    "bNiceMatrix",
    "NiceTabular",
    "xymatrix",
    "xy",
}
_TIKZ_ENV_ALT = "|".join(sorted((re.escape(e) for e in _TIKZ_ENVS), key=len, reverse=True))
_TIKZ_ENV_BLOCK_RE = re.compile(rf"\\begin\{{({_TIKZ_ENV_ALT})\}}.*?\\end\{{\1\}}", re.S)
_TIKZ_ENV_OPEN_RE = re.compile(rf"\\begin\{{(?:{_TIKZ_ENV_ALT})\}}")
_DISPLAY_TIKZ_FULL_RE = re.compile(
    rf"\s*(\\begin\{{({_TIKZ_ENV_ALT})\}}.*\\end\{{\2\}})(?:\s|\\[,;:\s]|[\.,;。，])*\s*",
    re.S,
)
_LIST_ENVS = {
    "itemize",
    "enumerate",
    "description",
    "list",
    "enumerate*",
    "itemize*",
    "description*",
    "inparaenum",
    "compactenum",
    "compactitem",
    "trivlist",
    "labeling",
    "tasks",
}
_ORDERED_LIST_ENVS = {"enumerate", "enumerate*", "inparaenum", "compactenum", "tasks"}
_VERBATIM_ENVS = {
    "verbatim",
    "verbatim*",
    "lstlisting",
    "minted",
    "Verbatim",
    "Verbatim*",
    "BVerbatim",
    "LVerbatim",
    "SaveVerbatim",
    "alltt",
    "tcblisting",
    "pycode",
    "console",
    "filecontents",
    "filecontents*",
}
_OPAQUE_ENVS = _VERBATIM_ENVS | {"comment"}
_QUOTE_ENVS = {"quote", "quotation", "verse", "epigraph"}
_DROP_ENVS = {"titlepage", "IEEEkeywords", "keywords", "comment"}
_UNWRAP_LAYOUT_ENVS = {
    "center",
    "flushleft",
    "flushright",
    "minipage",
    "adjustbox",
    "multicols",
    "multicols*",
    "sloppypar",
    "singlespace",
    "onehalfspace",
    "doublespace",
    "spacing",
}
_MULTIROW_MATH_ENVS = {"align", "gather", "flalign", "alignat", "eqnarray"}
_MATH_ENV_ALT = "|".join(sorted((re.escape(e) for e in (_MATH_ENVS | {"subequations"})), key=len, reverse=True))
_MATH_ENV_BEGIN_RE = re.compile(rf"\\begin\{{({_MATH_ENV_ALT})\}}")
_MATH_ENV_END_RE = re.compile(rf"\\end\{{({_MATH_ENV_ALT})\}}")

_STD_XCOLORS = {
    "black": "#111827",
    "white": "#ffffff",
    "red": "#dc2626",
    "green": "#16a34a",
    "blue": "#2563eb",
    "cyan": "#0891b2",
    "magenta": "#c026d3",
    "yellow": "#ca8a04",
    "orange": "#ea580c",
    "purple": "#7c3aed",
    "violet": "#7c3aed",
    "teal": "#0d9488",
    "gray": "#6b7280",
    "darkgray": "#374151",
    "lightgray": "#d1d5db",
    "brown": "#92400e",
    "olive": "#65a30d",
    "pink": "#db2777",
}
_DEFAULT_GRAPHICS_EXTS = (".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg")
_SUPPORTED_FIG_EXTS = _DEFAULT_GRAPHICS_EXTS
_GRAPHICS_INFO_LOCK = threading.Lock()
_GRAPHICS_INFO_CACHE: dict[tuple[str, str], tuple[list[str], list[str], set[str], list[str]]] = {}
_TEX_FILES_LOCK = threading.Lock()
_TEX_FILES_CACHE: dict[str, tuple[tuple[tuple[str, bool, int, int], ...], list[str]]] = {}
_MAX_TEX_FILES_CACHE = 32
_FIG_SHA1_LOCK = threading.Lock()
_FIG_SHA1_CACHE: dict[tuple[str, int, int], str] = {}
_MAX_FIG_SHA1_CACHE = 256
_SKIP_BRACE_BLOCK_RE = re.compile(
    r"^\{?\s*\\(?:ctexset|hypersetup|geometry|fancyhf|graphicspath|svgpath|DeclareGraphicsExtensions|captionsetup|subcaptionsetup|lstset|tcbset|tikzset|pgfplotsset|crefname|Crefname)\b"
)

_PREFERRED_MAINS = ("main.tex", "paper.tex", "manuscript.tex")


def resolve_main_tex(target: str | Path) -> Path:
    path = Path(target).expanduser().resolve()
    if path.is_file():
        if path.suffix.lower() != ".tex":
            raise FileNotFoundError(f"Expected a .tex file, got: {path}")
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


def _count_preceding_backslashes(s: str, idx: int) -> int:
    c = 0
    j = idx - 1
    while j >= 0 and s[j] == "\\":
        c += 1
        j -= 1
    return c


def _is_escaped(text: str, idx: int) -> bool:
    """Return True iff text[idx] is preceded by an odd number of backslashes."""
    return (_count_preceding_backslashes(text, idx) % 2) == 1


def strip_tex_comment(line: str) -> str:
    if "%" not in line:
        return line
    n = len(line)
    if "\\verb" not in line and "\\lstinline" not in line and "\\mintinline" not in line:
        i = 0
        while i < n:
            ch = line[i]
            if ch == "\\":
                i += 2
                continue
            if ch == "%":
                return line[:i]
            i += 1
        return line
    i = 0
    while i < n:
        ch = line[i]
        if ch == "\\":
            if line.startswith("\\verb", i):
                k = i + 5
                if k < n and line[k] == "*":
                    k += 1
                if k < n and not line[k].isalpha() and not line[k].isspace():
                    end_d = line.find(line[k], k + 1)
                    if end_d != -1:
                        i = end_d + 1
                        continue
            elif line.startswith("\\lstinline", i) and (i + 10 >= n or not line[i + 10].isalpha()):
                k = i + 10
                while k < n and line[k] in " \t":
                    k += 1
                if k < n and line[k] == "[":
                    br = _extract_balanced_bracket(line, k)
                    if br:
                        k = br[1]
                        while k < n and line[k] in " \t":
                            k += 1
                if k < n and line[k] == "{":
                    cr = extract_balanced(line, k)
                    if cr:
                        i = cr[1]
                        continue
                elif k < n and not line[k].isspace():
                    end_d = line.find(line[k], k + 1)
                    if end_d != -1:
                        i = end_d + 1
                        continue
            elif line.startswith("\\mintinline", i) and (i + 11 >= n or not line[i + 11].isalpha()):
                k = i + 11
                while k < n and line[k] in " \t":
                    k += 1
                if k < n and line[k] == "[":
                    br = _extract_balanced_bracket(line, k)
                    if br:
                        k = br[1]
                        while k < n and line[k] in " \t":
                            k += 1
                if k < n and line[k] == "{":
                    lr = extract_balanced(line, k)
                    if lr:
                        k = lr[1]
                        while k < n and line[k] in " \t":
                            k += 1
                        if k < n and line[k] == "{":
                            cr = extract_balanced(line, k)
                            if cr:
                                i = cr[1]
                                continue
                        elif k < n and not line[k].isspace():
                            end_d = line.find(line[k], k + 1)
                            if end_d != -1:
                                i = end_d + 1
                                continue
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
    if "\\includegraphics" not in text and "\\includesvg" not in text:
        return []
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = _INCLUDEGRAPHICS_CMD_RE.search(text, pos)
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
    pieces: list[str] = []
    found = False
    while pos < n:
        m = _INCLUDEGRAPHICS_CMD_RE.search(cleaned, pos)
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
    if (
        "\\graphicspath" not in preamble
        and "\\svgpath" not in preamble
        and "\\graphicspath" not in body_text
        and "\\svgpath" not in body_text
    ):
        return []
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
    if "\\DeclareGraphicsExtensions" not in preamble and "\\DeclareGraphicsExtensions" not in body_text:
        return []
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


def _expand_all_lines(
    paper_dir: Path,
    tex_path: Path,
    depth: int = 0,
    seen: set[Path] | None = None,
    overrides: dict[str, str] | None = None,
) -> list[SourceLine]:
    """Recursively expand \\input/\\include into a unified SourceLine stream before preamble/body split."""
    if depth > 8:
        return []
    if seen is None:
        seen = set()
    try:
        resolved = tex_path.resolve()
    except OSError:
        return []
    if str(resolved).startswith("\\\\") or resolved in seen:
        return []
    nxt_seen = set(seen)
    nxt_seen.add(resolved)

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

    out: list[SourceLine] = []
    verbatim_env: str | None = None
    for idx, ln_text in enumerate(raw_lines):
        if verbatim_env is not None:
            out.append(SourceLine(file=rel_file, line=idx + 1, text=ln_text))
            if f"\\end{{{verbatim_env}}}" in ln_text:
                verbatim_env = None
            continue

        if "\\begin{" in ln_text:
            code = strip_tex_comment(ln_text)
            mv = _BEGIN_ENV_PREFIX_RE.match(code)
            if mv and mv.group(1) in _OPAQUE_ENVS:
                out.append(SourceLine(file=rel_file, line=idx + 1, text=ln_text))
                if f"\\end{{{mv.group(1)}}}" not in code:
                    verbatim_env = mv.group(1)
                continue

        if "\\input{" in ln_text or "\\include{" in ln_text:
            m_in = _INPUT_RE.match(ln_text)
        else:
            m_in = None
        if m_in:
            inc = m_in.group(1).strip()
            if inc and not inc.replace("\\", "/").startswith("//"):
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
                    inc_resolved = inc_path.resolve()
                except OSError:
                    inc_resolved = None
                if inc_resolved is not None and not str(inc_resolved).startswith("\\\\"):
                    try:
                        inc_rel = inc_resolved.relative_to(paper_dir).as_posix()
                    except ValueError:
                        inc_rel = inc_resolved.name
                    if (overrides is not None and inc_rel in overrides) or inc_resolved.is_file():
                        out.extend(_expand_all_lines(paper_dir, inc_resolved, depth + 1, nxt_seen, overrides=overrides))
                        continue
        out.append(SourceLine(file=rel_file, line=idx + 1, text=ln_text))
    return out


_MACRO_DEF_SKIP_CMDS = {
    "newcommand",
    "renewcommand",
    "providecommand",
    "DeclareRobustCommand",
    "NewDocumentCommand",
    "RenewDocumentCommand",
    "ProvideDocumentCommand",
    "def",
}
_XPARSE_DEF_CMDS = {"NewDocumentCommand", "RenewDocumentCommand", "ProvideDocumentCommand"}


def _has_matching_fi_ahead(buf: str, start: int) -> bool:
    """Return True if a balanced \\fi exists ahead in buf (quick check for undeclared boolean \\if<name>)."""
    return bool(re.search(r"\\fi(?![A-Za-z@])", buf[start:]))


def _evaluate_conditionals_in_lines(
    lines: list[SourceLine],
    initial_flags: dict[str, bool] | None = None,
    skip_macro_def_bodies: bool = False,
) -> tuple[list[SourceLine], dict[str, bool]]:
    """Evaluate TeX \\newif/\\ifX...\\else...\\fi conditionals cleanly with nesting & provenance tracking."""
    flags: dict[str, bool] = dict(initial_flags or {})
    if not lines:
        return lines, flags

    # Identify verbatim lines and comment-stripped code per line
    n_lines = len(lines)
    is_verb: list[bool] = [False] * n_lines
    orig_code: list[str] = [""] * n_lines
    verb_env: str | None = None
    for idx, sl in enumerate(lines):
        if verb_env is not None:
            is_verb[idx] = True
            orig_code[idx] = sl.text
            if f"\\end{{{verb_env}}}" in sl.text:
                verb_env = None
            continue
        code = strip_tex_comment(sl.text)
        if "\\begin{" in code:
            mv = _BEGIN_ENV_PREFIX_RE.match(code)
            if mv and mv.group(1) in _OPAQUE_ENVS:
                is_verb[idx] = True
                orig_code[idx] = sl.text
                if f"\\end{{{mv.group(1)}}}" not in code:
                    verb_env = mv.group(1)
                continue
        orig_code[idx] = code

    buf = "\n".join(orig_code)
    # Fast check: if there are no \newif, \if, \else, \fi, or known flag toggles, return immediately
    has_cond = bool(re.search(r"\\(?:newif|if[A-Za-z@]*|else|fi)(?![A-Za-z@])", buf))
    if not has_cond and not flags:
        return lines, flags

    # Map character positions in buf to line indices (each line k spans [line_start[k], line_end[k]))
    line_out: list[list[str]] = [[] for _ in range(n_lines)]
    line_touched: list[bool] = [False] * n_lines

    # Stack entries: (branch_active: bool, seen_else: bool, evaluating: bool)
    stack: list[tuple[bool, bool, bool]] = []

    def is_active() -> bool:
        return all(frame[0] for frame in stack)

    def emit_span(start_pos: int, end_pos: int, cur_ln: int, active: bool) -> int:
        seg = buf[start_pos:end_pos]
        if "\n" not in seg:
            if active:
                line_out[cur_ln].append(seg)
            elif seg.strip():
                line_touched[cur_ln] = True
            return cur_ln
        parts = seg.split("\n")
        for p_idx, p in enumerate(parts):
            if p_idx > 0:
                if not active:
                    line_touched[cur_ln] = True
                cur_ln += 1
            if active:
                line_out[cur_ln].append(p)
            else:
                line_touched[cur_ln] = True
        return cur_ln

    i = 0
    n = len(buf)
    cur_ln = 0
    in_math_delim: str | None = None

    while i < n:
        ch = buf[i]
        if ch == "\n":
            if not is_active():
                line_touched[cur_ln] = True
            cur_ln += 1
            i += 1
            continue

        # Verbatim line: emit whole line untouched when active, skip when inactive
        if is_verb[cur_ln]:
            nl = buf.find("\n", i)
            end_ln = n if nl == -1 else nl
            if is_active():
                line_out[cur_ln].append(buf[i:end_ln])
            else:
                line_touched[cur_ln] = True
            i = end_ln
            continue

        # Track simple inline math mode ($ / $$) when active so math commands aren't misread
        if ch == "$" and is_active():
            if i + 1 < n and buf[i + 1] == "$":
                in_math_delim = None if in_math_delim == "$$" else ("$$" if in_math_delim is None else in_math_delim)
                line_out[cur_ln].append("$$")
                i += 2
                continue
            in_math_delim = None if in_math_delim == "$" else ("$" if in_math_delim is None else in_math_delim)
            line_out[cur_ln].append("$")
            i += 1
            continue

        if ch != "\\":
            if is_active():
                line_out[cur_ln].append(ch)
            else:
                line_touched[cur_ln] = True
            i += 1
            continue

        # Control sequence starting with '\'
        if i + 1 >= n:
            if is_active():
                line_out[cur_ln].append(ch)
            i += 1
            continue

        nxt = buf[i + 1]
        if not (nxt.isalpha() or nxt == "@"):
            # Control symbol such as \\, \$, \%, \(, \), \[, \]
            sym = buf[i : i + 2]
            if is_active():
                if sym == "\\(":
                    in_math_delim = "\\(" if in_math_delim is None else in_math_delim
                elif sym == "\\)" and in_math_delim == "\\(":
                    in_math_delim = None
                elif sym == "\\[":
                    in_math_delim = "\\[" if in_math_delim is None else in_math_delim
                elif sym == "\\]" and in_math_delim == "\\[":
                    in_math_delim = None
                line_out[cur_ln].append(sym)
            else:
                line_touched[cur_ln] = True
            i += 2
            continue

        j = i + 1
        while j < n and (buf[j].isalpha() or buf[j] == "@"):
            j += 1
        cmd = buf[i + 1 : j]
        active = is_active()

        # Skip macro-definition bodies when requested so \if... inside \newcommand evaluates at call time
        if skip_macro_def_bodies and active and in_math_delim is None and cmd in _MACRO_DEF_SKIP_CMDS:
            k = j
            if k < n and buf[k] == "*":
                k += 1
            while k < n and buf[k] in " \t":
                k += 1
            if cmd == "def":
                # \def\name<params>{body}
                if k < n and buf[k] == "\\":
                    k += 1
                    if k < n and (buf[k].isalpha() or buf[k] == "@"):
                        while k < n and (buf[k].isalpha() or buf[k] == "@"):
                            k += 1
                    elif k < n:
                        k += 1
                # Advance to first '{' within reasonable param span
                brace_pos = -1
                scan = k
                limit = min(n, k + 80)
                while scan < limit:
                    if buf[scan] == "\\":
                        scan += 2
                        continue
                    if buf[scan] == "{":
                        brace_pos = scan
                        break
                    if buf[scan] == "\n":
                        break
                    scan += 1
                if brace_pos != -1:
                    res = extract_balanced(buf, brace_pos)
                    if res:
                        end_pos = res[1]
                        cur_ln = emit_span(i, end_pos, cur_ln, True)
                        i = end_pos
                        continue
            else:
                # \newcommand / \renewcommand / \providecommand / \DeclareRobustCommand / \NewDocumentCommand
                if k < n and buf[k] == "{":
                    r_name = extract_balanced(buf, k)
                    if r_name:
                        k = r_name[1]
                elif k < n and buf[k] == "\\":
                    k += 1
                    if k < n and (buf[k].isalpha() or buf[k] == "@"):
                        while k < n and (buf[k].isalpha() or buf[k] == "@"):
                            k += 1
                    elif k < n:
                        k += 1
                while k < n and buf[k].isspace():
                    k += 1
                if cmd in _XPARSE_DEF_CMDS:
                    if k < n and buf[k] == "{":
                        r_sig = extract_balanced(buf, k)
                        if r_sig:
                            k = r_sig[1]
                            while k < n and buf[k].isspace():
                                k += 1
                else:
                    for _ in range(2):
                        if k < n and buf[k] == "[":
                            r_opt = _extract_balanced_bracket(buf, k)
                            if r_opt:
                                k = r_opt[1]
                                while k < n and buf[k].isspace():
                                    k += 1
                if k < n and buf[k] == "{":
                    r_body = extract_balanced(buf, k)
                    if r_body:
                        end_pos = r_body[1]
                        cur_ln = emit_span(i, end_pos, cur_ln, True)
                        i = end_pos
                        continue

        # 1. \newif\if<name>
        if cmd == "newif":
            k = j
            while k < n and buf[k] in " \t":
                k += 1
            m_nf = re.match(r"\\if([A-Za-z@]+)", buf[k:])
            if m_nf:
                if active:
                    flags.setdefault(m_nf.group(1), False)
                line_touched[cur_ln] = True
                i = k + m_nf.end()
                while i < n and buf[i] in " \t":
                    i += 1
                continue

        # 2. \<flag>true / \<flag>false
        if cmd.endswith("true") and len(cmd) > 4:
            fname = cmd[:-4]
            if fname in flags:
                if active:
                    flags[fname] = True
                line_touched[cur_ln] = True
                i = j
                while i < n and buf[i] in " \t":
                    i += 1
                continue
        if cmd.endswith("false") and len(cmd) > 5:
            fname = cmd[:-5]
            if fname in flags:
                if active:
                    flags[fname] = False
                line_touched[cur_ln] = True
                i = j
                while i < n and buf[i] in " \t":
                    i += 1
                continue

        # 3. \else
        if cmd == "else" and stack:
            top_active, seen_else, evaluating = stack.pop()
            if evaluating:
                parent_active = all(f[0] for f in stack)
                new_active = parent_active and (not top_active) and (not seen_else)
                stack.append((new_active, True, True))
                line_touched[cur_ln] = True
                i = j
                if i < n and buf[i] in " \t":
                    i += 1
                continue
            else:
                stack.append((top_active, True, False))
                if active:
                    line_out[cur_ln].append(buf[i:j])
                i = j
                continue

        # 4. \fi
        if cmd == "fi" and stack:
            _, _, evaluating = stack.pop()
            if evaluating:
                line_touched[cur_ln] = True
                i = j
                if i < n and buf[i] in " \t":
                    i += 1
                continue
            else:
                if active:
                    line_out[cur_ln].append(buf[i:j])
                i = j
                continue

        # 5. \if...
        if cmd.startswith("if") and cmd not in _NON_FI_IF_CMDS:
            if not active:
                # Inside an inactive branch: track ANY nested TeX \if... so its \else/\fi match properly
                stack.append((False, False, True))
                line_touched[cur_ln] = True
                i = j
                continue

            if cmd == "iftrue":
                stack.append((True, False, True))
                line_touched[cur_ln] = True
                i = j
                if i < n and buf[i] in " \t":
                    i += 1
                continue
            if cmd == "iffalse":
                stack.append((False, False, True))
                line_touched[cur_ln] = True
                i = j
                if i < n and buf[i] in " \t":
                    i += 1
                continue

            fname = cmd[2:]
            if fname and fname in flags:
                stack.append((bool(flags[fname]), False, True))
                line_touched[cur_ln] = True
                i = j
                if i < n and buf[i] in " \t":
                    i += 1
                continue

            if (
                fname
                and cmd not in _TEX_PRIMITIVE_IFS
                and in_math_delim is None
                and _has_matching_fi_ahead(buf, j)
            ):
                # Undeclared custom \if<name> (e.g. standalone core file opened without wrapper) defaults to False
                flags.setdefault(fname, False)
                stack.append((False, False, True))
                line_touched[cur_ln] = True
                i = j
                if i < n and buf[i] in " \t":
                    i += 1
                continue

            if cmd in _TEX_PRIMITIVE_IFS:
                stack.append((True, False, False))

        # Default: emit token if active
        if active:
            line_out[cur_ln].append(buf[i:j])
        else:
            line_touched[cur_ln] = True
        i = j

    out: list[SourceLine] = []
    for k, sl in enumerate(lines):
        if is_verb[k]:
            txt = "".join(line_out[k])
            if txt or not line_touched[k]:
                out.append(SourceLine(file=sl.file, line=sl.line, text=txt))
            continue
        txt = "".join(line_out[k])
        if txt.strip():
            out.append(SourceLine(file=sl.file, line=sl.line, text=txt))
        elif not line_touched[k] and not orig_code[k].strip():
            out.append(SourceLine(file=sl.file, line=sl.line, text=""))
    return out, flags


def _split_preamble_and_body(lines: list[SourceLine]) -> tuple[list[SourceLine], list[SourceLine]]:
    """Split a flattened SourceLine stream at the first \\begin{document} and stop at \\end{document}."""
    doc_start_idx = -1
    doc_start_match: re.Match[str] | None = None
    verb_env: str | None = None
    for idx, sl in enumerate(lines):
        if verb_env is not None:
            if f"\\end{{{verb_env}}}" in sl.text:
                verb_env = None
            continue
        code = strip_tex_comment(sl.text)
        if "\\begin{" in code:
            mv = _BEGIN_ENV_PREFIX_RE.match(code)
            if mv and mv.group(1) in _OPAQUE_ENVS:
                if f"\\end{{{mv.group(1)}}}" not in code:
                    verb_env = mv.group(1)
                continue
            m_doc = _BEGIN_DOC_RE.search(code)
            if m_doc:
                doc_start_idx = idx
                doc_start_match = m_doc
                break

    if doc_start_idx == -1 or doc_start_match is None:
        return [], list(lines)

    preamble_lines = list(lines[:doc_start_idx])
    code_start = strip_tex_comment(lines[doc_start_idx].text)
    before_doc = code_start[: doc_start_match.start()].strip()
    if before_doc:
        preamble_lines.append(SourceLine(lines[doc_start_idx].file, lines[doc_start_idx].line, before_doc))

    body_lines: list[SourceLine] = []
    after_doc = code_start[doc_start_match.end() :].strip()
    if after_doc:
        body_lines.append(SourceLine(lines[doc_start_idx].file, lines[doc_start_idx].line, after_doc))

    verb_env = None
    for idx in range(doc_start_idx + 1, len(lines)):
        sl = lines[idx]
        if verb_env is not None:
            body_lines.append(sl)
            if f"\\end{{{verb_env}}}" in sl.text:
                verb_env = None
            continue
        if "\\begin{" in sl.text or "\\end{document}" in sl.text:
            code = strip_tex_comment(sl.text)
            if "\\begin{" in code:
                mv = _BEGIN_ENV_PREFIX_RE.match(code)
                if mv and mv.group(1) in _OPAQUE_ENVS:
                    body_lines.append(sl)
                    if f"\\end{{{mv.group(1)}}}" not in code:
                        verb_env = mv.group(1)
                    continue
            m_end = _END_DOC_RE.search(code)
            if m_end:
                before_end = code[: m_end.start()].strip()
                if before_end:
                    body_lines.append(SourceLine(sl.file, sl.line, before_end))
                break
        body_lines.append(sl)

    return preamble_lines, body_lines


_BODY_DECL_START_RE = re.compile(
    r"^\\(def|let|newcommand|renewcommand|providecommand|DeclareRobustCommand|NewDocumentCommand|RenewDocumentCommand|ProvideDocumentCommand)\b"
)


def _extract_body_macro_declarations(body_lines: list[SourceLine]) -> tuple[str, list[SourceLine]]:
    """Extract top-level macro declarations placed inside the document body so they register cleanly without leaking."""
    decls: list[str] = []
    kept: list[SourceLine] = []
    n = len(body_lines)
    i = 0
    verb_env: str | None = None
    math_env_depth = 0

    while i < n:
        sl = body_lines[i]
        if verb_env is not None:
            kept.append(sl)
            if f"\\end{{{verb_env}}}" in sl.text:
                verb_env = None
            i += 1
            continue
        txt_raw = sl.text
        if math_env_depth == 0 and "\\" not in txt_raw:
            kept.append(sl)
            i += 1
            continue
        code = strip_tex_comment(txt_raw)
        stripped = code.strip()
        if "\\begin{" in stripped:
            mv = _BEGIN_ENV_PREFIX_RE.match(stripped)
            if mv and mv.group(1) in _OPAQUE_ENVS:
                kept.append(sl)
                if f"\\end{{{mv.group(1)}}}" not in code:
                    verb_env = mv.group(1)
                i += 1
                continue

        if math_env_depth > 0 or ("\\begin{" in code and _MATH_ENV_BEGIN_RE.search(code)):
            math_env_depth = max(0, math_env_depth + len(_MATH_ENV_BEGIN_RE.findall(code)) - len(_MATH_ENV_END_RE.findall(code)))
            kept.append(sl)
            i += 1
            continue

        if stripped.startswith("\\"):
            m_decl = _BODY_DECL_START_RE.match(stripped)
            if m_decl:
                cmd = m_decl.group(1)
                if cmd == "let":
                    decls.append(stripped)
                    i += 1
                    continue
                # Accumulate balanced braces across lines for this declaration
                end_i = _find_brace_block_end(body_lines, i)
                chunk = "\n".join(strip_tex_comment(body_lines[k].text) for k in range(i, end_i + 1))
                decls.append(chunk)
                i = end_i + 1
                continue

        kept.append(sl)
        i += 1

    return "\n".join(decls), kept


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
    sig_parts: list[str] = []
    for rel in rels:
        p = (paper_dir / rel).resolve()
        if p.is_file():
            try:
                st = p.stat()
                sig_parts.append(f"{rel}:{st.st_mtime_ns}:{st.st_size}")
            except OSError:
                sig_parts.append(f"{rel}:0:0")
    tex_sig = "|".join(sig_parts)
    cache_key = (str(resolved_main), tex_sig)
    with _GRAPHICS_INFO_LOCK:
        cached = _GRAPHICS_INFO_CACHE.get(cache_key)
    if cached is not None:
        return cached

    body_parts: list[str] = []
    sub_dirs: list[str] = []
    seen_dirs: set[str] = set()
    has_gpath_cmd = False
    has_gext_cmd = False
    img_parts: list[str] = []
    for rel in rels:
        p = (paper_dir / rel).resolve()
        if not p.is_file():
            continue
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        body_parts.append(txt)
        if not has_gpath_cmd and ("\\graphicspath" in txt or "\\svgpath" in txt):
            has_gpath_cmd = True
        if not has_gext_cmd and "\\DeclareGraphicsExtensions" in txt:
            has_gext_cmd = True
        if "\\includegraphics" in txt or "\\includesvg" in txt:
            img_parts.append(txt)
        rel_parent = Path(rel).parent.as_posix()
        if rel_parent and rel_parent != "." and rel_parent not in seen_dirs:
            seen_dirs.add(rel_parent)
            sub_dirs.append(rel_parent)

    if has_gpath_cmd or has_gext_cmd:
        all_lines = _expand_all_lines(paper_dir, resolved_main)
        pre_lines, _ = _split_preamble_and_body(all_lines)
        preamble = "\n".join(sl.text for sl in pre_lines)
        body_joined = "\n".join(body_parts)
        gpaths = extract_graphics_paths(preamble, body_joined) if has_gpath_cmd else []
        gexts = extract_graphics_extensions(preamble, body_joined) if has_gext_cmd else []
    else:
        gpaths = []
        gexts = []

    if img_parts:
        clean_imgs = "\n".join(strip_tex_comment(ln) for part in img_parts for ln in part.splitlines())
        declared = set(_extract_includegraphics(clean_imgs))
    else:
        declared = set()

    result = (gpaths, gexts, declared, sub_dirs)
    with _GRAPHICS_INFO_LOCK:
        if len(_GRAPHICS_INFO_CACHE) >= 16:
            _GRAPHICS_INFO_CACHE.pop(next(iter(_GRAPHICS_INFO_CACHE)))
        _GRAPHICS_INFO_CACHE[cache_key] = result
    return result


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


def _resolve_figure_path_with_info(
    paper_dir: Path,
    rel_path: str,
    graphics_paths: list[str],
    graphics_exts: list[str],
    declared_images: set[str],
    subfile_dirs: list[str],
) -> Path | None:
    raw = rel_path.strip()
    if not raw or "\x00" in raw or raw.startswith("\\\\") or raw.startswith("//"):
        return None
    cleaned = raw.replace("{", "").replace("}", "").replace('"', "").strip().replace("\\", "/")
    if not cleaned or cleaned.startswith("//"):
        return None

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


def resolve_figure_path(main_path: str | Path, rel_path: str) -> Path | None:
    """Resolve an \\includegraphics / \\includesvg target using \\graphicspath and safe fallback rules."""
    main_tex = resolve_main_tex(main_path)
    paper_dir = main_tex.parent.resolve()
    gpaths, gexts, declared_images, subfile_dirs = collect_paper_graphics_info(main_tex)
    return _resolve_figure_path_with_info(paper_dir, rel_path, gpaths, gexts, declared_images, subfile_dirs)


def _cached_file_sha1(path: Path, mtime_ns: int, size: int) -> str:
    key = (str(path), mtime_ns, size)
    with _FIG_SHA1_LOCK:
        cached = _FIG_SHA1_CACHE.get(key)
    if cached is not None:
        return cached
    h = hashlib.sha1()
    try:
        if size > 200 * 1024 * 1024:
            with path.open("rb") as fh:
                h.update(fh.read(1024 * 1024))
                fh.seek(max(0, size - 1024 * 1024))
                h.update(fh.read(1024 * 1024))
            h.update(str(size).encode("ascii"))
        else:
            with path.open("rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    h.update(chunk)
        digest = h.hexdigest()
    except OSError:
        return ""
    with _FIG_SHA1_LOCK:
        if len(_FIG_SHA1_CACHE) >= _MAX_FIG_SHA1_CACHE:
            _FIG_SHA1_CACHE.pop(next(iter(_FIG_SHA1_CACHE)))
        _FIG_SHA1_CACHE[key] = digest
    return digest


def collect_paper_figure_states(
    main_path: str | Path,
    compute_sha1: bool = False,
) -> dict[str, dict[str, Any]]:
    """Collect resolved paths, (mtimeNs, size), and optional cached SHA-1 for all declared images."""
    resolved_main = resolve_main_tex(main_path)
    paper_dir = resolved_main.parent.resolve()
    gpaths, gexts, declared_images, subfile_dirs = collect_paper_graphics_info(resolved_main)
    if not declared_images:
        return {}
    states: dict[str, dict[str, Any]] = {}
    for rel in sorted(declared_images):
        hit = _resolve_figure_path_with_info(paper_dir, rel, gpaths, gexts, declared_images, subfile_dirs)
        if hit is None or not hit.is_file():
            states[rel] = {
                "exists": False,
                "path": "",
                "mtimeNs": 0,
                "size": 0,
                "sha1": "",
            }
            continue
        try:
            st = hit.stat()
            mtime_ns = st.st_mtime_ns
            size = st.st_size
        except OSError:
            states[rel] = {
                "exists": False,
                "path": "",
                "mtimeNs": 0,
                "size": 0,
                "sha1": "",
            }
            continue
        sha1 = _cached_file_sha1(hit, mtime_ns, size) if compute_sha1 else ""
        states[rel] = {
            "exists": True,
            "path": str(hit),
            "mtimeNs": mtime_ns,
            "size": size,
            "sha1": sha1,
        }
    return states


def get_figure_revision(main_path: str | Path) -> str:
    """Return a cheap stat-only digest covering all referenced figure files for hot-reload polling."""
    states = collect_paper_figure_states(main_path, compute_sha1=False)
    if not states:
        return ""
    lines = [
        f"{rel}|{1 if st['exists'] else 0}|{st['path']}|{st['mtimeNs']}|{st['size']}"
        for rel, st in sorted(states.items())
    ]
    return hashlib.sha1("\n".join(lines).encode("utf-8")).hexdigest()[:12]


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


def _hex_to_rgb(hx: str) -> tuple[int, int, int] | None:
    s = hx.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) != 6 or not re.fullmatch(r"[0-9a-fA-F]{6}", s):
        return None
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


def _resolve_xcolor(spec: str, palette: dict[str, str]) -> str:
    """Resolve an xcolor expression such as 'tealmain!65!black' or 'accent!75' to #rrggbb."""
    raw = spec.strip().strip("{}")
    if not raw:
        return ""
    if raw.startswith("#"):
        rgb = _hex_to_rgb(raw)
        return f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}" if rgb else ""
    parts = [p.strip() for p in raw.split("!") if p.strip()]
    if not parts:
        return ""

    def lookup(name: str) -> tuple[int, int, int] | None:
        key = name.lower()
        hx = palette.get(key) or _STD_XCOLORS.get(key)
        return _hex_to_rgb(hx) if hx else None

    cur = lookup(parts[0])
    if cur is None:
        return ""
    idx = 1
    while idx < len(parts):
        try:
            pct = max(0.0, min(100.0, float(parts[idx]))) / 100.0
        except ValueError:
            break
        if idx + 1 < len(parts):
            other = lookup(parts[idx + 1]) or (255, 255, 255)
            idx += 2
        else:
            other = (255, 255, 255)
            idx += 1
        cur = (
            int(round(cur[0] * pct + other[0] * (1.0 - pct))),
            int(round(cur[1] * pct + other[1] * (1.0 - pct))),
            int(round(cur[2] * pct + other[2] * (1.0 - pct))),
        )
    return f"#{cur[0]:02x}{cur[1]:02x}{cur[2]:02x}"


def extract_color_palette(preamble: str) -> dict[str, str]:
    """Parse \\definecolor and \\colorlet declarations from the preamble."""
    palette: dict[str, str] = {}
    clean = "\n".join(strip_tex_comment(ln) for ln in preamble.splitlines())
    for m in re.finditer(r"\\definecolor\s*\{([^}]+)\}\s*\{([^}]+)\}\s*\{([^}]+)\}", clean):
        name = m.group(1).strip().lower()
        model = m.group(2).strip()
        val = m.group(3).strip()
        if model.upper() == "HTML":
            rgb = _hex_to_rgb(val)
            if rgb:
                palette[name] = f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"
        elif model == "RGB":
            nums = [p.strip() for p in val.split(",")]
            if len(nums) == 3:
                try:
                    r, g, b = (max(0, min(255, int(float(x)))) for x in nums)
                    palette[name] = f"#{r:02x}{g:02x}{b:02x}"
                except ValueError:
                    pass
        elif model == "rgb":
            nums = [p.strip() for p in val.split(",")]
            if len(nums) == 3:
                try:
                    r, g, b = (max(0, min(255, int(round(float(x) * 255)))) for x in nums)
                    palette[name] = f"#{r:02x}{g:02x}{b:02x}"
                except ValueError:
                    pass
    for m in re.finditer(r"\\colorlet\s*\{([^}]+)\}\s*\{([^}]+)\}", clean):
        dst = m.group(1).strip().lower()
        resolved = _resolve_xcolor(m.group(2), palette)
        if resolved:
            palette[dst] = resolved
    return palette


def extract_tcolorbox_envs(preamble: str, palette: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Parse \\newtcolorbox / \\DeclareTColorBox and boxed \\newenvironment callout definitions from preamble."""
    envs: dict[str, dict[str, Any]] = {}
    clean = "\n".join(strip_tex_comment(ln) for ln in preamble.splitlines())
    cmd_re = re.compile(r"\\(?:newtcolorbox|renewtcolorbox|DeclareTColorBox)(?:\[[^\]]*\])?\s*\{")
    pos = 0
    while pos < len(clean):
        m = cmd_re.search(clean, pos)
        if not m:
            break
        e_res = extract_balanced(clean, m.end() - 1)
        if not e_res:
            pos = m.end()
            continue
        env_name, i = e_res
        env_name = env_name.strip()
        nargs = 0
        default_opt = ""
        is_declare = "DeclareTColorBox" in m.group(0)
        while i < len(clean) and clean[i].isspace():
            i += 1
        if is_declare and i < len(clean) and clean[i] == "{":
            sig_res = extract_balanced(clean, i)
            if sig_res:
                sig, i = sig_res
                nargs = len(re.findall(r"[mMoO]", sig))
                while i < len(clean) and clean[i].isspace():
                    i += 1
        else:
            if i < len(clean) and clean[i] == "[":
                b1 = _extract_balanced_bracket(clean, i)
                if b1:
                    try:
                        nargs = int(b1[0].strip())
                    except ValueError:
                        nargs = 0
                    i = b1[1]
                    while i < len(clean) and clean[i].isspace():
                        i += 1
            if i < len(clean) and clean[i] == "[":
                b2 = _extract_balanced_bracket(clean, i)
                if b2:
                    default_opt = b2[0].strip()
                    i = b2[1]
                    while i < len(clean) and clean[i].isspace():
                        i += 1
        if i < len(clean) and clean[i] == "{":
            opt_res = extract_balanced(clean, i)
            if opt_res:
                opts, i = opt_res
                m_frame = re.search(r"colframe\s*=\s*([^,\n}]+)", opts)
                m_back = re.search(r"colback\s*=\s*([^,\n}]+)", opts)
                m_title = re.search(r"(?<![a-z])title\s*=\s*(?:\{([^}]*)\}|([^,\n}]+))", opts)
                frame_col = _resolve_xcolor(m_frame.group(1), palette) if m_frame else ""
                back_col = _resolve_xcolor(m_back.group(1), palette) if m_back else ""
                title_tpl = ((m_title.group(1) if m_title.group(1) is not None else m_title.group(2)) or "").strip() if m_title else ""
                if env_name:
                    envs[env_name] = {
                        "nargs": nargs,
                        "defaultTitle": default_opt,
                        "titleTemplate": title_tpl,
                        "accentColor": frame_col,
                        "bgColor": back_col,
                    }
        pos = max(i, m.end())

    # Also detect custom \newenvironment{name}{begin}{end} callout boxes using \fcolorbox / \colorbox
    ne_re = re.compile(r"\\(?:newenvironment|renewenvironment)\*?\s*\{")
    pos = 0
    while pos < len(clean):
        m = ne_re.search(clean, pos)
        if not m:
            break
        e_res = extract_balanced(clean, m.end() - 1)
        if not e_res:
            pos = m.end()
            continue
        env_name, i = e_res
        env_name = env_name.strip()
        nargs = 0
        default_opt = ""
        while i < len(clean) and clean[i].isspace():
            i += 1
        if i < len(clean) and clean[i] == "[":
            b1 = _extract_balanced_bracket(clean, i)
            if b1:
                try:
                    nargs = int(b1[0].strip())
                except ValueError:
                    nargs = 0
                i = b1[1]
                while i < len(clean) and clean[i].isspace():
                    i += 1
        if i < len(clean) and clean[i] == "[":
            b2 = _extract_balanced_bracket(clean, i)
            if b2:
                default_opt = b2[0].strip()
                i = b2[1]
                while i < len(clean) and clean[i].isspace():
                    i += 1
        beg_body = ""
        end_body = ""
        if i < len(clean) and clean[i] == "{":
            r1 = extract_balanced(clean, i)
            if r1:
                beg_body, i = r1
                while i < len(clean) and clean[i].isspace():
                    i += 1
        if i < len(clean) and clean[i] == "{":
            r2 = extract_balanced(clean, i)
            if r2:
                end_body, i = r2
        combined_env = beg_body + "\n" + end_body
        if env_name and env_name not in envs and re.search(r"\\(?:fcolorbox|colorbox)\s*\{", combined_env):
            frame_col = ""
            back_col = ""
            m_fc = re.search(r"\\fcolorbox\s*\{([^}]+)\}\s*\{([^}]+)\}", combined_env)
            if m_fc:
                frame_col = _resolve_xcolor(m_fc.group(1), palette)
                back_col = _resolve_xcolor(m_fc.group(2), palette)
            else:
                m_cb = re.search(r"\\colorbox\s*\{([^}]+)\}", combined_env)
                if m_cb:
                    back_col = _resolve_xcolor(m_cb.group(1), palette)
            title_tpl = ""
            m_bf = re.search(r"\\textbf\s*\{", beg_body)
            if m_bf:
                r_bf = extract_balanced(beg_body, m_bf.end() - 1)
                if r_bf:
                    title_tpl = _clean_outside_math(r_bf[0]).rstrip(":：").strip()
            envs[env_name] = {
                "nargs": nargs,
                "defaultTitle": default_opt,
                "titleTemplate": title_tpl,
                "accentColor": frame_col,
                "bgColor": back_col,
            }
        pos = max(i, m.end())
    return envs


_RULING_LOOP_RE = re.compile(
    r"(?:\\loop\b.*?\\(?:hrule|rule)\b.*?\\repeat\b)|(?:\\foreach\b.*?\\(?:hrule|rule)\b)|(?:\\leaders\s*\\hrule\b)",
    re.S,
)
_STRUCTURAL_BODY_RE = re.compile(
    r"\\(?:section|subsection|subsubsection|chapter|item|par|noindent|tikz|hrule|rule|needspace|vspace|hspace|addcontentsline|markright|if[a-zA-Z]+)(?![A-Za-z])"
)
_TEXT_MACRO_BODY_RE = re.compile(
    r"\\(?:textcolor|textnormal|textbf|textit|emph|texttt|textsuperscript|textsubscript|bfseries|itshape|footnotesize|scriptsize|small|large|Large|LARGE|huge|Huge|texorpdfstring|fcolorbox)(?![A-Za-z])"
)
_NON_MATH_BEGIN_RE = re.compile(r"\\begin\{([A-Za-z0-9_*]+)\}")


def _resolve_colors_in_math(tex: str, palette: dict[str, str], for_katex_macro: bool = False) -> str:
    """Resolve xcolor specs (e.g. yellow!65 or custom palette names) inside math color commands to #rrggbb (or ##rrggbb in KaTeX macros)."""
    if not tex or ("color" not in tex):
        return tex
    out: list[str] = []
    pos = 0
    n = len(tex)
    pat = re.compile(r"\\(fcolorbox|colorbox|textcolor|color)\s*\{")

    def _fmt_hex(hx: str) -> str:
        if for_katex_macro and hx.startswith("#") and not hx.startswith("##"):
            return "#" + hx
        return hx

    while pos < n:
        m = pat.search(tex, pos)
        if not m:
            out.append(tex[pos:])
            break
        out.append(tex[pos : m.start()])
        cmd = m.group(1)
        r1 = extract_balanced(tex, m.end() - 1)
        if not r1:
            out.append(m.group(0))
            pos = m.end()
            continue
        spec1, nxt = r1
        res1 = _resolve_xcolor(spec1, palette) if not spec1.strip().startswith("#") else spec1.strip()
        col1 = _fmt_hex(res1) if res1 else spec1
        if cmd == "fcolorbox":
            ws_start = nxt
            while nxt < n and tex[nxt].isspace():
                nxt += 1
            if nxt < n and tex[nxt] == "{":
                r2 = extract_balanced(tex, nxt)
                if r2:
                    spec2, nxt2 = r2
                    res2 = _resolve_xcolor(spec2, palette) if not spec2.strip().startswith("#") else spec2.strip()
                    col2 = _fmt_hex(res2) if res2 else spec2
                    out.append(f"\\fcolorbox{{{col1}}}{{{col2}}}")
                    pos = nxt2
                    continue
            out.append(f"\\fcolorbox{{{col1}}}")
            pos = ws_start
            continue
        out.append(f"\\{cmd}{{{col1}}}")
        pos = nxt
    return "".join(out)


def _resolve_let_aliases_in_body(body: str, let_aliases: dict[str, str]) -> str:
    """Replace \\let-aliased commands in a macro body with their resolved targets."""
    if not body or not let_aliases:
        return body

    def resolve_target(name: str) -> str:
        cur = name
        seen: set[str] = set()
        while cur in let_aliases and cur not in seen:
            seen.add(cur)
            cur = let_aliases[cur]
        return cur

    def repl(m: re.Match[str]) -> str:
        cmd = m.group(1)
        if cmd in let_aliases:
            return "\\" + resolve_target(cmd)
        return m.group(0)

    return re.sub(r"\\([A-Za-z@]+)(?![A-Za-z@])", repl, body)


def _parse_xparse_argspec(spec: str) -> tuple[int, str | None]:
    """Parse an xparse argument specification (e.g. 'O{default} m' or 'o m') into (nargs, default_opt)."""
    nargs = 0
    default_opt: str | None = None
    i = 0
    n = len(spec)
    while i < n:
        ch = spec[i]
        if ch.isspace() or ch in "+>":
            i += 1
            continue
        if ch in "mM":
            nargs += 1
            i += 1
        elif ch == "o":
            if nargs == 0 and default_opt is None:
                default_opt = ""
            nargs += 1
            i += 1
        elif ch == "O":
            i += 1
            while i < n and spec[i].isspace():
                i += 1
            dval = ""
            if i < n and spec[i] == "{":
                r = extract_balanced(spec, i)
                if r:
                    dval, i = r
            if nargs == 0 and default_opt is None:
                default_opt = dval
            nargs += 1
        elif ch in "sSt":
            i += 1
        else:
            i += 1
    return nargs, default_opt


def _is_body_text_macro(body: str) -> bool:
    """Return True if a macro body is a structural/text/color prose macro rather than a KaTeX math macro."""
    if not body:
        return False
    # Check for non-math-inner \begin{env}
    for m_b in _NON_MATH_BEGIN_RE.finditer(body):
        if m_b.group(1) not in _MATH_INNER_ENVS:
            return True
    # Check for structural commands (excluding \iff)
    for m_s in _STRUCTURAL_BODY_RE.finditer(body):
        tok = m_s.group(0)[1:]
        if tok == "iff":
            continue
        return True
    if _TEXT_MACRO_BODY_RE.search(body):
        return True
    # Pure math colorbox wrapper like \colorbox{yellow!65}{$\displaystyle #1$} stays a math macro!
    if "\\colorbox" in body and "$" not in body:
        return True
    return False


_KATEX_IDDOTS_DEF = (
    "\\mathinner{\\mkern1mu\\raisebox{1pt}{.}\\mkern2mu\\raisebox{4pt}{.}\\mkern2mu\\raisebox{7pt}{.}\\mkern1mu}"
)


def extract_macro_registry(
    preamble: str,
    palette: dict[str, str] | None = None,
    body_decl_text: str = "",
) -> dict[str, Any]:
    """Unified macro registry parsing \\newcommand/\\DeclareRobustCommand/\\NewDocumentCommand/\\def/\\let/operators."""
    pal = palette or {}
    katex_macros: dict[str, str] = {
        "\\bm": "\\boldsymbol{#1}",
        "\\mathbbm": "\\mathbb{#1}",
        "\\mathds": "\\mathbb{#1}",
        "\\eqref": "\\text{(#1)}",
        "\\xspace": "",
        "\\iddots": _KATEX_IDDOTS_DEF,
        "\\adots": _KATEX_IDDOTS_DEF,
        "\\udots": _KATEX_IDDOTS_DEF,
        "\\idotsint": "\\mathop{\\int\\!\\cdots\\!\\int}",
        "\\iiiint": "\\mathop{\\int\\!\\!\\!\\int\\!\\!\\!\\int\\!\\!\\!\\int}",
        "\\fint": "\\mathop{\\mathrlap{\\mkern2mu-}\\int}",
        "\\varointclockwise": "\\oint",
        "\\ointctrclockwise": "\\oint",
        "\\sqint": "\\oint",
        "\\landupint": "\\int",
        "\\landdownint": "\\int",
        "\\widebar": "\\overline{#1}",
        "\\wideparen": "\\overgroup{#1}",
        "\\overparen": "\\overgroup{#1}",
        "\\overarc": "\\overgroup{#1}",
        "\\underparen": "\\undergroup{#1}",
        "\\llangle": "\\langle\\!\\langle",
        "\\rrangle": "\\rangle\\!\\rangle",
        "\\mapsfrom": "\\mathrel{\\leftarrow\\!\\shortmid}",
        "\\longmapsfrom": "\\mathrel{\\longleftarrow\\!\\shortmid}",
        "\\textperthousand": "\\text{‰}",
        "\\textcelsius": "\\text{℃}",
        "\\textohm": "\\text{Ω}",
        "\\textmu": "\\text{μ}",
        "\\texttimes": "\\times",
        "\\textdiv": "\\div",
        "\\textpm": "\\pm",
        "\\texttrademark": "\\text{™}",
        "\\textbullet": "\\text{•}",
        "\\textdegree": "\\text{°}",
        "\\textcopyright": "\\text{©}",
        "\\textregistered": "\\text{®}",
    }
    opt_math_macros: dict[str, dict[str, Any]] = {}
    body_macros: dict[str, dict[str, Any]] = {}
    symbol_math_macros: dict[str, str] = {}
    let_aliases: dict[str, str] = {}

    combined_raw = preamble + ("\n" + body_decl_text if body_decl_text else "")
    clean = "\n".join(strip_tex_comment(ln) for ln in combined_raw.splitlines())

    # 1. Track \let\alias\target chains
    for m_let in re.finditer(r"\\let\s*\\([A-Za-z@]+)\s*=?\s*\\([A-Za-z@]+)", clean):
        alias, target = m_let.group(1), m_let.group(2)
        if alias != target:
            let_aliases[alias] = target

    # 2. \DeclareMathOperator
    for m in _MATH_OP_RE.finditer(clean):
        starred = bool(m.group(1))
        name = "\\" + m.group(2)
        res = extract_balanced(clean, m.end() - 1)
        if not res:
            continue
        body = res[0].strip()
        op = "\\operatorname*" if starred else "\\operatorname"
        katex_macros[name] = f"{op}{{{body}}}"

    # 3. \DeclarePairedDelimiter
    paired_delims = extract_paired_delimiters(combined_raw)
    for name, (left_d, right_d) in paired_delims.items():
        if name not in _SKIP_MACRO_NAMES:
            katex_macros["\\" + name] = f"{left_d} #1 {right_d}"

    def _register_macro(name: str, is_symbol: bool, nargs: int, default_opt: str | None, raw_body: str) -> None:
        if not name:
            return
        if is_symbol:
            if name in {"(", ")", "[", "]"}:
                symbol_math_macros["\\" + name] = raw_body.strip()
            return
        if name in _SKIP_MACRO_NAMES or name in _SKIP_DIRECTIVES:
            return

        body_s = raw_body.strip()
        if not body_s:
            return

        # Resolve \let aliases inside body and guard against self-recursion (e.g. \let\svlim\lim; \def\lim{\svlim\limits})
        resolved_body = _resolve_let_aliases_in_body(body_s, let_aliases)
        if re.search(rf"\\{re.escape(name)}(?![A-Za-z@])", resolved_body):
            return

        # Ruling / answer-line loops -> emit semantic \lrhrule[answer-lines] marker instead of raw TeX primitives!
        if _RULING_LOOP_RE.search(resolved_body):
            m_col = re.search(r"\\color\{([^}]+)\}", resolved_body)
            col_hex = _resolve_xcolor(m_col.group(1), pal) if m_col else ""
            if nargs >= 1:
                sem_body = f"\\lrhrule[answer-lines][{col_hex}]{{#1}}"
            else:
                sem_body = f"\\lrhrule[answer-lines][{col_hex}]{{1}}"
            body_macros[name] = {"nargs": nargs, "default": default_opt, "body": sem_body}
            katex_macros.pop("\\" + name, None)
            return

        # Text / structural / color-note macros -> body_macros
        if _is_body_text_macro(resolved_body):
            body_macros[name] = {"nargs": nargs, "default": default_opt, "body": resolved_body}
            # Pure dual-mode \textcolor{color}{#1} wrappers also work inside math mode in LaTeX -> export to KaTeX too!
            if (
                default_opt is None
                and nargs == 1
                and re.fullmatch(r"\\textcolor\s*\{[^{}]+\}\s*\{#1\}", resolved_body)
            ):
                katex_macros["\\" + name] = _resolve_colors_in_math(resolved_body, pal, for_katex_macro=True)
            else:
                katex_macros.pop("\\" + name, None)
            return

        # Math macros -> filter non-KaTeX box/layout primitives (protects \iddots from \reflectbox override!)
        if _NON_MATH_BODY_RE.search(resolved_body):
            return
        if default_opt is not None:
            opt_math_macros[name] = {"nargs": nargs, "default": default_opt, "body": _resolve_colors_in_math(resolved_body, pal, for_katex_macro=False)}
            katex_macros.pop("\\" + name, None)
        else:
            katex_macros["\\" + name] = _resolve_colors_in_math(resolved_body, pal, for_katex_macro=True)

    # 4. \newcommand / \renewcommand / \providecommand / \DeclareRobustCommand / \NewDocumentCommand
    def_cmd_re = re.compile(
        r"\\(newcommand|renewcommand|providecommand|DeclareRobustCommand|NewDocumentCommand|RenewDocumentCommand|ProvideDocumentCommand)\*?\s*"
    )
    pos = 0
    n_clean = len(clean)
    while pos < n_clean:
        m = def_cmd_re.search(clean, pos)
        if not m:
            break
        kind = m.group(1)
        i = m.end()
        name = ""
        is_symbol = False
        if i < n_clean and clean[i] == "{":
            nr = extract_balanced(clean, i)
            if not nr:
                pos = m.end()
                continue
            raw_n, i = nr
            raw_n = raw_n.strip()
            if raw_n.startswith("\\") and len(raw_n) >= 2:
                tok = raw_n[1:]
                if re.fullmatch(r"[A-Za-z@]+", tok):
                    name = tok
                elif len(tok) == 1:
                    name = tok
                    is_symbol = True
        elif i < n_clean and clean[i] == "\\":
            i += 1
            start_n = i
            if i < n_clean and (clean[i].isalpha() or clean[i] == "@"):
                while i < n_clean and (clean[i].isalpha() or clean[i] == "@"):
                    i += 1
                name = clean[start_n:i]
            elif i < n_clean:
                name = clean[i]
                is_symbol = True
                i += 1
        while i < n_clean and clean[i].isspace():
            i += 1

        nargs = 0
        default_opt: str | None = None
        if kind in _XPARSE_DEF_CMDS:
            if i < n_clean and clean[i] == "{":
                sr = extract_balanced(clean, i)
                if sr:
                    nargs, default_opt = _parse_xparse_argspec(sr[0])
                    i = sr[1]
                    while i < n_clean and clean[i].isspace():
                        i += 1
        else:
            if i < n_clean and clean[i] == "[":
                b1 = _extract_balanced_bracket(clean, i)
                if b1:
                    try:
                        nargs = int(b1[0].strip())
                    except ValueError:
                        nargs = 0
                    i = b1[1]
                    while i < n_clean and clean[i].isspace():
                        i += 1
            if i < n_clean and clean[i] == "[":
                b2 = _extract_balanced_bracket(clean, i)
                if b2:
                    default_opt = b2[0]
                    i = b2[1]
                    while i < n_clean and clean[i].isspace():
                        i += 1

        if i < n_clean and clean[i] == "{":
            br = extract_balanced(clean, i)
            if br:
                body, i = br
                _register_macro(name, is_symbol, nargs, default_opt, body)
        pos = max(i, m.end())

    # 5. \def\foo[#1...]{body}
    def_re = re.compile(r"\\def\\([A-Za-z@]+)([#0-9\s]*)\{")
    pos = 0
    while pos < n_clean:
        m = def_re.search(clean, pos)
        if not m:
            break
        name = m.group(1)
        param_spec = m.group(2) or ""
        res = extract_balanced(clean, m.end() - 1)
        if not res:
            pos = m.end()
            continue
        body, next_pos = res
        pos = next_pos
        nargs = len(re.findall(r"#[1-9]", param_spec))
        if ("\\" + name) not in katex_macros and name not in body_macros and name not in opt_math_macros:
            _register_macro(name, False, nargs, None, body)

    # 6. Safe standalone \let aliases (e.g. \let\eps\varepsilon)
    for alias, target in let_aliases.items():
        if (
            alias not in _SKIP_MACRO_NAMES
            and alias not in _SKIP_DIRECTIVES
            and ("\\" + alias) not in katex_macros
            and alias not in body_macros
            and alias not in opt_math_macros
        ):
            # Resolve chain
            cur = target
            seen: set[str] = {alias}
            while cur in let_aliases and cur not in seen:
                seen.add(cur)
                cur = let_aliases[cur]
            if cur != alias and re.fullmatch(r"[A-Za-z]+", cur):
                katex_macros["\\" + alias] = "\\" + cur

    return {
        "katex_macros": katex_macros,
        "opt_math_macros": opt_math_macros,
        "body_macros": body_macros,
        "paired_delims": paired_delims,
        "symbol_math_macros": symbol_math_macros,
        "let_aliases": let_aliases,
    }


def extract_body_macros(preamble: str, palette: dict[str, str] | None = None) -> dict[str, dict[str, Any]]:
    """Extract safe structural/text/color/loop macro definitions from preamble."""
    return extract_macro_registry(preamble, palette=palette)["body_macros"]


def _break_block_envs_outside_math(text: str, palette: dict[str, str] | None = None) -> str:
    """Insert line breaks around block-level environments/headings/hrules ONLY outside math mode."""
    if not text:
        return text
    pal = palette or {}
    out: list[str] = []
    i = 0
    n = len(text)
    math_mode: str | None = None
    math_env_depth = 0

    while i < n:
        ch = text[i]
        # Track inline/display math delimiters
        if ch == "$" and not _is_escaped(text, i):
            if math_mode is None:
                if i + 1 < n and text[i + 1] == "$":
                    math_mode = "$$"
                    out.append("$$")
                    i += 2
                    continue
                math_mode = "$"
                out.append("$")
                i += 1
                continue
            if math_mode == "$$" and i + 1 < n and text[i + 1] == "$":
                math_mode = None
                out.append("$$")
                i += 2
                continue
            if math_mode == "$":
                math_mode = None
                out.append("$")
                i += 1
                continue
            out.append("$")
            i += 1
            continue

        if ch == "\\" and not _is_escaped(text, i):
            if i + 1 < n and text[i + 1] == "(" and math_mode is None:
                math_mode = "\\("
                out.append("\\(")
                i += 2
                continue
            if i + 1 < n and text[i + 1] == ")" and math_mode == "\\(":
                math_mode = None
                out.append("\\)")
                i += 2
                continue
            if i + 1 < n and text[i + 1] == "[" and math_mode is None:
                math_mode = "\\["
                out.append("\\[")
                i += 2
                continue
            if i + 1 < n and text[i + 1] == "]" and math_mode == "\\[":
                math_mode = None
                out.append("\\]")
                i += 2
                continue

            # Only split block-level envs/headings/hrules when completely outside math mode!
            if math_mode is None:
                if text.startswith("\\begin{", i):
                    res = extract_balanced(text, i + 6)
                    if res:
                        env_name, after_env = res
                        if env_name in _MATH_INNER_ENVS or math_env_depth > 0:
                            out.append(text[i:after_env])
                            i = after_env
                            continue
                        if env_name in _MATH_ENVS or env_name == "subequations":
                            math_env_depth += 1
                        # Include optional [...] argument on same line (flattening internal newlines!)
                        k = after_env
                        while k < n and text[k] in " \t":
                            k += 1
                        opt_str = ""
                        if k < n and text[k] == "[":
                            bres = _extract_balanced_bracket(text, k)
                            if bres:
                                flat_opt = re.sub(r"\s*\n\s*", " ", bres[0]).strip()
                                opt_str = f"[{flat_opt}]"
                                after_env = bres[1]
                        out.append(f"\n\\begin{{{env_name}}}{opt_str}\n")
                        i = after_env
                        continue

                if text.startswith("\\end{", i):
                    res = extract_balanced(text, i + 4)
                    if res:
                        env_name, after_env = res
                        if env_name in _MATH_ENVS or env_name == "subequations":
                            math_env_depth = max(0, math_env_depth - 1)
                            out.append(f"\n\\end{{{env_name}}}\n")
                            i = after_env
                            continue
                        if env_name in _MATH_INNER_ENVS or math_env_depth > 0:
                            out.append(text[i:after_env])
                            i = after_env
                            continue
                        out.append(f"\n\\end{{{env_name}}}\n")
                        i = after_env
                        continue

                if math_env_depth == 0:
                    # Break headings onto their own line
                    m_sec = re.match(r"\\(?:part|chapter|section|subsection|subsubsection|paragraph|subparagraph)\*?(?:\[[^\]]*\])?\{", text[i:])
                    if m_sec:
                        out.append("\n" + m_sec.group(0))
                        i += m_sec.end()
                        continue
                    # Break \lrhrule markers onto their own line
                    m_lhr = re.match(r"\\lrhrule(?:\[[^\]]*\])*\{[^}]*\}", text[i:])
                    if m_lhr:
                        out.append("\n" + m_lhr.group(0) + "\n")
                        i += m_lhr.end()
                        continue
                    # Break standalone inline \hrule height ... onto dedicated \lrhrule line
                    m_hr = re.match(r"\\hrule(?:\s+(?:height|width|depth)\s*[0-9.]+(?:pt|em|ex|cm|mm|in))*", text[i:])
                    if m_hr:
                        out.append("\n\\lrhrule{}\n")
                        i += m_hr.end()
                        continue

        # Scoped colored horizontal rule: {\color{...}\hrule height 0.5pt}
        if math_mode is None and math_env_depth == 0 and ch == "{":
            m_chr = re.match(
                r"\{\s*\\color\{([^}]+)\}\s*\\hrule(?:\s+(?:height|width|depth)\s*[0-9.]+(?:pt|em|ex|cm|mm|in))*\s*\}",
                text[i:],
            )
            if m_chr:
                col_hex = _resolve_xcolor(m_chr.group(1), pal)
                out.append(f"\n\\lrhrule{{{col_hex}}}\n")
                i += m_chr.end()
                continue

        out.append(ch)
        i += 1
    return "".join(out)


def _replace_direct_ruling_loops(text: str, palette: dict[str, str] | None = None) -> str:
    """Detect raw TeX blank-line/ruling loops written directly in body text and emit \\lrhrule[answer-lines]."""
    if "\\loop" not in text and "\\foreach" not in text:
        return text
    pal = palette or {}

    def _repl_tex_loop(m: re.Match[str]) -> str:
        chunk = m.group(0)
        m_cnt = re.search(r"\\ifnum\s*\\[A-Za-z]+\s*<\s*(\d+)", chunk)
        cnt = int(m_cnt.group(1)) if m_cnt else 4
        m_col = re.search(r"\\color\{([^}]+)\}", chunk)
        col = _resolve_xcolor(m_col.group(1), pal) if m_col else ""
        return f"\n\\lrhrule[answer-lines][{col}]{{{cnt}}}\n"

    text = re.sub(
        r"(?:\{\s*)?(?:\\parskip\s*=\s*[^\s\\]+\s*)?(?:\\offinterlineskip\s*)?(?:\\[A-Za-z]+\s*=\s*\d+(?:\\relax)?\s*)?\\loop\b.*?\\(?:hrule|rule)\b.*?\\repeat\b(?:\s*\})?",
        _repl_tex_loop,
        text,
        flags=re.S,
    )

    def _repl_foreach_loop(m: re.Match[str]) -> str:
        chunk = m.group(0)
        m_range = re.search(r"\{1\s*,\s*\.\.\.\s*,\s*(\d+)\}", chunk)
        cnt = int(m_range.group(1)) if m_range else 4
        m_col = re.search(r"\\color\{([^}]+)\}", chunk)
        col = _resolve_xcolor(m_col.group(1), pal) if m_col else ""
        return f"\n\\lrhrule[answer-lines][{col}]{{{cnt}}}\n"

    text = re.sub(
        r"(?:\\begingroup\s*)?(?:\\color\{[^}]+\}\s*)?\\foreach\s+\\[A-Za-z]+\s+in\s+\{[^}]+\}\s*\{[^{}]*\\(?:hrule|rule)\b[^{}]*\}(?:\s*\\endgroup)?",
        _repl_foreach_loop,
        text,
        flags=re.S,
    )
    return text


def _expand_body_macros_in_lines(
    lines: list[SourceLine],
    body_macros: dict[str, dict[str, Any]],
    if_flags: dict[str, bool] | None = None,
    palette: dict[str, str] | None = None,
) -> list[SourceLine]:
    """Expand structural/text/color/loop preamble macros outside math & verbatim, evaluating embedded conditionals."""
    if not lines:
        return lines
    if not body_macros:
        # Fast path: only scan if a direct TeX ruling loop exists outside TikZ/verbatim/comment
        if not any("\\loop" in sl.text or "\\foreach" in sl.text for sl in lines):
            return lines
        pal = palette or {}
        out_direct: list[SourceLine] = []
        in_skip_env: str | None = None
        i = 0
        n = len(lines)
        while i < n:
            sl = lines[i]
            if in_skip_env is not None:
                out_direct.append(sl)
                if f"\\end{{{in_skip_env}}}" in sl.text:
                    in_skip_env = None
                i += 1
                continue
            code = strip_tex_comment(sl.text)
            if "\\begin{" in code:
                mv = _BEGIN_ENV_PREFIX_RE.match(code)
                if mv and mv.group(1) in (_OPAQUE_ENVS | _TIKZ_ENVS):
                    out_direct.append(sl)
                    if f"\\end{{{mv.group(1)}}}" not in code:
                        in_skip_env = mv.group(1)
                    i += 1
                    continue
            if "\\loop" in code or ("\\foreach" in code and ("\\rule" in code or "\\hrule" in code)):
                buf_lp = [code]
                end_i = i
                while end_i + 1 < n and (end_i - i) < 30:
                    joined_lp = "\n".join(buf_lp)
                    if "\\repeat" in joined_lp or ("\\foreach" in joined_lp and joined_lp.count("{") <= joined_lp.count("}")):
                        break
                    end_i += 1
                    buf_lp.append(strip_tex_comment(lines[end_i].text))
                replaced_lp = _replace_direct_ruling_loops("\n".join(buf_lp), pal)
                for sub_ln in replaced_lp.splitlines():
                    if sub_ln.strip():
                        out_direct.append(SourceLine(file=sl.file, line=sl.line, text=sub_ln))
                i = end_i + 1
                continue
            out_direct.append(sl)
            i += 1
        return out_direct

    names_alt = "|".join(sorted((re.escape(k) for k in body_macros), key=len, reverse=True))
    macro_re = re.compile(rf"\\({names_alt})(?![A-Za-z])")
    flags = dict(if_flags or {})
    pal = palette or {}

    def _expand_chunk_once(text_chunk: str) -> tuple[str, bool]:
        """Mode-aware single pass macro expansion (never expands body macros inside math mode!)."""
        res_parts: list[str] = []
        pos = 0
        n_c = len(text_chunk)
        math_mode: str | None = None
        math_env_depth = 0
        changed = False

        while pos < n_c:
            ch = text_chunk[pos]
            if ch == "$" and not _is_escaped(text_chunk, pos):
                if math_mode is None:
                    if pos + 1 < n_c and text_chunk[pos + 1] == "$":
                        math_mode = "$$"
                        res_parts.append("$$")
                        pos += 2
                        continue
                    math_mode = "$"
                    res_parts.append("$")
                    pos += 1
                    continue
                if math_mode == "$$" and pos + 1 < n_c and text_chunk[pos + 1] == "$":
                    math_mode = None
                    res_parts.append("$$")
                    pos += 2
                    continue
                if math_mode == "$":
                    math_mode = None
                    res_parts.append("$")
                    pos += 1
                    continue
                res_parts.append("$")
                pos += 1
                continue

            if ch == "\\" and not _is_escaped(text_chunk, pos):
                if pos + 1 < n_c and text_chunk[pos + 1] == "(" and math_mode is None:
                    math_mode = "\\("
                    res_parts.append("\\(")
                    pos += 2
                    continue
                if pos + 1 < n_c and text_chunk[pos + 1] == ")" and math_mode == "\\(":
                    math_mode = None
                    res_parts.append("\\)")
                    pos += 2
                    continue
                if pos + 1 < n_c and text_chunk[pos + 1] == "[" and math_mode is None:
                    math_mode = "\\["
                    res_parts.append("\\[")
                    pos += 2
                    continue
                if pos + 1 < n_c and text_chunk[pos + 1] == "]" and math_mode == "\\[":
                    math_mode = None
                    res_parts.append("\\]")
                    pos += 2
                    continue

                if math_mode is None:
                    if text_chunk.startswith("\\begin{", pos):
                        r_env = extract_balanced(text_chunk, pos + 6)
                        if r_env:
                            if r_env[0] in _MATH_ENVS or r_env[0] == "subequations":
                                math_env_depth += 1
                            res_parts.append(text_chunk[pos : r_env[1]])
                            pos = r_env[1]
                            continue
                    if text_chunk.startswith("\\end{", pos):
                        r_env = extract_balanced(text_chunk, pos + 4)
                        if r_env:
                            if r_env[0] in _MATH_ENVS or r_env[0] == "subequations":
                                math_env_depth = max(0, math_env_depth - 1)
                            res_parts.append(text_chunk[pos : r_env[1]])
                            pos = r_env[1]
                            continue

                    if math_env_depth == 0:
                        mm = macro_re.match(text_chunk, pos)
                        if mm:
                            spec = body_macros[mm.group(1)]
                            nargs = spec["nargs"]
                            default_opt = spec["default"]
                            cur = mm.end()
                            args: list[str] = []
                            if default_opt is not None:
                                while cur < n_c and text_chunk[cur].isspace():
                                    cur += 1
                                if cur < n_c and text_chunk[cur] == "[":
                                    bres = _extract_balanced_bracket(text_chunk, cur)
                                    if bres:
                                        args.append(bres[0])
                                        cur = bres[1]
                                    else:
                                        args.append(default_opt)
                                else:
                                    args.append(default_opt)
                            parsed_ok = True
                            while len(args) < nargs:
                                while cur < n_c and text_chunk[cur].isspace():
                                    cur += 1
                                if cur < n_c and text_chunk[cur] == "{":
                                    cres = extract_balanced(text_chunk, cur)
                                    if not cres:
                                        parsed_ok = False
                                        break
                                    args.append(cres[0])
                                    cur = cres[1]
                                else:
                                    parsed_ok = False
                                    break
                            if parsed_ok:
                                expanded = spec["body"]
                                # Substitute args safely via single-pass regex so arg text containing #2 isn't re-substituted
                                if args:
                                    expanded = re.sub(
                                        r"#([1-9])",
                                        lambda am: args[int(am.group(1)) - 1] if int(am.group(1)) <= len(args) else am.group(0),
                                        expanded,
                                    )
                                # If the macro took 0 args and was followed by {}, consume trailing {}
                                if nargs == 0 and cur + 1 < n_c and text_chunk[cur : cur + 2] == "{}":
                                    cur += 2
                                res_parts.append(expanded)
                                pos = cur
                                changed = True
                                continue

            res_parts.append(ch)
            pos += 1

        return "".join(res_parts), changed

    out: list[SourceLine] = []
    i = 0
    n = len(lines)
    skip_env: str | None = None
    math_env_depth = 0

    while i < n:
        sl = lines[i]
        if skip_env is not None:
            out.append(sl)
            if f"\\end{{{skip_env}}}" in sl.text:
                skip_env = None
            i += 1
            continue

        code = strip_tex_comment(sl.text)
        if "\\begin{" in code:
            mv = _BEGIN_ENV_PREFIX_RE.match(code)
            if mv and mv.group(1) in (_OPAQUE_ENVS | _TIKZ_ENVS):
                out.append(sl)
                if f"\\end{{{mv.group(1)}}}" not in code:
                    skip_env = mv.group(1)
                i += 1
                continue

        if math_env_depth > 0 or ("\\begin{" in code and _MATH_ENV_BEGIN_RE.search(code)):
            math_env_depth = max(0, math_env_depth + len(_MATH_ENV_BEGIN_RE.findall(code)) - len(_MATH_ENV_END_RE.findall(code)))
            out.append(sl)
            i += 1
            continue

        # Check for direct TeX ruling loop starting on this line
        if "\\loop" in code or ("\\foreach" in code and ("\\rule" in code or "\\hrule" in code)):
            buf_lp = [code]
            end_i = i
            while end_i + 1 < n and (end_i - i) < 30:
                joined_lp = "\n".join(buf_lp)
                if "\\repeat" in joined_lp or ("\\foreach" in joined_lp and joined_lp.count("{") <= joined_lp.count("}")):
                    break
                end_i += 1
                buf_lp.append(strip_tex_comment(lines[end_i].text))
            replaced_lp = _replace_direct_ruling_loops("\n".join(buf_lp), pal)
            for sub_ln in replaced_lp.splitlines():
                if sub_ln.strip():
                    out.append(SourceLine(file=sl.file, line=sl.line, text=sub_ln))
            i = end_i + 1
            continue

        m = macro_re.search(code)
        if not m:
            out.append(sl)
            i += 1
            continue

        # Accumulate enough subsequent lines if braces of this macro call span multiple lines
        buf_lines = [code]
        end_i = i
        while end_i + 1 < n and (end_i - i) < 200:
            joined = "\n".join(buf_lines)
            ok = True
            cur_pos = m.end()
            spec = body_macros[m.group(1)]
            nargs = spec["nargs"]
            has_opt = spec["default"] is not None
            rem_args = nargs
            while cur_pos < len(joined) and joined[cur_pos].isspace():
                cur_pos += 1
            if has_opt and cur_pos < len(joined) and joined[cur_pos] == "[":
                bres = _extract_balanced_bracket(joined, cur_pos)
                if not bres:
                    ok = False
                else:
                    cur_pos = bres[1]
                    rem_args -= 1
            elif has_opt:
                rem_args -= 1
            for _ in range(max(0, rem_args)):
                while cur_pos < len(joined) and joined[cur_pos].isspace():
                    cur_pos += 1
                if cur_pos < len(joined) and joined[cur_pos] == "{":
                    cres = extract_balanced(joined, cur_pos)
                    if not cres:
                        ok = False
                        break
                    cur_pos = cres[1]
                else:
                    break
            if ok:
                break
            end_i += 1
            buf_lines.append(strip_tex_comment(lines[end_i].text))

        text_chunk = "\n".join(buf_lines)
        any_changed = False
        for _depth in range(4):
            text_chunk, changed = _expand_chunk_once(text_chunk)
            if not changed:
                break
            any_changed = True
            # Evaluate any conditionals revealed by macro expansion BEFORE next pass (avoids expanding dead branches!)
            if re.search(r"\\(?:if[A-Za-z@]+|else|fi)(?![A-Za-z@])", text_chunk):
                tmp_lines = [SourceLine(file=sl.file, line=sl.line, text=ln) for ln in text_chunk.splitlines()]
                eval_lines, flags = _evaluate_conditionals_in_lines(tmp_lines, initial_flags=flags, skip_macro_def_bodies=False)
                text_chunk = "\n".join(x.text for x in eval_lines)

        if any_changed:
            text_chunk = _replace_direct_ruling_loops(text_chunk, pal)
            text_chunk = _break_block_envs_outside_math(text_chunk, pal)
            for sub_ln in text_chunk.splitlines():
                if sub_ln.strip():
                    out.append(SourceLine(file=sl.file, line=sl.line, text=sub_ln))
        else:
            for k in range(i, end_i + 1):
                out.append(lines[k])
        i = end_i + 1
    return out


_SCOPED_SWITCH_PREFIX_RE = re.compile(
    r"^(?:\\noindent(?![A-Za-z])\s*)?\{\s*"
    r"(?:\\(?:small|footnotesize|scriptsize|tiny|normalsize|large|Large|LARGE|huge|Huge|bfseries|mdseries|itshape|rmfamily|sffamily|ttfamily|centering|raggedright|raggedleft|selectfont|noindent)(?![A-Za-z])\s*"
    r"|\\(?:color|zihao|linespread)\{[^}]*\}\s*"
    r"|\\fontsize\{[^}]*\}\{[^}]*\}\s*"
    r"|\\(?:renewcommand|setlength)\{[^}]*\}\{[^}]*\}\s*)*"
)


_STANDALONE_HRULE_RE = re.compile(r"^\{?\s*(?:\\color\{([^}]+)\}\s*)?\\hrule\b[^}]*\}?\s*$")
_SCOPED_END_CLOSE_RE = re.compile(r"^\\end\{[A-Za-z0-9_*-]+\}\s*\}+\s*$")


def _unwrap_scoped_env_lines(lines: list[SourceLine], palette: dict[str, str]) -> list[SourceLine]:
    """Unwrap brace-grouped environments like {\\footnotesize\\begin{enumerate}...\\end{enumerate}} and hrules."""
    out: list[SourceLine] = []
    pending_close_braces = 0
    verb_env: str | None = None
    i = 0
    n = len(lines)
    while i < n:
        sl = lines[i]
        if verb_env is not None:
            out.append(sl)
            if f"\\end{{{verb_env}}}" in sl.text:
                verb_env = None
            i += 1
            continue
        txt_raw = sl.text
        if pending_close_braces == 0 and "\\begin{" not in txt_raw and "\\hrule" not in txt_raw and "{" not in txt_raw:
            out.append(sl)
            i += 1
            continue
        code = strip_tex_comment(txt_raw)
        stripped = code.strip()
        if "\\begin{" in stripped:
            mv = _BEGIN_ENV_PREFIX_RE.match(stripped)
            if mv and mv.group(1) in _OPAQUE_ENVS:
                out.append(sl)
                if f"\\end{{{mv.group(1)}}}" not in code:
                    verb_env = mv.group(1)
                i += 1
                continue

        # Standalone colored/plain horizontal rule: {\color{tealmain}\hrule height 1.3pt} or \hrule
        if "\\hrule" in stripped:
            m_hr = _STANDALONE_HRULE_RE.match(stripped)
            if m_hr:
                col = _resolve_xcolor(m_hr.group(1) or "", palette) if m_hr.group(1) else ""
                out.append(SourceLine(file=sl.file, line=sl.line, text=f"\\lrhrule{{{col}}}"))
                i += 1
                continue

        # Leading '{<style switches> \begin{env}...' or '{<style switches>' followed on next line by '\begin{env}'
        if stripped.startswith("{") or stripped.startswith("\\noindent{"):
            mp = _SCOPED_SWITCH_PREFIX_RE.match(stripped)
            if mp and mp.end() > 0:
                rem = stripped[mp.end() :].strip()
                if rem.startswith("\\begin{"):
                    pending_close_braces += 1
                    # Also strip trailing '}' if the matching \end is on the same line
                    if rem.endswith("}") and "\\end{" in rem:
                        rem = rem[:-1].rstrip()
                        pending_close_braces -= 1
                    out.append(SourceLine(file=sl.file, line=sl.line, text=rem))
                    i += 1
                    continue
                if not rem and i + 1 < n:
                    nxt = strip_tex_comment(lines[i + 1].text).strip()
                    if nxt.startswith("\\begin{"):
                        pending_close_braces += 1
                        i += 1
                        continue

        # Strip matching trailing '}' after \end{env} when we unwrapped an opening scoped brace
        if pending_close_braces > 0 and _SCOPED_END_CLOSE_RE.match(stripped):
            new_s = stripped
            while pending_close_braces > 0 and new_s.endswith("}"):
                new_s = new_s[:-1].rstrip()
                pending_close_braces -= 1
            out.append(SourceLine(file=sl.file, line=sl.line, text=new_s))
            i += 1
            continue
        if pending_close_braces > 0 and stripped == "}":
            pending_close_braces -= 1
            i += 1
            continue

        out.append(sl)
        i += 1
    return out


_BUILTIN_THEOREM_OVERRIDE_NAMES = {
    "definition",
    "theorem",
    "lemma",
    "corollary",
    "proposition",
    "example",
    "remark",
    "axiom",
    "conjecture",
    "claim",
    "assumption",
    "notation",
    "fact",
    "observation",
    "property",
    "problem",
    "proof",
    "solution",
}
_CUSTOM_STRUCTURED_ENV_NAMES = {
    "solution",
    "exercises",
    "exercise",
    "errata",
    "note",
    "hint",
    "answer",
    "question",
    "problem",
    "summary",
    "tip",
    "warning",
    "caution",
    "case",
}
_NON_THEOREM_ENVS = (
    _MATH_ENVS
    | _MATH_INNER_ENVS
    | _LIST_ENVS
    | _VERBATIM_ENVS
    | _TIKZ_ENVS
    | _FIGURE_ENVS
    | _TABLE_ENVS
    | _STANDALONE_TABLE_ENVS
    | _QUOTE_ENVS
    | _DROP_ENVS
    | _UNWRAP_LAYOUT_ENVS
    | {"document", "abstract", "subequations", "thebibliography", "algorithm", "algorithm*", "tcolorbox", "lrbox"}
)


def _strip_heading_formatting(raw: str) -> str:
    """Unwrap inline font-formatting wrappers from a theorem/proof heading label."""
    s = _clean_outside_math(raw.strip())
    for cmd in ("textbf", "textit", "emph", "textrm", "textsf", "textsc", "textup", "textnormal", "textmd"):
        if f"\\{cmd}" in s:
            s = _replace_cmd_balanced(s, cmd, lambda inner: inner)
    return s.strip()


def _extract_heading_from_newenv_begin(beg_body: str, allow_italic: bool = False) -> tuple[str, bool]:
    """Extract (heading_text, found_heading) from a \\newenvironment begin-code."""
    # 1. \textbf{...} (or \textit{...} when allow_italic)
    cmds = ("textbf", "textit", "emph") if allow_italic else ("textbf",)
    for cmd in cmds:
        m = re.search(rf"\\{cmd}\s*\{{", beg_body)
        if m:
            res = extract_balanced(beg_body, m.end() - 1)
            if res:
                return res[0].strip(), True
    # 2. {\bfseries ...} or {\bf ...}
    m_sw = re.search(r"\{\s*(?:\\(?:large|Large|LARGE|small|normalsize|color\{[^}]*\})\s*)*\\(?:bfseries|bf)(?![A-Za-z])\s*", beg_body)
    if m_sw:
        res = extract_balanced(beg_body, m_sw.start())
        if res:
            inner = re.sub(
                r"^\s*(?:\\(?:large|Large|LARGE|small|normalsize|bfseries|bf)(?![A-Za-z])\s*|\\color\{[^}]*\}\s*)+",
                "",
                res[0],
            )
            return inner.strip(), True
    return "", False


def extract_numbering_config(preamble: str) -> dict[str, dict[str, str | None]]:
    """Parse preamble \\numberwithin / \\counterwithin / \\counterwithout and \\the(equation|figure|table|algorithm)."""
    cfg: dict[str, dict[str, str | None]] = {}
    if not preamble:
        return cfg
    clean = "\n".join(strip_tex_comment(ln) for ln in preamble.splitlines())
    targets = {"equation", "figure", "table", "algorithm"}
    parents = {"chapter", "section", "subsection"}

    # Scan \numberwithin, \counterwithin, \counterwithout, and \renewcommand{\the...} in document order
    tok_re = re.compile(
        r"\\(numberwithin|counterwithin|counterwithout)(\*)?\s*\{([^}]+)\}\s*\{([^}]+)\}"
        r"|\\(?:renewcommand|providecommand|def)\*?\s*(?:\{\\the(equation|figure|table|algorithm)\}|\\the(equation|figure|table|algorithm))\s*\{"
    )
    pos = 0
    n = len(clean)
    while pos < n:
        m = tok_re.search(clean, pos)
        if not m:
            break
        if m.group(1) is not None:
            cmd = m.group(1)
            starred = bool(m.group(2))
            child = m.group(3).strip()
            parent = m.group(4).strip()
            if child in targets:
                if cmd == "counterwithout":
                    cfg[child] = {"resetBy": None, "prefixBy": None}
                elif parent in parents:
                    cfg[child] = {
                        "resetBy": parent,
                        "prefixBy": None if starred else parent,
                    }
            pos = m.end()
            continue

        # \renewcommand{\theequation}{...}
        child = (m.group(5) or m.group(6) or "").strip()
        res = extract_balanced(clean, m.end() - 1)
        if not res:
            pos = m.end()
            continue
        body, pos = res
        entry = cfg.setdefault(child, {"resetBy": None, "prefixBy": None})
        if "\\thesubsection" in body or "\\arabic{subsection}" in body:
            entry["prefixBy"] = "subsection"
        elif "\\thesection" in body or "\\arabic{section}" in body:
            entry["prefixBy"] = "section"
        elif "\\thechapter" in body or "\\arabic{chapter}" in body:
            entry["prefixBy"] = "chapter"
        elif f"\\arabic{{{child}}}" in body:
            entry["prefixBy"] = None
    return cfg


def _classify_enumitem_label(raw_label: str) -> tuple[str, str]:
    """Classify an enumitem label=... spec into (listStyle, staticMarker).

    If the label contains a counter wildcard (\\arabic*, \\roman*, \\alph*, etc.), returns (listStyle, "").
    If the label is empty, returns ("none", "").
    If the label is a static custom marker (e.g. $1^\\circ$), returns ("none", cleaned_marker).
    """
    s = raw_label.strip()
    if s.startswith("{") and s.endswith("}"):
        res = extract_balanced(s, 0)
        if res and res[1] == len(s):
            s = res[0].strip()
    if not s:
        return "none", ""
    # Unwrap outer font wrappers when inspecting counter pattern
    norm = s
    for cmd in ("textbf", "textit", "emph", "textrm", "textsf", "textup", "textnormal", "normalfont", "bfseries"):
        if f"\\{cmd}" in norm:
            norm = _replace_cmd_balanced(norm, cmd, lambda inner: inner)
    norm = re.sub(r"\\(?:bfseries|normalfont|rmfamily|sffamily|ttfamily|scriptsize|footnotesize|small|large)(?![A-Za-z])\s*", "", norm).strip()
    if norm.startswith("{") and norm.endswith("}"):
        res = extract_balanced(norm, 0)
        if res and res[1] == len(norm):
            norm = res[0].strip()

    has_counter = bool(re.search(r"\\(?:arabic|roman|Roman|alph|Alph)(?:\*|\{[^}]*\})", norm))
    if has_counter:
        if "\\textcircled" in norm and "\\arabic" in norm:
            return "circled-arabic", ""
        if re.fullmatch(r"\(\s*\\arabic(?:\*|\{[^}]*\})\s*\)", norm):
            return "paren-arabic", ""
        if re.fullmatch(r"\(\s*\\roman(?:\*|\{[^}]*\})\s*\)", norm):
            return "paren-roman", ""
        if re.fullmatch(r"\(\s*\\Roman(?:\*|\{[^}]*\})\s*\)", norm):
            return "paren-Roman", ""
        if re.fullmatch(r"\(\s*\\alph(?:\*|\{[^}]*\})\s*\)", norm):
            return "paren-alpha", ""
        if re.fullmatch(r"\(\s*\\Alph(?:\*|\{[^}]*\})\s*\)", norm):
            return "paren-Alpha", ""
        if re.fullmatch(r"\\arabic(?:\*|\{[^}]*\})\s*\)", norm):
            return "arabic-paren", ""
        if re.fullmatch(r"\\roman(?:\*|\{[^}]*\})\s*\)", norm):
            return "roman-paren", ""
        if re.fullmatch(r"\\alph(?:\*|\{[^}]*\})\s*\)", norm):
            return "alpha-paren", ""
        if re.fullmatch(r"\\Alph(?:\*|\{[^}]*\})\s*\)", norm):
            return "Alpha-paren", ""
        if re.fullmatch(r"\[\s*\\arabic(?:\*|\{[^}]*\})\s*\]", norm):
            return "bracket-arabic", ""
        if re.fullmatch(r"\\arabic(?:\*|\{[^}]*\})\.?", norm):
            return "arabic", ""
        if re.fullmatch(r"\\roman(?:\*|\{[^}]*\})\.?", norm):
            return "lower-roman", ""
        if re.fullmatch(r"\\Roman(?:\*|\{[^}]*\})\.?", norm):
            return "upper-roman", ""
        if re.fullmatch(r"\\alph(?:\*|\{[^}]*\})\.?", norm):
            return "lower-alpha", ""
        if re.fullmatch(r"\\Alph(?:\*|\{[^}]*\})\.?", norm):
            return "upper-alpha", ""
        return "", ""

    # Short enumerate/paralist syntax or static label
    short_map = {
        "(1)": "paren-arabic",
        "(i)": "paren-roman",
        "(I)": "paren-Roman",
        "(a)": "paren-alpha",
        "(A)": "paren-Alpha",
        "1)": "arabic-paren",
        "i)": "roman-paren",
        "a)": "alpha-paren",
        "A)": "Alpha-paren",
    }
    if norm in short_map:
        return short_map[norm], ""
    return "none", s


def _parse_enumitem_options(opts_str: str, math_ctx: MathContext | None = None) -> dict[str, Any]:
    """Parse enumitem / enumerate optional [...] argument into {start, resume, listStyle, staticMarker}."""
    res: dict[str, Any] = {}
    s = opts_str.strip()
    if not s:
        return res

    # Short enumerate/paralist package syntax without '=' (e.g. [(1)], [(i)], [a)])
    if "=" not in s and not re.search(r"\b(?:resume|nosep|wide|leftmargin)\b", s):
        style, static_m = _classify_enumitem_label(s)
        if style:
            res["listStyle"] = style
        if static_m and not style:
            res["staticMarker"] = _clean_outside_math(static_m, math_ctx)
        return res

    # Parse key=val pairs respecting nested braces
    if re.search(r"(?:^|,)\s*resume\*?(?:\s*=\s*[^,]+)?\s*(?:,|$)", s):
        res["resume"] = True
    m_start = re.search(r"(?:^|,)\s*start\s*=\s*(-?\d+)", s)
    if m_start:
        try:
            res["start"] = int(m_start.group(1))
        except ValueError:
            pass
    m_lbl = re.search(r"(?:^|,)\s*label\s*=\s*", s)
    if m_lbl:
        k = m_lbl.end()
        if k < len(s) and s[k] == "{":
            br = extract_balanced(s, k)
            raw_lbl = br[0] if br else ""
        else:
            # Scan until top-level comma
            depth = 0
            start_k = k
            while k < len(s):
                ch = s[k]
                if ch == "\\":
                    k += 2
                    continue
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth = max(0, depth - 1)
                elif ch == "," and depth == 0:
                    break
                k += 1
            raw_lbl = s[start_k:k].strip()
        style, static_m = _classify_enumitem_label(raw_lbl)
        if style:
            res["listStyle"] = style
        if static_m:
            res["staticMarker"] = _clean_outside_math(static_m, math_ctx)
    return res


def extract_setlist_styles(preamble: str) -> dict[tuple[str, int], str]:
    """Parse preamble \\setlist[enumerate,1]{label=...} defaults into {(env, level): listStyle}."""
    styles: dict[tuple[str, int], str] = {}
    if not preamble or "\\setlist" not in preamble:
        return styles
    clean = "\n".join(strip_tex_comment(ln) for ln in preamble.splitlines())
    sl_re = re.compile(r"\\setlist\*?\s*")
    pos = 0
    n = len(clean)
    while pos < n:
        m = sl_re.search(clean, pos)
        if not m:
            break
        i = m.end()
        spec = ""
        if i < n and clean[i] == "[":
            br = _extract_balanced_bracket(clean, i)
            if br:
                spec, i = br
                while i < n and clean[i].isspace():
                    i += 1
        if i < n and clean[i] == "{":
            cr = extract_balanced(clean, i)
            if cr:
                body, i = cr
                parsed = _parse_enumitem_options(body)
                lstyle = parsed.get("listStyle") or ""
                if lstyle:
                    parts = [p.strip() for p in spec.split(",") if p.strip()]
                    envs_list: list[str] = []
                    levels_list: list[int] = []
                    for p in parts:
                        if p.isdigit():
                            levels_list.append(int(p))
                        else:
                            envs_list.append(p)
                    if not envs_list:
                        envs_list = ["enumerate"]
                    if not levels_list:
                        levels_list = [0]
                    for ev in envs_list:
                        for lv in levels_list:
                            styles[(ev, lv)] = lstyle
        pos = max(i, m.end())
    return styles


def extract_theorem_envs(
    preamble: str,
    is_cjk: bool = True,
    tcolorbox_envs: dict[str, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Build theorem environment definitions from built-ins + preamble \\newtheorem/\\declaretheorem/\\newenvironment."""
    base_map = _THEOREM_ENVS if is_cjk else _THEOREM_ENVS_EN
    envs: dict[str, dict[str, Any]] = {
        k: {
            "title": v,
            "counter": k,
            "numbered": k not in _UNNUMBERED_PROOF_LIKE_ENVS,
            "style": "definition" if k in _THEOREM_UPRIGHT_ENVS else "plain",
            "optReplacesTitle": k in _UNNUMBERED_PROOF_LIKE_ENVS,
            "hasQed": k in _UNNUMBERED_PROOF_LIKE_ENVS,
        }
        for k, v in base_map.items()
    }
    clean = "\n".join(strip_tex_comment(ln) for ln in preamble.splitlines())
    tcb_names = set((tcolorbox_envs or {}).keys())

    # 1. Extract \renewcommand{\proofname}{...} / \providecommand{\proofname}{...} / \def\proofname{...}
    m_pn = re.search(
        r"\\(?:renewcommand|providecommand|def)\*?\s*(?:\{\\proofname\}|\\proofname)\s*\{",
        clean,
    )
    if m_pn:
        pn_res = extract_balanced(clean, m_pn.end() - 1)
        if pn_res:
            pn_clean = _strip_heading_formatting(pn_res[0])
            if pn_clean:
                envs["proof"]["title"] = pn_clean

    cur_style = "plain"

    # 2. Track \theoremstyle{...} order along with \newtheorem
    pos = 0
    nt_re = re.compile(r"\\(?:theoremstyle\s*\{([^}]+)\}|newtheorem(\*)?\s*\{)")
    while pos < len(clean):
        m = nt_re.search(clean, pos)
        if not m:
            break
        if m.group(1) is not None:
            st_raw = m.group(1).strip().lower()
            cur_style = "definition" if st_raw in {"definition", "remark"} else "plain"
            pos = m.end()
            continue
        starred = bool(m.group(2))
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
                within: str | None = None
                while i < len(clean) and clean[i].isspace():
                    i += 1
                if not shared and i < len(clean) and clean[i] == "[":
                    w_res = _extract_balanced_bracket(clean, i)
                    if w_res:
                        w_cand = w_res[0].strip()
                        if w_cand in {"chapter", "section", "subsection"}:
                            within = w_cand
                        i = w_res[1]
                title_clean = _clean_outside_math(title.strip()) or env_name
                if env_name:
                    eff_style = "definition" if (cur_style == "definition" or env_name in _THEOREM_UPRIGHT_ENVS) else "plain"
                    envs[env_name] = {
                        "title": title_clean,
                        "counter": shared or env_name,
                        "within": within,
                        "numbered": not starred and env_name != "proof",
                        "style": eff_style,
                        "optReplacesTitle": env_name == "proof",
                        "hasQed": env_name == "proof",
                    }
        pos = max(i, m.end())

    # 3. \declaretheorem[name=..., sibling=..., numbered=no, style=..., parent=...]{env}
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
                    m_par = re.search(r"(?:parent|numberwithin|within)\s*=\s*([A-Za-z0-9_]+)", opts)
                    within = m_par.group(1).strip() if (m_par and m_par.group(1).strip() in {"chapter", "section", "subsection"}) else None
                    numbered = not bool(re.search(r"numbered\s*=\s*(?:no|false|unless unique)", opts, re.I))
                    m_st = re.search(r"style\s*=\s*([A-Za-z0-9_]+)", opts)
                    eff_style = (
                        "definition"
                        if ((m_st and m_st.group(1).lower() in {"definition", "remark"}) or env_name in _THEOREM_UPRIGHT_ENVS)
                        else "plain"
                    )
                    envs[env_name] = {
                        "title": _clean_outside_math(title) or env_name,
                        "counter": shared,
                        "within": within,
                        "numbered": numbered and env_name != "proof",
                        "style": eff_style,
                        "optReplacesTitle": env_name == "proof",
                        "hasQed": env_name == "proof",
                    }
        pos = max(i, m.end())

    # 4. \newenvironment / \renewenvironment overrides & structured custom titled environments
    ne_re = re.compile(r"\\(?:newenvironment|renewenvironment)\*?\s*\{")
    pos = 0
    while pos < len(clean):
        m = ne_re.search(clean, pos)
        if not m:
            break
        e_res = extract_balanced(clean, m.end() - 1)
        if not e_res:
            pos = m.end()
            continue
        env_name, i = e_res
        env_name = env_name.strip()
        nargs = 0
        default_opt: str | None = None
        while i < len(clean) and clean[i].isspace():
            i += 1
        if i < len(clean) and clean[i] == "[":
            b1 = _extract_balanced_bracket(clean, i)
            if b1:
                try:
                    nargs = int(b1[0].strip())
                except ValueError:
                    nargs = 0
                i = b1[1]
                while i < len(clean) and clean[i].isspace():
                    i += 1
        if i < len(clean) and clean[i] == "[":
            b2 = _extract_balanced_bracket(clean, i)
            if b2:
                default_opt = b2[0].strip()
                i = b2[1]
                while i < len(clean) and clean[i].isspace():
                    i += 1
        beg_body = ""
        end_body = ""
        if i < len(clean) and clean[i] == "{":
            r1 = extract_balanced(clean, i)
            if r1:
                beg_body, i = r1
                while i < len(clean) and clean[i].isspace():
                    i += 1
        if i < len(clean) and clean[i] == "{":
            r2 = extract_balanced(clean, i)
            if r2:
                end_body, i = r2

        pos = max(i, m.end())
        if not env_name or env_name in tcb_names or env_name in _NON_THEOREM_ENVS:
            continue
        # Skip box-colored callouts (already handled by extract_tcolorbox_envs)
        if re.search(r"\\(?:fcolorbox|colorbox)\s*\{", beg_body + "\n" + end_body):
            continue

        # Detect proof-wrapping environments, e.g. \newenvironment{solution}{\begin{proof}[解]}{\end{proof}}
        m_pf_wrap = re.search(r"\\begin\{proof\}", beg_body)
        if m_pf_wrap and re.search(r"\\end\{proof\}", end_body):
            pf_pos = m_pf_wrap.end()
            while pf_pos < len(beg_body) and beg_body[pf_pos].isspace():
                pf_pos += 1
            pf_opt = ""
            if pf_pos < len(beg_body) and beg_body[pf_pos] == "[":
                b_pf = _extract_balanced_bracket(beg_body, pf_pos)
                if b_pf:
                    pf_opt = b_pf[0].strip()
            default_proof_title = str((envs.get("proof") or {}).get("title") or ("证明" if is_cjk else "Proof"))
            title_tpl = ""
            if "#1" in pf_opt:
                h_clean = _strip_heading_formatting(pf_opt)
                if h_clean and h_clean != "#1":
                    title_tpl = h_clean
                eff_title = _strip_heading_formatting(default_opt) if default_opt else default_proof_title
            elif pf_opt:
                eff_title = _strip_heading_formatting(pf_opt).rstrip(".:：") or default_proof_title
            elif default_opt:
                eff_title = _strip_heading_formatting(default_opt) or default_proof_title
            else:
                eff_title = default_proof_title
            envs[env_name] = {
                "title": eff_title,
                "counter": env_name,
                "numbered": False,
                "style": "definition",
                "optReplacesTitle": True,
                "titleTemplate": title_tpl,
                "hasQed": True,
            }
            continue

        has_counter_step = bool(re.search(r"\\(?:refstepcounter|stepcounter|addtocounter)\b", beg_body))
        has_qed = bool(re.search(r"\\(?:square|qed|blacksquare|qedsymbol)\b", end_body)) or env_name == "proof"
        heading_raw, has_heading = _extract_heading_from_newenv_begin(beg_body, allow_italic=(env_name == "proof"))

        if env_name in _BUILTIN_THEOREM_OVERRIDE_NAMES and not has_counter_step:
            existing = envs.get(env_name) or {}
            uses_arg_title = ("#1" in heading_raw) or (nargs >= 1 and default_opt is not None and "#1" in beg_body)
            title_tpl = ""
            if uses_arg_title:
                h_clean = _strip_heading_formatting(heading_raw) if heading_raw else "#1"
                if h_clean and h_clean != "#1":
                    title_tpl = h_clean
                eff_title = (
                    _strip_heading_formatting(default_opt)
                    if default_opt
                    else str(existing.get("title") or env_name)
                )
            elif has_heading:
                eff_title = _strip_heading_formatting(heading_raw).rstrip(".:：") or str(existing.get("title") or env_name)
            else:
                eff_title = str(existing.get("title") or env_name)
            envs[env_name] = {
                "title": eff_title,
                "counter": env_name,
                "numbered": False,
                "style": str(existing.get("style") or ("definition" if env_name in _THEOREM_UPRIGHT_ENVS else "plain")),
                "optReplacesTitle": uses_arg_title or env_name == "proof",
                "titleTemplate": title_tpl,
                "hasQed": has_qed,
            }
        elif env_name not in envs and (has_heading or (env_name in _CUSTOM_STRUCTURED_ENV_NAMES and default_opt is not None)):
            uses_arg_title = ("#1" in heading_raw) or (nargs >= 1 and default_opt is not None and "#1" in beg_body)
            title_tpl = ""
            if uses_arg_title:
                h_clean = _strip_heading_formatting(heading_raw) if heading_raw else "#1"
                if h_clean and h_clean != "#1":
                    title_tpl = h_clean
                eff_title = _strip_heading_formatting(default_opt) if default_opt else env_name.capitalize()
            else:
                eff_title = _strip_heading_formatting(heading_raw).rstrip(".:：") or (
                    _strip_heading_formatting(default_opt) if default_opt else env_name.capitalize()
                )
            envs[env_name] = {
                "title": eff_title,
                "counter": env_name,
                "numbered": False,
                "style": "definition",
                "optReplacesTitle": uses_arg_title,
                "titleTemplate": title_tpl,
                "hasQed": has_qed,
            }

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


def _strip_bib_braces(s: str) -> str:
    """Strip BibTeX case-protection { and } ONLY outside $...$ / $$...$$ / \\(...\\) math spans."""
    if not s or ("{" not in s and "}" not in s):
        return s.strip()
    if "$" not in s and "\\(" not in s:
        return re.sub(r"(?<!\\)[{}]", "", s).strip()
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "$" and not _is_escaped(s, i):
            if i + 1 < n and s[i + 1] == "$":
                j = i + 2
                while j < n - 1:
                    if s[j] == "$" and s[j + 1] == "$" and not _is_escaped(s, j):
                        break
                    j += 1
                if j < n - 1 and s[j] == "$" and s[j + 1] == "$":
                    out.append(s[i : j + 2])
                    i = j + 2
                    continue
            else:
                j = i + 1
                while j < n:
                    if s[j] == "$" and not _is_escaped(s, j):
                        break
                    j += 1
                if j < n and s[j] == "$":
                    out.append(s[i : j + 1])
                    i = j + 1
                    continue
        if ch == "\\" and not _is_escaped(s, i) and i + 1 < n:
            if s[i + 1] == "(":
                j = i + 2
                while j < n - 1:
                    if s[j] == "\\" and s[j + 1] == ")" and not _is_escaped(s, j):
                        break
                    j += 1
                if j < n - 1 and s[j] == "\\" and s[j + 1] == ")":
                    out.append(s[i : j + 2])
                    i = j + 2
                    continue
            elif s[i + 1] in "{}":
                out.append(s[i : i + 2])
                i += 2
                continue
        if ch in "{}":
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out).strip()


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
        title = _strip_bib_braces(fields.get("title") or "")
        venue = _strip_bib_braces(
            fields.get("journaltitle")
            or fields.get("journal")
            or fields.get("booktitle")
            or fields.get("publisher")
            or ""
        )
        entries[key] = {
            "key": key,
            "author": _format_short_author(author_raw) or key,
            "authorsFull": _strip_bib_braces(author_raw),
            "year": year,
            "title": title,
            "venue": venue,
        }
    return entries


def _parse_bib_files_with_paths(
    paper_dir: Path,
    preamble: str,
    body_text: str,
) -> tuple[dict[str, dict[str, str]], list[Path]]:
    bib_names: list[str] = []
    combined = preamble + "\n" + body_text
    for m in re.finditer(r"\\(?:addbibresource|bibliography)\{([^}]+)\}", combined):
        for part in m.group(1).split(","):
            name = part.strip()
            if name and name not in bib_names:
                bib_names.append(name)

    bib_paths: list[Path] = []
    seen: set[Path] = set()
    for name in bib_names:
        p = paper_dir / name
        if not p.suffix:
            p = p.with_suffix(".bib")
        if p.is_file():
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                bib_paths.append(rp)
    if not bib_paths:
        bib_paths = [bp.resolve() for bp in sorted(paper_dir.glob("*.bib"))]

    merged: dict[str, dict[str, str]] = {}
    for bp in bib_paths:
        try:
            merged.update(_parse_single_bib(bp.read_text(encoding="utf-8", errors="replace")))
        except OSError:
            continue
    return merged, bib_paths


def parse_bib_files(paper_dir: Path, preamble: str, body_text: str) -> dict[str, dict[str, str]]:
    merged, _ = _parse_bib_files_with_paths(paper_dir, preamble, body_text)
    return merged


def extract_macros(preamble: str, palette: dict[str, str] | None = None) -> dict[str, str]:
    return extract_macro_registry(preamble, palette=palette)["katex_macros"]


def extract_paired_delimiters(preamble: str) -> dict[str, tuple[str, str]]:
    """Extract \\DeclarePairedDelimiter{\\cmd}{left}{right} pairs for starred/sized expansion."""
    out: dict[str, tuple[str, str]] = {}
    clean = "\n".join(strip_tex_comment(ln) for ln in preamble.splitlines())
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
                if name:
                    out[name] = (left_d.strip(), right_d.strip())
        pos = max(i, m.end())
    return out


def _expand_opt_math_macros(tex: str, opt_math_macros: dict[str, dict[str, Any]]) -> str:
    """Expand optional-argument math macros (e.g. \\eqstep[opt]{arg}) before KaTeX."""
    if not tex or not opt_math_macros:
        return tex
    names_alt = "|".join(sorted((re.escape(k) for k in opt_math_macros), key=len, reverse=True))
    pat = re.compile(rf"\\({names_alt})(?![A-Za-z@])")
    s = tex
    for _ in range(3):
        if not pat.search(s):
            break
        out: list[str] = []
        pos = 0
        n = len(s)
        changed = False
        while pos < n:
            mm = pat.search(s, pos)
            if not mm:
                out.append(s[pos:])
                break
            out.append(s[pos : mm.start()])
            spec = opt_math_macros[mm.group(1)]
            nargs = int(spec["nargs"])
            default_opt = str(spec["default"])
            cur = mm.end()
            args: list[str] = []
            while cur < n and s[cur].isspace():
                cur += 1
            if cur < n and s[cur] == "[":
                br = _extract_balanced_bracket(s, cur)
                if br:
                    args.append(br[0])
                    cur = br[1]
                else:
                    args.append(default_opt)
            else:
                args.append(default_opt)
            ok = True
            while len(args) < nargs:
                while cur < n and s[cur].isspace():
                    cur += 1
                if cur < n and s[cur] == "{":
                    cr = extract_balanced(s, cur)
                    if not cr:
                        ok = False
                        break
                    args.append(cr[0])
                    cur = cr[1]
                else:
                    ok = False
                    break
            if not ok:
                out.append(mm.group(0))
                pos = mm.end()
                continue
            body = str(spec["body"])
            expanded = re.sub(
                r"#([1-9])",
                lambda am: args[int(am.group(1)) - 1] if int(am.group(1)) <= len(args) else am.group(0),
                body,
            )
            out.append(expanded)
            pos = cur
            changed = True
        s = "".join(out)
        if not changed:
            break
    return s


_SIUNITX_UNIT_TOKENS: dict[str, str] = {
    # Full SI base & derived unit names
    "meter": "m",
    "metre": "m",
    "second": "s",
    "kilogram": "kg",
    "gram": "g",
    "tonne": "t",
    "ampere": "A",
    "kelvin": "K",
    "mole": "mol",
    "candela": "cd",
    "hertz": "Hz",
    "newton": "N",
    "pascal": "Pa",
    "joule": "J",
    "watt": "W",
    "coulomb": "C",
    "volt": "V",
    "farad": "F",
    "ohm": "Ω",
    "siemens": "S",
    "weber": "Wb",
    "tesla": "T",
    "henry": "H",
    "degreeCelsius": "℃",
    "celsius": "℃",
    "degC": "℃",
    "degree": "°",
    "deg": "°",
    "arcminute": "′",
    "arcsecond": "″",
    "radian": "rad",
    "steradian": "sr",
    "lumen": "lm",
    "lux": "lx",
    "becquerel": "Bq",
    "gray": "Gy",
    "sievert": "Sv",
    "katal": "kat",
    "liter": "L",
    "litre": "L",
    "minute": "min",
    "hour": "h",
    "day": "d",
    "electronvolt": "eV",
    "atomicmassunit": "u",
    "dalton": "Da",
    "bel": "B",
    "neper": "Np",
    "percent": "%",
    "permille": "‰",
    "bar": "bar",
    "atm": "atm",
    "angstrom": "Å",
    # Abbreviated siunitx unit macros
    "m": "m",
    "s": "s",
    "kg": "kg",
    "g": "g",
    "mg": "mg",
    "ug": "μg",
    "ng": "ng",
    "pg": "pg",
    "cm": "cm",
    "mm": "mm",
    "km": "km",
    "dm": "dm",
    "um": "μm",
    "nm": "nm",
    "pm": "pm",
    "fm": "fm",
    "ms": "ms",
    "us": "μs",
    "ns": "ns",
    "ps": "ps",
    "fs": "fs",
    "Hz": "Hz",
    "kHz": "kHz",
    "MHz": "MHz",
    "GHz": "GHz",
    "THz": "THz",
    "V": "V",
    "mV": "mV",
    "uV": "μV",
    "kV": "kV",
    "MV": "MV",
    "A": "A",
    "mA": "mA",
    "uA": "μA",
    "nA": "nA",
    "pA": "pA",
    "kA": "kA",
    "W": "W",
    "mW": "mW",
    "uW": "μW",
    "nW": "nW",
    "kW": "kW",
    "MW": "MW",
    "GW": "GW",
    "TW": "TW",
    "J": "J",
    "mJ": "mJ",
    "uJ": "μJ",
    "kJ": "kJ",
    "MJ": "MJ",
    "GJ": "GJ",
    "N": "N",
    "mN": "mN",
    "uN": "μN",
    "kN": "kN",
    "MN": "MN",
    "Pa": "Pa",
    "hPa": "hPa",
    "kPa": "kPa",
    "MPa": "MPa",
    "GPa": "GPa",
    "mbar": "mbar",
    "K": "K",
    "mK": "mK",
    "uK": "μK",
    "mol": "mol",
    "kmol": "kmol",
    "mmol": "mmol",
    "umol": "μmol",
    "nmol": "nmol",
    "rad": "rad",
    "mrad": "mrad",
    "urad": "μrad",
    "sr": "sr",
    "dB": "dB",
    "eV": "eV",
    "meV": "meV",
    "keV": "keV",
    "MeV": "MeV",
    "GeV": "GeV",
    "TeV": "TeV",
    "L": "L",
    "dL": "dL",
    "cL": "cL",
    "mL": "mL",
    "uL": "μL",
    "nL": "nL",
    "kohm": "kΩ",
    "kOhm": "kΩ",
    "Mohm": "MΩ",
    "MOhm": "MΩ",
    "Gohm": "GΩ",
    "GOhm": "GΩ",
    "F": "F",
    "mF": "mF",
    "uF": "μF",
    "nF": "nF",
    "pF": "pF",
    "H": "H",
    "mH": "mH",
    "uH": "μH",
    "T": "T",
    "mT": "mT",
    "uT": "μT",
    "nT": "nT",
    "C": "C",
    "mC": "mC",
    "uC": "μC",
    "nC": "nC",
    "Wb": "Wb",
    "lm": "lm",
    "lx": "lx",
    "Bq": "Bq",
    "Gy": "Gy",
    "Sv": "Sv",
    "min": "min",
    "h": "h",
    "d": "d",
    "Wh": "Wh",
    "kWh": "kWh",
    "MWh": "MWh",
    "Ah": "Ah",
    "mAh": "mAh",
    "ppm": "ppm",
    "ppb": "ppb",
    "rpm": "rpm",
    "fps": "fps",
    # SI prefixes & operators
    "yotta": "Y",
    "zetta": "Z",
    "exa": "E",
    "peta": "P",
    "tera": "T",
    "giga": "G",
    "mega": "M",
    "kilo": "k",
    "hecto": "h",
    "deca": "da",
    "deci": "d",
    "centi": "c",
    "milli": "m",
    "micro": "μ",
    "nano": "n",
    "pico": "p",
    "femto": "f",
    "atto": "a",
    "zepto": "z",
    "yocto": "y",
    "per": "/",
    "squared": "²",
    "cubed": "³",
    "cdot": "·",
}
_SIUNITX_UNIT_RE = re.compile(
    r"\\(" + "|".join(sorted(_SIUNITX_UNIT_TOKENS.keys(), key=len, reverse=True)) + r")(?![A-Za-z])"
)
_SIUNITX_TOTHE_RE = re.compile(r"\\tothe\s*\{([^}]+)\}")
_SIUNITX_SUP_TRANS = str.maketrans("0123456789+-", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻")
_SIUNITX_CMD_RE = re.compile(r"\\(SI|qty|num|unit|si|ang)(?![A-Za-z])")


def _format_siunitx_unit(raw_unit: str) -> str:
    s = raw_unit.strip()
    if not s:
        return ""
    def _sup_repl(m: re.Match[str]) -> str:
        exp = m.group(1).strip()
        if exp and all(c in "0123456789+-" for c in exp):
            return exp.translate(_SIUNITX_SUP_TRANS)
        return f"^{{{exp}}}"
    s = _SIUNITX_TOTHE_RE.sub(_sup_repl, s)
    s = _SIUNITX_UNIT_RE.sub(lambda m: _SIUNITX_UNIT_TOKENS[m.group(1)], s)
    s = re.sub(r"\s+", "", s)
    return s


def _expand_siunitx(text: str, *, in_math: bool = False) -> str:
    """Expand standard siunitx commands (\\SI, \\qty, \\num, \\unit, \\si, \\ang)."""
    if (
        "\\SI" not in text
        and "\\qty" not in text
        and "\\num" not in text
        and "\\unit" not in text
        and "\\si" not in text
        and "\\ang" not in text
    ):
        return text
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = _SIUNITX_CMD_RE.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        out.append(text[pos : m.start()])
        cmd = m.group(1)
        i = m.end()
        while i < n and text[i].isspace():
            i += 1
        if i < n and text[i] == "[":
            br = _extract_balanced_bracket(text, i)
            if br:
                i = br[1]
                while i < n and text[i].isspace():
                    i += 1
        if i >= n or text[i] != "{":
            out.append(m.group(0))
            pos = m.end()
            continue
        r1 = extract_balanced(text, i)
        if not r1:
            out.append(m.group(0))
            pos = m.end()
            continue
        arg1, i = r1
        if cmd in {"SI", "qty"}:
            while i < n and text[i].isspace():
                i += 1
            if i < n and text[i] == "[":
                br2 = _extract_balanced_bracket(text, i)
                if br2:
                    i = br2[1]
                    while i < n and text[i].isspace():
                        i += 1
            if i < n and text[i] == "{":
                r2 = extract_balanced(text, i)
                if r2:
                    arg2, i = r2
                    u = _format_siunitx_unit(arg2)
                    v = arg1.strip()
                    if in_math:
                        out.append(f"{v}\\,\\text{{{u}}}" if u else v)
                    else:
                        out.append(f"{v} {u}".strip())
                    pos = i
                    continue
            out.append(arg1.strip())
            pos = i
            continue
        if cmd == "num":
            out.append(arg1.strip())
            pos = i
            continue
        if cmd in {"unit", "si"}:
            u = _format_siunitx_unit(arg1)
            out.append(f"\\text{{{u}}}" if (in_math and u) else u)
            pos = i
            continue
        if cmd == "ang":
            parts = [p.strip() for p in arg1.split(";")]
            if len(parts) == 1:
                ang_s = f"{parts[0]}°"
            elif len(parts) == 2:
                ang_s = f"{parts[0]}°{parts[1]}′"
            else:
                ang_s = f"{parts[0]}°{parts[1]}′{parts[2]}″"
            out.append(f"\\text{{{ang_s}}}" if in_math else ang_s)
            pos = i
            continue
        out.append(m.group(0))
        pos = m.end()
    return "".join(out)


_MULTICOL_MATH_RE = re.compile(r"\\multicolumn\s*\{")
_MATH_SIMPLE_POLYFILL_MAP: dict[str, str] = {
    "xlongrightarrow": "\\xrightarrow",
    "xlongleftarrow": "\\xleftarrow",
    "xLongleftrightarrow": "\\xLeftrightarrow",
    "qedhere": "\\quad\\square",
    "idotsint": "\\mathop{\\int\\!\\cdots\\!\\int}",
    "iiiint": "\\mathop{\\int\\!\\!\\!\\int\\!\\!\\!\\int\\!\\!\\!\\int}",
    "fint": "\\mathop{\\mathrlap{\\mkern2mu-}\\int}",
    "varointclockwise": "\\oint",
    "ointctrclockwise": "\\oint",
    "sqint": "\\oint",
    "landupint": "\\int",
    "landdownint": "\\int",
    "adots": _KATEX_IDDOTS_DEF,
    "udots": _KATEX_IDDOTS_DEF,
    "widebar": "\\overline",
    "wideparen": "\\overgroup",
    "overparen": "\\overgroup",
    "overarc": "\\overgroup",
    "underparen": "\\undergroup",
    "llangle": "\\langle\\!\\langle",
    "rrangle": "\\rangle\\!\\rangle",
    "mapsfrom": "\\mathrel{\\leftarrow\\!\\shortmid}",
    "longmapsfrom": "\\mathrel{\\longleftarrow\\!\\shortmid}",
    "textperthousand": "\\text{‰}",
    "textcelsius": "\\text{℃}",
    "textohm": "\\text{Ω}",
    "textmu": "\\text{μ}",
    "texttimes": "\\times",
    "textdiv": "\\div",
    "textpm": "\\pm",
    "texttrademark": "\\text{™}",
    "textbullet": "\\text{•}",
    "textdegree": "\\text{°}",
    "textcopyright": "\\text{©}",
    "textregistered": "\\text{®}",
}
_MATH_SIMPLE_POLYFILL_RE = re.compile(
    r"\\(" + "|".join(sorted(_MATH_SIMPLE_POLYFILL_MAP.keys(), key=len, reverse=True)) + r")(?![A-Za-z])"
)
_MATH_DCASES_BEGIN_RE = re.compile(r"\\begin\{dcases\*?\}")
_MATH_DCASES_END_RE = re.compile(r"\\end\{dcases\*?\}")
_MATH_RCASES_BEGIN_RE = re.compile(r"\\begin\{rcases\*?\}")
_MATH_RCASES_END_RE = re.compile(r"\\end\{rcases\*?\}")
_MATH_DRCASES_BEGIN_RE = re.compile(r"\\begin\{drcases\*?\}")
_MATH_DRCASES_END_RE = re.compile(r"\\end\{drcases\*?\}")
_MATH_EMPHEQ_BEGIN_RE = re.compile(r"\\begin\{empheq\*?\}(?:\[[^\]]*\])?\{[^}]*\}")
_MATH_EMPHEQ_END_RE = re.compile(r"\\end\{empheq\*?\}")
_MATH_MULTLINED_BEGIN_RE = re.compile(r"\\begin\{multlined\}(?:\[[^\]]*\]){0,2}")
_MATH_MULTLINED_END_RE = re.compile(r"\\end\{multlined\}")
_SMALLMAT_DELIMS: dict[str, tuple[str, str]] = {
    "p": ("(", ")"),
    "b": ("[", "]"),
    "B": ("\\{", "\\}"),
    "v": ("|", "|"),
    "V": ("\\|", "\\|"),
}
_MATH_SMALLMAT_BEGIN_RE = re.compile(r"\\begin\{([pbBvV])smallmatrix\*?\}(?:\[[^\]]*\])?")
_MATH_SMALLMAT_END_RE = re.compile(r"\\end\{([pbBvV])smallmatrix\*?\}")
_MATH_CLINE_RE = re.compile(r"\\cline\{[^}]*\}")
_MATH_CDASHLINE_RE = re.compile(r"\\cdashline\{[^}]*\}")
_MATH_DISPLAYBREAK_RE = re.compile(r"\\(?:allowdisplaybreaks|displaybreak)(?![A-Za-z])(?:\[[^\]]*\])?")
_MATH_HDOTSFOR_RE = re.compile(r"\\hdotsfor(?:\[[^\]]*\])?\s*\{(\d+)\}")
_MATH_PRESCRIPT_RE = re.compile(r"\\prescript\s*\{")
_MATH_SIDESET_RE = re.compile(r"\\sideset\s*\{")
_MATH_CANCELTO_RE = re.compile(r"\\cancelto\s*\{")
_MATH_BRACKET_OP_RE = re.compile(r"\\(underbracket|overbracket|smashoperator|shoveleft|shoveright)(?![A-Za-z])")


def _rewrite_math_multicolumn(tex: str) -> str:
    """Rewrite \\multicolumn{n}{spec}{content} inside math array/cases into KaTeX-compatible cells."""
    if "\\multicolumn" not in tex:
        return tex
    out: list[str] = []
    pos = 0
    n = len(tex)
    while pos < n:
        m = _MULTICOL_MATH_RE.search(tex, pos)
        if not m:
            out.append(tex[pos:])
            break
        out.append(tex[pos : m.start()])
        r_num = extract_balanced(tex, m.end() - 1)
        if not r_num:
            out.append(m.group(0))
            pos = m.end()
            continue
        num_str, p1 = r_num
        while p1 < n and tex[p1].isspace():
            p1 += 1
        r_spec = extract_balanced(tex, p1) if p1 < n and tex[p1] == "{" else None
        if not r_spec:
            out.append(tex[m.start() : p1])
            pos = p1
            continue
        _, p2 = r_spec
        while p2 < n and tex[p2].isspace():
            p2 += 1
        r_body = extract_balanced(tex, p2) if p2 < n and tex[p2] == "{" else None
        if not r_body:
            out.append(tex[m.start() : p2])
            pos = p2
            continue
        body, p3 = r_body
        try:
            span = max(1, int(num_str.strip()))
        except ValueError:
            span = 1
        out.append(body.strip() + (" &" * (span - 1)))
        pos = p3
    return "".join(out)


def _rewrite_prescript(tex: str) -> str:
    out: list[str] = []
    pos = 0
    n = len(tex)
    while pos < n:
        m = _MATH_PRESCRIPT_RE.search(tex, pos)
        if not m:
            out.append(tex[pos:])
            break
        out.append(tex[pos : m.start()])
        r1 = extract_balanced(tex, m.end() - 1)
        if not r1:
            out.append(m.group(0))
            pos = m.end()
            continue
        sup_s, p1 = r1
        while p1 < n and tex[p1].isspace():
            p1 += 1
        r2 = extract_balanced(tex, p1) if p1 < n and tex[p1] == "{" else None
        if not r2:
            out.append(tex[m.start() : p1])
            pos = p1
            continue
        sub_s, p2 = r2
        while p2 < n and tex[p2].isspace():
            p2 += 1
        r3 = extract_balanced(tex, p2) if p2 < n and tex[p2] == "{" else None
        if not r3:
            out.append(tex[m.start() : p2])
            pos = p2
            continue
        base_s, p3 = r3
        out.append(f"{{}}^{{{sup_s}}}_{{{sub_s}}}\\!{{{base_s}}}")
        pos = p3
    return "".join(out)


def _rewrite_sideset(tex: str) -> str:
    out: list[str] = []
    pos = 0
    n = len(tex)
    while pos < n:
        m = _MATH_SIDESET_RE.search(tex, pos)
        if not m:
            out.append(tex[pos:])
            break
        out.append(tex[pos : m.start()])
        r1 = extract_balanced(tex, m.end() - 1)
        if not r1:
            out.append(m.group(0))
            pos = m.end()
            continue
        left_s, p1 = r1
        while p1 < n and tex[p1].isspace():
            p1 += 1
        r2 = extract_balanced(tex, p1) if p1 < n and tex[p1] == "{" else None
        if not r2:
            out.append(tex[m.start() : p1])
            pos = p1
            continue
        right_s, p2 = r2
        while p2 < n and tex[p2].isspace():
            p2 += 1
        op_s = ""
        if p2 < n and tex[p2] == "{":
            r3 = extract_balanced(tex, p2)
            if r3:
                op_s, p2 = r3
        elif p2 < n and tex[p2] == "\\":
            j = p2 + 1
            while j < n and tex[j].isalpha():
                j += 1
            op_s = tex[p2:j]
            p2 = j
        elif p2 < n:
            op_s = tex[p2]
            p2 += 1
        if op_s:
            l_part = f"{{{left_s}}}\\!" if left_s.strip() else ""
            r_part = f"{{{right_s}}}" if right_s.strip() else ""
            out.append(f"{l_part}{op_s}{r_part}")
            pos = p2
        else:
            out.append(tex[m.start() : p2])
            pos = p2
    return "".join(out)


def _rewrite_cancelto(tex: str) -> str:
    out: list[str] = []
    pos = 0
    n = len(tex)
    while pos < n:
        m = _MATH_CANCELTO_RE.search(tex, pos)
        if not m:
            out.append(tex[pos:])
            break
        out.append(tex[pos : m.start()])
        r1 = extract_balanced(tex, m.end() - 1)
        if not r1:
            out.append(m.group(0))
            pos = m.end()
            continue
        val_s, p1 = r1
        while p1 < n and tex[p1].isspace():
            p1 += 1
        r2 = extract_balanced(tex, p1) if p1 < n and tex[p1] == "{" else None
        if not r2:
            out.append(tex[m.start() : p1])
            pos = p1
            continue
        expr_s, p2 = r2
        out.append(f"\\overset{{{val_s}}}{{\\cancel{{{expr_s}}}}}")
        pos = p2
    return "".join(out)


def _rewrite_mathtools_opt_ops(tex: str) -> str:
    """Rewrite \\underbracket/\\overbracket/\\smashoperator/\\shoveleft/\\shoveright with up to 2 optional [...] args."""
    out: list[str] = []
    pos = 0
    n = len(tex)
    while pos < n:
        m = _MATH_BRACKET_OP_RE.search(tex, pos)
        if not m:
            out.append(tex[pos:])
            break
        out.append(tex[pos : m.start()])
        cmd = m.group(1)
        i = m.end()
        while i < n and tex[i].isspace():
            i += 1
        for _ in range(2):
            if i < n and tex[i] == "[":
                br = _extract_balanced_bracket(tex, i)
                if not br:
                    break
                i = br[1]
                while i < n and tex[i].isspace():
                    i += 1
        if i < n and tex[i] == "{":
            cr = extract_balanced(tex, i)
            if cr:
                inner, i = cr
                if cmd == "underbracket":
                    out.append(f"\\underbrace{{{inner}}}")
                elif cmd == "overbracket":
                    out.append(f"\\overbrace{{{inner}}}")
                else:
                    out.append(inner)
                pos = i
                continue
        out.append(m.group(0))
        pos = m.end()
    return "".join(out)


def _preprocess_math_tex(
    tex: str,
    paired_delims: MathContext | dict[str, tuple[str, str]] | None = None,
    is_display_env: bool = False,
) -> str:
    """Normalize LaTeX math constructs for KaTeX 0.16.22 compatibility (integrals, mathtools, textcomp, cancel, opt macros)."""
    s = tex
    if not s or "\\" not in s:
        return s

    if isinstance(paired_delims, MathContext):
        ctx = paired_delims
    else:
        ctx = MathContext(paired_delims=paired_delims or {})

    # 1. Explicit document delimiter redefinitions (e.g. \renewcommand{\(}{\left(}) inside display math envs
    if is_display_env and ctx.symbol_math_macros:
        for sym, rep in ctx.symbol_math_macros.items():
            if sym in s:
                s = s.replace(sym, rep)

    # 2. Optional-argument math macros (e.g. \eqstep[opt]{arg}, \xlongequal[opt]{arg})
    if ctx.opt_math_macros:
        s = _expand_opt_math_macros(s, ctx.opt_math_macros)

    # 3. Single-pass KaTeX 0.16.22 symbol/integral/arrow/textcomp/mathabx/stmaryrd/yhmath polyfill
    s = _MATH_SIMPLE_POLYFILL_RE.sub(lambda m: _MATH_SIMPLE_POLYFILL_MAP[m.group(1)], s)
    if "\\textsc" in s:
        s = _replace_cmd_balanced(s, "textsc", lambda inner: f"\\mathrm{{{inner}}}")

    # 4. mathtools & cancel multi-arg/optional macros
    if "\\prescript" in s:
        s = _rewrite_prescript(s)
    if "\\sideset" in s:
        s = _rewrite_sideset(s)
    if "\\cancelto" in s:
        s = _rewrite_cancelto(s)
    if (
        "\\underbracket" in s
        or "\\overbracket" in s
        or "\\smashoperator" in s
        or "\\shoveleft" in s
        or "\\shoveright" in s
    ):
        s = _rewrite_mathtools_opt_ops(s)
    if "\\displaybreak" in s or "\\allowdisplaybreaks" in s:
        s = _MATH_DISPLAYBREAK_RE.sub("", s)
    if "\\hdotsfor" in s:
        s = _MATH_HDOTSFOR_RE.sub(
            lambda m: " & ".join(["\\cdots"] * max(1, min(16, int(m.group(1))))),
            s,
        )
    if "\\SI" in s or "\\qty" in s or "\\num" in s or "\\unit" in s or "\\si" in s or "\\ang" in s:
        s = _expand_siunitx(s, in_math=True)

    # 5. mathtools environments (smallmatrix variants, multlined, dcases/rcases/drcases, empheq)
    if "\\begin{" in s:
        if "smallmatrix" in s:
            s = _MATH_SMALLMAT_BEGIN_RE.sub(
                lambda m: f"\\left{_SMALLMAT_DELIMS[m.group(1)][0]}\\begin{{smallmatrix}}",
                s,
            )
            s = _MATH_SMALLMAT_END_RE.sub(
                lambda m: f"\\end{{smallmatrix}}\\right{_SMALLMAT_DELIMS[m.group(1)][1]}",
                s,
            )
        if "multlined" in s:
            s = _MATH_MULTLINED_BEGIN_RE.sub(r"\\begin{aligned}", s)
            s = _MATH_MULTLINED_END_RE.sub(r"\\end{aligned}", s)
        if "dcases" in s:
            s = _MATH_DCASES_BEGIN_RE.sub(r"\\begin{dcases}", s)
            s = _MATH_DCASES_END_RE.sub(r"\\end{dcases}", s)
        if "drcases" in s:
            s = _MATH_DRCASES_BEGIN_RE.sub(r"\\begin{drcases}", s)
            s = _MATH_DRCASES_END_RE.sub(r"\\end{drcases}", s)
        if "rcases" in s:
            s = _MATH_RCASES_BEGIN_RE.sub(r"\\begin{rcases}", s)
            s = _MATH_RCASES_END_RE.sub(r"\\end{rcases}", s)
        if "empheq" in s:
            s = _MATH_EMPHEQ_BEGIN_RE.sub("", s)
            s = _MATH_EMPHEQ_END_RE.sub("", s)

    # \intertext{...} / \shortintertext{...} -> aligned text row
    if "\\intertext" in s or "\\shortintertext" in s:
        for it_cmd in ("shortintertext", "intertext"):
            if f"\\{it_cmd}" in s:
                s = _replace_cmd_balanced(s, it_cmd, lambda inner: f"\\\\ &\\text{{{inner.strip()}}} \\\\")

    # 6. \multicolumn and \cline/\cdashline inside array/cases
    if "\\multicolumn" in s:
        s = _rewrite_math_multicolumn(s)
    if "\\cline" in s:
        s = _MATH_CLINE_RE.sub(r"\\hline", s)
    if "\\cdashline" in s:
        s = _MATH_CDASHLINE_RE.sub(r"\\hdashline", s)

    # 7. Resolve xcolor specs inside math color commands
    if "color" in s:
        s = _resolve_colors_in_math(s, ctx.palette)

    # 8. Starred / sized \DeclarePairedDelimiter calls: \norm*{x} -> \left\lVert x \right\rVert
    if ctx.paired_delims:
        for name, (ld, rd) in ctx.paired_delims.items():
            if f"\\{name}" not in s:
                continue
            pat = re.compile(rf"\\{re.escape(name)}(\*|\[[^\]]*\])\s*\{{")
            if not pat.search(s):
                continue
            out: list[str] = []
            pos = 0
            while pos < len(s):
                mm = pat.search(s, pos)
                if not mm:
                    out.append(s[pos:])
                    break
                out.append(s[pos : mm.start()])
                cres = extract_balanced(s, mm.end() - 1)
                if not cres:
                    out.append(mm.group(0))
                    pos = mm.end()
                    continue
                inner, next_pos = cres
                mod = mm.group(1)
                if mod == "*":
                    out.append(f"\\left{ld} {inner} \\right{rd}")
                else:
                    sz = mod[1:-1].strip()
                    if sz.startswith("\\"):
                        out.append(f"{sz}{ld} {inner} {sz}{rd}")
                    else:
                        out.append(f"{ld} {inner} {rd}")
                pos = next_pos
            s = "".join(out)
    return s


def extract_paper_metadata(
    preamble: str,
    raw_body_head: str = "",
    math_ctx: MathContext | dict[str, tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Extract author(s), affiliations, date, and keywords for the academic title block."""
    combined = "\n".join(strip_tex_comment(ln) for ln in (preamble + "\n" + raw_body_head[:8000]).splitlines())

    def _clean_meta_field(val: str) -> str:
        t = _replace_cmd_balanced(val, "thanks", lambda _in: "")
        t = _replace_cmd_balanced(t, "orcidlink", lambda _in: "")
        t = _replace_cmd_balanced(t, "IEEEmembership", lambda inner: inner.strip())
        t = _replace_cmd_balanced(t, "IEEEauthorrefmark", lambda inner: f"^{{{inner.strip()}}}")
        t = _replace_cmd_balanced(t, "inst", lambda inner: f"^{{{inner.strip()}}}")
        t = re.sub(r"\\and\b", ", ", t)
        t = re.sub(r"\\\\(?:\[[^\]]*\])?", " · ", t)
        t = _clean_outside_math(t, math_ctx)
        t = re.sub(r"\s*,\s*,+", ", ", t)
        return t.strip(" ,·")

    authors_raw = _extract_cmd_arg(combined, "author") or ""
    authors = _clean_meta_field(authors_raw) if authors_raw else ""

    affils: list[str] = []
    for cmd in ("affil", "affiliation", "institute"):
        pos = 0
        pat = re.compile(rf"\\{cmd}(?:\[[^\]]*\])?\s*\{{")
        while pos < len(combined):
            m = pat.search(combined, pos)
            if not m:
                break
            res = extract_balanced(combined, m.end() - 1)
            if not res:
                pos = m.end()
                continue
            val, pos = res
            cleaned = _clean_meta_field(val)
            if cleaned and cleaned not in affils:
                affils.append(cleaned)

    date_raw = _extract_cmd_arg(combined, "date") or ""
    date = "" if "\\today" in date_raw else _clean_meta_field(date_raw)

    keywords = ""
    m_kw_env = re.search(r"\\begin\{(?:IEEEkeywords|keywords)\}(.*?)\\end\{(?:IEEEkeywords|keywords)\}", combined, re.S)
    if m_kw_env:
        keywords = _clean_outside_math(m_kw_env.group(1).strip(), math_ctx)
    else:
        kw_arg = _extract_cmd_arg(combined, "keywords") or _extract_cmd_arg(combined, "keyword")
        if kw_arg:
            keywords = _clean_outside_math(kw_arg.strip(), math_ctx)

    return {
        "authors": authors,
        "affiliations": affils,
        "date": date,
        "keywords": keywords,
    }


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


_SKIP_LINE_CMD_RE = re.compile(r"^\\([A-Za-z]+)(?:\*?)(?:\[[^\]]*\])?(?:\{[^}]*\})*\s*$")
_SKIP_LINE_PREFIX_RE = re.compile(
    r"^\\(label|setlength|addtolength|setcounter|addtocounter|stepcounter|floatplacement|addtocontents|newgeometry|pagenumbering|ctexset|hypersetup|graphicspath|svgpath|DeclareGraphicsExtensions|newtheorem|theoremstyle|declaretheorem|numberwithin|counterwithin|counterwithout|crefname|Crefname|setlist|microtypesetup|captionsetup|subcaptionsetup|lstset|tcbset|tikzset|pgfplotsset|titleformat|titlespacing|index|nocite)\b"
)


def _is_skippable_line(stripped: str) -> bool:
    if not stripped:
        return True
    if not stripped.startswith("\\"):
        return False
    m = _SKIP_LINE_CMD_RE.match(stripped)
    if m and m.group(1) in _SKIP_DIRECTIVES:
        return True
    if _SKIP_LINE_PREFIX_RE.match(stripped):
        return True
    return False


_REPLACE_CMD_RE_CACHE: dict[str, re.Pattern[str]] = {}


def _replace_cmd_balanced(text: str, cmd: str, transform) -> str:
    if f"\\{cmd}" not in text:
        return text
    pattern = _REPLACE_CMD_RE_CACHE.get(cmd)
    if pattern is None:
        pattern = re.compile(rf"\\{re.escape(cmd)}\*?(?:\[[^\]]*\])*\s*\{{")
        _REPLACE_CMD_RE_CACHE[cmd] = pattern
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


_MULTI_ARG_TEXT_CMDS: dict[str, int] = {
    "textcolor": 2,
    "href": 2,
    "hyperlink": 2,
    "hypertarget": 2,
    "foreignlanguage": 2,
    "colorbox": 2,
    "parbox": 2,
    "fcolorbox": 3,
    "addcontentsline": 3,
    "markboth": 2,
    "texorpdfstring": 2,
    "resizebox": 3,
    "scalebox": 2,
    "rotatebox": 2,
    "raisebox": 2,
}
_ZERO_ARG_TEXT_CMDS: set[str] = {
    "quad",
    "qquad",
    "dotfill",
    "textbackslash",
    "lrchg",
    "lrendchg",
}
_RESERVED_UI_CMDS: set[str] = {
    "textbf",
    "textit",
    "emph",
    "texttt",
    "textsc",
    "underline",
    "uline",
    "uuline",
    "uwave",
    "sout",
    "st",
    "hl",
    "textsuperscript",
    "textsubscript",
    "lrbadge",
    "footnote",
    "ref",
    "eqref",
    "cref",
    "Cref",
    "autoref",
    "pageref",
    "nameref",
    "hyperref",
    "url",
    "href",
    "cite",
    "citep",
    "citet",
    "autocite",
    "parencite",
    "textcite",
    "citeauthor",
    "citeyear",
    "quad",
    "qquad",
    "dotfill",
    "textcircled",
    "textcolor",
    "colorbox",
    "fcolorbox",
    "enquote",
    "verb",
    "begin",
    "end",
    "lrchg",
    "lrendchg",
    "textbackslash",
}
_VERBATIM_ARG_CMDS: set[str] = {
    "texttt",
    "url",
    "label",
    "ref",
    "eqref",
    "cref",
    "Cref",
    "autoref",
    "pageref",
    "nameref",
    "cite",
    "citep",
    "citet",
    "autocite",
    "parencite",
    "textcite",
    "citeauthor",
    "citeyear",
    "begin",
    "end",
}
_DIM_ONLY_RE = re.compile(
    r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)?\s*(?:pt|bp|pc|dd|cc|sp|in|cm|mm|em|ex|mu|\\(?:textwidth|linewidth|columnwidth|textheight|paperwidth|paperheight|baselineskip|parindent|parskip|fboxsep|fboxrule|hsize|vsize))$"
)
_CONFIG_CMD_PREFIX_RE = re.compile(r"^(?:set|addto|new|renew|provide|Declare|use|patch|preto|appto|define|reset)")
_DIM_CMD_SUFFIX_RE = re.compile(r"(?:skip|space|sep|width|height|depth|margin|indent|stretch|rule|penalty)$", re.I)

_CIRCLED_NUMS = "⓪①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"


def _to_circled_glyph(val: str) -> str:
    s = val.strip()
    if s.isdigit():
        num = int(s)
        if 0 <= num < len(_CIRCLED_NUMS):
            return _CIRCLED_NUMS[num]
    if len(s) == 1:
        o = ord(s)
        if ord("A") <= o <= ord("Z"):
            return chr(0x24B6 + (o - ord("A")))
        if ord("a") <= o <= ord("z"):
            return chr(0x24D0 + (o - ord("a")))
    return f"({s})"


def _unwrap_standalone_braces(s: str) -> str:
    """Unwrap balanced {...} grouping braces not attached to any LaTeX command (recursively)."""
    if "{" not in s:
        return s

    def _walk(text: str) -> str:
        if "{" not in text:
            return text
        out: list[str] = []
        pos = 0
        n = len(text)
        while pos < n:
            ch = text[pos]
            if ch == "\\":
                if pos + 1 < n and text[pos + 1].isalpha():
                    j = pos + 1
                    while j < n and text[j].isalpha():
                        j += 1
                    cmd = text[pos + 1 : j]
                    if j < n and text[j] == "*":
                        j += 1
                    out.append(text[pos:j])
                    k = j
                    if cmd in _ZERO_ARG_TEXT_CMDS:
                        pos = k
                        continue
                    # Preserve optional [...] args
                    while k < n and text[k] == "[":
                        br = _extract_balanced_bracket(text, k)
                        if not br:
                            break
                        out.append(text[k : br[1]])
                        k = br[1]
                    n_req = _MULTI_ARG_TEXT_CMDS.get(cmd, 1)
                    for arg_i in range(n_req):
                        ws_k = k
                        while ws_k < n and text[ws_k] in " \t":
                            ws_k += 1
                        if ws_k < n and text[ws_k] == "{":
                            cr = extract_balanced(text, ws_k)
                            if cr:
                                inner, end_p = cr
                                # Recurse inside text body arg (skip color/url/label/texttt literal arg)
                                if (arg_i == 0 and cmd in (_VERBATIM_ARG_CMDS | {"textcolor", "href", "hyperlink", "colorbox", "fcolorbox"})) or (
                                    arg_i == 1 and cmd == "fcolorbox"
                                ):
                                    out.append(text[k:ws_k] + "{" + inner + "}")
                                else:
                                    out.append(text[k:ws_k] + "{" + _walk(inner) + "}")
                                k = end_p
                                continue
                        break
                    pos = k
                    continue
                out.append(text[pos : pos + 2])
                pos += 2
                continue
            if ch == "{":
                prev_ch = text[pos - 1] if pos > 0 else ""
                if prev_ch not in {"^", "_"}:
                    res = extract_balanced(text, pos)
                    if res:
                        inner, end_pos = res
                        out.append(_walk(inner))
                        pos = end_pos
                        continue
            out.append(ch)
            pos += 1
        return "".join(out)

    return _walk(s)


_INLINE_TIKZ_NODE_RE = re.compile(r"\\tikz(?:\[[^\]]*\])?\s*\\node(?:\[[^\]]*\])?\s*\{")


def _strip_inline_tikz_nodes(s: str) -> str:
    """Convert inline \\tikz[...]\\node[...]{TEXT}; badges into clean \\lrbadge{TEXT} tags."""
    if "\\tikz" not in s:
        return s
    out: list[str] = []
    pos = 0
    while pos < len(s):
        m = _INLINE_TIKZ_NODE_RE.search(s, pos)
        if not m:
            out.append(s[pos:])
            break
        out.append(s[pos : m.start()])
        res = extract_balanced(s, m.end() - 1)
        if not res:
            out.append(m.group(0))
            pos = m.end()
            continue
        inner, end_pos = res
        if end_pos < len(s) and s[end_pos] == ";":
            end_pos += 1
        out.append(f"\\lrbadge{{{inner.strip()}}}")
        pos = end_pos
    return "".join(out)


_INLINE_BOX_CMD_RE = re.compile(
    r"\\(fcolorbox|colorbox|parbox|makebox|framebox|fbox|scalebox|resizebox|rotatebox|reflectbox|raisebox|mbox|hbox|vbox|rlap|llap|clap|centerline|hypertarget|hyperlink|foreignlanguage)\*?(?![A-Za-z])"
)
_INLINE_BOX_SKIP_ARGS: dict[str, int] = {
    "fcolorbox": 2,
    "resizebox": 2,
    "colorbox": 1,
    "parbox": 1,
    "scalebox": 1,
    "rotatebox": 1,
    "raisebox": 1,
    "hypertarget": 1,
    "hyperlink": 1,
    "foreignlanguage": 1,
}


def _unwrap_inline_boxes(s: str) -> str:
    """Unwrap inline box/transform/link wrappers (fbox, makebox, parbox, scalebox, resizebox, raisebox, mbox, etc.)."""
    if "\\" not in s or not _INLINE_BOX_CMD_RE.search(s):
        return s
    for _ in range(4):
        if not _INLINE_BOX_CMD_RE.search(s):
            break
        out: list[str] = []
        pos = 0
        n = len(s)
        changed = False
        while pos < n:
            m = _INLINE_BOX_CMD_RE.search(s, pos)
            if not m:
                out.append(s[pos:])
                break
            out.append(s[pos : m.start()])
            cmd = m.group(1)
            k = m.end()
            while k < n and s[k].isspace():
                k += 1
            while k < n and s[k] == "[":
                br = _extract_balanced_bracket(s, k)
                if not br:
                    break
                k = br[1]
                while k < n and s[k].isspace():
                    k += 1
            skip_args = _INLINE_BOX_SKIP_ARGS.get(cmd, 0)
            ok = True
            for _a in range(skip_args):
                if k < n and s[k] == "{":
                    cr = extract_balanced(s, k)
                    if not cr:
                        ok = False
                        break
                    k = cr[1]
                    while k < n and s[k].isspace():
                        k += 1
                    # Also skip optional [...] AFTER first mandatory arg (e.g. \scalebox{h}[v]{body}, \raisebox{lift}[h][d]{body})
                    while k < n and s[k] == "[":
                        br = _extract_balanced_bracket(s, k)
                        if not br:
                            break
                        k = br[1]
                        while k < n and s[k].isspace():
                            k += 1
                else:
                    ok = False
                    break
            if ok and k < n and s[k] == "{":
                body_res = extract_balanced(s, k)
                if body_res:
                    inner, end_p = body_res
                    inner_s = inner.strip()
                    if (
                        cmd in {"fbox", "framebox"}
                        and inner_s
                        and len(inner_s) <= 32
                        and "\n" not in inner_s
                        and "\\lrbadge" not in inner_s
                    ):
                        out.append(f"\\lrbadge{{{inner_s}}}")
                    else:
                        out.append(inner_s)
                    pos = end_p
                    changed = True
                    continue
            out.append(m.group(0))
            pos = m.end()
        s = "".join(out)
        if not changed:
            break
    return s


_LEGACY_SWITCH_MAP = {
    "bf": "textbf",
    "bfseries": "textbf",
    "it": "textit",
    "itshape": "textit",
    "slshape": "textit",
    "sl": "textit",
    "em": "emph",
    "tt": "texttt",
    "ttfamily": "texttt",
    "sc": "textsc",
    "scshape": "textsc",
    "rm": "",
    "upshape": "",
}
_LEGACY_PREFIX_SW_RE = re.compile(
    r"^\s*(?:\\(?:selectfont|centering|noindent|small|large|Large|LARGE|huge|Huge|normalsize|footnotesize|scriptsize|tiny|normalfont|kaishu|heiti|songti|fangsong)(?![A-Za-z])\s*|\\(?:color|zihao)(?:\[[^\]]*\])?\{[^}]*\}\s*)*"
    r"\\(bfseries|itshape|slshape|scshape|ttfamily|upshape|bf|it|sl|em|tt|sc|rm)(?![A-Za-z])\s*"
)


def _convert_legacy_font_switches(s: str) -> str:
    """Convert braced LaTeX 2.09 / switch groups like {\\bf text}, {\\tt{x}}, {\\bfseries text}, \\bf{x}."""
    if "\\" not in s:
        return s

    # 1. Braced groups {\bf ...}, {\tt{...}}, {\bfseries ...}
    if "{" in s:
        for _ in range(3):
            out: list[str] = []
            pos = 0
            n = len(s)
            changed = False
            while pos < n:
                if s[pos] == "\\":
                    out.append(s[pos : pos + 2])
                    pos += 2
                    continue
                if s[pos] == "{":
                    res = extract_balanced(s, pos)
                    if res:
                        inner, end_pos = res
                        if "\\" in inner:
                            msw = _LEGACY_PREFIX_SW_RE.match(inner)
                            if msw:
                                target_cmd = _LEGACY_SWITCH_MAP[msw.group(1)]
                                rest = inner[msw.end() :].strip()
                                if rest.startswith("{") and rest.endswith("}"):
                                    rr = extract_balanced(rest, 0)
                                    if rr and rr[1] == len(rest):
                                        rest = rr[0]
                                if target_cmd:
                                    out.append(f"\\{target_cmd}{{{rest}}}")
                                else:
                                    out.append(rest)
                                pos = end_pos
                                changed = True
                                continue
                out.append(s[pos])
                pos += 1
            s = "".join(out)
            if not changed:
                break

    # 2. Direct \bf{...}, \it{...}, \tt{...}, \sc{...}
    for old_cmd, new_cmd in (("bf", "textbf"), ("it", "textit"), ("tt", "texttt"), ("sc", "textsc")):
        if f"\\{old_cmd}" in s:
            s = _replace_cmd_balanced(s, old_cmd, lambda inner, nc=new_cmd: f"\\{nc}{{{inner}}}")
    return s


def _escape_for_texttt(raw_code: str) -> str:
    """Escape literal inline verbatim payload so frontend \\texttt{...} displays exact characters."""
    out: list[str] = []
    for ch in raw_code:
        if ch == "\\":
            out.append("\\textbackslash{}")
        elif ch == "{":
            out.append("\\{")
        elif ch == "}":
            out.append("\\}")
        elif ch == "%":
            out.append("\\%")
        elif ch == "$":
            out.append("\\$")
        elif ch == "_":
            out.append("\\_")
        elif ch == "#":
            out.append("\\#")
        elif ch == "&":
            out.append("\\&")
        elif ch == "~":
            out.append("\\textasciitilde{}")
        else:
            out.append(ch)
    return "".join(out)


_INLINE_VERB_RE = re.compile(r"\\(verb\*?|lstinline|mintinline)(?![A-Za-z])")
_SAFE_VERB_DELIMS = "|!@#+=;:,?"


def _format_verb_token(raw_code: str) -> str:
    """Emit \\verb<delim><body><delim> using a safe ASCII delimiter so UI preserves literal verbatim text."""
    if "\n" not in raw_code and "\r" not in raw_code:
        for delim in _SAFE_VERB_DELIMS:
            if delim not in raw_code:
                return f"\\verb{delim}{raw_code}{delim}"
    return f"\\texttt{{{_escape_for_texttt(raw_code)}}}"


def _stash_inline_verbatim(text: str) -> tuple[str, list[str]]:
    """Stash \\verb|...|, \\verb*|...|, \\lstinline, \\mintinline BEFORE math stashing so '$' inside verb is safe."""
    if "\\verb" not in text and "\\lstinline" not in text and "\\mintinline" not in text:
        return text, []
    placeholders: list[str] = []
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = _INLINE_VERB_RE.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        if _is_escaped(text, m.start()):
            out.append(text[pos : m.end()])
            pos = m.end()
            continue
        out.append(text[pos : m.start()])
        cmd = m.group(1)
        i = m.end()
        if cmd in {"lstinline", "mintinline"}:
            while i < n and text[i].isspace():
                i += 1
            if i < n and text[i] == "[":
                br = _extract_balanced_bracket(text, i)
                if br:
                    i = br[1]
                    while i < n and text[i].isspace():
                        i += 1
            if cmd == "mintinline" and i < n and text[i] == "{":
                lr = extract_balanced(text, i)
                if lr:
                    i = lr[1]
                    while i < n and text[i].isspace():
                        i += 1
            if i < n and text[i] == "{":
                cr = extract_balanced(text, i)
                if cr:
                    code_raw, end_p = cr
                    idx = len(placeholders)
                    placeholders.append(_format_verb_token(code_raw))
                    out.append(f"\uE000V{idx}\uE001")
                    pos = end_p
                    continue
        # Delimited form: \verb|...| or \lstinline|...|
        if i < n and not text[i].isspace():
            delim = text[i]
            end_d = text.find(delim, i + 1)
            if end_d != -1:
                code_raw = text[i + 1 : end_d]
                if cmd == "verb*":
                    code_raw = code_raw.replace(" ", "␣")
                idx = len(placeholders)
                placeholders.append(_format_verb_token(code_raw))
                out.append(f"\uE000V{idx}\uE001")
                pos = end_d + 1
                continue
        out.append(m.group(0))
        pos = m.end()
    return "".join(out), placeholders


def _stash_math_spans(
    text: str,
    math_ctx: MathContext | dict[str, tuple[str, str]] | None,
) -> tuple[str, list[str]]:
    """Mode-aware math stashing using _is_escaped (handles \\\\$, $$...$$, $...$, \\(...\\), \\[...\\])."""
    if "$" not in text and "\\(" not in text and "\\[" not in text:
        return text, []
    placeholders: list[str] = []
    out: list[str] = []
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]
        # $...$ or $$...$$
        if ch == "$" and not _is_escaped(text, i):
            if i + 1 < n and text[i + 1] == "$":
                j = i + 2
                while j < n - 1:
                    if text[j] == "$" and text[j + 1] == "$" and not _is_escaped(text, j):
                        break
                    j += 1
                if j < n - 1 and text[j] == "$" and text[j + 1] == "$":
                    inner = _preprocess_math_tex(text[i + 2 : j], math_ctx, is_display_env=True)
                    idx = len(placeholders)
                    placeholders.append(f"$${inner}$$")
                    out.append(f"\uE000M{idx}\uE001")
                    i = j + 2
                    continue
            else:
                j = i + 1
                while j < n:
                    if text[j] == "$" and not _is_escaped(text, j):
                        break
                    j += 1
                if j < n and text[j] == "$":
                    inner = _preprocess_math_tex(text[i + 1 : j], math_ctx, is_display_env=False)
                    idx = len(placeholders)
                    placeholders.append(f"${inner}$")
                    out.append(f"\uE000M{idx}\uE001")
                    i = j + 1
                    continue

        # \(...\) or \[...\]
        if ch == "\\" and not _is_escaped(text, i) and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "(":
                j = i + 2
                while j < n - 1:
                    if text[j] == "\\" and text[j + 1] == ")" and not _is_escaped(text, j):
                        break
                    j += 1
                if j < n - 1 and text[j] == "\\" and text[j + 1] == ")":
                    inner = _preprocess_math_tex(text[i + 2 : j], math_ctx, is_display_env=False)
                    idx = len(placeholders)
                    placeholders.append(f"\\({inner}\\)")
                    out.append(f"\uE000M{idx}\uE001")
                    i = j + 2
                    continue
            elif nxt == "[":
                j = i + 2
                while j < n - 1:
                    if text[j] == "\\" and text[j + 1] == "]" and not _is_escaped(text, j):
                        break
                    j += 1
                if j < n - 1 and text[j] == "\\" and text[j + 1] == "]":
                    inner = _preprocess_math_tex(text[i + 2 : j], math_ctx, is_display_env=True)
                    idx = len(placeholders)
                    placeholders.append(f"\\[{inner}\\]")
                    out.append(f"\uE000M{idx}\uE001")
                    i = j + 2
                    continue

        out.append(ch)
        i += 1
    return "".join(out), placeholders


_ACCENT_COMBINING: dict[str, str] = {
    "'": "\u0301",
    "`": "\u0300",
    "^": "\u0302",
    '"': "\u0308",
    "~": "\u0303",
    "=": "\u0304",
    ".": "\u0307",
    "u": "\u0306",
    "v": "\u030C",
    "H": "\u030B",
    "c": "\u0327",
    "d": "\u0323",
    "b": "\u0331",
    "r": "\u030A",
    "k": "\u0328",
}
_PUNCT_ACCENT_RE = re.compile(r"""(?<!\\)\\(['`^"~=.])(?:\{\\([ij])\}|\{([A-Za-z])\}|\\([ij])(?![A-Za-z])|([A-Za-z]))""")
_ALPHA_ACCENT_RE = re.compile(r"""(?<!\\)\\([uvHcdbrk])(?:\{\\([ij])\}|\{([A-Za-z])\}|\s+([A-Za-z])(?![A-Za-z]))""")
_TIE_ACCENT_RE = re.compile(r"(?<!\\)\\t\{([^}]{2})\}")


def _apply_latex_accents(s: str) -> str:
    def _comb(m: re.Match[str]) -> str:
        acc = m.group(1)
        base = m.group(2) or m.group(3) or m.group(4) or m.group(5) or ""
        return unicodedata.normalize("NFC", base + _ACCENT_COMBINING[acc])

    def _comb_alpha(m: re.Match[str]) -> str:
        acc = m.group(1)
        base = m.group(2) or m.group(3) or m.group(4) or ""
        return unicodedata.normalize("NFC", base + _ACCENT_COMBINING[acc])

    s = _PUNCT_ACCENT_RE.sub(_comb, s)
    s = _ALPHA_ACCENT_RE.sub(_comb_alpha, s)
    if "\\t{" in s:
        s = _TIE_ACCENT_RE.sub(lambda m: m.group(1)[0] + "\u0361" + m.group(1)[1], s)
    return s


_TEXT_SYMBOL_MAP: dict[str, str] = {
    # Special LaTeX2e letters
    "ae": "æ", "AE": "Æ",
    "oe": "œ", "OE": "Œ",
    "aa": "å", "AA": "Å",
    "o": "ø", "O": "Ø",
    "l": "ł", "L": "Ł",
    "ss": "ß", "SS": "SS",
    "i": "ı", "j": "ȷ",
    "dh": "ð", "DH": "Ð",
    "th": "þ", "TH": "Þ",
    "ng": "ŋ", "NG": "Ŋ",
    "dj": "đ", "DJ": "Đ",
    "ij": "ĳ", "IJ": "Ĳ",
    # TS1 / textcomp & standard LaTeX2e symbols
    "textperthousand": "‰",
    "textcelsius": "℃",
    "textohm": "Ω",
    "textmu": "μ",
    "texttimes": "×",
    "textdiv": "÷",
    "textpm": "±",
    "texttrademark": "™",
    "textbullet": "•",
    "textdegree": "°",
    "textregistered": "®",
    "textcopyright": "©",
    "copyright": "©",
    "textemdash": "—",
    "textendash": "–",
    "textellipsis": "…",
    "ldots": "…",
    "dots": "…",
    "guillemotleft": "«",
    "guillemotright": "»",
    "guilsinglleft": "‹",
    "guilsinglright": "›",
    "textquoteleft": "‘",
    "textquoteright": "’",
    "textquotedblleft": "“",
    "textquotedblright": "”",
    "quotedblbase": "„",
    "quotesinglbase": "‚",
    "textexclamdown": "¡",
    "textquestiondown": "¿",
    "textsterling": "£",
    "pounds": "£",
    "texteuro": "€",
    "euro": "€",
    "textyen": "¥",
    "textcent": "¢",
    "textsection": "§",
    "S": "§",
    "textparagraph": "¶",
    "P": "¶",
    "textdagger": "†",
    "dag": "†",
    "textdaggerdbl": "‡",
    "ddag": "‡",
    "textperiodcentered": "·",
    "textasteriskcentered": "∗",
    "textopenbullet": "◦",
    "textrightarrow": "→",
    "textleftarrow": "←",
    "textuparrow": "↑",
    "textdownarrow": "↓",
    "textless": "<",
    "textgreater": ">",
    "textbar": "|",
    "textasciitilde": "~",
    "textasciicircum": "^",
    "textunderscore": "_",
    "textvisiblespace": "␣",
    "textonehalf": "½",
    "textonequarter": "¼",
    "textthreequarters": "¾",
    "textnumero": "№",
    "textservicemark": "℠",
    "checkmark": "✓",
    # TeX logos
    "XeLaTeX": "XeLaTeX",
    "XeTeX": "XeTeX",
    "LuaLaTeX": "LuaLaTeX",
    "LuaTeX": "LuaTeX",
    "pdfLaTeX": "pdfLaTeX",
    "LaTeXe": "LaTeX2ε",
    "LaTeX": "LaTeX",
    "TeX": "TeX",
    "BibTeX": "BibTeX",
    "BibLaTeX": "BibLaTeX",
    "ConTeXt": "ConTeXt",
    "TikZ": "TikZ",
    "textcompwordmark": "",
    "xspace": "",
}
_TEXT_SYMBOL_RE = re.compile(
    r"(?<!\\)\\("
    + "|".join(sorted(_TEXT_SYMBOL_MAP.keys(), key=len, reverse=True))
    + r")(?![A-Za-z])(?:(\\[ \t]+)|\{\})?"
)

_TEXORPDFSTRING_RE = re.compile(r"\\texorpdfstring\s*\{")
_IEEEPARSTART_RE = re.compile(r"\\IEEEPARstart\s*\{")
_ENQUOTE_RE = re.compile(r"\\enquote(\*?)\s*\{")
_CLEAN_ADDCONTENTS_RE = re.compile(r"\\addcontentsline\{[^}]*\}\{[^}]*\}\{[^}]*\}")
_CLEAN_ONEARG_SKIP_RE = re.compile(
    r"\\(?:markright|markboth|needspace|thispagestyle|pagestyle|refstepcounter|index|nocite|phantom|hphantom|vphantom|CJKfamily|fontfamily|fontseries|fontshape|fontencoding)\{[^}]*\}"
)
_CLEAN_VSPACE_RE = re.compile(r"\\(?:vspace|hspace)\*?\{[^}]*\}")
_CLEAN_TWOARG_SKIP_RE = re.compile(r"\\(?:renewcommand|setlength|addtolength|setcounter|addtocounter|fontsize)\{[^}]*\}\{[^}]*\}")
_CLEAN_STYLEARG_SKIP_RE = re.compile(r"\\(?:zihao|linespread|setstretch|color)(?:\[[^\]]*\])?\{[^}]*\}")
_CLEAN_HRULE_RE = re.compile(r"\\hrule(?:\s+(?:height|width|depth)\s*[0-9.]+(?:pt|em|ex|cm|mm|in))*")
_CLEAN_DOTFILL_RE = re.compile(r"\\dotfill(?![A-Za-z])")
_CLEAN_FONT_SWITCH_RE = re.compile(
    r"\\(?:noindent|indent|centering|raggedright|raggedleft|selectfont|nopagebreak|nolinebreak(?:\[\d+\])?|allowbreak|leavevmode|IEEEpubidadjcol|"
    r"ynhei|ynsong|ynarial|ynli|ynxin|kaishu|heiti|songti|fangsong|youyuan|yahei|lishu|xingkai|kaiti|simsun|simhei|"
    r"normalsize|normalfont|small|large|Large|LARGE|huge|Huge|footnotesize|scriptsize|tiny|smallskip|medskip|bigskip|vfill|"
    r"relax|protect|ignorespaces|unskip|sloppy|fussy|bfseries|mdseries|itshape|upshape|slshape|scshape|rmfamily|sffamily|ttfamily|bf|it|sl|tt|rm|sc)(?![A-Za-z])\s*"
)
_CLEAN_HFILL_RE = re.compile(r"\\hfill(?![A-Za-z])\s*")
_CLEAN_PAR_RE = re.compile(r"\\par(?![A-Za-z])\s*")
_CLEAN_LINEBREAK_RE = re.compile(r"\\\\\*?(?:\[[^\]]*\])?")
_CLEAN_CTRL_SPACE_RE = re.compile(r"(?<!\\)\\[ ,;:!]")
_CLEAN_DISC_HYPHEN_RE = re.compile(r"(?<!\\)\\[-/]")
_CLEAN_NL_SPACE_RE = re.compile(r"[ \t]*\n[ \t]*")
_CLEAN_MULTI_NL_RE = re.compile(r"\n{3,}")
_CLEAN_MULTI_SP_RE = re.compile(r"[ \t]{2,}")
_RESTORE_MATH_RE = re.compile(r"\uE000M(\d+)\uE001")
_RESTORE_VERB_RE = re.compile(r"\uE000V(\d+)\uE001")


def _fallback_strip_unknown_commands(s: str) -> str:
    """Gracefully unwrap unknown \\cmd[opt]{body} -> body and strip standalone unknown \\cmd outside math/verbatim/UI whitelist."""
    if "\\" not in s:
        return s
    out: list[str] = []
    pos = 0
    n = len(s)
    while pos < n:
        ch = s[pos]
        if ch != "\\":
            out.append(ch)
            pos += 1
            continue
        if pos + 1 >= n:
            out.append(ch)
            pos += 1
            continue
        nxt = s[pos + 1]
        if not (nxt.isalpha() or nxt == "@"):
            # Escaped punctuation (\%, \_, \$, \&, \#, \{, \}, etc.) -> preserve untouched
            out.append(s[pos : pos + 2])
            pos += 2
            continue
        j = pos + 1
        while j < n and (s[j].isalpha() or s[j] == "@"):
            j += 1
        cmd = s[pos + 1 : j]
        j_end = j + 1 if (j < n and s[j] == "*") else j

        if cmd in _RESERVED_UI_CMDS:
            out.append(s[pos:j_end])
            k = j_end
            if cmd in _ZERO_ARG_TEXT_CMDS:
                if cmd == "textbackslash" and k + 1 < n and s[k : k + 2] == "{}":
                    out.append("{}")
                    k += 2
                pos = k
                continue
            # Preserve optional [...] args
            while k < n and s[k] == "[":
                br = _extract_balanced_bracket(s, k)
                if not br:
                    break
                out.append(s[k : br[1]])
                k = br[1]
            n_req = _MULTI_ARG_TEXT_CMDS.get(cmd, 1)
            for arg_i in range(n_req):
                ws_k = k
                while ws_k < n and s[ws_k] in " \t":
                    ws_k += 1
                if ws_k < n and s[ws_k] == "{":
                    cr = extract_balanced(s, ws_k)
                    if cr:
                        inner, end_p = cr
                        if (arg_i == 0 and cmd in (_VERBATIM_ARG_CMDS | {"textcolor", "href", "colorbox", "fcolorbox"})) or (
                            arg_i == 1 and cmd == "fcolorbox"
                        ):
                            out.append(s[k:ws_k] + "{" + inner + "}")
                        else:
                            out.append(s[k:ws_k] + "{" + _fallback_strip_unknown_commands(inner) + "}")
                        k = end_p
                        continue
                break
            pos = k
            continue

        # Unknown command: skip optional [...] args ONLY when immediately attached (no whitespace)
        k = j_end
        while k < n and s[k] == "[":
            br = _extract_balanced_bracket(s, k)
            if not br:
                break
            k = br[1]
        opt_end = k
        # Check for mandatory {body} directly following (without consuming space-separated [...])
        ws_k = opt_end
        while ws_k < n and s[ws_k] in " \t":
            ws_k += 1
        if ws_k < n and s[ws_k] == "{":
            cr = extract_balanced(s, ws_k)
            if cr:
                body, end_p = cr
                body_s = body.strip()
                is_cfg = (
                    cmd in _SKIP_DIRECTIVES
                    or (bool(_DIM_ONLY_RE.match(body_s)) and bool(_DIM_CMD_SUFFIX_RE.search(cmd)))
                    or (bool(_CONFIG_CMD_PREFIX_RE.match(cmd)) and bool(_DIM_ONLY_RE.match(body_s)))
                )
                if is_cfg:
                    # Also consume second arg if pure config command like \setfoo{a}{b}
                    ws2 = end_p
                    while ws2 < n and s[ws2] in " \t":
                        ws2 += 1
                    if ws2 < n and s[ws2] == "{":
                        cr2 = extract_balanced(s, ws2)
                        if cr2:
                            end_p = cr2[1]
                    pos = end_p
                    continue
                out.append(_fallback_strip_unknown_commands(body))
                pos = end_p
                continue
        # Standalone 0-arg unknown command (with any immediately attached [opt] args) -> strip cleanly
        pos = opt_end
    return "".join(out)


def _clean_outside_math(
    text: str,
    paired_delims: MathContext | dict[str, tuple[str, str]] | None = None,
) -> str:
    if not text:
        return ""

    # Ultra-fast path for plain prose with no commands, braces, or math delimiters
    if "\\" not in text and "{" not in text and "$" not in text:
        if "\n" in text:
            s = _CLEAN_NL_SPACE_RE.sub("\n", text)
            s = _CLEAN_MULTI_NL_RE.sub("\n\n", s)
        else:
            s = text
        return _CLEAN_MULTI_SP_RE.sub(" ", s).strip()

    # 1. Unwrap \texorpdfstring{tex}{pdf} -> tex BEFORE math stashing
    if "\\texorpdfstring" in text:
        out_tp: list[str] = []
        pos_tp = 0
        while pos_tp < len(text):
            m_tp = _TEXORPDFSTRING_RE.search(text, pos_tp)
            if not m_tp:
                out_tp.append(text[pos_tp:])
                break
            out_tp.append(text[pos_tp : m_tp.start()])
            r1 = extract_balanced(text, m_tp.end() - 1)
            if not r1:
                out_tp.append(m_tp.group(0))
                pos_tp = m_tp.end()
                continue
            first_arg, nxt_p = r1
            while nxt_p < len(text) and text[nxt_p].isspace():
                nxt_p += 1
            if nxt_p < len(text) and text[nxt_p] == "{":
                r2 = extract_balanced(text, nxt_p)
                if r2:
                    nxt_p = r2[1]
            out_tp.append(first_arg)
            pos_tp = nxt_p
        text = "".join(out_tp)

    # 2. Stash inline verbatim (\verb, \lstinline, \mintinline) BEFORE math stashing
    text, verb_placeholders = _stash_inline_verbatim(text)

    # 3. Protect $$...$$, $...$, \(...\), \[...\] using _is_escaped
    s, placeholders = _stash_math_spans(text, paired_delims)

    if "\\" in s:
        # 4. Inline \tikz[...]\node[...]{TEXT}; -> \lrbadge{TEXT}
        if "\\tikz" in s:
            s = _strip_inline_tikz_nodes(s)

        # 5. Inline box/transform/link wrappers
        s = _unwrap_inline_boxes(s)

        # 6. Strip layout/spacing/TOC directives
        if "\\addcontentsline" in s:
            s = _CLEAN_ADDCONTENTS_RE.sub("", s)
        s = _CLEAN_ONEARG_SKIP_RE.sub("", s)
        if "\\vspace" in s or "\\hspace" in s:
            s = _CLEAN_VSPACE_RE.sub(" ", s)
        s = _CLEAN_TWOARG_SKIP_RE.sub("", s)
        s = _CLEAN_STYLEARG_SKIP_RE.sub("", s)
        if "\\hrule" in s:
            s = _CLEAN_HRULE_RE.sub("", s)

        # 7. \IEEEPARstart{A}{BC}, \enquote{...}, \ul{...} -> \uline{...}, siunitx, \textcircled
        if "\\IEEEPARstart" in s:
            out_ip: list[str] = []
            pos_ip = 0
            while pos_ip < len(s):
                m_ip = _IEEEPARSTART_RE.search(s, pos_ip)
                if not m_ip:
                    out_ip.append(s[pos_ip:])
                    break
                out_ip.append(s[pos_ip : m_ip.start()])
                r1 = extract_balanced(s, m_ip.end() - 1)
                if not r1:
                    out_ip.append(m_ip.group(0))
                    pos_ip = m_ip.end()
                    continue
                a1, p1 = r1
                while p1 < len(s) and s[p1].isspace():
                    p1 += 1
                r2 = extract_balanced(s, p1) if p1 < len(s) and s[p1] == "{" else None
                if r2:
                    out_ip.append(a1 + r2[0])
                    pos_ip = r2[1]
                else:
                    out_ip.append(a1)
                    pos_ip = p1
            s = "".join(out_ip)

        if "\\enquote" in s:
            out_eq: list[str] = []
            pos_eq = 0
            while pos_eq < len(s):
                m_eq = _ENQUOTE_RE.search(s, pos_eq)
                if not m_eq:
                    out_eq.append(s[pos_eq:])
                    break
                out_eq.append(s[pos_eq : m_eq.start()])
                r_eq = extract_balanced(s, m_eq.end() - 1)
                if not r_eq:
                    out_eq.append(m_eq.group(0))
                    pos_eq = m_eq.end()
                    continue
                inner_q, pos_eq = r_eq
                if m_eq.group(1):
                    out_eq.append(f"‘{inner_q}’")
                else:
                    out_eq.append(f"“{inner_q}”")
            s = "".join(out_eq)

        if "\\ul{" in s or "\\ul " in s:
            s = _replace_cmd_balanced(s, "ul", lambda inner: f"\\uline{{{inner}}}")

        s = _expand_siunitx(s, in_math=False)

        for unwrap_cmd in ("IEEEmembership", "MakeLowercase", "MakeUppercase"):
            if f"\\{unwrap_cmd}" in s:
                s = _replace_cmd_balanced(s, unwrap_cmd, lambda inner: inner)
        if "\\textcircled" in s:
            s = _replace_cmd_balanced(s, "textcircled", _to_circled_glyph)
        if "\\shortstack" in s:
            s = _replace_cmd_balanced(s, "shortstack", lambda inner: _CLEAN_LINEBREAK_RE.sub("\n", inner.strip()))

        # 8. Explicit prose line breaks \\ / \\* / \\[len] -> \n BEFORE punctuation accents so \\"a != \"a
        if "\\\\" in s:
            s = _CLEAN_LINEBREAK_RE.sub("\n", s)

        # 9. Systematic LaTeX2e text accents & diacritics + special letters + TS1/textcomp symbols
        s = _apply_latex_accents(s)
        s = _TEXT_SYMBOL_RE.sub(lambda m: _TEXT_SYMBOL_MAP[m.group(1)] + (" " if m.group(2) else ""), s)
        if "\\dotfill" in s:
            s = _CLEAN_DOTFILL_RE.sub(" … ", s)

        # 10. Legacy LaTeX 2.09 / braced font switches & formatting-only declarations
        s = _convert_legacy_font_switches(s)
        s = _CLEAN_FONT_SWITCH_RE.sub("", s)
        if "\\hfill" in s:
            s = _CLEAN_HFILL_RE.sub(" ", s)
        if "\\par" in s:
            s = _CLEAN_PAR_RE.sub("\n", s)

        # 11. Control spaces (\ , \, , \; , \: , \!) and discretionary hyphen \- / italic corr \/
        s = _CLEAN_CTRL_SPACE_RE.sub(" ", s)
        s = _CLEAN_DISC_HYPHEN_RE.sub("", s)

        # 12. Universal unknown-command graceful fallback (strictly outside math, verbatim, & reserved UI whitelist)
        s = _fallback_strip_unknown_commands(s)

    # 13. Unwrap standalone balanced brace groups
    if "{" in s:
        s = _unwrap_standalone_braces(s)

    # 14. Normalize spaces while preserving explicit \n breaks
    if "\n" in s:
        s = _CLEAN_NL_SPACE_RE.sub("\n", s)
        s = _CLEAN_MULTI_NL_RE.sub("\n\n", s)
    s = _CLEAN_MULTI_SP_RE.sub(" ", s).strip()

    if verb_placeholders:
        s = _RESTORE_VERB_RE.sub(lambda m: verb_placeholders[int(m.group(1))], s)
    if placeholders:
        s = _RESTORE_MATH_RE.sub(lambda m: placeholders[int(m.group(1))], s)
    return s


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


def _split_inline_display_math(lines: list[SourceLine]) -> list[SourceLine]:
    """Safely split mid-line display math (\\[...\\], $$, \\begin{math_env}) AND mid-line block \\begin{env}/\\end{env}.

    Never splits inside math spans, _MATH_INNER_ENVS, _VERBATIM_ENVS, _TIKZ_ENVS, comment envs, \\verb|...|, or {...} args.
    """
    out: list[SourceLine] = []
    opaque_env: str | None = None
    in_dollar_display = False
    in_bracket_math = False
    math_env_depth = 0

    for sl in lines:
        raw_txt = sl.text
        if opaque_env is not None:
            out.append(sl)
            if f"\\end{{{opaque_env}}}" in raw_txt:
                opaque_env = None
            continue

        # Fast path: line has no display math or environment tokens at all
        if (
            "\\begin{" not in raw_txt
            and "\\end{" not in raw_txt
            and "\\[" not in raw_txt
            and "\\]" not in raw_txt
            and "$$" not in raw_txt
        ):
            out.append(sl)
            continue

        code = strip_tex_comment(raw_txt)
        stripped = code.strip()
        if not stripped:
            out.append(sl)
            continue

        mv = _BEGIN_ENV_PREFIX_RE.match(stripped)
        if mv and mv.group(1) in (_OPAQUE_ENVS | _TIKZ_ENVS):
            out.append(sl)
            if f"\\end{{{mv.group(1)}}}" not in code:
                opaque_env = mv.group(1)
            continue

        m = len(code)
        cuts: list[int] = [0]
        inline_math: str | None = None
        brace_depth = 0
        k = 0
        while k < m:
            ch = code[k]
            if ch == "$" and not _is_escaped(code, k):
                if k + 1 < m and code[k + 1] == "$" and inline_math is None and not in_bracket_math and math_env_depth == 0:
                    if not in_dollar_display:
                        cuts.append(k)
                        in_dollar_display = True
                    else:
                        cuts.append(k + 2)
                        in_dollar_display = False
                    k += 2
                    continue
                if not in_dollar_display and not in_bracket_math and math_env_depth == 0:
                    if inline_math is None:
                        inline_math = "$"
                    elif inline_math == "$":
                        inline_math = None
                k += 1
                continue

            if ch == "\\" and not _is_escaped(code, k) and k + 1 < m:
                nxt = code[k + 1]
                # Skip inline \verb|...| / \verb*|...| so literal \begin/\end inside verb never split
                if nxt == "v" and code.startswith("\\verb", k) and (k + 5 >= m or not code[k + 5].isalpha()):
                    vi = k + 5
                    if vi < m and code[vi] == "*":
                        vi += 1
                    if vi < m and not code[vi].isspace():
                        end_d = code.find(code[vi], vi + 1)
                        if end_d != -1:
                            k = end_d + 1
                            continue
                if nxt == "(" and inline_math is None and not in_dollar_display and not in_bracket_math and math_env_depth == 0:
                    inline_math = "\\("
                    k += 2
                    continue
                if nxt == ")" and inline_math == "\\(":
                    inline_math = None
                    k += 2
                    continue
                if nxt == "[" and inline_math is None and not in_dollar_display and not in_bracket_math and math_env_depth == 0:
                    cuts.append(k)
                    in_bracket_math = True
                    k += 2
                    continue
                if nxt == "]" and in_bracket_math:
                    cuts.append(k + 2)
                    in_bracket_math = False
                    k += 2
                    continue

                if nxt == "b" and code.startswith("\\begin{", k):
                    res = extract_balanced(code, k + 6)
                    if res:
                        env_name, after_env = res
                        in_outer_text = (
                            inline_math is None
                            and not in_dollar_display
                            and not in_bracket_math
                            and math_env_depth == 0
                            and brace_depth == 0
                        )
                        if env_name in _MATH_ENVS:
                            if in_outer_text:
                                cuts.append(k)
                                math_env_depth += 1
                            elif math_env_depth > 0:
                                math_env_depth += 1
                            k = after_env
                            continue
                        if env_name in _MATH_INNER_ENVS:
                            k = after_env
                            continue
                        if env_name in (_OPAQUE_ENVS | _TIKZ_ENVS):
                            if in_outer_text:
                                cuts.append(k)
                                end_tok = f"\\end{{{env_name}}}"
                                ep = code.find(end_tok, after_env)
                                if ep != -1:
                                    cuts.append(ep + len(end_tok))
                                    k = ep + len(end_tok)
                                else:
                                    opaque_env = env_name
                                    k = m
                                continue
                            k = after_env
                            continue
                        # Regular block environment (remark, theorem, quote, subequations, enumerate, etc.)
                        if in_outer_text:
                            cuts.append(k)
                        k = after_env
                        continue

                if nxt == "e" and code.startswith("\\end{", k):
                    res = extract_balanced(code, k + 4)
                    if res:
                        env_name, after_env = res
                        if env_name in _MATH_ENVS:
                            if math_env_depth > 0:
                                math_env_depth -= 1
                                if math_env_depth == 0 and brace_depth == 0:
                                    cuts.append(after_env)
                            k = after_env
                            continue
                        if env_name in _MATH_INNER_ENVS:
                            k = after_env
                            continue
                        if (
                            inline_math is None
                            and not in_dollar_display
                            and not in_bracket_math
                            and math_env_depth == 0
                            and brace_depth == 0
                        ):
                            cuts.append(after_env)
                        k = after_env
                        continue

                k += 2
                continue

            if inline_math is None and not in_dollar_display and not in_bracket_math and math_env_depth == 0:
                if ch == "{":
                    brace_depth += 1
                elif ch == "}":
                    brace_depth = max(0, brace_depth - 1)
            k += 1

        cuts.append(m)
        uniq_cuts = sorted(set(cuts))
        pieces = [code[uniq_cuts[j] : uniq_cuts[j + 1]].strip() for j in range(len(uniq_cuts) - 1)]
        pieces = [p for p in pieces if p]
        if len(pieces) <= 1:
            out.append(sl)
        else:
            for p in pieces:
                out.append(SourceLine(file=sl.file, line=sl.line, text=p))
    return out


def _find_matching_end(lines: list[SourceLine], start_idx: int, env: str) -> int:
    open_tok = f"\\begin{{{env}}}"
    close_tok = f"\\end{{{env}}}"
    depth = 0
    for i in range(start_idx, len(lines)):
        raw = lines[i].text
        if open_tok not in raw and close_tok not in raw:
            continue
        txt = strip_tex_comment(raw)
        if open_tok in txt:
            depth += txt.count(open_tok)
        if close_tok in txt:
            depth -= txt.count(close_tok)
        if depth <= 0:
            return i
    return len(lines) - 1


def _extract_env_inner_lines(
    lines: list[SourceLine],
    i: int,
    end_i: int,
    env: str,
    rest_first: str,
    body_start_k: int | None = None,
) -> list[SourceLine]:
    """Unified single-line & multi-line environment inner-line extractor.

    Always strips the matching \\end{env} on single-line blocks (end_i == i) and preserves
    both first-line remainder (rest_first) and last-line prefix before \\end{env}.
    """
    end_tok = f"\\end{{{env}}}"
    start_k = (i + 1) if body_start_k is None else body_start_k
    sl_start = lines[i]
    inner: list[SourceLine] = []

    if end_i < start_k:
        # Single-line block (or optional arg ended on end_i)
        s = rest_first
        rpos = s.rfind(end_tok)
        if rpos != -1:
            s = s[:rpos]
        s = s.strip()
        if s:
            inner.append(SourceLine(sl_start.file, sl_start.line, s))
        return inner

    rf = rest_first.strip()
    if rf:
        inner.append(SourceLine(sl_start.file, sl_start.line, rf))
    for k in range(start_k, end_i):
        inner.append(lines[k])
    last_code = strip_tex_comment(lines[end_i].text)
    rpos = last_code.rfind(end_tok)
    tail = (last_code[:rpos] if rpos != -1 else last_code).strip()
    if tail:
        inner.append(SourceLine(lines[end_i].file, lines[end_i].line, tail))
    return inner


def _strip_layout_env_args(env: str, rest_first: str) -> str:
    """Strip mandatory/optional layout arguments on unwrapped environments (minipage, multicols, adjustbox, spacing)."""
    s = rest_first.strip()
    if env == "minipage":
        # \begin{minipage}[pos][height][inner-pos]{width}
        for _ in range(3):
            if s.startswith("["):
                br = _extract_balanced_bracket(s, 0)
                if not br:
                    break
                s = s[br[1] :].lstrip()
            else:
                break
        if s.startswith("{"):
            cr = extract_balanced(s, 0)
            if cr:
                s = cr[1] if False else s[cr[1] :].lstrip()
        return s
    if env in {"multicols", "multicols*"}:
        # \begin{multicols}{cols}[header][preface]
        if s.startswith("{"):
            cr = extract_balanced(s, 0)
            if cr:
                s = s[cr[1] :].lstrip()
        for _ in range(2):
            if s.startswith("["):
                br = _extract_balanced_bracket(s, 0)
                if not br:
                    break
                s = s[br[1] :].lstrip()
            else:
                break
        return s
    if env in {"adjustbox", "spacing"}:
        if s.startswith("{"):
            cr = extract_balanced(s, 0)
            if cr:
                s = s[cr[1] :].lstrip()
        return s
    if s.startswith("["):
        br = _extract_balanced_bracket(s, 0)
        if br:
            s = s[br[1] :].lstrip()
    return s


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


def _parse_colspec_alignments(colspec: str) -> list[str]:
    """Parse LaTeX tabular column spec into a list of CSS alignments ('left'|'center'|'right')."""
    aligns: list[str] = []
    i = 0
    n = len(colspec)
    while i < n:
        ch = colspec[i]
        if ch in " \t\n\r|!":
            i += 1
            continue
        if ch in "@><":
            i += 1
            while i < n and colspec[i].isspace():
                i += 1
            if i < n and colspec[i] == "{":
                res = extract_balanced(colspec, i)
                i = res[1] if res else i + 1
            continue
        if ch == "*":
            i += 1
            while i < n and colspec[i].isspace():
                i += 1
            cnt_res = extract_balanced(colspec, i) if i < n and colspec[i] == "{" else None
            if cnt_res:
                try:
                    cnt = max(0, min(30, int(cnt_res[0].strip())))
                except ValueError:
                    cnt = 1
                i = cnt_res[1]
                while i < n and colspec[i].isspace():
                    i += 1
                sub_res = extract_balanced(colspec, i) if i < n and colspec[i] == "{" else None
                if sub_res:
                    aligns.extend(_parse_colspec_alignments(sub_res[0]) * cnt)
                    i = sub_res[1]
                    continue
            continue
        if ch in "pmb":
            aligns.append("left")
            i += 1
            while i < n and colspec[i].isspace():
                i += 1
            if i < n and colspec[i] == "{":
                res = extract_balanced(colspec, i)
                i = res[1] if res else i + 1
            continue
        if ch == "l" or ch == "X":
            aligns.append("left")
        elif ch == "c" or ch == "S":
            aligns.append("center")
        elif ch == "r":
            aligns.append("right")
        i += 1
    return aligns


def _split_tabular_rows(body: str) -> list[str]:
    """Split a tabular body on top-level \\\\ / \\tabularnewline ONLY at (brace=0, math=None, env=0)."""
    rows: list[str] = []
    start = 0
    brace_depth = 0
    env_depth = 0
    math_mode: str | None = None
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch == "$" and not _is_escaped(body, i):
            if math_mode is None:
                if i + 1 < n and body[i + 1] == "$":
                    math_mode = "$$"
                    i += 2
                    continue
                math_mode = "$"
                i += 1
                continue
            if math_mode == "$$" and i + 1 < n and body[i + 1] == "$":
                math_mode = None
                i += 2
                continue
            if math_mode == "$":
                math_mode = None
                i += 1
                continue
            i += 1
            continue

        if ch == "\\" and not _is_escaped(body, i):
            if i + 1 < n and body[i + 1] == "(" and math_mode is None:
                math_mode = "\\("
                i += 2
                continue
            if i + 1 < n and body[i + 1] == ")" and math_mode == "\\(":
                math_mode = None
                i += 2
                continue
            if i + 1 < n and body[i + 1] == "[" and math_mode is None:
                math_mode = "\\["
                i += 2
                continue
            if i + 1 < n and body[i + 1] == "]" and math_mode == "\\[":
                math_mode = None
                i += 2
                continue
            if body.startswith("\\begin{", i):
                res = extract_balanced(body, i + 6)
                if res:
                    env_depth += 1
                    i = res[1]
                    continue
            if body.startswith("\\end{", i):
                res = extract_balanced(body, i + 4)
                if res:
                    env_depth = max(0, env_depth - 1)
                    i = res[1]
                    continue
            if brace_depth == 0 and env_depth == 0 and math_mode is None:
                if i + 1 < n and body[i + 1] == "\\":
                    rows.append(body[start:i])
                    j = i + 2
                    if j < n and body[j] == "*":
                        j += 1
                    while j < n and body[j] in " \t":
                        j += 1
                    if j < n and body[j] == "[":
                        br = _extract_balanced_bracket(body, j)
                        if br:
                            j = br[1]
                    start = j
                    i = j
                    continue
                if body.startswith("\\tabularnewline", i) and (
                    i + 15 >= n or not body[i + 15].isalpha()
                ):
                    rows.append(body[start:i])
                    j = i + 15
                    while j < n and body[j] in " \t":
                        j += 1
                    if j < n and body[j] == "[":
                        br = _extract_balanced_bracket(body, j)
                        if br:
                            j = br[1]
                    start = j
                    i = j
                    continue
            i += 2
            continue

        if math_mode is None:
            if ch == "{":
                brace_depth += 1
            elif ch == "}":
                brace_depth = max(0, brace_depth - 1)
        i += 1
    rows.append(body[start:])
    return rows


def _split_row_cells(row_str: str) -> list[str]:
    """Split a tabular row on unescaped '&' ONLY at (brace=0, math=None, env=0)."""
    cells: list[str] = []
    start = 0
    brace_depth = 0
    env_depth = 0
    math_mode: str | None = None
    i = 0
    n = len(row_str)
    while i < n:
        ch = row_str[i]
        if ch == "$" and not _is_escaped(row_str, i):
            if math_mode is None:
                if i + 1 < n and row_str[i + 1] == "$":
                    math_mode = "$$"
                    i += 2
                    continue
                math_mode = "$"
                i += 1
                continue
            if math_mode == "$$" and i + 1 < n and row_str[i + 1] == "$":
                math_mode = None
                i += 2
                continue
            if math_mode == "$":
                math_mode = None
                i += 1
                continue
            i += 1
            continue

        if ch == "\\" and not _is_escaped(row_str, i):
            if i + 1 < n and row_str[i + 1] == "(" and math_mode is None:
                math_mode = "\\("
                i += 2
                continue
            if i + 1 < n and row_str[i + 1] == ")" and math_mode == "\\(":
                math_mode = None
                i += 2
                continue
            if i + 1 < n and row_str[i + 1] == "[" and math_mode is None:
                math_mode = "\\["
                i += 2
                continue
            if i + 1 < n and row_str[i + 1] == "]" and math_mode == "\\[":
                math_mode = None
                i += 2
                continue
            if row_str.startswith("\\begin{", i):
                res = extract_balanced(row_str, i + 6)
                if res:
                    env_depth += 1
                    i = res[1]
                    continue
            if row_str.startswith("\\end{", i):
                res = extract_balanced(row_str, i + 4)
                if res:
                    env_depth = max(0, env_depth - 1)
                    i = res[1]
                    continue
            i += 2
            continue

        if math_mode is None:
            if ch == "{":
                brace_depth += 1
            elif ch == "}":
                brace_depth = max(0, brace_depth - 1)
            elif ch == "&" and brace_depth == 0 and env_depth == 0:
                cells.append(row_str[start:i])
                start = i + 1
        i += 1
    cells.append(row_str[start:])
    return cells


def _parse_cell_value(
    raw_cell: str,
    math_ctx: MathContext | dict[str, tuple[str, str]] | None = None,
) -> dict[str, Any]:
    s = raw_cell.strip()
    colspan = 1
    rowspan = 1
    align = ""

    m = re.match(r"^\\multicolumn\{(\d+)\}\{", s)
    if m:
        colspan = max(1, int(m.group(1)))
        spec_res = extract_balanced(s, m.end() - 1)
        if spec_res:
            spec_str, after_spec = spec_res
            sp_al = _parse_colspec_alignments(spec_str)
            if sp_al:
                align = sp_al[0]
            while after_spec < len(s) and s[after_spec].isspace():
                after_spec += 1
            if after_spec < len(s) and s[after_spec] == "{":
                body_res = extract_balanced(s, after_spec)
                if body_res:
                    s = body_res[0].strip()

    # \multirow[vpos]{nrows}{width}{text}
    mr = re.match(r"^\\multirow(?:\[[^\]]*\])?\{(-?\d+)\}(?:\[[^\]]*\])?\{", s)
    if mr:
        try:
            rowspan = max(1, abs(int(mr.group(1))))
        except ValueError:
            rowspan = 1
        w_res = extract_balanced(s, mr.end() - 1)
        if w_res:
            _, after_w = w_res
            while after_w < len(s) and s[after_w].isspace():
                after_w += 1
            if after_w < len(s) and s[after_w] == "[":
                br = _extract_balanced_bracket(s, after_w)
                if br:
                    after_w = br[1]
                    while after_w < len(s) and s[after_w].isspace():
                        after_w += 1
            if after_w < len(s) and s[after_w] == "{":
                body_res = extract_balanced(s, after_w)
                if body_res:
                    s = body_res[0].strip()

    s = _clean_outside_math(s, math_ctx)
    cell: dict[str, Any] = {"text": s, "colspan": colspan}
    if rowspan > 1:
        cell["rowspan"] = rowspan
    if align:
        cell["align"] = align
    return cell


def _extract_tabular_body_and_alignments(block_text: str) -> tuple[str, str, list[str]]:
    """Extract (env_name, inner_body, alignments) for the outermost tabular/longtable in block_text."""
    m_begin = re.search(r"\\begin\{(tabular\*?|tabularx|tabulary|longtable)\}", block_text)
    if not m_begin:
        return "", "", []
    env_name = m_begin.group(1)
    pos = m_begin.end()
    n = len(block_text)

    while pos < n and block_text[pos].isspace():
        pos += 1
    if pos < n and block_text[pos] == "[":
        br = _extract_balanced_bracket(block_text, pos)
        if br:
            pos = br[1]

    if env_name in {"tabular*", "tabularx", "tabulary"}:
        while pos < n and block_text[pos].isspace():
            pos += 1
        if pos < n and block_text[pos] == "{":
            w_res = extract_balanced(block_text, pos)
            if w_res:
                pos = w_res[1]

    alignments: list[str] = []
    while pos < n and block_text[pos].isspace():
        pos += 1
    if pos < n and block_text[pos] == "{":
        col_res = extract_balanced(block_text, pos)
        if col_res:
            alignments = _parse_colspec_alignments(col_res[0])
            pos = col_res[1]

    # Find matching \end{env_name} accounting for nested environments of the same name!
    open_re = re.compile(rf"\\begin\{{{re.escape(env_name)}\}}")
    close_re = re.compile(rf"\\end\{{{re.escape(env_name)}\}}")
    tok_re = re.compile(rf"\\(begin|end)\{{{re.escape(env_name)}\}}")
    depth = 1
    end_idx = n
    for tm in tok_re.finditer(block_text, pos):
        if tm.group(1) == "begin":
            depth += 1
        else:
            depth -= 1
            if depth == 0:
                end_idx = tm.start()
                break
    return env_name, block_text[pos:end_idx], alignments


def _parse_tabular(
    block_text: str,
    math_ctx: MathContext | dict[str, tuple[str, str]] | None = None,
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    env_name, body, alignments = _extract_tabular_body_and_alignments(block_text)
    if not env_name:
        return [], [], []

    # Extract threeparttable notes if present after tabular
    notes: list[str] = []
    m_notes = re.search(r"\\begin\{tablenotes\}(?:\[[^\]]*\])?(.*?)\\end\{tablenotes\}", block_text, re.S)
    if m_notes:
        for raw_item in re.split(r"\\item\b", m_notes.group(1)):
            s_item = raw_item.strip()
            if not s_item:
                continue
            prefix = ""
            if s_item.startswith("["):
                br = _extract_balanced_bracket(s_item, 0)
                if br:
                    prefix = br[0].strip()
                    s_item = s_item[br[1] :].strip()
            cleaned_n = _clean_outside_math(s_item, math_ctx)
            if cleaned_n:
                notes.append(f"{prefix} {cleaned_n}".strip() if prefix else cleaned_n)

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
    active_rowspans: dict[int, int] = {}

    raw_rows = _split_tabular_rows(body)
    cmid_re = re.compile(r"\\(?:cmidrule(?:\([^)]*\))?|cline)\{(\d+)-(\d+)\}")
    for r in raw_rows:
        r_lead = r.lstrip()
        lead_cmids = [[int(a), int(b)] for a, b in cmid_re.findall(r_lead[:260])]
        lead_rule = bool(re.match(r"^(?:\\midrule|\\hline)\b", r_lead))
        if rows and lead_cmids:
            rows[-1].setdefault("cmidrules", []).extend(lead_cmids)
        if rows and lead_rule and header_done:
            rows[-1]["ruleBelow"] = True
        if r_lead.startswith("\\midrule"):
            header_done = True

        r_clean = re.sub(r"\\(?:toprule|midrule|bottomrule|hline|addlinespace(?:\[[^\]]*\])?)\b", "", r)
        r_clean = cmid_re.sub("", r_clean)
        r_clean = r_clean.strip()
        if r_clean:
            parsed_cells = [_parse_cell_value(c, math_ctx) for c in _split_row_cells(r_clean)]
            final_cells: list[dict[str, Any]] = []
            col_cursor = 0
            next_spans: dict[int, int] = {}
            for k_c, rem in active_rowspans.items():
                if rem > 1:
                    next_spans[k_c] = rem - 1
            for cell in parsed_cells:
                span = int(cell.get("colspan") or 1)
                if active_rowspans.get(col_cursor, 0) > 0 and not cell["text"]:
                    col_cursor += span
                    continue
                if not cell.get("align") and col_cursor < len(alignments):
                    cell["align"] = alignments[col_cursor]
                rspan = int(cell.get("rowspan") or 1)
                if rspan > 1:
                    for c_off in range(span):
                        next_spans[col_cursor + c_off] = rspan - 1
                final_cells.append(cell)
                col_cursor += span
            active_rowspans = next_spans
            if any(c["text"] for c in final_cells):
                rows.append({"isHeader": not header_done, "cells": final_cells})
        if "\\midrule" in r:
            header_done = True

    return rows, alignments, notes


def _extract_algo_comment(
    line: str,
    math_ctx: MathContext | dict[str, tuple[str, str]] | None = None,
) -> tuple[str, str]:
    for cmd in ("Comment", "COMMENT", "tcp", "tcc"):
        m = re.search(rf"\\{cmd}(?:\[[^\]]*\])?\s*\{{", line)
        if m:
            res = extract_balanced(line, m.end() - 1)
            if res:
                cmt, end_pos = res
                rest = (line[: m.start()] + line[end_pos:]).strip()
                return rest, _clean_outside_math(cmt.strip(), math_ctx)
    return line, ""


def _parse_algorithm_lines(
    block_text: str,
    math_ctx: MathContext | dict[str, tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    m = re.search(r"\\begin\{algorithmic\}(?:\[\d+\])?(.*?)\\end\{algorithmic\}", block_text, re.S)
    algo_body = m.group(1) if m else ""
    is_algo2e = False
    if not algo_body:
        # Support algorithm2e style directly inside \begin{algorithm}...\end{algorithm}
        if re.search(r"\\(?:KwIn|KwOut|KwData|KwResult|For|While|If|Return|tcp)\b", block_text):
            is_algo2e = True
            inner = re.sub(r"^\s*\\begin\{algorithm\*?\}(?:\[[^\]]*\])?", "", block_text)
            inner = re.sub(r"\\end\{algorithm\*?\}\s*$", "", inner)
            inner = _replace_cmd_balanced(inner, "caption", lambda _x: "")
            inner = _LABEL_RE.sub("", inner)
            algo_body = inner
        else:
            return []

    out: list[dict[str, Any]] = []
    indent = 0
    cmd_re = re.compile(r"^\\([A-Za-z]+)(?![A-Za-z])(.*)$")
    for raw in algo_body.splitlines():
        s = strip_tex_comment(raw).strip()
        if not s:
            continue
        if is_algo2e:
            s = re.sub(r"\\;\s*$", "", s).strip()
            if not s or s in {"{", "}"}:
                if s == "}":
                    indent = max(0, indent - 1)
                continue
        s, comment = _extract_algo_comment(s, math_ctx)

        def push(kw: str, txt: str, ind: int) -> None:
            entry: dict[str, Any] = {"indent": ind, "keyword": kw, "text": txt}
            if comment:
                entry["comment"] = comment
            out.append(entry)

        mc = cmd_re.match(s)
        if mc:
            raw_cmd = mc.group(1)
            cmd_up = raw_cmd.upper()
            tail = mc.group(2).strip()

            def _arg_or_tail() -> str:
                extracted = _extract_cmd_arg(s, raw_cmd)
                if extracted is not None:
                    return extracted.strip()
                return tail

            if cmd_up in {"ENDFOR", "ENDWHILE", "ENDIF", "ENDLOOP", "ENDPROCEDURE", "ENDFUNCTION"}:
                indent = max(0, indent - 1)
                kw_map = {
                    "ENDFOR": "end for",
                    "ENDWHILE": "end while",
                    "ENDIF": "end if",
                    "ENDLOOP": "end loop",
                }
                push(kw_map.get(cmd_up, "end"), "", indent)
                continue
            if cmd_up == "UNTIL":
                indent = max(0, indent - 1)
                push("until", _clean_outside_math(_arg_or_tail(), math_ctx), indent)
                continue
            if cmd_up == "ELSIF":
                indent = max(0, indent - 1)
                push("else if", _clean_outside_math(_arg_or_tail(), math_ctx), indent)
                indent += 1
                continue
            if cmd_up == "ELSE":
                indent = max(0, indent - 1)
                push("else", _clean_outside_math(tail, math_ctx), indent)
                indent += 1
                continue
            if cmd_up == "FORALL":
                push("for all", _clean_outside_math(_arg_or_tail(), math_ctx), indent)
                indent += 1
                continue
            if cmd_up == "FOR":
                push("for", _clean_outside_math(_arg_or_tail(), math_ctx), indent)
                indent += 1
                continue
            if cmd_up == "WHILE":
                push("while", _clean_outside_math(_arg_or_tail(), math_ctx), indent)
                indent += 1
                continue
            if cmd_up == "REPEAT":
                push("repeat", _clean_outside_math(tail, math_ctx), indent)
                indent += 1
                continue
            if cmd_up == "LOOP":
                push("loop", _clean_outside_math(tail, math_ctx), indent)
                indent += 1
                continue
            if cmd_up == "IF":
                push("if", _clean_outside_math(_arg_or_tail(), math_ctx), indent)
                indent += 1
                continue
            if cmd_up in {"PROCEDURE", "FUNCTION"}:
                push(cmd_up.lower(), _clean_outside_math(_arg_or_tail(), math_ctx), indent)
                indent += 1
                continue
            if cmd_up in {"REQUIRE", "KWIN", "KWDATA"}:
                push("Require", _clean_outside_math(_arg_or_tail(), math_ctx), indent)
                continue
            if cmd_up in {"ENSURE", "KWOUT", "KWRESULT"}:
                push("Ensure", _clean_outside_math(_arg_or_tail(), math_ctx), indent)
                continue
            if cmd_up == "RETURN":
                push("return", _clean_outside_math(tail, math_ctx), indent)
                continue
            if cmd_up == "PRINT":
                push("print", _clean_outside_math(_arg_or_tail(), math_ctx), indent)
                continue
            if cmd_up in {"STATE", "STATEX"}:
                cleaned_st = _clean_outside_math(tail, math_ctx)
                if cleaned_st or comment:
                    push("", cleaned_st, indent)
                continue

        if s or comment:
            push("", _clean_outside_math(s, math_ctx), indent)
    return out


def _extract_main_figure_caption(
    joined: str,
    math_ctx: MathContext | dict[str, tuple[str, str]] | None = None,
) -> str:
    """Extract the outer figure \\caption{...}, ignoring captions nested inside subfigure/minipage."""
    stripped = re.sub(
        r"\\begin\{(?:subfigure|minipage)\}.*?\\end\{(?:subfigure|minipage)\}",
        "",
        joined,
        flags=re.S,
    )
    cap = _extract_cmd_arg(stripped, "caption")
    if cap is None:
        cap = _extract_cmd_arg(joined, "caption") or ""
    return _clean_outside_math(cap, math_ctx)


def _parse_width_fraction(width_spec: str) -> float:
    m = re.search(r"([0-9]*\.?[0-9]+)\s*\\(?:linewidth|textwidth|columnwidth|hsize)", width_spec)
    if m:
        try:
            val = float(m.group(1))
            if 0.08 <= val <= 1.0:
                return val
        except ValueError:
            pass
    return 0.0


def _parse_subfigures(joined: str, counters: _CounterState | None = None) -> list[dict[str, Any]]:
    """Extract subfigure/minipage/\\subfloat items supporting both images and multiple TikZ/diagram blocks."""
    subs: list[dict[str, Any]] = []
    math_ctx = counters.math_ctx if counters is not None else None

    # 1. \begin{subfigure}[pos]{width} ... \end{subfigure} or \begin{minipage}[pos]{width} ... \end{minipage}
    env_re = re.compile(r"\\begin\{(subfigure|minipage)\}(?:\[[^\]]*\])?\s*\{")
    pos = 0
    while pos < len(joined):
        m = env_re.search(joined, pos)
        if not m:
            break
        env_name = m.group(1)
        w_res = extract_balanced(joined, m.end() - 1)
        if not w_res:
            pos = m.end()
            continue
        w_spec, body_start = w_res
        end_m = re.search(rf"\\end\{{{env_name}\}}", joined[body_start:])
        if not end_m:
            pos = body_start
            continue
        body = joined[body_start : body_start + end_m.start()]
        pos = body_start + end_m.end()
        imgs = _extract_includegraphics(body)
        subcap = _clean_outside_math(
            _extract_cmd_arg(body, "subcaption") or _extract_cmd_arg(body, "caption") or "",
            math_ctx,
        )
        w_frac = _parse_width_fraction(w_spec)
        if imgs:
            subs.append({"images": imgs, "caption": subcap, "widthFrac": w_frac})
            continue
        tk_matches = list(_TIKZ_ENV_BLOCK_RE.finditer(body))
        if tk_matches and counters is not None:
            for tm in tk_matches:
                tk_code = tm.group(0)
                th = compute_tikz_hash(counters.tikz_preamble, tk_code)
                counters.tikz_sources[th] = tk_code
                subs.append({"images": [], "tikzHash": th, "caption": subcap, "widthFrac": w_frac})

    if subs:
        return subs

    # 2. \subfloat[subcaption]{\includegraphics{...}}
    sf_re = re.compile(r"\\subfloat\b")
    pos = 0
    while pos < len(joined):
        m = sf_re.search(joined, pos)
        if not m:
            break
        i = m.end()
        subcap = ""
        while i < len(joined) and joined[i].isspace():
            i += 1
        while i < len(joined) and joined[i] == "[":
            br = _extract_balanced_bracket(joined, i)
            if not br:
                break
            subcap = br[0]
            i = br[1]
            while i < len(joined) and joined[i].isspace():
                i += 1
        if i < len(joined) and joined[i] == "{":
            cr = extract_balanced(joined, i)
            if cr:
                body, i = cr
                imgs = _extract_includegraphics(body)
                if imgs:
                    subs.append({"images": imgs, "caption": _clean_outside_math(subcap, math_ctx), "widthFrac": 0.0})
                elif counters is not None:
                    tk_matches = list(_TIKZ_ENV_BLOCK_RE.finditer(body))
                    for tm in tk_matches:
                        tk_code = tm.group(0)
                        th = compute_tikz_hash(counters.tikz_preamble, tk_code)
                        counters.tikz_sources[th] = tk_code
                        subs.append(
                            {
                                "images": [],
                                "tikzHash": th,
                                "caption": _clean_outside_math(subcap, math_ctx),
                                "widthFrac": 0.0,
                            }
                        )
        pos = max(i, m.end())
    return subs


def _to_roman(num: int) -> str:
    if num <= 0:
        return str(num)
    vals = [
        (1000, "M"), (900, "CM"), (500, "D"), (400, "CD"),
        (100, "C"), (90, "XC"), (50, "L"), (40, "XL"),
        (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I"),
    ]
    out: list[str] = []
    rem = num
    for v, sym in vals:
        while rem >= v:
            out.append(sym)
            rem -= v
    return "".join(out)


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
        tcolorbox_envs: dict[str, dict[str, Any]] | None = None,
        palette: dict[str, str] | None = None,
        paired_delims: dict[str, tuple[str, str]] | None = None,
        opt_math_macros: dict[str, dict[str, Any]] | None = None,
        symbol_math_macros: dict[str, str] | None = None,
        numbering_config: dict[str, dict[str, str | None]] | None = None,
        setlist_styles: dict[tuple[str, int], str] | None = None,
        tikz_preamble: str = "",
        is_cjk: bool = True,
    ) -> None:
        self.part = 0
        self.chapter = 0
        self.section = 0
        self.subsection = 0
        self.subsubsection = 0
        self.matter = "main"  # "front" | "main" | "back"
        self.in_appendix = False
        self.equation = 0
        self.subeq_parent: int | None = None
        self.subeq_letter = 0
        self.figure = 0
        self.table = 0
        self.algorithm = 0
        self.total_equations = 0
        self.total_figures = 0
        self.total_tables = 0
        self.total_algorithms = 0
        self.theorem: dict[str, int] = {}
        self.numbering_config: dict[str, dict[str, str | None]] = dict(numbering_config or {})
        self.setlist_styles: dict[tuple[str, int], str] = dict(setlist_styles or {})
        self.enum_resume_counts: dict[int, int] = {}
        self.labels: dict[str, str] = {}
        self.label_types: dict[str, str] = {}
        self.label_pages: dict[str, str] = {}
        self.label_names: dict[str, str] = {}
        self.label_targets: dict[str, str] = {}
        self.aux_labels: dict[str, str] = dict(aux_labels or {})
        self.aux_types: dict[str, str] = dict(aux_types or {})
        self.aux_pages: dict[str, str] = dict(aux_pages or {})
        self.aux_names: dict[str, str] = dict(aux_names or {})
        self.is_cjk: bool = is_cjk
        self.theorem_envs: dict[str, dict[str, Any]] = theorem_envs or {
            k: {
                "title": v,
                "counter": k,
                "numbered": k not in _UNNUMBERED_PROOF_LIKE_ENVS,
                "style": "definition" if k in _THEOREM_UPRIGHT_ENVS else "plain",
                "optReplacesTitle": k in _UNNUMBERED_PROOF_LIKE_ENVS,
                "hasQed": k in _UNNUMBERED_PROOF_LIKE_ENVS,
            }
            for k, v in (_THEOREM_ENVS if is_cjk else _THEOREM_ENVS_EN).items()
        }
        self.tcolorbox_envs: dict[str, dict[str, Any]] = dict(tcolorbox_envs or {})
        self.palette: dict[str, str] = dict(palette or {})
        self.paired_delims: dict[str, tuple[str, str]] = dict(paired_delims or {})
        self.math_ctx = MathContext(
            paired_delims=self.paired_delims,
            opt_math_macros=dict(opt_math_macros or {}),
            palette=self.palette,
            symbol_math_macros=dict(symbol_math_macros or {}),
        )
        self.tikz_preamble: str = tikz_preamble
        self.tikz_sources: dict[str, str] = {}
        self.inline_bib: dict[str, dict[str, str]] = {}
        self.has_inline_bib_block: bool = False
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

    def _section_prefix_for(self, parent: str | None) -> str:
        if not parent:
            return ""
        ch_str = _appendix_section_letter(self.chapter) if self.in_appendix else str(self.chapter)
        if parent == "chapter":
            return ch_str if self.chapter > 0 else ""
        if parent == "section":
            if self.section <= 0:
                return ""
            if self.in_appendix and not self.chapter:
                return _appendix_section_letter(self.section)
            return f"{ch_str}.{self.section}" if self.chapter > 0 else str(self.section)
        if parent == "subsection":
            if self.subsection <= 0:
                return ""
            sec_p = self._section_prefix_for("section")
            return f"{sec_p}.{self.subsection}" if sec_p else str(self.subsection)
        return ""

    def format_counter(self, kind: str, raw_val: int) -> str:
        cfg = self.numbering_config.get(kind)
        if cfg and cfg.get("prefixBy"):
            pref = self._section_prefix_for(cfg.get("prefixBy"))
            if pref:
                return f"{pref}.{raw_val}"
        return str(raw_val)

    def theorem_within_for(self, ctr_key: str) -> str | None:
        spec = self.theorem_envs.get(ctr_key)
        if spec and spec.get("within"):
            return str(spec["within"])
        return None

    def format_theorem_number(self, ctr_key: str, raw_val: int) -> str:
        within = self.theorem_within_for(ctr_key)
        if within:
            pref = self._section_prefix_for(within)
            if pref:
                return f"{pref}.{raw_val}"
        return str(raw_val)

    def reset_for_heading(self, heading_cmd: str) -> None:
        """Reset counters bound via \\numberwithin / \\counterwithin / \\newtheorem[within] when a parent level steps."""
        hierarchy = {
            "chapter": {"chapter", "section", "subsection"},
            "section": {"section", "subsection"},
            "subsection": {"subsection"},
        }
        affected = hierarchy.get(heading_cmd)
        if not affected:
            return
        for child, cfg in self.numbering_config.items():
            if cfg.get("resetBy") in affected:
                if child == "equation":
                    self.equation = 0
                elif child == "figure":
                    self.figure = 0
                elif child == "table":
                    self.table = 0
                elif child == "algorithm":
                    self.algorithm = 0
        for env_k, spec in self.theorem_envs.items():
            if spec.get("within") in affected:
                ctr_k = str(spec.get("counter") or env_k)
                self.theorem[ctr_k] = 0

    def next_equation_number(self, labels: list[str] | None = None, explicit_tag: str | None = None) -> str:
        self.total_equations += 1
        if explicit_tag:
            return explicit_tag
        if self.subeq_parent is not None:
            self.subeq_letter += 1
            parent_fmt = self.format_counter("equation", self.subeq_parent)
            fallback = f"{parent_fmt}{_subeq_suffix(self.subeq_letter)}"
        else:
            self.equation += 1
            fallback = self.format_counter("equation", self.equation)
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


def _apply_empheq_wrappers(tex: str, empheq_opts: str, inline_tagged: bool) -> str:
    if not empheq_opts or inline_tagged:
        return tex
    out = tex
    has_left_brace = bool(re.search(r"\bleft\s*=\s*\\empheqlbrace(?![A-Za-z])", empheq_opts))
    has_right_brace = bool(re.search(r"\bright\s*=\s*\\empheqrbrace(?![A-Za-z])", empheq_opts))
    if has_left_brace and not has_right_brace:
        out = f"\\left\\{{{out}\\right."
    elif has_right_brace and not has_left_brace:
        out = f"\\left.{out}\\right\\}}"
    if re.search(r"\bbox\s*=", empheq_opts):
        out = f"\\boxed{{{out}}}"
    return out


def _process_math_env(
    env: str,
    inner_lines: list[str],
    counters: _CounterState,
    block_id: str,
    alignat_cols: str = "",
) -> tuple[str, str, list[str], bool]:
    """Clean a display math environment, number rows/labels, and return (tex, display_num, labels, inline_tagged)."""
    joined = "\n".join(strip_tex_comment(x) for x in inner_lines).strip()
    empheq_opts = ""
    if env.rstrip("*") == "empheq":
        empheq_starred = env.endswith("*")
        if joined.startswith("["):
            br = _extract_balanced_bracket(joined, 0)
            if br:
                empheq_opts = br[0].strip()
                joined = joined[br[1] :].lstrip()
        eff_env = "align*" if empheq_starred else "align"
        if joined.startswith("{"):
            cr = extract_balanced(joined, 0)
            if cr:
                inner_spec = cr[0].strip()
                joined = joined[cr[1] :].lstrip()
                if "=" in inner_spec:
                    spec_env, spec_cols = inner_spec.split("=", 1)
                    spec_env = spec_env.strip()
                    if not alignat_cols:
                        alignat_cols = spec_cols.strip()
                else:
                    spec_env = inner_spec
                if spec_env in _MATH_ENVS and spec_env.rstrip("*") != "empheq":
                    eff_env = spec_env
                    if empheq_starred and not eff_env.endswith("*"):
                        eff_env += "*"
        env = eff_env

    joined = _preprocess_math_tex(joined, counters.math_ctx, is_display_env=True)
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
        tex_out = _apply_empheq_wrappers(f"\\begin{{{wrap}}}\n{body_clean}\n\\end{{{wrap}}}", empheq_opts, False)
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
    cleaned = _apply_empheq_wrappers(cleaned, empheq_opts, False)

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


_ANY_BEGIN_ENV_RE = re.compile(r"\\begin\{([A-Za-z0-9_*-]+)\}")
_ANY_END_ENV_RE = re.compile(r"\\end\{([A-Za-z0-9_*-]+)\}")
_ENUM_SETCOUNTER_RE = re.compile(r"^\\setcounter\{(enumi|enumii|enumiii|enumiv)\}\{(-?\d+)\}\s*$")
_LIST_ITEM_RE = re.compile(r"^\\item(?![A-Za-z])")
_LIST_TASK_RE = re.compile(r"^\\(?:item|task)(?![A-Za-z])")


def _extract_direct_labels(lines: list[SourceLine]) -> tuple[list[str], list[SourceLine]]:
    """Extract top-level \\label{...} outside nested environments/math, returning (labels, remaining_lines)."""
    found: list[str] = []
    out: list[SourceLine] = []
    env_depth = 0
    in_bmath = False
    in_dmath = False

    for sl in lines:
        code = strip_tex_comment(sl.text)
        stripped = code.strip()
        if env_depth == 0 and not in_bmath and not in_dmath:
            # Check if this line starts an inner environment or display math
            if "\\begin{" in stripped and _BEGIN_ENV_RE.match(stripped):
                env_depth += len(_ANY_BEGIN_ENV_RE.findall(code)) - len(_ANY_END_ENV_RE.findall(code))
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
            if "\\label{" in code:
                lbs = [lb.strip() for lb in _LABEL_RE.findall(code) if lb.strip()]
                if lbs:
                    found.extend(lbs)
                    rem = _LABEL_RE.sub("", code).strip()
                    if rem:
                        out.append(SourceLine(sl.file, sl.line, rem))
                    continue
            out.append(sl)
        else:
            if env_depth > 0 and ("\\begin{" in code or "\\end{" in code):
                env_depth += len(_ANY_BEGIN_ENV_RE.findall(code)) - len(_ANY_END_ENV_RE.findall(code))
                env_depth = max(0, env_depth)
            if in_bmath and "\\]" in code:
                in_bmath = False
            if in_dmath and "$$" in code:
                in_dmath = False
            out.append(sl)
    return found, out


def _flatten_rich_item_to_str(
    lead_text: str,
    marker: str,
    has_custom_marker: bool,
    children: list[dict[str, Any]],
) -> str:
    """Derive a backward-compatible string summary for blk['items'][idx] from parsed rich item parts."""
    parts: list[str] = []
    if has_custom_marker and marker:
        parts.append(f"\\textbf{{{marker}}}")
    if lead_text:
        parts.append(lead_text)
    for ch in children:
        ck = ch.get("kind")
        if ck == "list":
            sub_ord = bool(ch.get("ordered"))
            sub_start = int(ch.get("start") or 1)
            sub_rich = ch.get("richItems")
            sub_items = ch.get("items") or []
            lines_sub: list[str] = []
            for s_i, s_txt in enumerate(sub_items):
                if sub_rich and s_i < len(sub_rich) and sub_rich[s_i].get("hasCustomMarker"):
                    lines_sub.append(f"\\quad {s_txt}")
                elif sub_ord:
                    lines_sub.append(f"\\quad {sub_start + s_i}. {s_txt}")
                else:
                    lines_sub.append(f"\\quad • {s_txt}")
            if lines_sub:
                parts.append("\n" + "\n".join(lines_sub))
        elif ck == "paragraph":
            if ch.get("text"):
                parts.append(str(ch["text"]))
        elif ck == "math":
            if ch.get("tex"):
                parts.append(f"$$ {ch['tex']} $$")
        elif ck in {"quote", "theorem", "callout", "abstract"}:
            for qch in ch.get("children") or []:
                if qch.get("text"):
                    parts.append(str(qch["text"]))
    return " ".join(p for p in parts if p).strip()


def _parse_list_item_rich(
    item_lines: list[SourceLine],
    counters: _CounterState,
    toc: list[dict[str, Any]],
    block_id: str,
    item_index: int = 0,
    ordered: bool = False,
    depth: int = 0,
    _already_split: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """Parse lines inside a single \\item into (lead_text, child_blocks) with true recursive nested lists."""
    norm_lines = item_lines if _already_split else _split_inline_display_math(item_lines)
    lead_parts: list[str] = []
    children: list[dict[str, Any]] = []
    text_buf: list[SourceLine] = []

    def flush_text() -> None:
        if not text_buf:
            return
        ls_f = text_buf[0].line
        le_f = text_buf[-1].line
        file_f = text_buf[0].file
        joined = " ".join(strip_tex_comment(x.text).strip() for x in text_buf).strip()
        raw_t = "\n".join(x.text for x in text_buf)
        text_buf.clear()
        lbs = [lb.strip() for lb in _LABEL_RE.findall(joined) if lb.strip()]
        for lb in lbs:
            num = str(item_index) if ordered and item_index > 0 else ""
            counters.register_label(lb, num, "item", block_id)
        joined = _LABEL_RE.sub("", joined).strip()
        cleaned = _clean_outside_math(joined, counters.math_ctx)
        if not cleaned:
            return
        if not children:
            lead_parts.append(cleaned)
        else:
            children.append(
                {
                    "id": counters.next_id(),
                    "kind": "paragraph",
                    "text": cleaned,
                    "labels": lbs,
                    "file": file_f,
                    "lineStart": ls_f,
                    "lineEnd": le_f,
                    "rawTex": raw_t,
                }
            )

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
            raw_collected = [sl.text]
            if delim_close not in stripped[2:]:
                while end_i + 1 < n:
                    end_i += 1
                    raw_collected.append(norm_lines[end_i].text)
                    nxt = strip_tex_comment(norm_lines[end_i].text)
                    collected.append(nxt)
                    if delim_close in nxt:
                        break
            joined = "\n".join(collected)
            start_pos = joined.find(delim_open) + 2
            end_pos = joined.rfind(delim_close)
            inner = joined[start_pos:end_pos] if end_pos > start_pos else joined[start_pos:]
            m_tk = _DISPLAY_TIKZ_FULL_RE.fullmatch(inner)
            if m_tk:
                raw_joined = "\n".join(raw_collected)
                m_tk_raw = _TIKZ_ENV_BLOCK_RE.search(raw_joined)
                tk_code = m_tk_raw.group(0) if m_tk_raw else m_tk.group(1)
                thash = compute_tikz_hash(counters.tikz_preamble, tk_code)
                counters.tikz_sources[thash] = tk_code
                children.append(
                    {
                        "id": counters.next_id(),
                        "kind": "tikz",
                        "env": m_tk.group(2),
                        "tikzHash": thash,
                        "file": sl.file,
                        "lineStart": sl.line,
                        "lineEnd": norm_lines[end_i].line,
                        "rawTex": raw_joined[:4000],
                    }
                )
                i = end_i + 1
                continue
            m_tex, disp_num, m_labels, inline_tagged = _process_math_env(delim_open, [inner], counters, block_id)
            if not children:
                if disp_num and not inline_tagged:
                    tag_num = disp_num[1:-1] if (disp_num.startswith("(") and disp_num.endswith(")")) else disp_num
                    lead_parts.append(f"$$ \\tag{{{tag_num}}} {m_tex} $$")
                else:
                    lead_parts.append(f"$$ {m_tex} $$")
            else:
                children.append(
                    {
                        "id": counters.next_id(),
                        "kind": "math",
                        "tex": m_tex,
                        "number": disp_num,
                        "labels": m_labels,
                        "file": sl.file,
                        "lineStart": sl.line,
                        "lineEnd": norm_lines[end_i].line,
                        "rawTex": "\n".join(raw_collected),
                    }
                )
            i = end_i + 1
            continue

        me = _BEGIN_ENV_RE.match(stripped) if stripped.startswith("\\begin{") else None
        if me:
            env = me.group(1)
            end_i = _find_matching_end(norm_lines, i, env)
            rest_first = me.group(2).strip()
            if env in _DROP_ENVS:
                i = end_i + 1
                continue
            if env == "subequations":
                flush_text()
                prev_parent, prev_letter = counters.subeq_parent, counters.subeq_letter
                counters.equation += 1
                counters.subeq_parent = counters.equation
                counters.subeq_letter = 0
                sub_inner = _extract_env_inner_lines(norm_lines, i, end_i, env, rest_first)
                sub_labels, sub_inner = _extract_direct_labels(sub_inner)
                for lb in sub_labels:
                    counters.register_label(lb, counters.format_counter("equation", counters.subeq_parent), "equation", block_id)
                sub_lead, sub_ch = _parse_list_item_rich(
                    sub_inner, counters, toc, block_id, item_index=0, ordered=False, depth=depth, _already_split=True
                )
                if sub_lead:
                    if not children:
                        lead_parts.append(sub_lead)
                    else:
                        children.append(
                            {
                                "id": counters.next_id(),
                                "kind": "paragraph",
                                "text": sub_lead,
                                "labels": [],
                                "file": sl.file,
                                "lineStart": sl.line,
                                "lineEnd": norm_lines[end_i].line,
                                "rawTex": sub_lead,
                            }
                        )
                children.extend(sub_ch)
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
                m_tex, disp_num, m_labels, inline_tagged = _process_math_env(
                    env, inner_texts, counters, block_id, alignat_cols=alignat_cols
                )
                if not children:
                    if disp_num and not inline_tagged:
                        tag_num = disp_num[1:-1] if (disp_num.startswith("(") and disp_num.endswith(")")) else disp_num
                        lead_parts.append(f"$$ \\tag{{{tag_num}}} {m_tex} $$")
                    else:
                        lead_parts.append(f"$$ {m_tex} $$")
                else:
                    children.append(
                        {
                            "id": counters.next_id(),
                            "kind": "math",
                            "tex": m_tex,
                            "number": disp_num,
                            "labels": m_labels,
                            "file": sl.file,
                            "lineStart": sl.line,
                            "lineEnd": norm_lines[end_i].line,
                            "rawTex": "\n".join(norm_lines[k].text for k in range(i, end_i + 1)),
                        }
                    )
                i = end_i + 1
                continue

            if env in _LIST_ENVS and depth < 6:
                flush_text()
                rf_sub = _strip_list_env_mandatory_args(env, rest_first)
                sub_inner = _extract_env_inner_lines(norm_lines, i, end_i, env, rf_sub)
                sub_raw = "\n".join(norm_lines[k].text for k in range(i, end_i + 1))
                if len(sub_raw) > 4000:
                    sub_raw = sub_raw[:4000] + "\n... (truncated)"
                sub_blks = _parse_list_blocks(
                    sub_inner,
                    counters,
                    toc,
                    env=env,
                    list_file=sl.file,
                    line_start=sl.line,
                    line_end=norm_lines[end_i].line,
                    raw_tex=sub_raw,
                    depth=depth + 1,
                )
                children.extend(sub_blks)
                i = end_i + 1
                continue

            if env in _QUOTE_ENVS:
                flush_text()
                sub_inner = _extract_env_inner_lines(norm_lines, i, end_i, env, rest_first)
                sub_blks = _parse_block_sequence(sub_inner, counters, toc, allow_headings=False, _pre_split=False)
                if sub_blks:
                    q_raw = "\n".join(norm_lines[k].text for k in range(i, end_i + 1))
                    children.append(
                        {
                            "id": counters.next_id(),
                            "kind": "quote",
                            "children": sub_blks,
                            "file": sl.file,
                            "lineStart": sl.line,
                            "lineEnd": norm_lines[end_i].line,
                            "rawTex": q_raw[:4000],
                        }
                    )
                i = end_i + 1
                continue

            if _is_heavy_block_env(env, counters):
                flush_text()
                heavy_blks = _parse_block_sequence(
                    norm_lines[i : end_i + 1], counters, toc, allow_headings=False, _pre_split=False
                )
                children.extend(heavy_blks)
                i = end_i + 1
                continue

            # Unwrap lightweight layout/unknown envs cleanly
            if env not in _MATH_INNER_ENVS:
                flush_text()
                rf_lay = _strip_layout_env_args(env, rest_first) if env in _UNWRAP_LAYOUT_ENVS else rest_first
                sub_inner = _extract_env_inner_lines(norm_lines, i, end_i, env, rf_lay)
                sub_lead, sub_ch = _parse_list_item_rich(
                    sub_inner, counters, toc, block_id, item_index=0, ordered=False, depth=depth + 1, _already_split=True
                )
                if sub_lead:
                    if not children:
                        lead_parts.append(sub_lead)
                    else:
                        children.append(
                            {
                                "id": counters.next_id(),
                                "kind": "paragraph",
                                "text": sub_lead,
                                "labels": [],
                                "file": sl.file,
                                "lineStart": sl.line,
                                "lineEnd": norm_lines[end_i].line,
                                "rawTex": sub_lead,
                            }
                        )
                children.extend(sub_ch)
                i = end_i + 1
                continue

        if _is_skippable_line(stripped):
            i += 1
            continue
        text_buf.append(sl)
        i += 1

    flush_text()
    return " ".join(p for p in lead_parts if p).strip(), children


def _strip_list_env_mandatory_args(env: str, rest_first: str) -> str:
    """Strip mandatory arguments on special list envs (list, labeling, tasks)."""
    s = rest_first.strip()
    if env == "list":
        for _ in range(2):
            s = s.lstrip()
            if s.startswith("{"):
                lr = extract_balanced(s, 0)
                if lr:
                    s = s[lr[1] :].strip()
    elif env == "labeling":
        if s.startswith("["):
            br = _extract_balanced_bracket(s, 0)
            if br:
                s = s[br[1] :].lstrip()
        if s.startswith("{"):
            lr = extract_balanced(s, 0)
            if lr:
                s = s[lr[1] :].strip()
    elif env == "tasks":
        # \begin{tasks}[opts](cols) or \begin{tasks}(cols)
        if s.startswith("("):
            rp = s.find(")")
            if rp != -1:
                s = s[rp + 1 :].strip()
    return s


def _split_raw_list_items(
    inner_lines: list[SourceLine],
    env: str = "itemize",
    math_ctx: MathContext | None = None,
) -> tuple[list[tuple[bool, str, list[SourceLine], int | None]], dict[str, Any]]:
    """Split list inner lines into (items_raw, list_meta) respecting nested env depths, [enumitem opts], and \\setcounter."""
    items_raw: list[tuple[bool, str, list[SourceLine], int | None]] = []
    list_meta: dict[str, Any] = {}
    cur_has_opt = False
    cur_label = ""
    cur_lines: list[SourceLine] = []
    cur_setcounter: int | None = None
    pending_setcounter: int | None = None
    nested_env_depth = 0
    started = False
    item_re = _LIST_TASK_RE if env == "tasks" else _LIST_ITEM_RE

    idx_ln = 0
    n_ln = len(inner_lines)
    while idx_ln < n_ln:
        sl = inner_lines[idx_ln]
        code = strip_tex_comment(sl.text)
        txt = code.strip()
        if not txt:
            if started:
                cur_lines.append(sl)
            idx_ln += 1
            continue

        # Leading enumitem option [...] before first \item (supports multi-line options!)
        if not started and txt.startswith("["):
            opt_buf = txt
            opt_end_ln = idx_ln
            bres = _extract_balanced_bracket(opt_buf, 0)
            while bres is None and opt_end_ln + 1 < n_ln and (opt_end_ln - idx_ln) < 8:
                opt_end_ln += 1
                opt_buf += " " + strip_tex_comment(inner_lines[opt_end_ln].text).strip()
                bres = _extract_balanced_bracket(opt_buf, 0)
            if bres:
                parsed_opts = _parse_enumitem_options(bres[0], math_ctx)
                list_meta.update(parsed_opts)
                rem = opt_buf[bres[1] :].strip()
                if env == "tasks" and rem.startswith("("):
                    rp = rem.find(")")
                    if rp != -1:
                        rem = rem[rp + 1 :].strip()
                idx_ln = opt_end_ln
                if not rem:
                    idx_ln += 1
                    continue
                txt = rem
                code = rem
                sl = SourceLine(sl.file, sl.line, rem)

        # \setcounter{enumi|enumii|enumiii|enumiv}{N} at list top level
        if nested_env_depth == 0 and txt.startswith("\\setcounter{"):
            m_sc = _ENUM_SETCOUNTER_RE.match(txt)
            if m_sc:
                try:
                    sc_val = int(m_sc.group(2)) + 1
                except ValueError:
                    sc_val = None
                if sc_val is not None:
                    if not started:
                        list_meta["setcounterStart"] = sc_val
                    else:
                        pending_setcounter = sc_val
                idx_ln += 1
                continue

        if nested_env_depth == 0 and item_re.match(txt):
            if started:
                items_raw.append((cur_has_opt, cur_label, cur_lines, cur_setcounter))
            started = True
            cur_has_opt = False
            cur_label = ""
            cur_lines = []
            cur_setcounter = pending_setcounter
            pending_setcounter = None
            m_it = item_re.match(txt)
            rest_pos = m_it.end() if m_it else 5
            while rest_pos < len(txt) and txt[rest_pos].isspace():
                rest_pos += 1
            if rest_pos < len(txt) and txt[rest_pos] == "[":
                bres = _extract_balanced_bracket(txt, rest_pos)
                if bres:
                    cur_has_opt = True
                    cur_label = bres[0].strip()
                    rest_pos = bres[1]
            rest = txt[rest_pos:].strip()
            if rest:
                cur_lines.append(SourceLine(sl.file, sl.line, rest))
                if "\\begin{" in rest or "\\end{" in rest:
                    opens = [e for e in _ANY_BEGIN_ENV_RE.findall(rest) if e not in _MATH_INNER_ENVS]
                    closes = [e for e in _ANY_END_ENV_RE.findall(rest) if e not in _MATH_INNER_ENVS]
                    nested_env_depth = max(0, nested_env_depth + len(opens) - len(closes))
            idx_ln += 1
            continue

        if not started:
            if _is_skippable_line(txt):
                idx_ln += 1
                continue
            started = True
        cur_lines.append(sl)
        if "\\begin{" in code or "\\end{" in code:
            opens = [e for e in _ANY_BEGIN_ENV_RE.findall(code) if e not in _MATH_INNER_ENVS]
            closes = [e for e in _ANY_END_ENV_RE.findall(code) if e not in _MATH_INNER_ENVS]
            nested_env_depth = max(0, nested_env_depth + len(opens) - len(closes))
        idx_ln += 1

    if started and (cur_lines or cur_label or cur_has_opt):
        items_raw.append((cur_has_opt, cur_label, cur_lines, cur_setcounter))
    return items_raw, list_meta


def _parse_list_items(
    inner_lines: list[SourceLine],
    counters: _CounterState | None = None,
    block_id: str = "",
    env: str = "itemize",
    depth: int = 0,
) -> list[str]:
    if counters is None:
        counters = _CounterState()
    ordered = env in _ORDERED_LIST_ENVS
    items_raw, _ = _split_raw_list_items(inner_lines, env=env, math_ctx=counters.math_ctx)
    rendered: list[str] = []
    toc_dummy: list[dict[str, Any]] = []
    for idx, (has_opt, lbl, lines_grp, _sc) in enumerate(items_raw, start=1):
        lead, ch = _parse_list_item_rich(
            lines_grp,
            counters,
            toc_dummy,
            block_id,
            item_index=idx,
            ordered=ordered,
            depth=depth,
        )
        m_clean = _clean_outside_math(lbl, counters.math_ctx) if (has_opt and lbl) else ""
        flat = _flatten_rich_item_to_str(lead, m_clean, has_opt, ch)
        if flat:
            rendered.append(flat)
    return rendered


def _is_heavy_block_env(env: str, counters: _CounterState) -> bool:
    return (
        env in _TABLE_ENVS
        or env in _STANDALONE_TABLE_ENVS
        or env in _FIGURE_ENVS
        or env in _TIKZ_ENVS
        or env in _VERBATIM_ENVS
        or env in {"algorithm", "algorithm*", "thebibliography", "tcolorbox"}
        or env in counters.theorem_envs
        or env in counters.tcolorbox_envs
    )


def _slice_contains_heavy_env(lines_slice: list[SourceLine], counters: _CounterState) -> bool:
    for sl in lines_slice:
        if "\\begin{" not in sl.text:
            continue
        stripped = strip_tex_comment(sl.text).strip()
        me = _BEGIN_ENV_RE.match(stripped)
        if me and _is_heavy_block_env(me.group(1), counters):
            return True
    return False


def _parse_list_blocks(
    inner_lines: list[SourceLine],
    counters: _CounterState,
    toc: list[dict[str, Any]],
    env: str,
    list_file: str,
    line_start: int,
    line_end: int,
    raw_tex: str,
    depth: int = 0,
) -> list[dict[str, Any]]:
    """Parse a list environment with true recursive nested lists, enumitem semantics, and backward-compatible items."""
    ordered = env in _ORDERED_LIST_ENVS
    items_raw, list_meta = _split_raw_list_items(inner_lines, env=env, math_ctx=counters.math_ctx)
    if not items_raw:
        return []

    base_env_name = env.rstrip("*")
    list_style = str(list_meta.get("listStyle") or "")
    if not list_style:
        list_style = (
            counters.setlist_styles.get((env, depth + 1))
            or counters.setlist_styles.get((base_env_name, depth + 1))
            or counters.setlist_styles.get((env, 0))
            or counters.setlist_styles.get((base_env_name, 0))
            or ""
        )
    static_marker = str(list_meta.get("staticMarker") or "")

    cur_num = 1
    if ordered:
        if list_meta.get("resume"):
            cur_num = counters.enum_resume_counts.get(depth, 0) + 1
        if list_meta.get("start") is not None:
            cur_num = int(list_meta["start"])
        if list_meta.get("setcounterStart") is not None:
            cur_num = int(list_meta["setcounterStart"])

    out_blocks: list[dict[str, Any]] = []
    cur_items: list[str] = []
    cur_rich: list[dict[str, Any]] = []
    cur_needs_rich = bool(static_marker)
    cur_start_idx = cur_num
    cur_line_start = line_start
    cur_line_end = line_start
    cur_bid = counters.next_id()

    def flush_cur_list() -> None:
        nonlocal cur_bid, cur_needs_rich
        if not cur_items and not cur_rich:
            return
        blk: dict[str, Any] = {
            "id": cur_bid,
            "kind": "list",
            "ordered": ordered,
            "items": list(cur_items),
            "file": list_file,
            "lineStart": cur_line_start,
            "lineEnd": cur_line_end,
            "rawTex": raw_tex,
        }
        if ordered and cur_start_idx != 1:
            blk["start"] = cur_start_idx
        if list_style:
            blk["listStyle"] = list_style
        if cur_needs_rich:
            blk["richItems"] = list(cur_rich)
        out_blocks.append(blk)
        cur_items.clear()
        cur_rich.clear()
        cur_needs_rich = bool(static_marker)
        cur_bid = counters.next_id()

    for has_opt, lbl, item_lines, sc_before in items_raw:
        if ordered and sc_before is not None:
            if cur_items and sc_before != cur_num:
                flush_cur_list()
            cur_num = sc_before

        has_custom = has_opt or bool(static_marker)
        if has_opt:
            marker_clean = _clean_outside_math(lbl, counters.math_ctx) if lbl else ""
        elif static_marker:
            marker_clean = static_marker
        else:
            marker_clean = ""

        norm_lines = _split_inline_display_math(item_lines)
        item_ls = norm_lines[0].line if norm_lines else line_start
        item_le = norm_lines[-1].line if norm_lines else line_end
        if not cur_items and not cur_rich:
            cur_start_idx = cur_num
            cur_line_start = item_ls

        item_index = cur_num if (ordered and not has_custom) else 0

        # At top level (depth == 0), split out heavy blocks (table/figure/tikz/theorem/callout/code/algorithm)
        # so diff_tracker and top-level block viewers see them directly; at depth > 0 keep them in richItems.children!
        segments: list[tuple[str, list[SourceLine]]] = []
        if depth == 0:
            inline_buf: list[SourceLine] = []
            j = 0
            m_n = len(norm_lines)
            while j < m_n:
                sl_j = norm_lines[j]
                cleaned_j = strip_tex_comment(sl_j.text)
                stripped_j = cleaned_j.strip()

                # Check \[ \begin{tikzpicture|tikzcd|...}...\end{...} \] inside item
                if stripped_j.startswith("\\[") or stripped_j.startswith("$$"):
                    delim_open = "\\[" if stripped_j.startswith("\\[") else "$$"
                    delim_close = "\\]" if delim_open == "\\[" else "$$"
                    end_j = j
                    collected = [cleaned_j]
                    if delim_close not in stripped_j[2:]:
                        while end_j + 1 < m_n:
                            end_j += 1
                            nxt = strip_tex_comment(norm_lines[end_j].text)
                            collected.append(nxt)
                            if delim_close in nxt:
                                break
                    joined_m = "\n".join(collected)
                    if _TIKZ_ENV_OPEN_RE.search(joined_m):
                        if inline_buf:
                            segments.append(("inline", list(inline_buf)))
                            inline_buf.clear()
                        segments.append(("heavy", norm_lines[j : end_j + 1]))
                        j = end_j + 1
                        continue

                me = _BEGIN_ENV_RE.match(stripped_j) if stripped_j.startswith("\\begin{") else None
                if me:
                    sub_env = me.group(1)
                    end_j = _find_matching_end(norm_lines, j, sub_env)
                    sub_slice = norm_lines[j : end_j + 1]
                    if sub_env in _LIST_ENVS:
                        # Keep nested sub-lists atomic so inner heavy blocks never chop an inner \begin/\end in half!
                        inline_buf.extend(sub_slice)
                        j = end_j + 1
                        continue
                    is_heavy = _is_heavy_block_env(sub_env, counters) or (
                        sub_env in (_UNWRAP_LAYOUT_ENVS | _QUOTE_ENVS)
                        and _slice_contains_heavy_env(norm_lines[j + 1 : end_j], counters)
                    )
                    if is_heavy:
                        if inline_buf:
                            segments.append(("inline", list(inline_buf)))
                            inline_buf.clear()
                        segments.append(("heavy", sub_slice))
                        j = end_j + 1
                        continue
                    inline_buf.extend(sub_slice)
                    j = end_j + 1
                    continue
                inline_buf.append(sl_j)
                j += 1
            if inline_buf:
                segments.append(("inline", inline_buf))
        else:
            segments.append(("inline", norm_lines))

        has_heavy = any(kind == "heavy" for kind, _ in segments)
        if not has_heavy:
            lead_txt, item_children = _parse_list_item_rich(
                norm_lines,
                counters,
                toc,
                cur_bid,
                item_index=item_index,
                ordered=ordered,
                depth=depth,
                _already_split=True,
            )
            flat_str = _flatten_rich_item_to_str(lead_txt, marker_clean, has_custom, item_children)
            if flat_str or has_custom or item_children:
                cur_items.append(flat_str)
                rich_entry: dict[str, Any] = {"text": lead_txt}
                if has_custom:
                    rich_entry["hasCustomMarker"] = True
                    rich_entry["marker"] = marker_clean
                    cur_needs_rich = True
                if item_children:
                    rich_entry["children"] = item_children
                    cur_needs_rich = True
                cur_rich.append(rich_entry)
                cur_line_end = max(cur_line_end, item_le)
                if ordered and not has_custom:
                    cur_num += 1
            continue

        # Item contains heavy block environments at depth == 0
        emitted_item_head = False
        for seg_kind, seg_lines in segments:
            if seg_kind == "inline":
                if not emitted_item_head:
                    lead_txt, item_children = _parse_list_item_rich(
                        seg_lines,
                        counters,
                        toc,
                        cur_bid,
                        item_index=item_index,
                        ordered=ordered,
                        depth=depth,
                        _already_split=True,
                    )
                    flat_str = _flatten_rich_item_to_str(lead_txt, marker_clean, has_custom, item_children)
                    if flat_str or has_custom or item_children:
                        cur_items.append(flat_str)
                        rich_entry = {"text": lead_txt}
                        if has_custom:
                            rich_entry["hasCustomMarker"] = True
                            rich_entry["marker"] = marker_clean
                            cur_needs_rich = True
                        if item_children:
                            rich_entry["children"] = item_children
                            cur_needs_rich = True
                        cur_rich.append(rich_entry)
                        cur_line_end = max(cur_line_end, seg_lines[-1].line)
                    emitted_item_head = True
                else:
                    flush_cur_list()
                    tail_blocks = _parse_block_sequence(seg_lines, counters, toc, allow_headings=False, _pre_split=False)
                    out_blocks.extend(tail_blocks)
            else:
                if not emitted_item_head and has_custom:
                    flat_m = f"\\textbf{{{marker_clean}}}" if marker_clean else ""
                    cur_items.append(flat_m)
                    cur_rich.append({"text": "", "hasCustomMarker": True, "marker": marker_clean})
                    cur_needs_rich = True
                    cur_line_end = max(cur_line_end, item_ls)
                    emitted_item_head = True
                flush_cur_list()
                heavy_blocks = _parse_block_sequence(seg_lines, counters, toc, allow_headings=False, _pre_split=False)
                out_blocks.extend(heavy_blocks)
        if ordered and not has_custom:
            cur_num += 1

    flush_cur_list()
    if ordered:
        counters.enum_resume_counts[depth] = cur_num - 1
    return out_blocks


def _clean_bib_accents(s: str) -> str:
    """Convert common LaTeX text accents inside bibliography entries to Unicode."""
    accent_map = {
        ('"', "a"): "ä", ('"', "o"): "ö", ('"', "u"): "ü", ('"', "e"): "ë", ('"', "i"): "ï",
        ('"', "A"): "Ä", ('"', "O"): "Ö", ('"', "U"): "Ü",
        ("'", "a"): "á", ("'", "e"): "é", ("'", "i"): "í", ("'", "o"): "ó", ("'", "u"): "ú",
        ("'", "A"): "Á", ("'", "E"): "É", ("'", "O"): "Ó",
        ("`", "a"): "à", ("`", "e"): "è", ("`", "o"): "ò", ("`", "u"): "ù",
        ("^", "a"): "â", ("^", "e"): "ê", ("^", "o"): "ô", ("^", "u"): "û",
        ("~", "n"): "ñ", ("~", "a"): "ã", ("~", "o"): "õ",
    }

    def repl(m: re.Match[str]) -> str:
        acc, ch = m.group(1), m.group(2)
        return accent_map.get((acc, ch), ch)

    s = re.sub(r'\\(["\'`^~])\{?([A-Za-z])\}?', repl, s)
    s = s.replace("``", '"').replace("''", '"').replace("~", " ").replace("--", "–")
    return s


def _parse_inline_thebibliography(
    inner_text: str,
    math_ctx: MathContext | None = None,
) -> tuple[dict[str, dict[str, str]], list[dict[str, str]]]:
    """Parse inline \\begin{thebibliography}...\\bibitem[opt]{key}...\\end{thebibliography}."""
    cleaned_src = re.sub(r"\\bibliographystyle\{[^}]*\}", "", inner_text)
    bib_re = re.compile(r"\\bibitem(?:\[([^\]]*)\])?\s*\{([^}]+)\}")
    matches = list(bib_re.finditer(cleaned_src))
    bib_dict: dict[str, dict[str, str]] = {}
    entries: list[dict[str, str]] = []
    for idx, m in enumerate(matches):
        opt_label = (m.group(1) or "").strip()
        key = m.group(2).strip()
        body_start = m.end()
        body_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(cleaned_src)
        raw_body = cleaned_src[body_start:body_end].strip()
        clean_body = _clean_outside_math(raw_body, math_ctx)
        # Strip inline formatting macros for clean plain-text bibliography display
        for fcmd in ("textbf", "textit", "emph", "texttt", "textsc", "textrm", "textsf", "url"):
            clean_body = _replace_cmd_balanced(clean_body, fcmd, lambda x: x)
        clean_body = _clean_bib_accents(clean_body)
        clean_body = re.sub(r"\s+", " ", clean_body).strip()
        years = re.findall(r"\b((?:19|20)\d{2})\b", clean_body)
        year = years[-1] if years else ""
        if opt_label:
            short_author = _clean_bib_accents(opt_label)
        else:
            first_seg = re.split(r"[.,]", clean_body, maxsplit=1)[0].strip()
            short_author = first_seg[:32] if first_seg else key
        entry = {
            "key": key,
            "author": short_author,
            "authorsFull": clean_body,
            "year": year,
            "title": "",
            "venue": "",
        }
        bib_dict[key] = entry
        entries.append(entry)
    return bib_dict, entries


def _consume_frontmatter_directive(lines: list[SourceLine], start_idx: int) -> int | None:
    """If lines[start_idx] starts with a multi-line front-matter directive (\\title, \\author, \\markboth, etc.), return end_i."""
    first = strip_tex_comment(lines[start_idx].text).strip()
    m = re.match(r"^\\([A-Za-z]+)\*?(?![A-Za-z])", first)
    if not m or m.group(1) not in _FRONTMATTER_CMDS:
        return None
    cmd = m.group(1)
    req_args = _FRONTMATTER_CMDS[cmd]
    n = len(lines)
    buf_lines = [first]
    end_i = start_idx
    while end_i < n and (end_i - start_idx) < 80:
        joined = "\n".join(buf_lines)
        pos = m.end()
        while pos < len(joined) and joined[pos].isspace():
            pos += 1
        # Optional [...] argument
        if pos < len(joined) and joined[pos] == "[":
            br = _extract_balanced_bracket(joined, pos)
            if not br:
                end_i += 1
                if end_i < n:
                    buf_lines.append(strip_tex_comment(lines[end_i].text))
                continue
            pos = br[1]
            while pos < len(joined) and joined[pos].isspace():
                pos += 1
        ok = True
        for _a in range(req_args):
            while pos < len(joined) and joined[pos].isspace():
                pos += 1
            if pos >= len(joined):
                ok = False
                break
            if joined[pos] != "{":
                ok = True
                break
            cr = extract_balanced(joined, pos)
            if not cr:
                ok = False
                break
            pos = cr[1]
        if ok:
            return end_i
        end_i += 1
        if end_i < n:
            buf_lines.append(strip_tex_comment(lines[end_i].text))
    return min(end_i, n - 1)


def _try_consume_callout_box(
    lines: list[SourceLine],
    start_idx: int,
    counters: _CounterState,
    toc: list[dict[str, Any]],
) -> tuple[dict[str, Any], int] | None:
    """Promote standalone \\colorbox{bg}{\\parbox{...}{...}} / \\fcolorbox{b}{bg}{\\parbox{...}{...}} into a callout block."""
    first = strip_tex_comment(lines[start_idx].text).strip()
    m = re.match(r"^(?:\\noindent(?![A-Za-z])\s*)?\\(fcolorbox|colorbox)\b", first)
    if not m:
        return None
    cmd = m.group(1)
    n = len(lines)
    buf_lines = [first]
    end_i = start_idx
    parsed_args: list[str] | None = None
    rem_tail = ""
    while end_i < n and (end_i - start_idx) < 80:
        joined = "\n".join(buf_lines)
        pos = m.end()
        while pos < len(joined) and joined[pos].isspace():
            pos += 1
        while pos < len(joined) and joined[pos] == "[":
            br = _extract_balanced_bracket(joined, pos)
            if not br:
                break
            pos = br[1]
            while pos < len(joined) and joined[pos].isspace():
                pos += 1
        n_brace = 3 if cmd == "fcolorbox" else 2
        args: list[str] = []
        ok = True
        for _ in range(n_brace):
            while pos < len(joined) and joined[pos].isspace():
                pos += 1
            if pos >= len(joined) or joined[pos] != "{":
                ok = False
                break
            cr = extract_balanced(joined, pos)
            if not cr:
                ok = False
                break
            args.append(cr[0])
            pos = cr[1]
        if ok and len(args) == n_brace:
            parsed_args = args
            rem_tail = joined[pos:].strip()
            break
        end_i += 1
        if end_i < n:
            buf_lines.append(strip_tex_comment(lines[end_i].text))

    if not parsed_args or rem_tail:
        return None

    content = parsed_args[-1].strip()
    # Only promote standalone box wrappers containing \parbox or \begin{minipage} (not inline colored words!)
    if not (re.search(r"\\parbox\b", content) or "\\begin{minipage}" in content):
        return None

    accent_col = ""
    bg_col = ""
    if cmd == "fcolorbox":
        accent_col = _resolve_xcolor(parsed_args[0], counters.palette)
        bg_col = _resolve_xcolor(parsed_args[1], counters.palette)
    else:
        bg_col = _resolve_xcolor(parsed_args[0], counters.palette)

    # Unwrap \parbox[pos]{width}{inner} or \begin{minipage}[pos]{width}...\end{minipage}
    inner_body = content
    mp = re.match(r"^\s*\\parbox(?:\[[^\]]*\])*\s*\{", inner_body)
    if mp:
        w_r = extract_balanced(inner_body, mp.end() - 1)
        if w_r:
            p_after = w_r[1]
            while p_after < len(inner_body) and inner_body[p_after].isspace():
                p_after += 1
            if p_after < len(inner_body) and inner_body[p_after] == "{":
                b_r = extract_balanced(inner_body, p_after)
                if b_r:
                    inner_body = b_r[0]
    else:
        mm = re.match(r"^\s*\\begin\{minipage\}(?:\[[^\]]*\])?\s*\{", inner_body)
        if mm:
            w_r = extract_balanced(inner_body, mm.end() - 1)
            if w_r:
                rest_m = inner_body[w_r[1] :]
                inner_body = re.sub(r"\\end\{minipage\}\s*$", "", rest_m).strip()

    sl_start = lines[start_idx]
    inner_src = [SourceLine(sl_start.file, sl_start.line, ln) for ln in inner_body.splitlines()]
    sub_blocks = _parse_block_sequence(inner_src, counters, toc, allow_headings=False, _pre_split=True)
    if not sub_blocks:
        return None
    bid = counters.next_id()
    raw_tex = "\n".join(lines[k].text for k in range(start_idx, end_i + 1))
    blk: dict[str, Any] = {
        "id": bid,
        "kind": "callout",
        "env": cmd,
        "title": "",
        "accentColor": accent_col,
        "bgColor": bg_col,
        "children": sub_blocks,
        "file": sl_start.file,
        "lineStart": sl_start.line,
        "lineEnd": lines[end_i].line,
        "rawTex": raw_tex,
    }
    return blk, end_i


def _unwrap_boxed_figure_lines(lines: list[SourceLine], start_idx: int, end_idx: int) -> list[SourceLine]:
    """Extract inner SourceLines of a non-image boxed figure (e.g. \\fbox{\\begin{minipage}...\\end{minipage}})."""
    inner_lines = [lines[k] for k in range(start_idx + 1, end_idx)]
    # Remove outer \caption{...} and \label{...} and unwrap \fbox/\framebox and minipage
    joined = "\n".join(strip_tex_comment(sl.text) for sl in inner_lines)
    # Remove outer caption & labels
    cleaned = _replace_cmd_balanced(joined, "caption", lambda _x: "")
    cleaned = _LABEL_RE.sub("", cleaned)
    # Unwrap outer \fbox{...} or \framebox[...]{...}
    m_fb = re.search(r"\\(?:fbox|framebox)(?:\[[^\]]*\])*\s*\{", cleaned)
    if m_fb:
        fb_res = extract_balanced(cleaned, m_fb.end() - 1)
        if fb_res:
            cleaned = cleaned[: m_fb.start()] + fb_res[0] + cleaned[fb_res[1] :]
    # Unwrap \begin{minipage}[pos]{width} ... \end{minipage}
    m_mp = re.search(r"\\begin\{minipage\}(?:\[[^\]]*\])?\s*\{", cleaned)
    if m_mp:
        w_res = extract_balanced(cleaned, m_mp.end() - 1)
        if w_res:
            cleaned = cleaned[: m_mp.start()] + cleaned[w_res[1] :]
    cleaned = re.sub(r"\\end\{minipage\}", "", cleaned)
    base_file = lines[start_idx].file
    base_line = lines[start_idx].line + 1
    return [SourceLine(base_file, base_line + off, ln) for off, ln in enumerate(cleaned.splitlines())]


def _extract_code_block_meta(env: str, first_line_rest: str) -> tuple[str, str, list[str], str]:
    """Extract (lang, caption, labels, remaining_code_on_first_line) for verbatim/lstlisting/minted/etc."""
    lang = ""
    caption = ""
    labels: list[str] = []
    rest = first_line_rest

    if env == "lstlisting":
        s = rest.lstrip()
        if s.startswith("["):
            br = _extract_balanced_bracket(s, 0)
            if br:
                opts = br[0]
                rest = s[br[1] :]
                m_lang = re.search(r"language\s*=\s*(?:\{([^}]*)\}|([^,\]]+))", opts, re.I)
                if m_lang:
                    lang = (m_lang.group(1) or m_lang.group(2) or "").strip()
                m_cap = re.search(r"caption\s*=\s*(?:\{([^}]*)\}|([^,\]]+))", opts, re.I)
                if m_cap:
                    caption = (m_cap.group(1) or m_cap.group(2) or "").strip()
                m_lbl = re.search(r"label\s*=\s*(?:\{([^}]*)\}|([^,\]]+))", opts, re.I)
                if m_lbl:
                    lb = (m_lbl.group(1) or m_lbl.group(2) or "").strip()
                    if lb:
                        labels.append(lb)
    elif env == "minted":
        s = rest.lstrip()
        if s.startswith("["):
            br = _extract_balanced_bracket(s, 0)
            if br:
                s = s[br[1] :].lstrip()
        if s.startswith("{"):
            cr = extract_balanced(s, 0)
            if cr:
                lang = cr[0].strip()
                rest = s[cr[1] :]
    elif env == "tcblisting":
        s = rest.lstrip()
        if s.startswith("{"):
            cr = extract_balanced(s, 0)
            if cr:
                opts = cr[0]
                rest = s[cr[1] :]
                m_t = re.search(r"(?<![a-z])title\s*=\s*(?:\{([^}]*)\}|([^,\n}]+))", opts)
                if m_t:
                    caption = (m_t.group(1) or m_t.group(2) or "").strip()
                m_lang = re.search(r"language\s*=\s*(?:\{([^}]*)\}|([^,\n}]+))", opts, re.I)
                if m_lang:
                    lang = (m_lang.group(1) or m_lang.group(2) or "").strip()
    elif env in {"filecontents", "filecontents*"}:
        s = rest.lstrip()
        if s.startswith("["):
            br = _extract_balanced_bracket(s, 0)
            if br:
                s = s[br[1] :].lstrip()
        if s.startswith("{"):
            cr = extract_balanced(s, 0)
            if cr:
                caption = cr[0].strip()
                rest = s[cr[1] :]
    elif env in {"Verbatim", "Verbatim*", "BVerbatim", "LVerbatim", "SaveVerbatim"}:
        s = rest.lstrip()
        if s.startswith("["):
            br = _extract_balanced_bracket(s, 0)
            if br:
                s = s[br[1] :]
        if env == "SaveVerbatim" and s.lstrip().startswith("{"):
            s_l = s.lstrip()
            cr = extract_balanced(s_l, 0)
            if cr:
                s = s_l[cr[1] :]
        rest = s
    elif env == "pycode":
        lang = "python"
    elif env == "console":
        lang = "shell"
    return lang, caption, labels, rest


def _appendix_section_letter(n: int) -> str:
    if n <= 0:
        return "A"
    out = ""
    v = n
    while v > 0:
        v, rem = divmod(v - 1, 26)
        out = chr(ord("A") + rem) + out
    return out


_APPENDIX_LINE_RE = re.compile(r"^\{?\s*\\(appendices|appendix)(?![A-Za-z])(.*)$")
_MATTER_LINE_RE = re.compile(r"^\\(frontmatter|mainmatter|backmatter)(?![A-Za-z])\s*$")
_BODY_SETCOUNTER_RE = re.compile(
    r"^\\setcounter\{(part|chapter|section|subsection|subsubsection|equation|figure|table)\}\{(-?\d+)\}\s*$"
)
_ALHR_LINE_RE = re.compile(r"^\\lrhrule\[answer-lines\](?:\[([^\]]*)\])?\{([^}]*)\}\s*$")
_LHR_LINE_RE = re.compile(r"^\\lrhrule\{([^}]*)\}\s*$")
_NOINDENT_COLORBOX_RE = re.compile(r"^\\noindent\s*\\f?colorbox\b")
_LABEL_ONLY_LINE_RE = re.compile(r"^\s*\\label\{[^}]+\}\s*$")
_FRONTMATTER_HEAD_RE = re.compile(r"^\\([A-Za-z]+)\*?(?![A-Za-z])")
_PART_TITLE_SELF_RE = re.compile(r"(?:上册|下册|中册|第.{1,8}部分|\bPart\b)", re.I)
_HEADING_LEVEL_MAP = {
    "part": 0,
    "chapter": 1,
    "section": 2,
    "subsection": 3,
    "subsubsection": 4,
    "paragraph": 5,
    "subparagraph": 6,
}
_COMPOSITE_TAB_RE = re.compile(rf"\\begin\{{(?:tabular\*?|tabularx|tabulary|{_TIKZ_ENV_ALT})\}}")


def _strip_matched_group_close_brace(lines: list[SourceLine], start_idx: int) -> list[SourceLine]:
    """Strip the balanced closing '}' matching the leading '{' on lines[start_idx] (e.g. {\\appendix[...] ...})."""
    n = len(lines)
    depth = 0
    verb_env: str | None = None
    for k in range(start_idx, n):
        raw = lines[k].text
        if verb_env is not None:
            if f"\\end{{{verb_env}}}" in raw:
                verb_env = None
            continue
        code = strip_tex_comment(raw)
        if k > start_idx and "\\begin{" in code:
            mv = _BEGIN_ENV_PREFIX_RE.match(code.strip())
            if mv and mv.group(1) in _OPAQUE_ENVS:
                if f"\\end{{{mv.group(1)}}}" not in code:
                    verb_env = mv.group(1)
                continue
        p = 0
        ln = len(code)
        while p < ln:
            ch = code[p]
            if ch == "\\":
                p += 2
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    out = list(lines)
                    new_text = raw[:p] + raw[p + 1 :]
                    out[k] = SourceLine(lines[k].file, lines[k].line, new_text)
                    return out
            p += 1
    return lines


def _norm_theorem_title_key(s: str) -> str:
    return re.sub(r"[\s.:：。]+", "", s).lower()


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
        if not stripped:
            i += 1
            continue

        # Book matter state (\frontmatter, \mainmatter, \backmatter)
        if stripped.startswith("\\") and stripped.endswith("matter"):
            m_mat = _MATTER_LINE_RE.match(stripped)
            if m_mat:
                mkind = m_mat.group(1)
                if mkind == "frontmatter":
                    counters.matter = "front"
                elif mkind == "mainmatter":
                    counters.matter = "main"
                    counters.in_appendix = False
                    counters.chapter = 0
                    counters.section = 0
                    counters.subsection = 0
                    counters.subsubsection = 0
                    counters.equation = 0
                elif mkind == "backmatter":
                    counters.matter = "back"
                i += 1
                continue

        # Body \setcounter{part|chapter|section|subsection|subsubsection|equation|figure|table}{N}
        if stripped.startswith("\\setcounter{"):
            m_sc = _BODY_SETCOUNTER_RE.match(stripped)
            if m_sc:
                cname = m_sc.group(1)
                try:
                    cval = int(m_sc.group(2))
                except ValueError:
                    cval = None
                if cval is not None:
                    setattr(counters, cname, cval)
                i += 1
                continue

        # Appendix switching (\appendices, \appendix, or {\appendix[Title])
        if "\\appendix" in stripped or "\\appendices" in stripped:
            m_app = _APPENDIX_LINE_RE.match(stripped)
            if m_app:
                if stripped.startswith("{"):
                    lines = _strip_matched_group_close_brace(lines, i)
                    sl = lines[i]
                    cleaned = strip_tex_comment(sl.text)
                    stripped = cleaned.strip()
                    m_app = _APPENDIX_LINE_RE.match(stripped) or m_app
                counters.in_appendix = True
                counters.matter = "main"
                counters.chapter = 0
                counters.section = 0
                counters.subsection = 0
                counters.subsubsection = 0
                tail_app = m_app.group(2).strip()
                if tail_app.startswith("["):
                    br = _extract_balanced_bracket(tail_app, 0)
                    if br:
                        app_title = _clean_outside_math(br[0].strip(), counters.math_ctx)
                        rem_after = tail_app[br[1] :].strip()
                        if app_title and allow_headings:
                            bid = counters.next_id()
                            anchor_id = f"sec_{bid}"
                            app_num = "附录" if counters.is_cjk else "Appendix"
                            blocks.append(
                                {
                                    "id": bid,
                                    "kind": "heading",
                                    "level": 2,
                                    "number": app_num,
                                    "title": app_title,
                                    "anchorId": anchor_id,
                                    "file": sl.file,
                                    "lineStart": sl.line,
                                    "lineEnd": sl.line,
                                    "rawTex": sl.text,
                                }
                            )
                            toc.append({"id": anchor_id, "level": 2, "number": app_num, "title": app_title})
                        if rem_after and rem_after != "}":
                            lines = list(lines)
                            lines[i] = SourceLine(sl.file, sl.line, rem_after)
                            continue
                i += 1
                continue

        # Multi-line front-matter directives (\title, \author, \thanks, \date, \markboth, \IEEEpubid, etc.)
        if stripped.startswith("\\"):
            fm_end = _consume_frontmatter_directive(lines, i)
            if fm_end is not None:
                i = fm_end + 1
                continue

        if _is_skippable_line(stripped):
            i += 1
            continue

        # Multi-line {\ctexset{...}} or \graphicspath{...} config blocks
        if _SKIP_BRACE_BLOCK_RE.match(stripped):
            end_i = _find_brace_block_end(lines, i)
            i = end_i + 1
            continue

        # Standalone answer-lines or horizontal rule emitted by macro/loop expansion or _unwrap_scoped_env_lines
        if stripped.startswith("\\lrhrule"):
            m_alhr = _ALHR_LINE_RE.match(stripped)
            if m_alhr:
                col = (m_alhr.group(1) or "").strip()
                try:
                    cnt = max(1, min(30, int(m_alhr.group(2).strip())))
                except ValueError:
                    cnt = 4
                bid = counters.next_id()
                blocks.append(
                    {
                        "id": bid,
                        "kind": "hr",
                        "style": "answer-lines",
                        "count": cnt,
                        "color": col,
                        "file": sl.file,
                        "lineStart": sl.line,
                        "lineEnd": sl.line,
                        "rawTex": sl.text,
                    }
                )
                i += 1
                continue

            m_lhr = _LHR_LINE_RE.match(stripped)
            if m_lhr:
                bid = counters.next_id()
                blocks.append(
                    {
                        "id": bid,
                        "kind": "hr",
                        "color": m_lhr.group(1).strip(),
                        "file": sl.file,
                        "lineStart": sl.line,
                        "lineEnd": sl.line,
                        "rawTex": sl.text,
                    }
                )
                i += 1
                continue

        # Multi-line standalone \colorbox{bg}{\parbox{...}{...}} / \fcolorbox{b}{bg}{\parbox{...}{...}} callout boxes
        if stripped.startswith("\\colorbox") or stripped.startswith("\\fcolorbox") or (
            stripped.startswith("\\noindent") and _NOINDENT_COLORBOX_RE.match(stripped)
        ):
            cbox = _try_consume_callout_box(lines, i, counters, toc)
            if cbox is not None:
                c_blk, c_end = cbox
                blocks.append(c_blk)
                i = c_end + 1
                continue

        # Standalone \includegraphics / \includesvg (e.g. cover/declaration PDFs or centerlined figures)
        if ("\\includegraphics" in stripped or "\\includesvg" in stripped) and _is_standalone_graphics_line(stripped):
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

        # 1. Headings (\part, \chapter, \section, \subsection, \subsubsection, \paragraph, \subparagraph)
        if allow_headings and stripped.startswith("\\"):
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
                title = _clean_outside_math(res[0].strip() if res else stripped, counters.math_ctx)
                labels = [lb.strip() for lb in _LABEL_RE.findall(buf) if lb.strip()]
                while end_i + 1 < n and _LABEL_ONLY_LINE_RE.match(strip_tex_comment(lines[end_i + 1].text)):
                    end_i += 1
                    labels.extend(lb.strip() for lb in _LABEL_RE.findall(lines[end_i].text) if lb.strip())

                level = _HEADING_LEVEL_MAP[cmd]
                num_str = ""
                bare_num = ""
                if not starred and cmd not in {"paragraph", "subparagraph"}:
                    if cmd == "part":
                        counters.part += 1
                        roman = _to_roman(counters.part)
                        bare_num = roman
                        if _PART_TITLE_SELF_RE.search(title):
                            num_str = ""
                        else:
                            num_str = f"第 {roman} 部分" if counters.is_cjk else f"Part {roman}"
                    elif counters.matter == "main":
                        if cmd == "chapter":
                            counters.chapter += 1
                            counters.section = counters.subsection = counters.subsubsection = 0
                            counters.reset_for_heading("chapter")
                            if counters.in_appendix:
                                bare_num = _appendix_section_letter(counters.chapter)
                                num_str = f"附录 {bare_num}" if counters.is_cjk else f"Appendix {bare_num}"
                            else:
                                bare_num = str(counters.chapter)
                                num_str = f"第 {counters.chapter} 章" if counters.is_cjk else f"Chapter {counters.chapter}"
                        elif cmd == "section":
                            counters.section += 1
                            counters.subsection = counters.subsubsection = 0
                            counters.reset_for_heading("section")
                            if counters.in_appendix and not counters.chapter:
                                bare_num = _appendix_section_letter(counters.section)
                                num_str = bare_num
                            else:
                                ch_prefix = _appendix_section_letter(counters.chapter) if counters.in_appendix else str(counters.chapter)
                                bare_num = f"{ch_prefix}.{counters.section}" if counters.chapter else f"{counters.section}"
                                num_str = bare_num
                        elif cmd == "subsection":
                            counters.subsection += 1
                            counters.subsubsection = 0
                            counters.reset_for_heading("subsection")
                            if counters.in_appendix and not counters.chapter:
                                sec_lbl = _appendix_section_letter(counters.section)
                                bare_num = f"{sec_lbl}.{counters.subsection}"
                            else:
                                ch_prefix = _appendix_section_letter(counters.chapter) if counters.in_appendix else str(counters.chapter)
                                bare_num = (
                                    f"{ch_prefix}.{counters.section}.{counters.subsection}"
                                    if counters.chapter
                                    else f"{counters.section}.{counters.subsection}"
                                )
                            num_str = bare_num
                        elif cmd == "subsubsection":
                            counters.subsubsection += 1
                            if counters.in_appendix and not counters.chapter:
                                sec_lbl = _appendix_section_letter(counters.section)
                                bare_num = f"{sec_lbl}.{counters.subsection}.{counters.subsubsection}"
                            else:
                                ch_prefix = _appendix_section_letter(counters.chapter) if counters.in_appendix else str(counters.chapter)
                                bare_num = (
                                    f"{ch_prefix}.{counters.section}.{counters.subsection}.{counters.subsubsection}"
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

        # 2. Display math \[ ... \] or $$ ... $$ (also promote \[ \begin{tikzpicture|tikzcd|...}...\end{...} \] to tikz!)
        if stripped.startswith("\\[") or stripped.startswith("$$"):
            delim_open = "\\[" if stripped.startswith("\\[") else "$$"
            delim_close = "\\]" if delim_open == "\\[" else "$$"
            end_i = i
            collected = [cleaned]
            raw_collected = [sl.text]
            if delim_close not in stripped[2:]:
                while end_i + 1 < n:
                    end_i += 1
                    raw_collected.append(lines[end_i].text)
                    nxt = strip_tex_comment(lines[end_i].text)
                    collected.append(nxt)
                    if delim_close in nxt:
                        break
            joined = "\n".join(collected)
            start_pos = joined.find(delim_open) + 2
            end_pos = joined.rfind(delim_close)
            inner = joined[start_pos:end_pos] if end_pos > start_pos else joined[start_pos:]
            raw_tex = "\n".join(raw_collected)

            # Route \[ \begin{tikzpicture|tikzcd|forest|...}...\end{...}[punct] \] to tikz block instead of KaTeX!
            m_tk = _DISPLAY_TIKZ_FULL_RE.fullmatch(inner) if "\\begin{" in inner else None
            if m_tk:
                raw_joined = "\n".join(raw_collected)
                m_tk_raw = _TIKZ_ENV_BLOCK_RE.search(raw_joined)
                tk_code = m_tk_raw.group(0) if m_tk_raw else m_tk.group(1)
                thash = compute_tikz_hash(counters.tikz_preamble, tk_code)
                counters.tikz_sources[thash] = tk_code
                bid = counters.next_id()
                blocks.append(
                    {
                        "id": bid,
                        "kind": "tikz",
                        "env": m_tk.group(2),
                        "tikzHash": thash,
                        "file": sl.file,
                        "lineStart": sl.line,
                        "lineEnd": lines[end_i].line,
                        "rawTex": raw_tex[:4000] + ("\n... (truncated)" if len(raw_tex) > 4000 else ""),
                    }
                )
                i = end_i + 1
                continue

            bid = counters.next_id()
            cleaned_math, disp_num, labels, _ = _process_math_env(delim_open, [inner], counters, bid)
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
        me = _BEGIN_ENV_RE.match(stripped) if stripped.startswith("\\begin{") else None
        if me:
            env = me.group(1)
            rest_first = me.group(2).strip()
            end_i = _find_matching_end(lines, i, env)
            raw_tex = "\n".join(lines[k].text for k in range(i, end_i + 1))
            if len(raw_tex) > 4000:
                raw_tex = raw_tex[:4000] + "\n... (truncated)"

            if env in _DROP_ENVS:
                i = end_i + 1
                continue

            if env in _VERBATIM_ENVS:
                # Emit structured code block instead of silently dropping verbatim/lstlisting/minted/etc.!
                first_raw = lines[i].text
                m_beg_raw = re.search(rf"\\begin\{{{re.escape(env)}\}}", first_raw)
                first_rest = first_raw[m_beg_raw.end() :] if m_beg_raw else ""
                lang, cap_raw, code_labels, first_code = _extract_code_block_meta(env, first_rest)
                code_lines: list[str] = []
                end_tok = f"\\end{{{env}}}"
                if end_i == i:
                    ep = first_code.rfind(end_tok)
                    only_code = first_code[:ep] if ep != -1 else first_code
                    if only_code.strip():
                        code_lines.append(only_code)
                else:
                    if first_code.strip():
                        code_lines.append(first_code)
                    for k in range(i + 1, end_i):
                        code_lines.append(lines[k].text)
                    last_raw = lines[end_i].text
                    ep = last_raw.rfind(end_tok)
                    last_before = last_raw[:ep] if ep != -1 else ""
                    if last_before.strip():
                        code_lines.append(last_before)
                code_text = "\n".join(code_lines).strip("\n")
                if not lang and re.search(r"\\(?:begin|end|section|label|ref|frac)\b", code_text):
                    lang = "latex"
                bid = counters.next_id()
                cap_clean = _clean_outside_math(cap_raw, counters.math_ctx) if cap_raw else ""
                for lb in code_labels:
                    counters.register_label(lb, "", "listing", bid, name=cap_clean)
                blocks.append(
                    {
                        "id": bid,
                        "kind": "code",
                        "lang": lang,
                        "caption": cap_clean,
                        "code": code_text,
                        "file": sl.file,
                        "lineStart": sl.line,
                        "lineEnd": lines[end_i].line,
                        "rawTex": raw_tex,
                    }
                )
                i = end_i + 1
                continue

            if env == "thebibliography":
                inner_bib = "\n".join(strip_tex_comment(lines[k].text) for k in range(i + 1, end_i))
                bib_dict, entries = _parse_inline_thebibliography(inner_bib, counters.math_ctx)
                counters.inline_bib.update(bib_dict)
                if entries:
                    counters.has_inline_bib_block = True
                    bid = counters.next_id()
                    anchor_id = f"sec_{bid}"
                    bib_title = "参考文献" if counters.is_cjk else "References"
                    blocks.append(
                        {
                            "id": bid,
                            "kind": "bibliography",
                            "title": bib_title,
                            "anchorId": anchor_id,
                            "entries": entries,
                            "file": sl.file,
                            "lineStart": sl.line,
                            "lineEnd": lines[end_i].line,
                            "rawTex": raw_tex,
                        }
                    )
                    toc.append({"id": anchor_id, "level": 1, "number": "", "title": bib_title})
                i = end_i + 1
                continue

            if env == "subequations":
                prev_parent, prev_letter = counters.subeq_parent, counters.subeq_letter
                counters.equation += 1
                counters.subeq_parent = counters.equation
                counters.subeq_letter = 0
                sub_lines = _extract_env_inner_lines(lines, i, end_i, env, rest_first)
                parent_labels, sub_lines = _extract_direct_labels(sub_lines)
                sub_blocks = _parse_block_sequence(sub_lines, counters, toc, allow_headings=False, _pre_split=False)
                first_target = sub_blocks[0]["id"] if sub_blocks else ""
                for lb in parent_labels:
                    counters.register_label(lb, counters.format_counter("equation", counters.subeq_parent), "equation", first_target)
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
                inner_joined_m = "\n".join(inner_texts)
                m_tk_eq = _DISPLAY_TIKZ_FULL_RE.fullmatch(_LABEL_RE.sub("", inner_joined_m)) if "\\begin{" in inner_joined_m else None
                if m_tk_eq:
                    m_tk_raw = _TIKZ_ENV_BLOCK_RE.search(raw_tex)
                    tk_code = m_tk_raw.group(0) if m_tk_raw else m_tk_eq.group(1)
                    thash = compute_tikz_hash(counters.tikz_preamble, tk_code)
                    counters.tikz_sources[thash] = tk_code
                    bid = counters.next_id()
                    for lb in _LABEL_RE.findall(inner_joined_m):
                        counters.register_label(lb, "", "equation", bid)
                    blocks.append(
                        {
                            "id": bid,
                            "kind": "tikz",
                            "env": m_tk_eq.group(2),
                            "tikzHash": thash,
                            "file": sl.file,
                            "lineStart": sl.line,
                            "lineEnd": lines[end_i].line,
                            "rawTex": raw_tex,
                        }
                    )
                    i = end_i + 1
                    continue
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
                opt_title = ""
                body_start_k = i + 1
                if rest_first.startswith("["):
                    opt_buf = rest_first
                    b_opt = _extract_balanced_bracket(opt_buf, 0)
                    while b_opt is None and body_start_k <= end_i:
                        opt_buf += " " + strip_tex_comment(lines[body_start_k].text).strip()
                        body_start_k += 1
                        b_opt = _extract_balanced_bracket(opt_buf, 0)
                    if b_opt:
                        opt_title = _clean_outside_math(b_opt[0].strip(), counters.math_ctx)
                        rest_first = opt_buf[b_opt[1] :].strip()
                inner_lines = _extract_env_inner_lines(lines, i, end_i, env, rest_first, body_start_k=body_start_k)

                direct_labels, body_inner = _extract_direct_labels(inner_lines)
                label_name = str(spec["title"])
                bid = counters.next_id()
                opt_replaces = bool(spec.get("optReplacesTitle")) or env == "proof"
                title_tpl = str(spec.get("titleTemplate") or "")

                norm_label = _norm_theorem_title_key(label_name)
                norm_opt = _norm_theorem_title_key(opt_title) if opt_title else ""

                if spec["numbered"]:
                    ctr_key = str(spec["counter"])
                    counters.theorem[ctr_key] = counters.theorem.get(ctr_key, 0) + 1
                    aux_num = counters.aux_num_for(direct_labels)
                    thm_num = aux_num or counters.format_theorem_number(ctr_key, counters.theorem[ctr_key])
                    num_str = f"{label_name} {thm_num}"
                    for lb in direct_labels:
                        counters.register_label(lb, thm_num, env, bid, name=opt_title or num_str)
                    if opt_title and norm_opt not in {norm_label, _norm_theorem_title_key(num_str)}:
                        num_str = f"{num_str}（{opt_title}）" if counters.is_cjk else f"{num_str} ({opt_title})"
                else:
                    if opt_title:
                        if title_tpl and "#1" in title_tpl:
                            num_str = title_tpl.replace("#1", opt_title)
                        elif opt_replaces:
                            num_str = opt_title
                        elif norm_opt == norm_label:
                            num_str = label_name
                        else:
                            num_str = f"{label_name}（{opt_title}）" if counters.is_cjk else f"{label_name} ({opt_title})"
                    else:
                        num_str = label_name
                    for lb in direct_labels:
                        counters.register_label(lb, "", env, bid, name=opt_title or num_str)

                sub_blocks = _parse_block_sequence(body_inner, counters, toc, allow_headings=False, _pre_split=False)
                thm_blk: dict[str, Any] = {
                    "id": bid,
                    "kind": "theorem",
                    "env": env,
                    "style": str(spec.get("style") or "plain"),
                    "title": num_str,
                    "children": sub_blocks,
                    "file": sl.file,
                    "lineStart": sl.line,
                    "lineEnd": lines[end_i].line,
                    "rawTex": raw_tex,
                }
                if spec.get("hasQed") or env == "proof":
                    thm_blk["hasQed"] = True
                blocks.append(thm_blk)
                i = end_i + 1
                continue

            if env in _TIKZ_ENVS:
                tikz_code = "\n".join(lines[k].text for k in range(i, end_i + 1))
                thash = compute_tikz_hash(counters.tikz_preamble, tikz_code)
                counters.tikz_sources[thash] = tikz_code
                bid = counters.next_id()
                blocks.append(
                    {
                        "id": bid,
                        "kind": "tikz",
                        "env": env,
                        "tikzHash": thash,
                        "file": sl.file,
                        "lineStart": sl.line,
                        "lineEnd": lines[end_i].line,
                        "rawTex": raw_tex,
                    }
                )
                i = end_i + 1
                continue

            if env == "tcolorbox" or env in counters.tcolorbox_envs:
                spec = counters.tcolorbox_envs.get(env) or {}
                box_title = ""
                accent_col = str(spec.get("accentColor") or "")
                bg_col = str(spec.get("bgColor") or "")
                body_start_k = i + 1
                if rest_first.startswith("["):
                    opt_buf = rest_first
                    b_opt = _extract_balanced_bracket(opt_buf, 0)
                    while b_opt is None and body_start_k <= end_i:
                        opt_buf += " " + strip_tex_comment(lines[body_start_k].text).strip()
                        body_start_k += 1
                        b_opt = _extract_balanced_bracket(opt_buf, 0)
                    if b_opt:
                        raw_opt = b_opt[0].strip()
                        rest_first = opt_buf[b_opt[1] :].strip()
                        if env == "tcolorbox" or "=" in raw_opt:
                            mt = re.search(r"(?<![a-z])title\s*=\s*(?:\{([^}]*)\}|([^,\]]+))", raw_opt)
                            if mt:
                                box_title = _clean_outside_math((mt.group(1) or mt.group(2) or "").strip(), counters.math_ctx)
                            mf = re.search(r"colframe\s*=\s*([^,\]]+)", raw_opt)
                            if mf:
                                accent_col = _resolve_xcolor(mf.group(1), counters.palette) or accent_col
                            mb = re.search(r"colback\s*=\s*([^,\]]+)", raw_opt)
                            if mb:
                                bg_col = _resolve_xcolor(mb.group(1), counters.palette) or bg_col
                            if not box_title and not mt and not mf and not mb:
                                box_title = _clean_outside_math(raw_opt, counters.math_ctx)
                        else:
                            box_title = _clean_outside_math(raw_opt, counters.math_ctx)
                elif rest_first.startswith("{") and int(spec.get("nargs") or 0) >= 1 and "#1" in str(spec.get("titleTemplate") or ""):
                    c_opt = extract_balanced(rest_first, 0)
                    if c_opt:
                        box_title = _clean_outside_math(c_opt[0].strip(), counters.math_ctx)
                        rest_first = rest_first[c_opt[1] :].strip()
                if not box_title and spec.get("defaultTitle"):
                    box_title = _clean_outside_math(str(spec["defaultTitle"]), counters.math_ctx)
                if not box_title:
                    tpl = str(spec.get("titleTemplate") or "")
                    if tpl and "#1" not in tpl:
                        box_title = _clean_outside_math(tpl, counters.math_ctx)

                inner_lines = _extract_env_inner_lines(lines, i, end_i, env, rest_first, body_start_k=body_start_k)
                bid = counters.next_id()
                sub_blocks = _parse_block_sequence(inner_lines, counters, toc, allow_headings=False, _pre_split=False)
                blocks.append(
                    {
                        "id": bid,
                        "kind": "callout",
                        "env": env,
                        "title": box_title,
                        "accentColor": accent_col,
                        "bgColor": bg_col,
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
                caption = _extract_main_figure_caption(joined, counters.math_ctx)
                labels = [lb.strip() for lb in _LABEL_RE.findall(joined) if lb.strip()]
                images = _extract_includegraphics(joined)
                subfigures = _parse_subfigures(joined, counters)
                tikz_hash = ""
                if not images and not subfigures:
                    tk_matches = list(_TIKZ_ENV_BLOCK_RE.finditer(joined))
                    if len(tk_matches) == 1:
                        tk_code = tk_matches[0].group(0)
                        tikz_hash = compute_tikz_hash(counters.tikz_preamble, tk_code)
                        counters.tikz_sources[tikz_hash] = tk_code
                    elif len(tk_matches) >= 2:
                        wf = round(1.0 / len(tk_matches), 2)
                        for tm in tk_matches:
                            tk_code = tm.group(0)
                            th = compute_tikz_hash(counters.tikz_preamble, tk_code)
                            counters.tikz_sources[th] = tk_code
                            subfigures.append({"images": [], "tikzHash": th, "caption": "", "widthFrac": wf})
                elif len(subfigures) == 1 and not images and subfigures[0].get("tikzHash") and not subfigures[0].get("caption"):
                    tikz_hash = str(subfigures[0]["tikzHash"])
                    subfigures = []

                fig_children: list[dict[str, Any]] = []
                if not images and not subfigures and not tikz_hash:
                    boxed_inner = _unwrap_boxed_figure_lines(lines, i, end_i)
                    fig_children = _parse_block_sequence(boxed_inner, counters, toc, allow_headings=False, _pre_split=True)

                is_text_placeholder = (
                    not images
                    and not subfigures
                    and not tikz_hash
                    and bool(fig_children)
                    and not caption
                )
                bid = counters.next_id()
                if is_text_placeholder and not labels:
                    num_str = ""
                else:
                    counters.figure += 1
                    counters.total_figures += 1
                    fig_num = counters.aux_num_for(labels) or counters.format_counter("figure", counters.figure)
                    num_str = f"图 {fig_num}" if counters.is_cjk else f"Figure {fig_num}"
                    for lb in labels:
                        counters.register_label(lb, fig_num, "figure", bid, name=caption)
                fig_blk: dict[str, Any] = {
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
                if subfigures:
                    fig_blk["subfigures"] = subfigures
                if tikz_hash:
                    fig_blk["tikzHash"] = tikz_hash
                if fig_children:
                    fig_blk["children"] = fig_children
                blocks.append(fig_blk)
                i = end_i + 1
                continue

            if env in _TABLE_ENVS:
                joined = "\n".join(strip_tex_comment(lines[k].text) for k in range(i, end_i + 1))
                caption = _clean_outside_math(_extract_cmd_arg(joined, "caption") or "", counters.math_ctx)
                labels = [lb.strip() for lb in _LABEL_RE.findall(joined) if lb.strip()]
                rows, alignments, notes = _parse_tabular(joined, counters.math_ctx)
                counters.table += 1
                counters.total_tables += 1
                tab_num = counters.aux_num_for(labels) or counters.format_counter("table", counters.table)
                num_str = f"表 {tab_num}" if counters.is_cjk else f"Table {tab_num}"
                bid = counters.next_id()
                for lb in labels:
                    counters.register_label(lb, tab_num, "table", bid, name=caption)
                tbl_blk: dict[str, Any] = {
                    "id": bid,
                    "kind": "table",
                    "number": num_str,
                    "caption": caption,
                    "rows": rows,
                    "alignments": alignments,
                    "labels": labels,
                    "file": sl.file,
                    "lineStart": sl.line,
                    "lineEnd": lines[end_i].line,
                    "rawTex": raw_tex,
                }
                if notes:
                    tbl_blk["notes"] = notes
                blocks.append(tbl_blk)
                i = end_i + 1
                continue

            if env in _STANDALONE_TABLE_ENVS:
                joined = "\n".join(strip_tex_comment(lines[k].text) for k in range(i, end_i + 1))
                _, tab_body, _ = _extract_tabular_body_and_alignments(joined)
                # Detect composite layout tabular containing nested tabular or TikZ/diagram environments
                if _COMPOSITE_TAB_RE.search(tab_body):
                    for raw_r in _split_tabular_rows(tab_body):
                        for raw_c in _split_row_cells(raw_r):
                            c_str = raw_c.strip()
                            if not c_str:
                                continue
                            cell_lines = [SourceLine(sl.file, sl.line, ln) for ln in c_str.splitlines()]
                            blocks.extend(_parse_block_sequence(cell_lines, counters, toc, allow_headings=False, _pre_split=True))
                    i = end_i + 1
                    continue

                rows, alignments, notes = _parse_tabular(joined, counters.math_ctx)
                bid = counters.next_id()
                tbl_blk = {
                    "id": bid,
                    "kind": "table",
                    "number": "",
                    "caption": "",
                    "rows": rows,
                    "alignments": alignments,
                    "standalone": True,
                    "labels": [],
                    "file": sl.file,
                    "lineStart": sl.line,
                    "lineEnd": lines[end_i].line,
                    "rawTex": raw_tex,
                }
                if notes:
                    tbl_blk["notes"] = notes
                blocks.append(tbl_blk)
                i = end_i + 1
                continue

            if env in {"algorithm", "algorithm*"}:
                joined = "\n".join(strip_tex_comment(lines[k].text) for k in range(i, end_i + 1))
                caption = _clean_outside_math(_extract_cmd_arg(joined, "caption") or "", counters.math_ctx)
                labels = [lb.strip() for lb in _LABEL_RE.findall(joined) if lb.strip()]
                algo_lines = _parse_algorithm_lines(joined, counters.math_ctx)
                counters.algorithm += 1
                counters.total_algorithms += 1
                alg_num = counters.aux_num_for(labels) or counters.format_counter("algorithm", counters.algorithm)
                num_str = f"算法 {alg_num}" if counters.is_cjk else f"Algorithm {alg_num}"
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
                rf_list = _strip_list_env_mandatory_args(env, rest_first)
                inner_lines = _extract_env_inner_lines(lines, i, end_i, env, rf_list)
                list_blks = _parse_list_blocks(
                    inner_lines,
                    counters,
                    toc,
                    env=env,
                    list_file=sl.file,
                    line_start=sl.line,
                    line_end=lines[end_i].line,
                    raw_tex=raw_tex,
                    depth=0,
                )
                blocks.extend(list_blks)
                i = end_i + 1
                continue

            if env == "abstract":
                inner_lines = _extract_env_inner_lines(lines, i, end_i, env, rest_first)
                sub_blocks = _parse_block_sequence(inner_lines, counters, toc, allow_headings=False, _pre_split=False)
                bid = counters.next_id()
                blocks.append(
                    {
                        "id": bid,
                        "kind": "abstract",
                        "title": "摘要" if counters.is_cjk else "Abstract",
                        "children": sub_blocks,
                        "file": sl.file,
                        "lineStart": sl.line,
                        "lineEnd": lines[end_i].line,
                        "rawTex": raw_tex,
                    }
                )
                i = end_i + 1
                continue

            if env in _QUOTE_ENVS:
                inner_lines = _extract_env_inner_lines(lines, i, end_i, env, rest_first)
                sub_blocks = _parse_block_sequence(inner_lines, counters, toc, allow_headings=False, _pre_split=False)
                if sub_blocks:
                    bid = counters.next_id()
                    blocks.append(
                        {
                            "id": bid,
                            "kind": "quote",
                            "children": sub_blocks,
                            "file": sl.file,
                            "lineStart": sl.line,
                            "lineEnd": lines[end_i].line,
                            "rawTex": raw_tex,
                        }
                    )
                i = end_i + 1
                continue

            if env in _UNWRAP_LAYOUT_ENVS:
                rf_lay = _strip_layout_env_args(env, rest_first)
                inner_lines = _extract_env_inner_lines(lines, i, end_i, env, rf_lay)
                sub_blocks = _parse_block_sequence(inner_lines, counters, toc, allow_headings=allow_headings, _pre_split=False)
                blocks.extend(sub_blocks)
                i = end_i + 1
                continue

            # Fallback unknown wrapper environment
            inner_lines = _extract_env_inner_lines(lines, i, end_i, env, rest_first)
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
                if cur_strip[0] in {"\\", "{", "$"}:
                    if _is_skippable_line(cur_strip):
                        break
                    if _SKIP_BRACE_BLOCK_RE.match(cur_strip):
                        break
                    if cur_strip.startswith("\\lrhrule"):
                        break
                    if cur_strip.startswith("\\setcounter{") and _BODY_SETCOUNTER_RE.match(cur_strip):
                        break
                    if cur_strip.endswith("matter") and _MATTER_LINE_RE.match(cur_strip):
                        break
                    if ("\\appendix" in cur_strip or "\\appendices" in cur_strip) and _APPENDIX_LINE_RE.match(cur_strip):
                        break
                    m_fm_cur = _FRONTMATTER_HEAD_RE.match(cur_strip)
                    if m_fm_cur and m_fm_cur.group(1) in _FRONTMATTER_CMDS:
                        break
                    if (
                        cur_strip.startswith("\\colorbox")
                        or cur_strip.startswith("\\fcolorbox")
                        or (cur_strip.startswith("\\noindent") and _NOINDENT_COLORBOX_RE.match(cur_strip))
                    ):
                        break
                    if ("\\includegraphics" in cur_strip or "\\includesvg" in cur_strip) and _is_standalone_graphics_line(cur_strip):
                        break
                    if allow_headings and _HEADING_RE.match(cur_clean):
                        break
                    if cur_strip.startswith("\\begin{") and _BEGIN_ENV_RE.match(cur_strip):
                        break
                    if cur_strip.startswith("\\[") or cur_strip.startswith("$$"):
                        break
            para_lines.append(SourceLine(cur_sl.file, cur_sl.line, cur_clean))
            end_i += 1

        if para_lines:
            text_joined = " ".join(p.text.strip() for p in para_lines).strip()
            if "\\label{" in text_joined:
                labels = [lb.strip() for lb in _LABEL_RE.findall(text_joined) if lb.strip()]
                text_joined = _LABEL_RE.sub("", text_joined).strip()
            else:
                labels = []
            text_joined = _clean_outside_math(text_joined, counters.math_ctx)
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


def _validate_tex_dep_stats(dep_stats: tuple[tuple[str, bool, int, int], ...]) -> bool:
    for raw_path, was_exists, old_mtime_ns, old_size in dep_stats:
        try:
            st = os.stat(raw_path)
            is_reg = stat.S_ISREG(st.st_mode)
        except OSError:
            if was_exists:
                return False
            continue
        if not is_reg:
            if was_exists:
                return False
            continue
        if not was_exists or st.st_mtime_ns != old_mtime_ns or st.st_size != old_size:
            return False
    return True


def collect_paper_tex_files(main_path: str | Path) -> list[str]:
    """Resolve main_path and traverse \\input/\\include directives to collect unique relative POSIX .tex paths."""
    resolved_main = resolve_main_tex(main_path)
    cache_key = os.path.normcase(str(resolved_main))
    with _TEX_FILES_LOCK:
        cached = _TEX_FILES_CACHE.get(cache_key)
    if cached is not None and _validate_tex_dep_stats(cached[0]):
        return list(cached[1])

    paper_dir = resolved_main.parent.resolve()
    collected: set[str] = {resolved_main.name}
    seen_paths: set[Path] = set()
    dep_stats_map: dict[str, tuple[str, bool, int, int]] = {}

    def _record_stat(p: Path, exists: bool, st_obj: os.stat_result | None = None) -> None:
        key = os.path.normcase(str(p))
        if exists and st_obj is not None:
            dep_stats_map[key] = (str(p), True, st_obj.st_mtime_ns, st_obj.st_size)
        elif key not in dep_stats_map:
            dep_stats_map[key] = (str(p), False, 0, 0)

    def _walk(tex_path: Path, depth: int) -> None:
        if depth > 8:
            return
        cur = tex_path.resolve()
        if cur in seen_paths:
            return
        try:
            st = os.stat(cur)
            if not stat.S_ISREG(st.st_mode):
                _record_stat(cur, False)
                return
        except OSError:
            _record_stat(cur, False)
            return
        seen_paths.add(cur)
        _record_stat(cur, True, st)
        try:
            rel_file = cur.relative_to(paper_dir).as_posix()
        except ValueError:
            rel_file = cur.name
        collected.add(rel_file)
        try:
            raw_text = cur.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        if "\\input{" not in raw_text and "\\include{" not in raw_text:
            return
        for m_in in _INPUT_MULTILINE_RE.finditer(raw_text):
            inc = m_in.group(1).strip()
            inc_path = paper_dir / inc
            if not inc_path.suffix:
                inc_path = inc_path.with_suffix(".tex")
            if inc_path.is_file():
                _walk(inc_path, depth + 1)
                continue
            _record_stat(inc_path.resolve(), False)
            alt = cur.parent / inc
            if not alt.suffix:
                alt = alt.with_suffix(".tex")
            if alt.is_file():
                _walk(alt, depth + 1)
            else:
                _record_stat(alt.resolve(), False)

    _walk(resolved_main, 0)
    result = sorted(collected)
    dep_stats = tuple(dep_stats_map[k] for k in sorted(dep_stats_map))
    with _TEX_FILES_LOCK:
        if len(_TEX_FILES_CACHE) >= _MAX_TEX_FILES_CACHE and cache_key not in _TEX_FILES_CACHE:
            _TEX_FILES_CACHE.pop(next(iter(_TEX_FILES_CACHE)))
        _TEX_FILES_CACHE[cache_key] = (dep_stats, result)
    return list(result)


def parse_blocks_with_overrides(main_path: Path, overrides: dict[str, str]) -> list[dict[str, Any]]:
    """Parse LaTeX body blocks using overrides mapping relative POSIX file paths to raw text."""
    resolved_main = main_path.resolve()
    paper_dir = resolved_main.parent.resolve()
    all_lines = _expand_all_lines(paper_dir, resolved_main, overrides=overrides)
    eval_lines, if_flags = _evaluate_conditionals_in_lines(all_lines, skip_macro_def_bodies=True)
    preamble_lines, body_lines = _split_preamble_and_body(eval_lines)
    body_decl_text, body_lines = _extract_body_macro_declarations(body_lines)
    preamble = "\n".join(sl.text for sl in preamble_lines)
    body_head = "\n".join(sl.text for sl in body_lines[:80])
    is_cjk = bool(re.search(r"[\u4e00-\u9fff]", preamble[:3000] + body_head[:3000]))
    palette = extract_color_palette(preamble)
    reg = extract_macro_registry(preamble, palette=palette, body_decl_text=body_decl_text)
    tcolorbox_envs = extract_tcolorbox_envs(preamble, palette)
    theorem_envs = extract_theorem_envs(preamble, is_cjk=is_cjk, tcolorbox_envs=tcolorbox_envs)
    numbering_config = extract_numbering_config(preamble)
    setlist_styles = extract_setlist_styles(preamble)
    tikz_preamble = extract_tikz_preamble_subset(preamble)
    body_lines = _expand_body_macros_in_lines(body_lines, reg["body_macros"], if_flags=if_flags, palette=palette)
    body_lines = _unwrap_scoped_env_lines(body_lines, palette)
    counters = _CounterState(
        theorem_envs=theorem_envs,
        tcolorbox_envs=tcolorbox_envs,
        palette=palette,
        paired_delims=reg["paired_delims"],
        opt_math_macros=reg["opt_math_macros"],
        symbol_math_macros=reg["symbol_math_macros"],
        numbering_config=numbering_config,
        setlist_styles=setlist_styles,
        tikz_preamble=tikz_preamble,
        is_cjk=is_cjk,
    )
    toc: list[dict[str, Any]] = []
    return _parse_block_sequence(body_lines, counters, toc, allow_headings=True)


def parse_latex_paper(target: str | Path) -> dict[str, Any]:
    main_path = resolve_main_tex(target)
    paper_dir = main_path.parent.resolve()

    # Unified Stage 0: flatten \input/\include -> evaluate \newif conditionals -> split preamble/body
    all_lines = _expand_all_lines(paper_dir, main_path)
    eval_lines, if_flags = _evaluate_conditionals_in_lines(all_lines, skip_macro_def_bodies=True)
    preamble_lines, body_lines = _split_preamble_and_body(eval_lines)
    body_decl_text, body_lines = _extract_body_macro_declarations(body_lines)
    preamble = "\n".join(sl.text for sl in preamble_lines)

    palette = extract_color_palette(preamble)
    reg = extract_macro_registry(preamble, palette=palette, body_decl_text=body_decl_text)
    macros = reg["katex_macros"]
    paired_delims = reg["paired_delims"]
    opt_math_macros = reg["opt_math_macros"]
    symbol_math_macros = reg["symbol_math_macros"]
    tcolorbox_envs = extract_tcolorbox_envs(preamble, palette)
    numbering_config = extract_numbering_config(preamble)
    setlist_styles = extract_setlist_styles(preamble)
    tikz_preamble = extract_tikz_preamble_subset(preamble)
    block_tex_preamble = extract_tikz_preamble_subset(preamble, include_theorems=True)
    math_ctx = MathContext(
        paired_delims=paired_delims,
        opt_math_macros=opt_math_macros,
        palette=palette,
        symbol_math_macros=symbol_math_macros,
    )

    raw_body_joined = "\n".join(sl.text for sl in body_lines)
    title_raw = _extract_cmd_arg(preamble + "\n" + raw_body_joined[:8000], "title") or main_path.stem
    title = _clean_outside_math(re.sub(r"\\\\(?:\[[^\]]*\])?", " ", title_raw.strip()), math_ctx)
    title = re.sub(r"\s+", " ", title).strip() or main_path.stem

    is_cjk = bool(re.search(r"[\u4e00-\u9fff]", title + raw_body_joined[:3000]))
    theorem_envs = extract_theorem_envs(preamble, is_cjk=is_cjk, tcolorbox_envs=tcolorbox_envs)
    meta_fields = extract_paper_metadata(preamble, raw_body_joined, math_ctx=math_ctx)
    bib_map, bib_paths = _parse_bib_files_with_paths(paper_dir, preamble, raw_body_joined)
    graphics_paths = extract_graphics_paths(preamble, raw_body_joined)
    aux_labels, aux_types, aux_pages, aux_names = _parse_aux_labels(paper_dir, main_path)

    body_lines = _expand_body_macros_in_lines(body_lines, reg["body_macros"], if_flags=if_flags, palette=palette)
    body_lines = _unwrap_scoped_env_lines(body_lines, palette)
    body_joined = "\n".join(sl.text for sl in body_lines)

    counters = _CounterState(
        aux_labels=aux_labels,
        aux_types=aux_types,
        aux_pages=aux_pages,
        aux_names=aux_names,
        theorem_envs=theorem_envs,
        tcolorbox_envs=tcolorbox_envs,
        palette=palette,
        paired_delims=paired_delims,
        opt_math_macros=opt_math_macros,
        symbol_math_macros=symbol_math_macros,
        numbering_config=numbering_config,
        setlist_styles=setlist_styles,
        tikz_preamble=tikz_preamble,
        is_cjk=is_cjk,
    )
    toc: list[dict[str, Any]] = []
    blocks = _parse_block_sequence(body_lines, counters, toc, allow_headings=True)

    # Merge inline \begin{thebibliography} entries into bib_map
    if counters.inline_bib:
        bib_map.update(counters.inline_bib)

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
    bib_entries = [bib_map[k] for k in cited_keys if k in bib_map and k not in counters.inline_bib]
    if bib_entries and not counters.has_inline_bib_block:
        bid = counters.next_id()
        anchor_id = f"sec_{bid}"
        bib_title = "参考文献" if is_cjk else "References"
        blocks.append(
            {
                "id": bid,
                "kind": "bibliography",
                "title": bib_title,
                "anchorId": anchor_id,
                "entries": bib_entries,
                "file": main_path.name,
                "lineStart": body_lines[-1].line if body_lines else 1,
                "lineEnd": body_lines[-1].line if body_lines else 1,
                "rawTex": "\\printbibliography",
            }
        )
        toc.append({"id": anchor_id, "level": 1, "number": "", "title": bib_title})

    compiled_pdf = main_path.with_suffix(".pdf")
    synctex_file = main_path.with_suffix(".synctex.gz")
    synctex_plain = main_path.with_suffix(".synctex")

    kind_counts = {"math": 0, "figure": 0, "tikz": 0, "table": 0, "algorithm": 0}

    def _walk_kind_counts(blks: list[dict[str, Any]]) -> None:
        for b in blks:
            k = b.get("kind")
            if k in kind_counts:
                kind_counts[k] += 1
            ch = b.get("children")
            if ch:
                _walk_kind_counts(ch)
            rits = b.get("richItems")
            if rits:
                for rit in rits:
                    if isinstance(rit, dict) and rit.get("children"):
                        _walk_kind_counts(rit["children"])

    _walk_kind_counts(blocks)
    stat_equations = counters.total_equations if counters.total_equations > 0 else kind_counts["math"]
    stat_figures = (
        counters.total_figures
        if counters.total_figures > 0
        else (kind_counts["tikz"] if kind_counts["tikz"] > 0 else kind_counts["figure"])
    )
    stat_tables = counters.total_tables if counters.total_tables > 0 else kind_counts["table"]
    stat_algorithms = counters.total_algorithms if counters.total_algorithms > 0 else kind_counts["algorithm"]

    return {
        "texPath": str(main_path),
        "paperDir": str(paper_dir),
        "mainFile": main_path.name,
        "title": title,
        "authors": meta_fields["authors"],
        "affiliations": meta_fields["affiliations"],
        "date": meta_fields["date"],
        "keywords": meta_fields["keywords"],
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
        "bibFiles": [str(bp.resolve()) for bp in bib_paths],
        "toc": toc,
        "blocks": blocks,
        "tikzPreamble": tikz_preamble,
        "blockTexPreamble": block_tex_preamble,
        "tikzSources": counters.tikz_sources,
        "pdfPath": str(compiled_pdf) if compiled_pdf.is_file() else "",
        "pdfMtimeNs": compiled_pdf.stat().st_mtime_ns if compiled_pdf.is_file() else 0,
        "hasSynctex": synctex_file.is_file() or synctex_plain.is_file(),
        "stats": {
            "lines": len(body_lines),
            "blocks": len(blocks),
            "headings": len(toc),
            "equations": stat_equations,
            "figures": stat_figures,
            "tables": stat_tables,
            "algorithms": stat_algorithms,
            "bib": len(bib_map),
        },
    }
