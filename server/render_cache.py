"""Thread-safe, bounded 2-tier persistent render cache for LaTeX Reader.

Tier 1 caches parsed + diff-annotated paper payloads (L1 RAM LRU + L2 gzip JSON).
Tier 2 caches browser pre-rendered HTML bundles (L1 RAM LRU + L2 gzip JSON + meta JSON).
"""

from __future__ import annotations

from collections import OrderedDict
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time
from typing import Any
import zlib

from latex_parser import collect_paper_figure_states, collect_paper_tex_files

SERVER_DIR = Path(__file__).resolve().parent
_CACHE_VERSION = 1
_CODE_FILES: tuple[str, ...] = (
    "latex_parser.py",
    "diff_tracker.py",
    "tikz_renderer.py",
    "render_cache.py",
)

_MAX_PAPER_RAM_ENTRIES = 4
_MAX_HTML_RAM_ENTRIES = 3
_MAX_HTML_RAM_BYTES = 24 * 1024 * 1024

MAX_DISK_PAPERS = 32
MAX_DISK_BYTES = 120 * 1024 * 1024
MAX_HTML_GZ_BYTES = 16 * 1024 * 1024
MAX_HTML_RAW_BYTES = 96 * 1024 * 1024

_RENDER_KEY_RE = re.compile(r"^[0-9a-f]{12,40}$")
_UI_REV_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_MODE_KEY_CLEAN_RE = re.compile(r"[^a-z0-9_-]")
_REQUIRED_HTML_FIELDS: tuple[str, ...] = ("headerHtml", "blocksHtml", "tocHtml", "tocSig")

_CACHE_LOCK = threading.Lock()
_PAPER_RAM_CACHE: OrderedDict[tuple[str, str, str, str], dict[str, Any]] = OrderedDict()
_HTML_RAM_CACHE: OrderedDict[tuple[str, str, str], dict[str, Any]] = OrderedDict()
_IO_LOCKS = tuple(threading.Lock() for _ in range(64))
_PRUNE_LOCK = threading.Lock()


def _compute_code_sig() -> str:
    parts: list[str] = []
    for fname in _CODE_FILES:
        p = SERVER_DIR / fname
        try:
            st = p.stat()
            parts.append(f"{fname}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            parts.append(f"{fname}:0:0")
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()


_CODE_SIG = _compute_code_sig()


def _io_lock(key: str) -> threading.Lock:
    return _IO_LOCKS[hash(key) & 63]


def _cache_dir(data_dir: Path) -> Path:
    return data_dir.expanduser().resolve() / "render_cache"


def paper_cache_hash(main_tex: Path) -> str:
    norm = os.path.normcase(str(main_tex.expanduser().resolve()))
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def _short_tag(val: str) -> str:
    return hashlib.sha1(str(val or "").encode("utf-8")).hexdigest()[:8]


def normalize_mode_key(requested_mode: str | None) -> str:
    cleaned = _MODE_KEY_CLEAN_RE.sub("", (requested_mode or "auto").strip().lower())
    return cleaned or "auto"


def _norm_tex_engine_flag(val: Any) -> Any:
    if isinstance(val, (tuple, list)):
        return [bool(x) for x in val]
    return bool(val)


def validate_render_key(render_key: Any) -> str:
    if not isinstance(render_key, str) or not _RENDER_KEY_RE.fullmatch(render_key):
        raise ValueError("Invalid renderKey")
    return render_key


def validate_ui_rev(ui_rev: Any) -> str:
    if not isinstance(ui_rev, str) or not _UI_REV_RE.fullmatch(ui_rev):
        raise ValueError("Invalid uiRev")
    return ui_rev


def _safe_gzip_decompress(data: bytes, max_bytes: int) -> bytes:
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as gz:
            out = gz.read(max_bytes + 1)
    except (OSError, EOFError, zlib.error, gzip.BadGzipFile) as exc:
        raise ValueError(f"Invalid gzip payload: {exc}") from exc
    if len(out) > max_bytes:
        raise ValueError(f"Decompressed payload exceeds {max_bytes} byte limit")
    return out


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(
        f"{path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
    )
    try:
        tmp.write_bytes(data)
        for attempt in range(8):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.02 * (attempt + 1) + secrets.randbelow(15) / 1000.0)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _copy_tikz_meta(meta: dict[str, Any]) -> dict[str, Any]:
    raw_sources = meta.get("tikzSources")
    sources = dict(raw_sources) if isinstance(raw_sources, dict) else {}
    return {
        "tikzPreamble": str(meta.get("tikzPreamble") or ""),
        "blockTexPreamble": str(meta.get("blockTexPreamble") or ""),
        "tikzSources": sources,
    }


def clear_ram_caches() -> None:
    """Clear in-memory L1 LRU caches (primarily for testing simulated restarts)."""
    with _CACHE_LOCK:
        _PAPER_RAM_CACHE.clear()
        _HTML_RAM_CACHE.clear()


def collect_paper_dep_entries(
    main_tex: Path,
    extra_bib_files: list[str] | None = None,
) -> list[list[Any]]:
    """Collect [abs_path, exists, mtime_ns, size] entries for all .tex, .bib, and side files."""
    resolved_main = main_tex.expanduser().resolve()
    paper_dir = resolved_main.parent.resolve()

    paths_by_norm: dict[str, Path] = {}

    def _add(p: Path) -> None:
        try:
            rp = p.expanduser().resolve()
        except OSError:
            rp = p
        norm = os.path.normcase(str(rp))
        if norm not in paths_by_norm:
            paths_by_norm[norm] = rp

    # 1. All .tex files reachable via \input/\include
    for rel in collect_paper_tex_files(resolved_main):
        _add(paper_dir / rel)

    # 2. All .bib files in paper_dir plus any external \bibliography{../...} paths
    try:
        for bp in sorted(paper_dir.glob("*.bib")):
            _add(bp)
    except OSError:
        pass
    if extra_bib_files:
        for raw_bp in extra_bib_files:
            if isinstance(raw_bp, str) and raw_bp.strip():
                _add(Path(raw_bp.strip()))

    # 3. Sidecar build artifacts (recorded even when absent so creation invalidates)
    for ext in (".aux", ".pdf", ".synctex.gz", ".synctex"):
        _add(resolved_main.with_suffix(ext))

    entries: list[list[Any]] = []
    for norm_key in sorted(paths_by_norm):
        p = paths_by_norm[norm_key]
        try:
            st = os.stat(p)
            if stat.S_ISREG(st.st_mode):
                entries.append([str(p), True, int(st.st_mtime_ns), int(st.st_size)])
                continue
        except OSError:
            pass
        entries.append([str(p), False, 0, 0])
    return entries


def validate_dep_entries(dep_entries: Any) -> bool:
    """Re-stat every tracked dependency and return True iff every file state matches exactly."""
    if not isinstance(dep_entries, list) or not dep_entries:
        return False
    for entry in dep_entries:
        if not isinstance(entry, (list, tuple)) or len(entry) != 4:
            return False
        raw_path, was_exists, old_mtime_ns, old_size = entry
        if not isinstance(raw_path, str) or not raw_path:
            return False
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
        if not was_exists:
            return False
        if int(st.st_mtime_ns) != int(old_mtime_ns) or int(st.st_size) != int(old_size):
            return False
    return True


def _has_untracked_bib_file(paper_dir: Path, dep_entries: list[list[Any]]) -> bool:
    """Detect newly created .bib files in paper_dir since the cache entry was written."""
    tracked_existing = {
        os.path.normcase(str(e[0]))
        for e in dep_entries
        if isinstance(e, (list, tuple)) and len(e) == 4 and e[1]
    }
    try:
        for bp in paper_dir.glob("*.bib"):
            if os.path.normcase(str(bp.resolve())) not in tracked_existing:
                return True
    except OSError:
        return True
    return False


def compute_figure_dep_sig(main_tex: Path) -> str:
    """Compute a deterministic stat-only SHA-1 digest across all declared paper figures."""
    states = collect_paper_figure_states(main_tex, compute_sha1=False)
    if not states:
        return "none"
    lines = [
        f"{rel}|{1 if st.get('exists') else 0}|{st.get('path', '')}|{int(st.get('mtimeNs') or 0)}|{int(st.get('size') or 0)}"
        for rel, st in sorted(states.items())
    ]
    return hashlib.sha1("\n".join(lines).encode("utf-8")).hexdigest()[:20]


def compute_render_key(
    deps: list[list[Any]],
    diff_rev: str,
    active_diff_mode: str,
    fig_sig: str,
    tex_engine_available: Any,
    pdf_js_available: bool,
    *,
    diff_flavor: str = "",
) -> str:
    """Return a 20-hex SHA-1 content key incorporating code version, deps, diff state, figures, and capabilities."""
    payload = [
        _CACHE_VERSION,
        _CODE_SIG,
        deps,
        str(diff_rev or ""),
        str(active_diff_mode or "none"),
        str(fig_sig or ""),
        _norm_tex_engine_flag(tex_engine_available),
        bool(pdf_js_available),
        str(diff_flavor or ""),
    ]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:20]


def _prune_disk_cache(cache_dir: Path, keep_names: set[str] | None = None) -> None:
    """Enforce bounded disk count (MAX_DISK_PAPERS) and total size (MAX_DISK_BYTES) via mtime LRU."""
    keep = keep_names or set()
    if not _PRUNE_LOCK.acquire(blocking=False):
        return
    try:
        if not cache_dir.is_dir():
            return
        now = time.time()
        paper_files: list[tuple[int, int, Path]] = []
        all_files: list[tuple[int, int, Path]] = []
        total_bytes = 0

        for p in cache_dir.iterdir():
            try:
                st = p.stat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            name = p.name
            if name.endswith(".tmp"):
                if now - st.st_mtime > 300.0:
                    try:
                        p.unlink()
                    except OSError:
                        pass
                continue
            size = int(st.st_size)
            mtime_ns = int(st.st_mtime_ns)
            total_bytes += size
            rec = (mtime_ns, size, p)
            all_files.append(rec)
            if name.endswith(".paper.json.gz"):
                paper_files.append(rec)

        removed: set[str] = set()

        def _unlink_file(fp: Path, fsize: int) -> int:
            if fp.name in removed or fp.name in keep:
                return 0
            try:
                fp.unlink()
                removed.add(fp.name)
                return fsize
            except OSError:
                return 0

        # 1. Bound Tier-1 paper cache count
        if len(paper_files) > MAX_DISK_PAPERS:
            paper_files.sort(key=lambda t: t[0])
            excess = len(paper_files) - MAX_DISK_PAPERS
            for _mt, sz, fp in paper_files:
                if excess <= 0:
                    break
                if fp.name in keep:
                    continue
                freed = _unlink_file(fp, sz)
                if freed or fp.name in removed:
                    total_bytes = max(0, total_bytes - freed)
                    excess -= 1

        # 2. Bound total cache directory bytes
        if total_bytes > MAX_DISK_BYTES:
            size_by_name = {fp.name: sz for _, sz, fp in all_files}
            all_files.sort(key=lambda t: t[0])
            for _mt, sz, fp in all_files:
                if total_bytes <= MAX_DISK_BYTES:
                    break
                if fp.name in removed or fp.name in keep:
                    continue
                freed = _unlink_file(fp, sz)
                total_bytes = max(0, total_bytes - freed)
                # Keep .html.gz and .html.meta.json paired during eviction
                if fp.name.endswith(".html.gz"):
                    mate = fp.with_name(fp.name[: -len(".html.gz")] + ".html.meta.json")
                    if mate.name in size_by_name:
                        total_bytes = max(0, total_bytes - _unlink_file(mate, size_by_name[mate.name]))
                elif fp.name.endswith(".html.meta.json"):
                    mate = fp.with_name(fp.name[: -len(".html.meta.json")] + ".html.gz")
                    if mate.name in size_by_name:
                        total_bytes = max(0, total_bytes - _unlink_file(mate, size_by_name[mate.name]))
    except OSError:
        pass
    finally:
        _PRUNE_LOCK.release()


def _put_paper_ram(ram_key: tuple[str, str, str, str], entry: dict[str, Any]) -> None:
    with _CACHE_LOCK:
        if ram_key in _PAPER_RAM_CACHE:
            _PAPER_RAM_CACHE.pop(ram_key, None)
        elif len(_PAPER_RAM_CACHE) >= _MAX_PAPER_RAM_ENTRIES:
            _PAPER_RAM_CACHE.popitem(last=False)
        _PAPER_RAM_CACHE[ram_key] = entry


def _put_html_ram(ram_key: tuple[str, str, str], render_key: str, ui_rev: str, gz_bytes: bytes) -> None:
    gz_len = len(gz_bytes)
    if gz_len > _MAX_HTML_RAM_BYTES:
        return
    with _CACHE_LOCK:
        if ram_key in _HTML_RAM_CACHE:
            _HTML_RAM_CACHE.pop(ram_key, None)
        cur_total = sum(len(v["gz"]) for v in _HTML_RAM_CACHE.values())
        while _HTML_RAM_CACHE and (
            len(_HTML_RAM_CACHE) >= _MAX_HTML_RAM_ENTRIES
            or cur_total + gz_len > _MAX_HTML_RAM_BYTES
        ):
            _, evicted = _HTML_RAM_CACHE.popitem(last=False)
            cur_total -= len(evicted["gz"])
        _HTML_RAM_CACHE[ram_key] = {
            "renderKey": render_key,
            "uiRev": ui_rev,
            "gz": gz_bytes,
        }


def load_cached_paper(
    data_dir: Path,
    main_tex: Path,
    *,
    requested_mode: str | None,
    diff_rev: str,
    fig_sig: str,
    tex_engine_available: Any,
    pdf_js_available: bool,
    diff_flavor: str = "",
) -> tuple[dict[str, Any], dict[str, Any], str, str] | None:
    """Look up Tier-1 parsed + diff-annotated paper cache (L1 RAM -> L2 disk).

    Returns (paper_dict, tikz_meta_dict, render_key, hit_tier) on HIT, or None on MISS.
    """
    try:
        resolved_main = main_tex.expanduser().resolve()
        paper_dir = resolved_main.parent.resolve()
        cdir = _cache_dir(data_dir)
        cdir_norm = os.path.normcase(str(cdir))
        p_hash = paper_cache_hash(resolved_main)
        mode_key = normalize_mode_key(requested_mode)
        flavor_s = str(diff_flavor or "")
        flavor_tag = _short_tag(flavor_s)
        ram_key = (cdir_norm, p_hash, mode_key, flavor_tag)
        norm_main = os.path.normcase(str(resolved_main))
        norm_eng = _norm_tex_engine_flag(tex_engine_available)
        diff_rev_s = str(diff_rev or "")
        fig_sig_s = str(fig_sig or "")
        pdf_js_b = bool(pdf_js_available)
    except Exception:
        return None

    def _matches(entry: Any) -> bool:
        if not isinstance(entry, dict):
            return False
        if entry.get("v") != _CACHE_VERSION:
            return False
        if entry.get("codeSig") != _CODE_SIG:
            return False
        if os.path.normcase(str(entry.get("texPath") or "")) != norm_main:
            return False
        if entry.get("requestedMode") != mode_key:
            return False
        if str(entry.get("diffRev") or "") != diff_rev_s:
            return False
        if str(entry.get("figSig") or "") != fig_sig_s:
            return False
        if _norm_tex_engine_flag(entry.get("texEngineAvailable")) != norm_eng:
            return False
        if bool(entry.get("pdfJsAvailable")) != pdf_js_b:
            return False
        if str(entry.get("diffFlavor") or "") != flavor_s:
            return False
        rkey = entry.get("renderKey")
        if not isinstance(rkey, str) or not _RENDER_KEY_RE.fullmatch(rkey):
            return False
        if not isinstance(entry.get("paper"), dict) or not isinstance(entry.get("tikzMeta"), dict):
            return False
        deps = entry.get("deps")
        if not validate_dep_entries(deps):
            return False
        if _has_untracked_bib_file(paper_dir, deps):
            return False
        return True

    # L1 RAM LRU lookup
    with _CACHE_LOCK:
        ram_entry = _PAPER_RAM_CACHE.get(ram_key)
        if ram_entry is not None:
            _PAPER_RAM_CACHE.move_to_end(ram_key)
    if ram_entry is not None and _matches(ram_entry):
        return (
            dict(ram_entry["paper"]),
            _copy_tikz_meta(ram_entry["tikzMeta"]),
            str(ram_entry["renderKey"]),
            "ram",
        )

    # L2 Disk lookup
    disk_path = cdir / f"{p_hash}_{mode_key}_{flavor_tag}.paper.json.gz"
    if not disk_path.is_file():
        return None
    try:
        with _io_lock(f"paper:{cdir_norm}:{p_hash}:{mode_key}:{flavor_tag}"):
            if not disk_path.is_file():
                return None
            raw_gz = disk_path.read_bytes()
        raw_json = _safe_gzip_decompress(raw_gz, MAX_HTML_RAW_BYTES)
        disk_entry = json.loads(raw_json.decode("utf-8"))
    except Exception:
        return None

    if not _matches(disk_entry):
        return None

    _put_paper_ram(ram_key, disk_entry)
    return (
        dict(disk_entry["paper"]),
        _copy_tikz_meta(disk_entry["tikzMeta"]),
        str(disk_entry["renderKey"]),
        "disk",
    )


def get_ram_cached_paper(data_dir: Path, main_tex: Path) -> dict[str, Any] | None:
    """Return a valid RAM-cached paper dict for main_tex (any mode) without disk I/O."""
    try:
        resolved_main = main_tex.expanduser().resolve()
        cdir_norm = os.path.normcase(str(_cache_dir(data_dir)))
        p_hash = paper_cache_hash(resolved_main)
    except Exception:
        return None

    candidates: list[dict[str, Any]] = []
    with _CACHE_LOCK:
        for (k_dir, k_hash, _k_mode, _k_flavor), entry in reversed(_PAPER_RAM_CACHE.items()):
            if k_dir == cdir_norm and k_hash == p_hash:
                candidates.append(entry)

    for entry in candidates:
        if entry.get("codeSig") != _CODE_SIG:
            continue
        if validate_dep_entries(entry.get("deps")):
            paper = entry.get("paper")
            if isinstance(paper, dict):
                return paper
    return None


def save_cached_paper(
    data_dir: Path,
    main_tex: Path,
    *,
    requested_mode: str | None,
    diff_rev: str,
    active_diff_mode: str,
    fig_sig: str,
    tex_engine_available: Any,
    pdf_js_available: bool,
    deps: list[list[Any]],
    tikz_meta: dict[str, Any],
    paper: dict[str, Any],
    diff_flavor: str = "",
) -> str:
    """Store parsed + diff-annotated paper in L1 RAM LRU and L2 gzipped disk cache.

    Returns the deterministic 20-hex renderKey.
    """
    resolved_main = main_tex.expanduser().resolve()
    cdir = _cache_dir(data_dir)
    cdir_norm = os.path.normcase(str(cdir))
    p_hash = paper_cache_hash(resolved_main)
    mode_key = normalize_mode_key(requested_mode)
    flavor_s = str(diff_flavor or "")
    flavor_tag = _short_tag(flavor_s)
    ram_key = (cdir_norm, p_hash, mode_key, flavor_tag)

    norm_eng = _norm_tex_engine_flag(tex_engine_available)
    render_key = compute_render_key(
        deps,
        diff_rev,
        active_diff_mode,
        fig_sig,
        norm_eng,
        bool(pdf_js_available),
        diff_flavor=diff_flavor,
    )

    clean_paper = dict(paper)
    clean_paper.pop("bibFiles", None)
    clean_paper.pop("tikzPreamble", None)
    clean_paper.pop("blockTexPreamble", None)
    clean_paper.pop("tikzSources", None)

    entry: dict[str, Any] = {
        "v": _CACHE_VERSION,
        "codeSig": _CODE_SIG,
        "texPath": str(resolved_main),
        "requestedMode": mode_key,
        "diffRev": str(diff_rev or ""),
        "activeDiffMode": str(active_diff_mode or "none"),
        "figSig": str(fig_sig or ""),
        "texEngineAvailable": norm_eng,
        "pdfJsAvailable": bool(pdf_js_available),
        "diffFlavor": str(diff_flavor or ""),
        "deps": deps,
        "renderKey": render_key,
        "tikzMeta": _copy_tikz_meta(tikz_meta),
        "paper": clean_paper,
    }

    _put_paper_ram(ram_key, entry)

    disk_path = cdir / f"{p_hash}_{mode_key}_{flavor_tag}.paper.json.gz"
    try:
        raw_json = json.dumps(entry, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        gz_bytes = gzip.compress(raw_json, compresslevel=1)
        with _io_lock(f"paper:{cdir_norm}:{p_hash}:{mode_key}:{flavor_tag}"):
            _atomic_write_bytes(disk_path, gz_bytes)
        _prune_disk_cache(cdir, keep_names={disk_path.name})
    except OSError:
        pass

    return render_key


def has_render_html_cache(
    data_dir: Path,
    main_tex: Path,
    *,
    render_key: str,
    ui_rev: str,
) -> bool:
    """Fast check (< 0.2 ms) for whether a matching Tier-2 pre-rendered HTML bundle exists."""
    try:
        rkey = validate_render_key(render_key)
        urev = validate_ui_rev(ui_rev)
        resolved_main = main_tex.expanduser().resolve()
        cdir = _cache_dir(data_dir)
        cdir_norm = os.path.normcase(str(cdir))
        p_hash = paper_cache_hash(resolved_main)
        ui_tag = _short_tag(urev)
        ram_key = (cdir_norm, p_hash, ui_tag)
    except Exception:
        return False

    with _CACHE_LOCK:
        ram_entry = _HTML_RAM_CACHE.get(ram_key)
        if (
            ram_entry is not None
            and ram_entry.get("renderKey") == rkey
            and ram_entry.get("uiRev") == urev
        ):
            _HTML_RAM_CACHE.move_to_end(ram_key)
            return True

    meta_path = cdir / f"{p_hash}_{ui_tag}.html.meta.json"
    gz_path = cdir / f"{p_hash}_{ui_tag}.html.gz"
    try:
        if not meta_path.is_file() or not gz_path.is_file():
            return False
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(meta, dict):
            return False
        if meta.get("v") != _CACHE_VERSION:
            return False
        if meta.get("renderKey") != rkey or meta.get("uiRev") != urev:
            return False
        st = gz_path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > MAX_HTML_GZ_BYTES:
            return False
        expected_gz_bytes = meta.get("gzBytes")
        if expected_gz_bytes is not None and int(expected_gz_bytes) != int(st.st_size):
            return False
        return True
    except Exception:
        return False


def get_render_html_gz(
    data_dir: Path,
    main_tex: Path,
    *,
    render_key: str,
    ui_rev: str,
) -> bytes | None:
    """Return raw pre-compressed gzip bytes for a matching Tier-2 HTML bundle, or None on MISS."""
    try:
        rkey = validate_render_key(render_key)
        urev = validate_ui_rev(ui_rev)
        resolved_main = main_tex.expanduser().resolve()
        cdir = _cache_dir(data_dir)
        cdir_norm = os.path.normcase(str(cdir))
        p_hash = paper_cache_hash(resolved_main)
        ui_tag = _short_tag(urev)
        ram_key = (cdir_norm, p_hash, ui_tag)
    except Exception:
        return None

    with _CACHE_LOCK:
        ram_entry = _HTML_RAM_CACHE.get(ram_key)
        if (
            ram_entry is not None
            and ram_entry.get("renderKey") == rkey
            and ram_entry.get("uiRev") == urev
        ):
            _HTML_RAM_CACHE.move_to_end(ram_key)
            return ram_entry["gz"]

    meta_path = cdir / f"{p_hash}_{ui_tag}.html.meta.json"
    gz_path = cdir / f"{p_hash}_{ui_tag}.html.gz"
    try:
        with _io_lock(f"html:{cdir_norm}:{p_hash}:{ui_tag}"):
            if not meta_path.is_file() or not gz_path.is_file():
                return None
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if (
                not isinstance(meta, dict)
                or meta.get("v") != _CACHE_VERSION
                or meta.get("renderKey") != rkey
                or meta.get("uiRev") != urev
            ):
                return None
            gz_bytes = gz_path.read_bytes()
    except Exception:
        return None

    expected_gz_bytes = meta.get("gzBytes")
    if (
        not gz_bytes
        or len(gz_bytes) > MAX_HTML_GZ_BYTES
        or gz_bytes[:2] != b"\x1f\x8b"
        or (expected_gz_bytes is not None and len(gz_bytes) != int(expected_gz_bytes))
    ):
        return None

    # Verify gzip CRC32 & size bound once on disk load so corrupted files always fall back to MISS
    try:
        _safe_gzip_decompress(gz_bytes, MAX_HTML_RAW_BYTES)
    except ValueError:
        try:
            with _io_lock(f"html:{cdir_norm}:{p_hash}:{ui_tag}"):
                for p in (meta_path, gz_path):
                    if p.exists():
                        p.unlink()
        except OSError:
            pass
        return None

    _put_html_ram(ram_key, rkey, urev, gz_bytes)
    return gz_bytes


def save_render_html_cache(
    data_dir: Path,
    main_tex: Path,
    *,
    render_key: str,
    ui_rev: str,
    raw_bytes: bytes,
    is_gzipped: bool = False,
) -> dict[str, Any]:
    """Validate and persist a Tier-2 pre-rendered HTML bundle to L2 disk and L1 RAM LRU."""
    rkey = validate_render_key(render_key)
    urev = validate_ui_rev(ui_rev)

    if not isinstance(raw_bytes, (bytes, bytearray)) or len(raw_bytes) == 0:
        raise ValueError("Empty render cache payload")
    payload_bytes = bytes(raw_bytes)

    if is_gzipped:
        if len(payload_bytes) > MAX_HTML_GZ_BYTES:
            raise ValueError(f"Compressed payload exceeds {MAX_HTML_GZ_BYTES} bytes")
        if payload_bytes[:2] != b"\x1f\x8b":
            raise ValueError("Payload marked gzipped is missing gzip header")
        json_bytes = _safe_gzip_decompress(payload_bytes, MAX_HTML_RAW_BYTES)
        gz_bytes = payload_bytes
    else:
        if len(payload_bytes) > MAX_HTML_RAW_BYTES:
            raise ValueError(f"Uncompressed payload exceeds {MAX_HTML_RAW_BYTES} bytes")
        json_bytes = payload_bytes
        gz_bytes = b""

    try:
        obj = json.loads(json_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid render cache JSON: {exc}") from exc

    if not isinstance(obj, dict):
        raise ValueError("Render cache payload must be a JSON object")
    if obj.get("renderKey") != rkey or obj.get("uiRev") != urev:
        raise ValueError("Render cache payload renderKey/uiRev mismatch")
    for field_name in _REQUIRED_HTML_FIELDS:
        if not isinstance(obj.get(field_name), str):
            raise ValueError(f"Render cache payload missing string field: {field_name}")

    if not is_gzipped:
        gz_bytes = gzip.compress(json_bytes, compresslevel=1)
        if len(gz_bytes) > MAX_HTML_GZ_BYTES:
            raise ValueError(f"Compressed payload exceeds {MAX_HTML_GZ_BYTES} bytes")

    resolved_main = main_tex.expanduser().resolve()
    cdir = _cache_dir(data_dir)
    cdir_norm = os.path.normcase(str(cdir))
    p_hash = paper_cache_hash(resolved_main)
    ui_tag = _short_tag(urev)
    ram_key = (cdir_norm, p_hash, ui_tag)

    meta = {
        "v": _CACHE_VERSION,
        "texPath": str(resolved_main),
        "renderKey": rkey,
        "uiRev": urev,
        "gzBytes": len(gz_bytes),
        "savedAt": time.time(),
    }
    meta_bytes = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    gz_path = cdir / f"{p_hash}_{ui_tag}.html.gz"
    meta_path = cdir / f"{p_hash}_{ui_tag}.html.meta.json"

    with _io_lock(f"html:{cdir_norm}:{p_hash}:{ui_tag}"):
        # Write .html.gz before .html.meta.json so readers never observe new metadata with old gzip data
        _atomic_write_bytes(gz_path, gz_bytes)
        _atomic_write_bytes(meta_path, meta_bytes)

    _put_html_ram(ram_key, rkey, urev, gz_bytes)
    _prune_disk_cache(cdir, keep_names={gz_path.name, meta_path.name})
    return {
        "ok": True,
        "renderKey": rkey,
        "uiRev": urev,
        "gzBytes": len(gz_bytes),
    }
