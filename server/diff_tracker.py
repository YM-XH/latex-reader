"""Snapshot tracking, Git HEAD fallback, and LaTeX-aware inline diff annotation."""

from __future__ import annotations

from datetime import datetime, timezone
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from typing import Any
import zlib

from latex_parser import (
    collect_paper_figure_states,
    collect_paper_tex_files,
    get_figure_revision,
    parse_blocks_with_overrides,
    strip_tex_comment,
)

MARK_START = "\uE002"
MARK_END = "\uE003"
_FIGURES_MANIFEST = "figures.json"
_FIGURE_TURN_COALESCE_SECONDS = 30.0

_MODE_LABELS = {
    "review": "自上次审阅",
    "turn": "最近一次 AI 修改",
    "git": "相对 Git HEAD",
    "none": "无对比基线",
}
_VALID_MODES = {"auto", "review", "turn", "git"}
_TURN_GAP_SECONDS = 600.0

_GIT_ROOT_CACHE: dict[str, str | None] = {}
_GIT_ROOT_CACHE_LOCK = threading.Lock()
_BASELINE_BLOCKS_CACHE: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
_BASELINE_BLOCKS_CACHE_LOCK = threading.Lock()
_WRITE_LOCKS = tuple(threading.Lock() for _ in range(64))


def _path_lock(path: Path) -> threading.Lock:
    key = str(path.resolve()).lower()
    return _WRITE_LOCKS[hash(key) & 63]


def _strip_bom(text: str) -> str:
    return text[1:] if text.startswith("\ufeff") else text


def _git_exe() -> str | None:
    return shutil.which("git")


def _git_output(args: list[str], timeout: float) -> str | None:
    # A Windows git.cmd wrapper can leave children holding redirected pipes
    # after timeout. Never share MCP stdin or wait for a pipe EOF here.
    with tempfile.TemporaryFile() as output:
        proc = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=output,
                              stderr=subprocess.DEVNULL, timeout=timeout,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if proc.returncode:
            return None
        output.seek(0)
        return output.read().decode("utf-8", errors="replace")

_INLINE_LATEX_RE = re.compile(
    r"\$\$.*?\$\$"
    r"|\\\[.*?\\\]"
    r"|\\\(.*?\\\)"
    r"|(?<!\\)\$.*?(?<!\\)\$"
    r"|\\(?:citeauthor|citeyear|citet|textcite|cite|citep|autocite|parencite|hyperref|eqref|ref|autoref|cref|Cref|pageref|nameref|textbf|emph|textit|texttt|underline|footnote)\*?(?:\[[^\]]*\])*\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}"
    r"|\\."
    r"|[A-Za-z0-9_.-]+"
    r"|\s+"
    r"|.",
    re.S,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _parse_iso_ts(val: Any) -> float:
    if not isinstance(val, str) or not val.strip():
        return 0.0
    try:
        dt = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
        return dt.timestamp()
    except Exception:
        return 0.0


def _meta_review_ts(meta: dict[str, Any]) -> float:
    ts = float(meta.get("reviewMarkedTs") or 0.0)
    if ts > 0.0:
        return ts
    return _parse_iso_ts(meta.get("reviewMarkedAt"))


def _meta_edit_ts(meta: dict[str, Any]) -> float:
    ts = float(meta.get("lastAiEditTs") or 0.0)
    if ts > 0.0:
        return ts
    return _parse_iso_ts(meta.get("lastAiEditAt"))


def _is_sqlite_review_acked(root: Path, resolved_main: Path, rid: str, stamp: float) -> bool:
    digest = hashlib.sha256(
        json.dumps([str(resolved_main)], ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:32]
    ack_path = root / f"ack-{digest}.json"
    if not ack_path.is_file():
        return False
    try:
        payload = json.loads(ack_path.read_text(encoding="utf-8"))
        if isinstance(payload, list) and len(payload) == 2:
            ack_id, ack_ts = payload[0], float(payload[1] or 0.0)
            if ack_id == rid or ack_ts >= stamp - 1e-3:
                return True
    except Exception:
        pass
    return False


def _copy_dir_replace(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(src, dst)


def merge_legacy_baselines(legacy_dir: Path, data_dir: Path) -> int:
    """Merge newer per-paper baseline snapshots from a legacy data dir into the shared data dir."""
    src_base = legacy_dir.expanduser().resolve() / "baselines"
    dst_base = data_dir.expanduser().resolve() / "baselines"
    if not src_base.is_dir() or src_base == dst_base:
        return 0
    merged = 0
    for src_root in sorted(src_base.iterdir()):
        if not src_root.is_dir():
            continue
        dst_root = dst_base / src_root.name
        if not dst_root.exists():
            try:
                dst_base.mkdir(parents=True, exist_ok=True)
                shutil.copytree(src_root, dst_root)
                merged += 1
            except OSError:
                pass
            continue

        src_meta_path = src_root / "meta.json"
        dst_meta_path = dst_root / "meta.json"
        if not src_meta_path.is_file():
            continue
        try:
            src_meta = json.loads(src_meta_path.read_text(encoding="utf-8"))
            if not isinstance(src_meta, dict):
                continue
        except Exception:
            continue
        dst_meta: dict[str, Any] = {}
        if dst_meta_path.is_file():
            try:
                loaded = json.loads(dst_meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    dst_meta = loaded
            except Exception:
                dst_meta = {}

        src_rev_ts = _meta_review_ts(src_meta)
        dst_rev_ts = _meta_review_ts(dst_meta)
        src_edit_ts = _meta_edit_ts(src_meta)
        dst_edit_ts = _meta_edit_ts(dst_meta)
        newest_rev_ts = max(src_rev_ts, dst_rev_ts)
        changed = False

        if _dir_has_files(src_root / "review") and (
            not _dir_has_files(dst_root / "review") or src_rev_ts > dst_rev_ts + 1e-3
        ):
            try:
                _copy_dir_replace(src_root / "review", dst_root / "review")
                dst_meta["reviewMarkedAt"] = src_meta.get("reviewMarkedAt")
                dst_meta["reviewMarkedTs"] = src_rev_ts
                if src_rev_ts > max(dst_edit_ts, src_edit_ts) + 1e-3:
                    shutil.rmtree(dst_root / "turn", ignore_errors=True)
                    dst_meta["turnStartedAt"] = None
                changed = True
            except OSError:
                pass

        if src_edit_ts > dst_edit_ts + 1e-3:
            try:
                if _dir_has_files(src_root / "turn") and src_edit_ts >= newest_rev_ts - 1e-3:
                    _copy_dir_replace(src_root / "turn", dst_root / "turn")
                if _dir_has_files(src_root / "latest"):
                    _copy_dir_replace(src_root / "latest", dst_root / "latest")
                dst_meta["lastAiEditTs"] = src_edit_ts
                dst_meta["lastAiEditAt"] = src_meta.get("lastAiEditAt")
                if src_meta.get("lastAiTurnId"):
                    dst_meta["lastAiTurnId"] = src_meta.get("lastAiTurnId")
                if src_meta.get("turnStartedAt"):
                    dst_meta["turnStartedAt"] = src_meta.get("turnStartedAt")
                if src_meta.get("mainTex"):
                    dst_meta["mainTex"] = src_meta.get("mainTex")
                if src_meta.get("paperDir"):
                    dst_meta["paperDir"] = src_meta.get("paperDir")
                changed = True
            except OSError:
                pass

        for ack_file in src_root.glob("ack-*.json"):
            dst_ack = dst_root / ack_file.name
            try:
                src_ack = json.loads(ack_file.read_text(encoding="utf-8"))
                src_ack_ts = float(src_ack[1] or 0.0) if isinstance(src_ack, list) and len(src_ack) == 2 else 0.0
                copy_ack = not dst_ack.is_file()
                if not copy_ack:
                    dst_ack_val = json.loads(dst_ack.read_text(encoding="utf-8"))
                    dst_ack_ts = float(dst_ack_val[1] or 0.0) if isinstance(dst_ack_val, list) and len(dst_ack_val) == 2 else 0.0
                    copy_ack = src_ack_ts > dst_ack_ts + 1e-3
                if copy_ack:
                    shutil.copy2(ack_file, dst_ack)
                    changed = True
            except Exception:
                pass

        if changed:
            if not dst_meta.get("preferredMode") and src_meta.get("preferredMode"):
                dst_meta["preferredMode"] = src_meta.get("preferredMode")
            dst_meta["aiRevision"] = max(
                int(dst_meta.get("aiRevision") or 0),
                int(src_meta.get("aiRevision") or 0),
            ) + 1
            _atomic_write_json(dst_meta_path, dst_meta)
            merged += 1
    return merged


def _sync_newer_sqlite_review(
    data_dir: Path,
    paper_dir: Path,
    resolved_main: Path,
    root: Path,
    meta: dict[str, Any],
) -> dict[str, Any]:
    """Self-heal turn/review baselines if shared reviews.sqlite holds a newer Codex turn."""
    db_path = data_dir.expanduser().resolve() / "reviews.sqlite"
    if not db_path.is_file():
        return meta
    main_str = str(resolved_main)
    try:
        conn = sqlite3.connect(db_path, timeout=1.5)
        try:
            row = conn.execute(
                "SELECT id, MAX(stamp) FROM changes WHERE main=? GROUP BY id ORDER BY MAX(stamp) DESC LIMIT 1",
                (main_str,),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT id, MAX(stamp) FROM changes WHERE lower(main)=lower(?) GROUP BY id ORDER BY MAX(stamp) DESC LIMIT 1",
                    (main_str,),
                ).fetchone()
            if not row or not row[0]:
                return meta
            rid = str(row[0])
            stamp = float(row[1] or 0.0)
            known_ts = max(_meta_edit_ts(meta), _meta_review_ts(meta))
            if stamp <= known_ts + 1e-3:
                return meta
            if _is_sqlite_review_acked(root, resolved_main, rid, stamp):
                return meta
            rows = conn.execute(
                "SELECT path, old, new FROM changes WHERE id=? AND lower(main)=lower(?)",
                (rid, main_str),
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        return meta

    changes: dict[str, tuple[str, str]] = {}
    for raw_path, old_blob, new_blob in rows:
        try:
            rel = Path(raw_path).resolve().relative_to(paper_dir).as_posix()
            old_txt = zlib.decompress(old_blob).decode("utf-8", errors="replace")
            new_txt = zlib.decompress(new_blob).decode("utf-8", errors="replace")
            changes[rel] = (old_txt, new_txt)
        except Exception:
            continue
    if not changes:
        return meta

    review_dir = root / "review"
    turn_dir = root / "turn"
    latest_dir = root / "latest"
    all_rels = collect_paper_tex_files(resolved_main)

    has_review = _dir_has_files(review_dir)
    if not has_review:
        for rel in all_rels:
            dst = _safe_snap_file(review_dir, rel)
            if not dst:
                continue
            if rel in changes:
                _atomic_write_text(dst, changes[rel][0])
            else:
                src = (paper_dir / rel).resolve()
                if src.is_file():
                    try:
                        _atomic_write_text(dst, src.read_text(encoding="utf-8", errors="replace"))
                    except OSError:
                        pass
    else:
        for rel, (old_txt, _) in changes.items():
            dst = _safe_snap_file(review_dir, rel)
            if dst and not dst.is_file():
                _atomic_write_text(dst, old_txt)

    shutil.rmtree(turn_dir, ignore_errors=True)
    turn_dir.mkdir(parents=True, exist_ok=True)
    for rel in all_rels:
        dst = _safe_snap_file(turn_dir, rel)
        if not dst:
            continue
        if rel in changes:
            _atomic_write_text(dst, changes[rel][0])
        else:
            src = (paper_dir / rel).resolve()
            if src.is_file():
                try:
                    _atomic_write_text(dst, src.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    pass
    if not (review_dir / _FIGURES_MANIFEST).is_file():
        _copy_figure_manifest(latest_dir, review_dir)
    _copy_figure_manifest(latest_dir, turn_dir)

    for rel, (_, new_txt) in changes.items():
        src = (paper_dir / rel).resolve()
        lat = _safe_snap_file(latest_dir, rel)
        if lat and src.is_file():
            try:
                if src.read_text(encoding="utf-8", errors="replace") == new_txt:
                    _atomic_write_text(lat, new_txt)
            except OSError:
                pass

    stamp_iso = datetime.fromtimestamp(stamp, timezone.utc).astimezone().isoformat(timespec="seconds")
    meta["preferredMode"] = "auto"
    meta["mainTex"] = main_str
    meta["lastAiTurnId"] = rid
    meta["lastAiEditTs"] = stamp
    meta["lastAiEditAt"] = stamp_iso
    meta["turnStartedAt"] = stamp_iso
    meta["aiRevision"] = int(meta.get("aiRevision") or 0) + 1
    _atomic_write_json(root / "meta.json", meta)
    return meta


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _path_lock(path):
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


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def _atomic_write_json(path: Path, payload: Any) -> None:
    _atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


def _paper_key(paper_dir: Path) -> str:
    norm = str(paper_dir.resolve()).lower()
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]


def _baseline_root(data_dir: Path, paper_dir: Path) -> Path:
    return data_dir.expanduser().resolve() / "baselines" / _paper_key(paper_dir)


def _safe_snap_file(snap_dir: Path, rel: str) -> Path | None:
    base = snap_dir.resolve()
    cand = (base / rel).resolve()
    try:
        cand.relative_to(base)
    except ValueError:
        return None
    return cand


def _default_meta(paper_dir: Path, main_tex: Path) -> dict[str, Any]:
    return {
        "paperDir": str(paper_dir.resolve()),
        "mainTex": str(main_tex.resolve()),
        "preferredMode": "auto",
        "aiRevision": 0,
        "lastAiEditTs": 0.0,
        "lastAiEditAt": None,
        "lastAiConvId": None,
        "lastAiTurnId": None,
        "reviewMarkedAt": None,
        "reviewMarkedTs": 0.0,
        "turnStartedAt": None,
    }


def _load_meta(root: Path, paper_dir: Path, main_tex: Path) -> dict[str, Any]:
    meta_path = root / "meta.json"
    meta = _default_meta(paper_dir, main_tex)
    if meta_path.is_file():
        try:
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                meta.update(loaded)
        except Exception:
            pass
    return meta


def _dir_has_files(path: Path) -> bool:
    if not path.is_dir():
        return False
    for p in path.rglob("*"):
        if p.is_file():
            return True
    return False


def _git_repo_root(paper_dir: Path) -> Path | None:
    resolved_dir = paper_dir.resolve()
    key = str(resolved_dir).lower()
    with _GIT_ROOT_CACHE_LOCK:
        if key in _GIT_ROOT_CACHE:
            cached = _GIT_ROOT_CACHE[key]
            return Path(cached) if cached else None
    git_bin = _git_exe()
    root_val: str | None = None
    has_git_marker = bool(os.environ.get("GIT_DIR")) or any(
        (p / ".git").exists() for p in (resolved_dir, *resolved_dir.parents)
    )
    if git_bin and has_git_marker:
        try:
            top = _git_output([git_bin, "-C", str(resolved_dir), "rev-parse", "--show-toplevel"], 3)
            if top and top.strip():
                root_val = str(Path(top.strip()).resolve())
        except Exception:
            root_val = None
    with _GIT_ROOT_CACHE_LOCK:
        _GIT_ROOT_CACHE[key] = root_val
    return Path(root_val) if root_val else None


def _read_git_head_text(paper_dir: Path, file_path: Path) -> str | None:
    repo_root = _git_repo_root(paper_dir)
    git_bin = _git_exe()
    if repo_root is None or not git_bin:
        return None
    try:
        git_rel = file_path.resolve().relative_to(repo_root).as_posix()
    except ValueError:
        return None
    try:
        return _git_output([git_bin, "-C", str(repo_root), "show", f"HEAD:{git_rel}"], 4)
    except Exception:
        pass
    return None


def _reverse_single_edit(text: str, target: str, replacement: str) -> str | None:
    if not replacement or text.count(replacement) != 1:
        return None
    return text.replace(replacement, target, 1)


def _reverse_tool_edit(new_text: str, tool_name: str, tool_args: dict[str, Any]) -> str | None:
    if not isinstance(tool_args, dict):
        return None

    if tool_name == "edit_file":
        edits = tool_args.get("Edits")
        if isinstance(edits, list) and edits:
            cur = new_text
            for item in reversed(edits):
                if not isinstance(item, dict):
                    return None
                tgt = item.get("Target")
                rep = item.get("Replacement")
                if not isinstance(tgt, str) or not isinstance(rep, str):
                    return None
                nxt = _reverse_single_edit(cur, tgt, rep)
                if nxt is None:
                    return None
                cur = nxt
            return cur
        tgt = tool_args.get("Target")
        rep = tool_args.get("Replacement")
        if isinstance(tgt, str) and isinstance(rep, str):
            return _reverse_single_edit(new_text, tgt, rep)
        return None

    if tool_name == "replace_file_content":
        tgt = tool_args.get("TargetContent")
        rep = tool_args.get("ReplacementContent")
        if isinstance(tgt, str) and isinstance(rep, str):
            return _reverse_single_edit(new_text, tgt, rep)
        return None

    if tool_name == "multi_replace_file_content":
        chunks = tool_args.get("ReplacementChunks")
        if isinstance(chunks, list) and chunks:
            cur = new_text
            for item in reversed(chunks):
                if not isinstance(item, dict):
                    return None
                tgt = item.get("TargetContent")
                rep = item.get("ReplacementContent")
                if not isinstance(tgt, str) or not isinstance(rep, str):
                    return None
                nxt = _reverse_single_edit(cur, tgt, rep)
                if nxt is None:
                    return None
                cur = nxt
            return cur
        return None

    return None


def _load_figure_manifest(snap_dir: Path) -> dict[str, dict[str, Any]] | None:
    manifest_path = snap_dir / _FIGURES_MANIFEST
    if not manifest_path.is_file():
        return None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            figs = raw.get("figures")
            if isinstance(figs, dict):
                return figs
    except Exception:
        pass
    return None


def _write_figure_manifest(snap_dir: Path, states: dict[str, dict[str, Any]]) -> None:
    compact: dict[str, dict[str, Any]] = {}
    for rel, st in sorted(states.items()):
        compact[rel] = {
            "exists": bool(st.get("exists")),
            "mtimeNs": int(st.get("mtimeNs") or 0),
            "size": int(st.get("size") or 0),
            "sha1": str(st.get("sha1") or ""),
        }
    _atomic_write_json(snap_dir / _FIGURES_MANIFEST, {"version": 1, "figures": compact})


def _copy_figure_manifest(src_dir: Path, dst_dir: Path) -> bool:
    src = src_dir / _FIGURES_MANIFEST
    if not src.is_file():
        return False
    dst = dst_dir / _FIGURES_MANIFEST
    try:
        _atomic_write_text(dst, src.read_text(encoding="utf-8"))
        return True
    except OSError:
        return False


def _active_turn_from_state(
    data_dir: Path,
    resolved_main: Path,
    meta: dict[str, Any],
) -> tuple[str | None, str | None]:
    """Peek at Antigravity turn_state.json to distinguish same-turn vs new-turn figure edits."""
    state_path = data_dir.expanduser().resolve() / "turn_state.json"
    if not state_path.is_file():
        return None, None
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return None, None
    if not isinstance(raw, dict):
        return None, None
    now = time.time()
    main_str = str(resolved_main)
    last_conv = meta.get("lastAiConvId")
    if isinstance(last_conv, str) and last_conv in raw:
        entry = raw.get(last_conv)
        if isinstance(entry, dict) and now - float(entry.get("updatedAt") or 0.0) <= _TURN_GAP_SECONDS:
            tid = entry.get("turnId")
            if isinstance(tid, str) and tid:
                return tid, last_conv
    best: tuple[float, str, str] | None = None
    for cid, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        upd = float(entry.get("updatedAt") or 0.0)
        if now - upd > _TURN_GAP_SECONDS:
            continue
        if str(entry.get("preFigTex") or "") == main_str:
            tid = entry.get("turnId")
            if isinstance(tid, str) and tid:
                if best is None or upd > best[0]:
                    best = (upd, tid, str(cid))
    if best is not None:
        return best[1], best[2]
    return None, None


def _figure_states_to_revs(states: dict[str, dict[str, Any]]) -> dict[str, str]:
    revs: dict[str, str] = {}
    for rel, st in states.items():
        if not st.get("exists"):
            revs[rel] = "missing"
        else:
            sha = str(st.get("sha1") or "")[:10]
            if sha:
                revs[rel] = f"{int(st.get('mtimeNs') or 0)}:{int(st.get('size') or 0)}:{sha}"
            else:
                revs[rel] = f"{int(st.get('mtimeNs') or 0)}:{int(st.get('size') or 0)}"
    return revs


def _git_changed_figure_rels(
    paper_dir: Path,
    cur_figs: dict[str, dict[str, Any]],
) -> set[str]:
    repo_root = _git_repo_root(paper_dir)
    git_bin = _git_exe()
    if repo_root is None or not git_bin or not cur_figs:
        return set()
    git_rel_to_rels: dict[str, list[str]] = {}
    for rel, st in cur_figs.items():
        raw_p = st.get("path")
        if not raw_p:
            continue
        try:
            grel = Path(raw_p).resolve().relative_to(repo_root).as_posix()
        except ValueError:
            continue
        git_rel_to_rels.setdefault(grel, []).append(rel)
    if not git_rel_to_rels:
        return set()
    try:
        out = _git_output(
            [git_bin, "-C", str(repo_root), "diff", "--name-only", "HEAD", "--", *sorted(git_rel_to_rels)],
            4,
        )
    except Exception:
        return set()
    if not out:
        return set()
    changed: set[str] = set()
    for line in out.splitlines():
        key = line.strip().replace("\\", "/")
        for rel in git_rel_to_rels.get(key, []):
            changed.add(rel)
    return changed


def sync_latest_snapshots(data_dir: Path, main_tex: Path) -> None:
    """Prime or refresh `latest/` snapshots for all .tex files and figure fingerprints in the paper."""
    resolved_main = main_tex.resolve()
    paper_dir = resolved_main.parent.resolve()
    root = _baseline_root(data_dir, paper_dir)
    latest_dir = root / "latest"

    for rel in collect_paper_tex_files(resolved_main):
        src = (paper_dir / rel).resolve()
        dst = _safe_snap_file(latest_dir, rel)
        if dst is None or not src.is_file():
            continue
        try:
            disk_text = src.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if dst.is_file():
            try:
                if dst.read_text(encoding="utf-8", errors="replace") == disk_text:
                    continue
            except OSError:
                pass
        _atomic_write_text(dst, disk_text)

    if _load_figure_manifest(latest_dir) is None:
        cur_figs = collect_paper_figure_states(resolved_main, compute_sha1=True)
        if cur_figs:
            _write_figure_manifest(latest_dir, cur_figs)
            review_dir = root / "review"
            if _dir_has_files(review_dir) and not (review_dir / _FIGURES_MANIFEST).is_file():
                _write_figure_manifest(review_dir, cur_figs)
            turn_dir = root / "turn"
            if _dir_has_files(turn_dir) and not (turn_dir / _FIGURES_MANIFEST).is_file():
                _write_figure_manifest(turn_dir, cur_figs)


def detect_figure_changes(
    data_dir: Path,
    main_tex: Path,
    turn_id: str | None = None,
    conv_id: str | None = None,
) -> bool:
    """Detect on-disk modifications to referenced figure files without touching .tex files."""
    resolved_main = main_tex.resolve()
    paper_dir = resolved_main.parent.resolve()
    root = _baseline_root(data_dir, paper_dir)
    latest_dir = root / "latest"
    review_dir = root / "review"
    turn_dir = root / "turn"

    stat_figs = collect_paper_figure_states(resolved_main, compute_sha1=False)
    prev_figs = _load_figure_manifest(latest_dir)

    if prev_figs is None:
        if not stat_figs:
            return False
        cur_figs = collect_paper_figure_states(resolved_main, compute_sha1=True)
        _write_figure_manifest(latest_dir, cur_figs)
        if _dir_has_files(review_dir) and not (review_dir / _FIGURES_MANIFEST).is_file():
            _write_figure_manifest(review_dir, cur_figs)
        if _dir_has_files(turn_dir) and not (turn_dir / _FIGURES_MANIFEST).is_file():
            _write_figure_manifest(turn_dir, cur_figs)
        return False

    if not stat_figs:
        return False

    need_hash = False
    for rel, st in stat_figs.items():
        prev = prev_figs.get(rel)
        if prev is None:
            if st["exists"]:
                need_hash = True
                break
            continue
        if bool(st["exists"]) != bool(prev.get("exists", True)):
            need_hash = True
            break
        if st["exists"] and (
            int(st["mtimeNs"]) != int(prev.get("mtimeNs") or 0)
            or int(st["size"]) != int(prev.get("size") or 0)
            or not prev.get("sha1")
        ):
            need_hash = True
            break

    if not need_hash:
        return False

    cur_figs = collect_paper_figure_states(resolved_main, compute_sha1=True)
    changed_rels: list[str] = []
    manifest_dirty = False
    for rel, st in cur_figs.items():
        prev = prev_figs.get(rel)
        if prev is None:
            # Newly referenced in .tex — record in latest without creating a spurious figure-only turn
            manifest_dirty = True
            continue
        prev_exists = bool(prev.get("exists", True))
        cur_exists = bool(st["exists"])
        if cur_exists != prev_exists:
            changed_rels.append(rel)
            manifest_dirty = True
        elif cur_exists:
            prev_sha = str(prev.get("sha1") or "")
            cur_sha = str(st.get("sha1") or "")
            if prev_sha and cur_sha and prev_sha != cur_sha:
                changed_rels.append(rel)
                manifest_dirty = True
            elif (
                int(st["mtimeNs"]) != int(prev.get("mtimeNs") or 0)
                or int(st["size"]) != int(prev.get("size") or 0)
                or prev_sha != cur_sha
            ):
                manifest_dirty = True

    if not changed_rels:
        if manifest_dirty:
            _write_figure_manifest(latest_dir, cur_figs)
        return False

    meta = _load_meta(root, paper_dir, resolved_main)
    now = time.time()
    eff_turn_id = turn_id
    eff_conv_id = conv_id
    if not eff_turn_id:
        eff_turn_id, eff_conv_id = _active_turn_from_state(data_dir, resolved_main, meta)

    # Seed review baseline from previous snapshots if missing
    if not _dir_has_files(review_dir):
        _seed_other_files(review_dir, latest_dir, paper_dir, resolved_main, "")
        _write_figure_manifest(review_dir, prev_figs)
    elif not (review_dir / _FIGURES_MANIFEST).is_file():
        _write_figure_manifest(review_dir, prev_figs)

    last_ts = float(meta.get("lastAiEditTs") or 0.0)
    if eff_turn_id:
        new_turn = (
            (not meta.get("lastAiTurnId"))
            or (eff_turn_id != meta.get("lastAiTurnId"))
            or (not _dir_has_files(turn_dir))
        )
    else:
        new_turn = (
            last_ts <= 0.0
            or (now - last_ts > _FIGURE_TURN_COALESCE_SECONDS)
            or (not _dir_has_files(turn_dir))
        )

    if new_turn:
        shutil.rmtree(turn_dir, ignore_errors=True)
        turn_dir.mkdir(parents=True, exist_ok=True)
        _seed_other_files(turn_dir, latest_dir, paper_dir, resolved_main, "")
        _write_figure_manifest(turn_dir, prev_figs)
        meta["turnStartedAt"] = _now_iso()
    elif not (turn_dir / _FIGURES_MANIFEST).is_file():
        _write_figure_manifest(turn_dir, prev_figs)

    if new_turn or meta.get("preferredMode") in {"auto", "git", None, ""}:
        meta["preferredMode"] = "auto"

    _write_figure_manifest(latest_dir, cur_figs)

    meta["aiRevision"] = int(meta.get("aiRevision") or 0) + 1
    meta["lastAiEditTs"] = now
    meta["lastAiEditAt"] = _now_iso()
    if eff_conv_id:
        meta["lastAiConvId"] = eff_conv_id
    if eff_turn_id:
        meta["lastAiTurnId"] = eff_turn_id
    _atomic_write_json(root / "meta.json", meta)
    return True


def _seed_other_files(
    snap_dir: Path,
    latest_dir: Path,
    paper_dir: Path,
    main_tex: Path,
    skip_rel: str,
) -> None:
    for other_rel in collect_paper_tex_files(main_tex):
        if other_rel == skip_rel:
            continue
        dst = _safe_snap_file(snap_dir, other_rel)
        if dst is None or dst.is_file():
            continue
        lat = _safe_snap_file(latest_dir, other_rel)
        src = (paper_dir / other_rel).resolve()
        content: str | None = None
        if lat and lat.is_file():
            try:
                content = lat.read_text(encoding="utf-8", errors="replace")
            except OSError:
                content = None
        elif src.is_file():
            try:
                content = src.read_text(encoding="utf-8", errors="replace")
            except OSError:
                content = None
        if content is not None:
            _atomic_write_text(dst, content)


def record_ai_edit(
    data_dir: Path,
    edited_path: Path,
    main_tex: Path,
    tool_name: str,
    tool_args: dict[str, Any],
    conv_id: str | None = None,
    turn_id: str | None = None,
) -> None:
    """Record a pre-edit baseline snapshot when an AI edit tool modifies a .tex file."""
    resolved_main = main_tex.resolve()
    paper_dir = resolved_main.parent.resolve()
    resolved_edit = edited_path.resolve()
    if not resolved_edit.is_file():
        return
    try:
        rel = resolved_edit.relative_to(paper_dir).as_posix()
    except ValueError:
        return

    new_text = resolved_edit.read_text(encoding="utf-8", errors="replace")
    root = _baseline_root(data_dir, paper_dir)
    latest_dir = root / "latest"
    review_dir = root / "review"
    turn_dir = root / "turn"
    meta = _load_meta(root, paper_dir, resolved_main)

    pre_text: str | None = None
    latest_file = _safe_snap_file(latest_dir, rel)
    if latest_file and latest_file.is_file():
        try:
            cand = latest_file.read_text(encoding="utf-8", errors="replace")
            if cand != new_text:
                pre_text = cand
        except OSError:
            pre_text = None

    if pre_text is None:
        pre_text = _reverse_tool_edit(new_text, tool_name, tool_args)

    if pre_text is None:
        git_head = _read_git_head_text(paper_dir, resolved_edit)
        if git_head is not None and git_head != new_text:
            pre_text = git_head

    now = time.time()
    if pre_text is not None:
        rev_file = _safe_snap_file(review_dir, rel)
        if rev_file and not rev_file.is_file():
            _atomic_write_text(rev_file, pre_text)
            _seed_other_files(review_dir, latest_dir, paper_dir, resolved_main, rel)
        if not (review_dir / _FIGURES_MANIFEST).is_file():
            if not _copy_figure_manifest(latest_dir, review_dir):
                cur_figs = collect_paper_figure_states(resolved_main, compute_sha1=True)
                if cur_figs:
                    _write_figure_manifest(review_dir, cur_figs)
                    if not (latest_dir / _FIGURES_MANIFEST).is_file():
                        _write_figure_manifest(latest_dir, cur_figs)

        last_ts = float(meta.get("lastAiEditTs") or 0.0)
        last_conv = meta.get("lastAiConvId")
        if turn_id:
            new_turn = (
                (not meta.get("lastAiTurnId"))
                or (turn_id != meta.get("lastAiTurnId"))
                or (not _dir_has_files(turn_dir))
            )
        else:
            new_turn = (
                last_ts <= 0.0
                or (conv_id is not None and bool(last_conv) and conv_id != last_conv)
                or (now - last_ts > _TURN_GAP_SECONDS)
                or (not _dir_has_files(turn_dir))
            )
        if new_turn:
            shutil.rmtree(turn_dir, ignore_errors=True)
            turn_dir.mkdir(parents=True, exist_ok=True)
            t_file = _safe_snap_file(turn_dir, rel)
            if t_file:
                _atomic_write_text(t_file, pre_text)
            _seed_other_files(turn_dir, latest_dir, paper_dir, resolved_main, rel)
            if not _copy_figure_manifest(latest_dir, turn_dir):
                cur_figs = collect_paper_figure_states(resolved_main, compute_sha1=True)
                if cur_figs:
                    _write_figure_manifest(turn_dir, cur_figs)
            meta["turnStartedAt"] = _now_iso()
        else:
            t_file = _safe_snap_file(turn_dir, rel)
            if t_file and not t_file.is_file():
                _atomic_write_text(t_file, pre_text)
            if not (turn_dir / _FIGURES_MANIFEST).is_file():
                _copy_figure_manifest(latest_dir, turn_dir)

        if new_turn or meta.get("preferredMode") in {"auto", "git", None, ""}:
            meta["preferredMode"] = "auto"

    if latest_file:
        _atomic_write_text(latest_file, new_text)

    meta["aiRevision"] = int(meta.get("aiRevision") or 0) + 1
    meta["lastAiEditTs"] = now
    meta["lastAiEditAt"] = _now_iso()
    if conv_id:
        meta["lastAiConvId"] = conv_id
    if turn_id:
        meta["lastAiTurnId"] = turn_id
    _atomic_write_json(root / "meta.json", meta)


def mark_reviewed(data_dir: Path, main_tex: Path) -> dict[str, Any]:
    """Reset review and turn baselines to current paper content on disk."""
    resolved_main = main_tex.resolve()
    paper_dir = resolved_main.parent.resolve()
    root = _baseline_root(data_dir, paper_dir)
    review_dir = root / "review"
    turn_dir = root / "turn"
    latest_dir = root / "latest"

    shutil.rmtree(review_dir, ignore_errors=True)
    shutil.rmtree(turn_dir, ignore_errors=True)
    review_dir.mkdir(parents=True, exist_ok=True)

    for rel in collect_paper_tex_files(resolved_main):
        src = (paper_dir / rel).resolve()
        if not src.is_file():
            continue
        text = src.read_text(encoding="utf-8", errors="replace")
        rev_dst = _safe_snap_file(review_dir, rel)
        lat_dst = _safe_snap_file(latest_dir, rel)
        if rev_dst:
            _atomic_write_text(rev_dst, text)
        if lat_dst:
            _atomic_write_text(lat_dst, text)

    cur_figs = collect_paper_figure_states(resolved_main, compute_sha1=True)
    if cur_figs:
        _write_figure_manifest(review_dir, cur_figs)
        _write_figure_manifest(latest_dir, cur_figs)
    elif (latest_dir / _FIGURES_MANIFEST).is_file():
        try:
            (latest_dir / _FIGURES_MANIFEST).unlink()
        except OSError:
            pass

    meta = _load_meta(root, paper_dir, resolved_main)
    meta["preferredMode"] = "auto"
    meta["reviewMarkedAt"] = _now_iso()
    meta["reviewMarkedTs"] = time.time()
    meta["turnStartedAt"] = None
    meta["aiRevision"] = int(meta.get("aiRevision") or 0) + 1
    _atomic_write_json(root / "meta.json", meta)
    return meta


def get_content_diff_revision(data_dir: Path, main_tex: Path) -> str:
    """Return a cheap content/diff revision string excluding comment file mtimes.

    Used by render_cache so adding/editing/resolving comments never invalidates
    parsed paper or pre-rendered HTML caches.
    """
    resolved_main = main_tex.resolve()
    paper_dir = resolved_main.parent.resolve()
    max_mtime = 0.0
    for rel in collect_paper_tex_files(resolved_main):
        p = (paper_dir / rel).resolve()
        if p.is_file():
            try:
                mt = p.stat().st_mtime
                if mt > max_mtime:
                    max_mtime = mt
            except OSError:
                pass
    root = _baseline_root(data_dir, paper_dir)
    meta = _load_meta(root, paper_dir, resolved_main)
    fig_rev = get_figure_revision(resolved_main)
    base_rev = (
        f"{max_mtime:.6f}:{int(meta.get('aiRevision') or 0)}:"
        f"{meta.get('preferredMode') or 'auto'}:{meta.get('reviewMarkedTs') or 0}"
    )
    return f"{base_rev}:{fig_rev}" if fig_rev else base_rev


def get_diff_revision(data_dir: Path, main_tex: Path) -> str:
    """Return a cheap composite revision string for hot-reload polling."""
    resolved_main = main_tex.resolve()
    paper_dir = resolved_main.parent.resolve()
    max_mtime = 0.0
    for rel in collect_paper_tex_files(resolved_main):
        p = (paper_dir / rel).resolve()
        if p.is_file():
            try:
                mt = p.stat().st_mtime
                if mt > max_mtime:
                    max_mtime = mt
            except OSError:
                pass
    comments_file = paper_dir / ".latex-reader-comments.json"
    comments_mtime = 0.0
    if comments_file.is_file():
        try:
            comments_mtime = comments_file.stat().st_mtime
        except OSError:
            pass
    root = _baseline_root(data_dir, paper_dir)
    meta = _load_meta(root, paper_dir, resolved_main)
    fig_rev = get_figure_revision(resolved_main)
    base_rev = (
        f"{max_mtime:.6f}:{int(meta.get('aiRevision') or 0)}:"
        f"{meta.get('preferredMode') or 'auto'}:{comments_mtime:.6f}"
    )
    return f"{base_rev}:{fig_rev}" if fig_rev else base_rev


def _tokenize_inline_latex(text: str) -> list[str]:
    return _INLINE_LATEX_RE.findall(text)


def _mark_inline_diff(old_text: str, new_text: str) -> tuple[str, bool]:
    """Highlight inserted/replaced inline LaTeX tokens using MARK_START/MARK_END."""
    if old_text == new_text:
        return new_text, False
    if not old_text:
        return (f"{MARK_START}{new_text}{MARK_END}", True) if new_text.strip() else (new_text, False)

    old_toks = _tokenize_inline_latex(old_text)
    new_toks = _tokenize_inline_latex(new_text)
    sm = difflib.SequenceMatcher(None, old_toks, new_toks, autojunk=False)

    parts: list[str] = []
    changed = False
    for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
        seg = "".join(new_toks[j1:j2])
        if not seg:
            continue
        if tag in {"replace", "insert"} and seg.strip():
            parts.append(f"{MARK_START}{seg}{MARK_END}")
            changed = True
        else:
            parts.append(seg)

    if not changed:
        return new_text, False

    merged = "".join(parts)
    merged = re.sub(rf"{re.escape(MARK_END)}(\s*){re.escape(MARK_START)}", r"\1", merged)
    return merged, True


def _load_baseline_texts(
    paper_dir: Path,
    root: Path,
    mode: str,
    files: set[str],
) -> dict[str, str]:
    out: dict[str, str] = {}
    if mode in {"review", "turn"}:
        snap_dir = root / mode
        latest_dir = root / "latest"
        for rel in sorted(files):
            snap_file = _safe_snap_file(snap_dir, rel)
            if snap_file and snap_file.is_file():
                out[rel] = _strip_bom(snap_file.read_text(encoding="utf-8", errors="replace"))
                continue
            lat_file = _safe_snap_file(latest_dir, rel)
            if lat_file and lat_file.is_file():
                out[rel] = _strip_bom(lat_file.read_text(encoding="utf-8", errors="replace"))
                continue
            disk_file = (paper_dir / rel).resolve()
            out[rel] = (
                _strip_bom(disk_file.read_text(encoding="utf-8", errors="replace"))
                if disk_file.is_file()
                else ""
            )
    elif mode == "git":
        for rel in sorted(files):
            head_txt = _read_git_head_text(paper_dir, (paper_dir / rel).resolve())
            out[rel] = _strip_bom(head_txt) if head_txt is not None else ""
    return out


_SLICE_ANY_DEPTH_UNSAFE_RE = re.compile(r"\\(?:fi|input|include|newif)(?![A-Za-z])")
_SLICE_TOPLEVEL_DECL_RE = re.compile(
    r"^\s*\\(?:newcommand|renewcommand|providecommand|def|edef|gdef|xdef|let|"
    r"DeclareMathOperator|DeclarePairedDelimiter|newtheorem|declaretheorem|"
    r"newenvironment|renewenvironment|newtcolorbox|renewtcolorbox|DeclareTColorBox|"
    r"definecolor|colorlet|setlist|renewlist|newlist)(?![A-Za-z])"
)
_SLICE_ENV_TOKEN_RE = re.compile(r"\\(begin|end)\{([A-Za-z0-9_*-]+)\}")
_SLICE_OPAQUE_ENVS = frozenset(
    {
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
        "comment",
    }
)


def _slice_baseline_text_for_ranges(
    raw_text: str,
    ranges: list[tuple[int, int]],
    *,
    is_main: bool,
) -> str | None:
    """Keep preamble + balanced top-level windows around touched 1-based line ranges, blanking untouched body lines."""
    if not raw_text:
        return None
    lines = raw_text.splitlines()
    n_lines = len(lines)
    if n_lines <= 2500:
        return None

    if is_main:
        body_start = -1
        body_end = -1
        for idx, ln in enumerate(lines):
            if "\\begin{document}" in ln and "\\begin{document}" in strip_tex_comment(ln):
                body_start = idx + 1
                break
        if body_start < 0:
            return None
        for idx in range(n_lines - 1, body_start - 1, -1):
            ln = lines[idx]
            if "\\end{document}" in ln and "\\end{document}" in strip_tex_comment(ln):
                body_end = idx
                break
        if body_end <= body_start:
            return None
    else:
        body_start = 0
        body_end = n_lines

    body_len = body_end - body_start
    if body_len < 2000:
        return None

    if not ranges:
        # Untouched large file: keep preamble/document shell only
        out_lines = list(lines[:body_start]) + [""] * body_len + list(lines[body_end:])
        return "\n".join(out_lines) + ("\n" if raw_text.endswith("\n") else "")

    depth = 0
    opaque_env: str | None = None
    depth_before = [0] * (body_len + 1)

    for idx in range(body_start, body_end):
        depth_before[idx - body_start] = depth if opaque_env is None else max(depth, 1)
        raw_ln = lines[idx]
        if opaque_env is not None:
            if f"\\end{{{opaque_env}}}" in raw_ln:
                opaque_env = None
                depth = max(0, depth - 1)
            continue
        if "\\" not in raw_ln:
            continue
        code = strip_tex_comment(raw_ln)
        if "\\" not in code:
            continue
        if _SLICE_ANY_DEPTH_UNSAFE_RE.search(code):
            return None
        if depth == 0 and _SLICE_TOPLEVEL_DECL_RE.match(code):
            return None
        if "\\begin{" in code or "\\end{" in code:
            for m in _SLICE_ENV_TOKEN_RE.finditer(code):
                tok_kind, tok_env = m.group(1), m.group(2)
                if tok_kind == "begin":
                    if tok_env in _SLICE_OPAQUE_ENVS:
                        if f"\\end{{{tok_env}}}" in code[m.end() :]:
                            continue
                        depth += 1
                        opaque_env = tok_env
                        break
                    depth += 1
                else:
                    depth -= 1
                    if depth < 0:
                        return None

    depth_before[body_len] = depth
    if depth != 0 or opaque_env is not None:
        return None

    intervals: list[tuple[int, int]] = []
    for r_start, r_end in ranges:
        lo = max(body_start, int(r_start) - 6)
        while lo > body_start and (depth_before[lo - body_start] > 0 or lines[lo - 1].strip() != ""):
            lo -= 1
        hi = min(body_end, int(r_end) + 5)
        while hi < body_end and (depth_before[hi - body_start] > 0 or lines[hi].strip() != ""):
            hi += 1
        intervals.append((lo, hi))

    intervals.sort()
    merged: list[tuple[int, int]] = []
    for lo, hi in intervals:
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))

    kept_body = sum(hi - lo for lo, hi in merged)
    if kept_body > int(body_len * 0.35):
        return None

    out_lines = list(lines[:body_start]) + [""] * body_len + list(lines[body_end:])
    for lo, hi in merged:
        out_lines[lo:hi] = lines[lo:hi]
    return "\n".join(out_lines) + ("\n" if raw_text.endswith("\n") else "")


def _get_baseline_blocks(
    resolved_main: Path,
    active_mode: str,
    baseline_texts: dict[str, str],
) -> list[dict[str, Any]]:
    digest_hash = hashlib.sha1(
        "\0".join(f"{k}:{baseline_texts[k]}" for k in sorted(baseline_texts)).encode("utf-8")
    ).hexdigest()[:16]
    cache_key = (str(resolved_main), active_mode, digest_hash)
    with _BASELINE_BLOCKS_CACHE_LOCK:
        cached = _BASELINE_BLOCKS_CACHE.get(cache_key)
    if cached is not None:
        return cached
    old_blocks = parse_blocks_with_overrides(resolved_main, baseline_texts)
    with _BASELINE_BLOCKS_CACHE_LOCK:
        if len(_BASELINE_BLOCKS_CACHE) >= 8:
            oldest = next(iter(_BASELINE_BLOCKS_CACHE), None)
            if oldest is not None:
                _BASELINE_BLOCKS_CACHE.pop(oldest, None)
        _BASELINE_BLOCKS_CACHE[cache_key] = old_blocks
    return old_blocks


def _map_range_hunk(
    opcodes: list[tuple[str, int, int, int, int]],
    line_start: int,
    line_end: int,
) -> tuple[bool, bool, int, int]:
    """Return (touched, pure_insert, old_line_start, old_line_end) for 1-based [line_start, line_end]."""
    b0 = max(0, line_start - 1)
    b1 = max(b0 + 1, line_end)
    touched = False
    all_insert = True
    old_starts: list[int] = []
    old_ends: list[int] = []

    for tag, i1, i2, j1, j2 in opcodes:
        if j2 <= b0 or j1 >= b1:
            continue
        if tag in {"replace", "insert"}:
            touched = True
            if tag != "insert":
                all_insert = False
            if i2 > i1:
                old_starts.append(i1 + 1)
                old_ends.append(i2)
            else:
                old_starts.append(i1 + 1)
                old_ends.append(i1 + 1)
        elif tag == "equal":
            all_insert = False
            ov_j1 = max(j1, b0)
            ov_j2 = min(j2, b1)
            ov_i1 = i1 + (ov_j1 - j1)
            ov_i2 = i1 + (ov_j2 - j1)
            if ov_i2 > ov_i1:
                old_starts.append(ov_i1 + 1)
                old_ends.append(ov_i2)
            else:
                old_starts.append(ov_i1 + 1)
                old_ends.append(ov_i1 + 1)
        else:
            if i2 > i1:
                old_starts.append(i1 + 1)
                old_ends.append(i2)
            else:
                old_starts.append(i1 + 1)
                old_ends.append(i1 + 1)

    if not touched:
        return False, False, 1, 1
    o_start = min(old_starts) if old_starts else 1
    o_end = max(old_ends) if old_ends else o_start
    return True, all_insert, o_start, o_end


def _collect_block_labels(blk: dict[str, Any] | None) -> set[str]:
    if not isinstance(blk, dict):
        return set()
    out = set(blk.get("labels") or [])
    for ch in blk.get("children") or []:
        if isinstance(ch, dict):
            out.update(_collect_block_labels(ch))
    for rit in blk.get("richItems") or []:
        if isinstance(rit, dict):
            for ch in rit.get("children") or []:
                if isinstance(ch, dict):
                    out.update(_collect_block_labels(ch))
    return out


def _pick_matching_old_block(
    cur: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    cur_sig = (
        _block_plain_text(cur)
        or str(
            cur.get("title")
            or cur.get("caption")
            or cur.get("text")
            or cur.get("tex")
            or cur.get("code")
            or cur.get("rawTex")
            or ""
        )
    )[:400]
    cur_labels = _collect_block_labels(cur)
    cur_line = int(cur.get("lineStart") or 1)
    cur_kind = cur.get("kind")
    cur_env = cur.get("env")
    cur_ordered = cur.get("ordered")
    cur_list_type = cur.get("listType")
    best = candidates[0]
    best_score = -1.0
    for cand in candidates:
        cand_sig = (
            _block_plain_text(cand)
            or str(
                cand.get("title")
                or cand.get("caption")
                or cand.get("text")
                or cand.get("tex")
                or cand.get("code")
                or cand.get("rawTex")
                or ""
            )
        )[:400]
        lbl_bonus = 0.5 if (cur_labels and (cur_labels & _collect_block_labels(cand))) else 0.0
        txt_score = difflib.SequenceMatcher(None, cur_sig, cand_sig).ratio() if (cur_sig or cand_sig) else 0.0
        dist_bonus = 0.05 / (1.0 + abs(cur_line - int(cand.get("lineStart") or 1)))
        struct_bonus = 0.0
        if cur_kind == "list":
            if bool(cur_ordered) == bool(cand.get("ordered")) and cur_list_type == cand.get("listType"):
                struct_bonus = 0.03
        elif cur_env and cur_env == cand.get("env"):
            struct_bonus = 0.03
        score = txt_score + lbl_bonus + dist_bonus + struct_bonus
        if score > best_score:
            best_score = score
            best = cand
    return best


def _strip_diff_markers(s: str) -> str:
    return s.replace(MARK_START, "").replace(MARK_END, "")


def _block_plain_text(blk: dict[str, Any] | None) -> str:
    if not blk:
        return ""
    kind = blk.get("kind")
    if kind == "paragraph":
        return _strip_diff_markers(str(blk.get("text") or ""))
    if kind == "heading":
        return _strip_diff_markers(str(blk.get("title") or ""))
    if kind == "math":
        return str(blk.get("tex") or "")
    if kind == "code":
        parts: list[str] = []
        hdr = _strip_diff_markers(str(blk.get("title") or blk.get("caption") or ""))
        if hdr:
            parts.append(hdr)
        code_body = str(blk.get("code") if blk.get("code") is not None else (blk.get("text") or ""))
        if code_body:
            parts.append(code_body)
        return "\n".join(parts)
    if kind == "list":
        rich_items = blk.get("richItems")
        if isinstance(rich_items, list) and rich_items:
            parts = []
            for rit in rich_items:
                if not isinstance(rit, dict):
                    parts.append(f"• {_strip_diff_markers(str(rit))}")
                    continue
                marker = _strip_diff_markers(str(rit.get("marker") or "")).strip()
                has_custom = bool(rit.get("hasCustomMarker")) or (
                    "hasCustomMarker" not in rit and bool(marker)
                )
                prefix = marker if has_custom else "•"
                txt = _strip_diff_markers(str(rit.get("text") or ""))
                if txt or has_custom:
                    parts.append(f"{prefix} {txt}".strip())
                for ch in rit.get("children") or []:
                    if not isinstance(ch, dict):
                        continue
                    if ch.get("kind") == "math":
                        parts.append(f"$$ {ch.get('tex') or ''} $$")
                    else:
                        ch_txt = _block_plain_text(ch)
                        if ch_txt:
                            parts.append(ch_txt)
            return "\n".join(p for p in parts if p)
        return "\n".join(f"• {_strip_diff_markers(str(it))}" for it in (blk.get("items") or []))
    if kind in {"theorem", "abstract", "callout", "quote"}:
        parts = []
        if kind == "callout" and blk.get("title"):
            parts.append(_strip_diff_markers(str(blk.get("title") or "")))
        for ch in blk.get("children") or []:
            if not isinstance(ch, dict):
                continue
            ck = ch.get("kind")
            if ck == "math":
                parts.append(f"$$ {ch.get('tex') or ''} $$")
            else:
                ch_txt = _block_plain_text(ch)
                if ch_txt:
                    parts.append(ch_txt)
        if not parts and blk.get("text"):
            parts.append(_strip_diff_markers(str(blk.get("text") or "")))
        return "\n".join(p for p in parts if p)
    if kind == "tikz":
        return str(blk.get("rawTex") or "")
    if kind == "figure":
        parts = []
        cap = _strip_diff_markers(str(blk.get("caption") or ""))
        if cap:
            parts.append(cap)
        for ch in blk.get("children") or []:
            ch_txt = _block_plain_text(ch)
            if ch_txt:
                parts.append(ch_txt)
        return "\n".join(parts)
    if kind == "table":
        parts = [_strip_diff_markers(str(blk.get("caption") or ""))]
        for row in blk.get("rows") or []:
            row_txt = " | ".join(_strip_diff_markers(str(c.get("text") or "")) for c in (row.get("cells") or []))
            if row_txt:
                parts.append(row_txt)
        return "\n".join(p for p in parts if p)
    if kind == "algorithm":
        parts = [_strip_diff_markers(str(blk.get("caption") or ""))]
        for ln in blk.get("lines") or []:
            kw = str(ln.get("keyword") or "").strip()
            txt = _strip_diff_markers(str(ln.get("text") or ""))
            parts.append(f"{kw} {txt}".strip() if kw else txt)
        return "\n".join(p for p in parts if p)
    return ""


def _build_diff_segments(old_text: str, new_text: str) -> list[dict[str, str]]:
    old_toks = _tokenize_inline_latex(old_text)
    new_toks = _tokenize_inline_latex(new_text)
    sm = difflib.SequenceMatcher(None, old_toks, new_toks, autojunk=False)
    segs: list[dict[str, str]] = []

    def push(op: str, text: str) -> None:
        if not text:
            return
        if segs and segs[-1]["op"] == op:
            segs[-1]["text"] += text
        else:
            segs.append({"op": op, "text": text})

    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            push("eq", "".join(new_toks[j1:j2]))
        elif tag == "delete":
            push("del", "".join(old_toks[i1:i2]))
        elif tag == "insert":
            push("ins", "".join(new_toks[j1:j2]))
        elif tag == "replace":
            push("del", "".join(old_toks[i1:i2]))
            push("ins", "".join(new_toks[j1:j2]))
    return segs


def _norm_raw_tex(raw: str) -> str:
    cleaned = "\n".join(strip_tex_comment(ln) for ln in str(raw or "").splitlines())
    return re.sub(r"\s+", " ", cleaned).strip()


def _annotate_children(
    new_children: list[dict[str, Any]],
    old_children: list[dict[str, Any]],
    parent_is_new: bool,
) -> bool:
    any_changed = parent_is_new or len(old_children) != len(new_children)
    for idx, ch in enumerate(new_children):
        if not isinstance(ch, dict):
            continue
        old_ch = (
            old_children[idx]
            if idx < len(old_children)
            and isinstance(old_children[idx], dict)
            and old_children[idx].get("kind") == ch.get("kind")
            else None
        )
        if _annotate_block(ch, old_ch):
            if ch.get("kind") in {"math", "code", "tikz"}:
                ch["changed"] = True
            any_changed = True
    return any_changed


def _annotate_block(cur: dict[str, Any], old: dict[str, Any] | None) -> bool:
    """Mutate `cur` with inline diff markers and return True iff rendered content actually differs."""
    kind = cur.get("kind")

    if kind == "paragraph":
        old_txt = (old or {}).get("text", "")
        marked, changed = _mark_inline_diff(old_txt, cur.get("text", ""))
        if changed:
            cur["text"] = marked
        return changed

    if kind == "heading":
        old_title = (old or {}).get("title", "")
        marked, changed = _mark_inline_diff(old_title, cur.get("title", ""))
        if changed:
            cur["title"] = marked
        return changed

    if kind == "math":
        return old is None or cur.get("tex", "") != old.get("tex", "")

    if kind == "code":
        if old is None:
            return True
        old_code = str(old.get("code") if old.get("code") is not None else (old.get("text") or ""))
        new_code = str(cur.get("code") if cur.get("code") is not None else (cur.get("text") or ""))
        any_changed = old_code != new_code or str(old.get("language") or "") != str(cur.get("language") or "")
        if cur.get("title") or old.get("title"):
            marked_t, t_chg = _mark_inline_diff(str(old.get("title") or ""), str(cur.get("title") or ""))
            if t_chg:
                cur["title"] = marked_t
                any_changed = True
        if cur.get("caption") or old.get("caption"):
            marked_c, c_chg = _mark_inline_diff(str(old.get("caption") or ""), str(cur.get("caption") or ""))
            if c_chg:
                cur["caption"] = marked_c
                any_changed = True
        return any_changed

    if kind == "list":
        old_items = (old or {}).get("items") or []
        new_items = cur.get("items") or []
        any_changed = old is None or len(old_items) != len(new_items)
        out_items: list[str] = []
        for idx, item in enumerate(new_items):
            prev_item = old_items[idx] if idx < len(old_items) else ""
            marked, chg = _mark_inline_diff(prev_item, item)
            out_items.append(marked)
            if chg:
                any_changed = True
        if any_changed and new_items:
            cur["items"] = out_items

        new_rich = cur.get("richItems")
        old_rich = (old or {}).get("richItems")
        if isinstance(new_rich, list):
            old_rich_list = old_rich if isinstance(old_rich, list) else []
            if old is None or len(old_rich_list) != len(new_rich):
                any_changed = True
            for idx, rit in enumerate(new_rich):
                if not isinstance(rit, dict):
                    continue
                prev_rit = (
                    old_rich_list[idx]
                    if idx < len(old_rich_list) and isinstance(old_rich_list[idx], dict)
                    else None
                )
                if prev_rit is not None:
                    prev_txt = str(prev_rit.get("text") or "")
                    if (
                        str(rit.get("marker") or "") != str(prev_rit.get("marker") or "")
                        or bool(rit.get("hasCustomMarker")) != bool(prev_rit.get("hasCustomMarker"))
                    ):
                        any_changed = True
                elif old is not None and not old_rich_list and idx < len(old_items):
                    prev_txt = str(old_items[idx])
                else:
                    prev_txt = ""
                cur_txt = str(rit.get("text") or "")
                marked_txt, txt_chg = _mark_inline_diff(prev_txt, cur_txt)
                if txt_chg:
                    rit["text"] = marked_txt
                    any_changed = True
                new_ch = rit.get("children") or []
                old_ch = (prev_rit or {}).get("children") or []
                if new_ch or old_ch:
                    if _annotate_children(new_ch, old_ch, parent_is_new=(prev_rit is None)):
                        any_changed = True
        elif isinstance(old_rich, list) and old_rich:
            any_changed = True
        return any_changed

    if kind in {"theorem", "abstract", "callout", "quote"}:
        old_children = (old or {}).get("children") or []
        new_children = cur.get("children") or []
        any_changed = False
        if kind == "callout":
            old_t = (old or {}).get("title", "")
            marked_t, t_chg = _mark_inline_diff(old_t, cur.get("title", ""))
            if t_chg:
                cur["title"] = marked_t
                any_changed = True
        if new_children or old_children:
            if _annotate_children(new_children, old_children, parent_is_new=(old is None)):
                any_changed = True
        elif old is None:
            any_changed = True
        if not new_children and (cur.get("text") or (old or {}).get("text")):
            marked_q, q_chg = _mark_inline_diff(str((old or {}).get("text") or ""), str(cur.get("text") or ""))
            if q_chg:
                cur["text"] = marked_q
                any_changed = True
        return any_changed

    if kind == "tikz":
        return old is None or cur.get("tikzHash") != old.get("tikzHash")

    if kind == "hr":
        return False

    if kind == "figure":
        old_cap = (old or {}).get("caption", "")
        marked, chg = _mark_inline_diff(old_cap, cur.get("caption", ""))
        if chg:
            cur["caption"] = marked
        imgs_changed = old is None or (cur.get("images") or []) != (old.get("images") or [])
        subfigs_changed = old is not None and (cur.get("subfigures") or []) != (old.get("subfigures") or [])
        tikz_changed = old is not None and (cur.get("tikzHash") or "") != (old.get("tikzHash") or "")
        children_changed = False
        new_children = cur.get("children") or []
        old_children = (old or {}).get("children") or []
        if new_children or old_children:
            children_changed = _annotate_children(new_children, old_children, parent_is_new=(old is None))
        raw_changed = old is not None and _norm_raw_tex(cur.get("rawTex", "")) != _norm_raw_tex(old.get("rawTex", ""))
        return chg or imgs_changed or subfigs_changed or tikz_changed or children_changed or raw_changed

    if kind == "table":
        any_changed = False
        old_cap = (old or {}).get("caption", "")
        marked_cap, cap_chg = _mark_inline_diff(old_cap, cur.get("caption", ""))
        if cap_chg:
            cur["caption"] = marked_cap
            any_changed = True
        old_rows = (old or {}).get("rows") or []
        new_rows = cur.get("rows") or []
        if old is None or len(old_rows) != len(new_rows):
            any_changed = True
        for r_idx, row in enumerate(new_rows):
            old_cells = (old_rows[r_idx].get("cells") or []) if r_idx < len(old_rows) else []
            for c_idx, cell in enumerate(row.get("cells") or []):
                prev_txt = old_cells[c_idx].get("text", "") if c_idx < len(old_cells) else ""
                marked_cell, cell_chg = _mark_inline_diff(prev_txt, cell.get("text", ""))
                if cell_chg:
                    cell["text"] = marked_cell
                    any_changed = True
        return any_changed

    if kind == "algorithm":
        any_changed = False
        old_cap = (old or {}).get("caption", "")
        marked_cap, cap_chg = _mark_inline_diff(old_cap, cur.get("caption", ""))
        if cap_chg:
            cur["caption"] = marked_cap
            any_changed = True
        old_lines = (old or {}).get("lines") or []
        new_lines = cur.get("lines") or []
        if old is None or len(old_lines) != len(new_lines):
            any_changed = True
        for l_idx, ln in enumerate(new_lines):
            prev_ln = old_lines[l_idx].get("text", "") if l_idx < len(old_lines) else ""
            marked_ln, ln_chg = _mark_inline_diff(prev_ln, ln.get("text", ""))
            if ln_chg:
                ln["text"] = marked_ln
                any_changed = True
        return any_changed

    return False


def _fast_line_opcodes(
    old_lines: list[str],
    new_lines: list[str],
) -> list[tuple[str, int, int, int, int]]:
    """Compute line opcodes quickly by trimming exact matching prefix/suffix before SequenceMatcher."""
    n_old = len(old_lines)
    n_new = len(new_lines)
    if n_old == 0 and n_new == 0:
        return []

    p = 0
    p_limit = min(n_old, n_new)
    while p < p_limit and old_lines[p] == new_lines[p]:
        p += 1
    if p == n_old and p == n_new:
        return [("equal", 0, n_old, 0, n_new)]

    s = 0
    s_limit = min(n_old - p, n_new - p)
    while s < s_limit and old_lines[n_old - 1 - s] == new_lines[n_new - 1 - s]:
        s += 1

    old_end = n_old - s
    new_end = n_new - s
    old_mid = old_lines[p:old_end]
    new_mid = new_lines[p:new_end]

    if not old_mid and not new_mid:
        return [("equal", 0, n_old, 0, n_new)]

    ops: list[tuple[str, int, int, int, int]] = []
    if p > 0:
        ops.append(("equal", 0, p, 0, p))

    if not old_mid:
        ops.append(("insert", p, p, p, new_end))
    elif not new_mid:
        ops.append(("delete", p, old_end, p, p))
    else:
        use_autojunk = (len(old_mid) + len(new_mid)) > 1500
        sm = difflib.SequenceMatcher(None, old_mid, new_mid, autojunk=use_autojunk)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            ni1, ni2, nj1, nj2 = i1 + p, i2 + p, j1 + p, j2 + p
            if tag == "equal" and ops and ops[-1][0] == "equal":
                prev = ops[-1]
                ops[-1] = ("equal", prev[1], ni2, prev[3], nj2)
            else:
                ops.append((tag, ni1, ni2, nj1, nj2))

    if s > 0:
        if ops and ops[-1][0] == "equal":
            prev = ops[-1]
            ops[-1] = ("equal", prev[1], n_old, prev[3], n_new)
        else:
            ops.append(("equal", old_end, n_old, new_end, n_new))

    return ops


def annotate_paper_diff(
    data_dir: Path,
    main_tex: Path,
    parsed: dict[str, Any],
    requested_mode: str | None = None,
    manual_git: bool = False,
) -> dict[str, Any]:
    """Compare parsed paper blocks against the active baseline and annotate changed blocks inline."""
    resolved_main = main_tex.resolve()
    paper_dir = resolved_main.parent.resolve()
    root = _baseline_root(data_dir, paper_dir)
    meta = _load_meta(root, paper_dir, resolved_main)
    meta = _sync_newer_sqlite_review(data_dir, paper_dir, resolved_main, root, meta)

    available: list[str] = []
    if _dir_has_files(root / "turn"):
        available.append("turn")
    if _dir_has_files(root / "review"):
        available.append("review")
    if manual_git and requested_mode != "git":
        if _git_exe() and any((p / ".git").exists() for p in (paper_dir, *paper_dir.parents)):
            if not available:
                available.append("none")
            available.append("git")
    elif _git_repo_root(paper_dir) is not None:
        available.append("git")

    def _pick_auto() -> str:
        if "turn" in available:
            return "turn"
        if "review" in available:
            return "review"
        if "git" in available and not manual_git:
            return "git"
        return "none"

    req = requested_mode.strip().lower() if isinstance(requested_mode, str) and requested_mode.strip() else None
    if req in _VALID_MODES:
        meta["preferredMode"] = req
        _atomic_write_json(root / "meta.json", meta)

    pref = str(meta.get("preferredMode") or "auto").lower()
    if req in {"review", "turn", "git"} and req in available:
        active_mode = req
    elif pref in available and not (manual_git and pref == "git"):
        active_mode = pref
    else:
        active_mode = _pick_auto()

    base_meta = {
        "mode": active_mode,
        "modeLabel": _MODE_LABELS.get(active_mode, active_mode),
        "availableModes": available,
        "changedBlockIds": [],
        "changedCount": 0,
        "aiRevision": int(meta.get("aiRevision") or 0),
        "lastAiEditAt": meta.get("lastAiEditAt"),
        "reviewMarkedAt": meta.get("reviewMarkedAt"),
    }

    cur_figs = collect_paper_figure_states(resolved_main, compute_sha1=True)
    if cur_figs:
        parsed["figureRevs"] = _figure_states_to_revs(cur_figs)
    else:
        parsed["figureRevs"] = {}

    if active_mode == "none":
        parsed["diff"] = base_meta
        return parsed

    blocks: list[dict[str, Any]] = parsed.get("blocks") or []
    files = {str(b.get("file")) for b in blocks if b.get("file")}
    if not files:
        parsed["diff"] = base_meta
        return parsed

    changed_fig_rels: set[str] = set()
    if cur_figs:
        if active_mode in {"review", "turn"}:
            base_figs = _load_figure_manifest(root / active_mode)
            if base_figs is not None:
                for rel, cur_info in cur_figs.items():
                    prev_info = base_figs.get(rel)
                    if prev_info is None:
                        continue
                    prev_exists = bool(prev_info.get("exists", True))
                    cur_exists = bool(cur_info.get("exists"))
                    if cur_exists != prev_exists:
                        changed_fig_rels.add(rel)
                    elif (
                        cur_exists
                        and cur_info.get("sha1")
                        and prev_info.get("sha1")
                        and cur_info["sha1"] != prev_info["sha1"]
                    ):
                        changed_fig_rels.add(rel)
        elif active_mode == "git":
            changed_fig_rels = _git_changed_figure_rels(paper_dir, cur_figs)

    baseline_texts = _load_baseline_texts(paper_dir, root, active_mode, files)

    opcodes_by_file: dict[str, list[tuple[str, int, int, int, int]]] = {}
    any_file_diff = False
    for rel in sorted(files):
        disk_file = (paper_dir / rel).resolve()
        new_lines = (
            _strip_bom(disk_file.read_text(encoding="utf-8", errors="replace")).splitlines()
            if disk_file.is_file()
            else []
        )
        old_lines = _strip_bom(baseline_texts.get(rel, "")).splitlines()
        if new_lines == old_lines:
            continue
        ops = _fast_line_opcodes(old_lines, new_lines)
        if any(tag in {"replace", "insert"} for tag, *_ in ops):
            opcodes_by_file[rel] = ops
            any_file_diff = True

    if not any_file_diff and not changed_fig_rels:
        parsed["diff"] = base_meta
        return parsed

    touched_by_idx: dict[int, tuple[bool, int, int]] = {}
    needed_old_ranges: dict[str, list[tuple[int, int]]] = {}
    if any_file_diff:
        for idx, blk in enumerate(blocks):
            if blk.get("kind") == "bibliography":
                continue
            rel = str(blk.get("file") or "")
            ops = opcodes_by_file.get(rel)
            if not ops:
                continue
            l_start = int(blk.get("lineStart") or 1)
            l_end = int(blk.get("lineEnd") or l_start)
            touched, pure_insert, o_start, o_end = _map_range_hunk(ops, l_start, l_end)
            if touched:
                touched_by_idx[idx] = (pure_insert, o_start, o_end)
                if not pure_insert:
                    needed_old_ranges.setdefault(rel, []).append((o_start, o_end))

    old_index: dict[tuple[str, str], list[dict[str, Any]]] = {}
    if needed_old_ranges:
        sliced_texts: dict[str, str] | None = None
        any_sliced = False
        candidate_sliced: dict[str, str] = {}
        for rel, b_txt in baseline_texts.items():
            s_txt = _slice_baseline_text_for_ranges(
                b_txt,
                needed_old_ranges.get(rel, []),
                is_main=(rel == resolved_main.name),
            )
            if s_txt is not None:
                candidate_sliced[rel] = s_txt
                any_sliced = True
            else:
                candidate_sliced[rel] = b_txt
        if any_sliced:
            sliced_texts = candidate_sliced
            old_blocks = parse_blocks_with_overrides(resolved_main, sliced_texts)
        else:
            old_blocks = _get_baseline_blocks(resolved_main, active_mode, baseline_texts)
        for ob in old_blocks:
            ok = (str(ob.get("file") or ""), str(ob.get("kind") or ""))
            old_index.setdefault(ok, []).append(ob)

    changed_ids: list[str] = []
    for idx, blk in enumerate(blocks):
        kind = blk.get("kind")
        if kind == "bibliography":
            continue
        rel = str(blk.get("file") or "")
        blk_marked = False
        hit_info = touched_by_idx.get(idx)
        if hit_info is not None:
            pure_insert, o_start, o_end = hit_info
            matched_old: dict[str, Any] | None = None
            if not pure_insert:
                cands = [
                    ob
                    for ob in old_index.get((rel, str(kind)), [])
                    if int(ob.get("lineEnd") or 1) >= o_start and int(ob.get("lineStart") or 1) <= o_end
                ]
                matched_old = _pick_matching_old_block(blk, cands)

            if _annotate_block(blk, matched_old):
                blk["changed"] = True
                blk["changeType"] = "inserted" if matched_old is None else "modified"
                if matched_old is not None:
                    old_plain = _block_plain_text(matched_old)
                    new_plain = _block_plain_text(blk)
                    if old_plain != new_plain and (old_plain or new_plain):
                        blk["diffCompare"] = _build_diff_segments(old_plain, new_plain)
                changed_ids.append(str(blk.get("id")))
                blk_marked = True

        if kind == "figure" and changed_fig_rels:
            blk_changed_imgs = [img for img in (blk.get("images") or []) if img in changed_fig_rels]
            if blk_changed_imgs:
                blk["changedImages"] = blk_changed_imgs
                if not blk_marked:
                    blk["changed"] = True
                    blk["changeType"] = "modified"
                    changed_ids.append(str(blk.get("id")))

    base_meta["changedBlockIds"] = changed_ids
    base_meta["changedCount"] = len(changed_ids)
    parsed["diff"] = base_meta
    return parsed


def _match_blocks_in_hunk(
    new_blocks: list[dict[str, Any]],
    old_blocks: list[dict[str, Any]],
    j1: int,
    j2: int,
    i1: int,
    i2: int,
) -> dict[str, dict[str, Any]]:
    """1-to-1 match current blocks to baseline blocks within a hunk by labels, text similarity, and position."""
    if not new_blocks or not old_blocks:
        return {}
    j_span = max(1, j2 - j1)
    i_span = max(1, i2 - i1)

    def _sig(b: dict[str, Any]) -> str:
        s = _block_plain_text(b)
        if not s:
            s = str(b.get("rawTex") or "")
        return s[:400]

    def _rel_pos(b: dict[str, Any], base: int, span: int) -> float:
        s0 = max(0, int(b.get("lineStart") or 1) - 1)
        s1 = max(s0 + 1, int(b.get("lineEnd") or (s0 + 1)))
        return (0.5 * (s0 + s1) - base) / span

    scored: list[tuple[float, int, int]] = []
    new_sigs = [_sig(nb) for nb in new_blocks]
    old_sigs = [_sig(ob) for ob in old_blocks]
    new_labels = [_collect_block_labels(nb) for nb in new_blocks]
    old_labels = [_collect_block_labels(ob) for ob in old_blocks]

    for ni, nb in enumerate(new_blocks):
        npos = _rel_pos(nb, j1, j_span)
        for oi, ob in enumerate(old_blocks):
            opos = _rel_pos(ob, i1, i_span)
            lbl_bonus = 0.5 if (new_labels[ni] and (new_labels[ni] & old_labels[oi])) else 0.0
            txt_sim = (
                difflib.SequenceMatcher(None, new_sigs[ni], old_sigs[oi]).ratio()
                if (new_sigs[ni] or old_sigs[oi])
                else 0.0
            )
            pos_sim = max(0.0, 1.0 - abs(npos - opos))
            score = txt_sim + lbl_bonus + 0.15 * pos_sim
            scored.append((score, ni, oi))

    scored.sort(key=lambda t: t[0], reverse=True)
    matched: dict[str, dict[str, Any]] = {}
    used_n: set[int] = set()
    used_o: set[int] = set()
    for _score, ni, oi in scored:
        if ni in used_n or oi in used_o:
            continue
        used_n.add(ni)
        used_o.add(oi)
        matched[str(new_blocks[ni].get("id") or "")] = old_blocks[oi]
    return matched


def revert_block_to_baseline(
    data_dir: Path,
    main_tex: Path,
    parsed: dict[str, Any],
    block_id: str,
    requested_mode: str | None = None,
    expected_raw_tex: str | None = None,
    manual_git: bool = False,
) -> dict[str, Any]:
    """Safely revert a single changed block's .tex lines back to the active diff baseline."""
    resolved_main = main_tex.resolve()
    paper_dir = resolved_main.parent.resolve()
    root = _baseline_root(data_dir, paper_dir)
    annotate_paper_diff(
        data_dir,
        resolved_main,
        parsed,
        requested_mode=requested_mode,
        manual_git=manual_git,
    )
    active_mode = str((parsed.get("diff") or {}).get("mode") or "none")
    if active_mode not in {"turn", "review", "git"}:
        return {"ok": False, "error": "当前没有可用的修改基线"}

    blk = next((b for b in (parsed.get("blocks") or []) if str(b.get("id")) == str(block_id)), None)
    if blk is None:
        return {"ok": False, "error": f"未找到目标段落块: {block_id}"}
    if expected_raw_tex is not None and str(blk.get("rawTex") or "") != expected_raw_tex:
        return {"ok": False, "error": "文件内容已变化，请刷新后再试"}

    rel = str(blk.get("file") or "")
    if not rel:
        return {"ok": False, "error": "目标块缺少源文件路径"}
    disk_file = (paper_dir / rel).resolve()
    try:
        disk_file.relative_to(paper_dir)
    except ValueError:
        return {"ok": False, "error": "目标文件不在论文目录内"}
    if not disk_file.is_file() or disk_file.suffix.lower() != ".tex":
        return {"ok": False, "error": f"不支持回滚该文件: {rel}"}

    all_blocks: list[dict[str, Any]] = parsed.get("blocks") or []
    all_files = {str(b.get("file")) for b in all_blocks if b.get("file")}
    all_files.add(rel)
    baseline_texts = _load_baseline_texts(paper_dir, root, active_mode, all_files)
    old_text = baseline_texts.get(rel)
    if old_text is None:
        return {"ok": False, "error": "未找到该文件的基线快照"}

    try:
        raw_bytes = disk_file.read_bytes()
    except OSError as exc:
        return {"ok": False, "error": f"读取目标文件失败: {exc}"}
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    payload_bytes = raw_bytes[3:] if has_bom else raw_bytes
    try:
        new_raw = payload_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return {"ok": False, "error": "该文件不是 UTF-8 编码，为避免乱码已取消自动撤销"}

    eol = "\r\n" if b"\r\n" in payload_bytes else "\n"
    trailing_nl = new_raw.endswith("\r\n") or new_raw.endswith("\n")
    old_text_clean = _strip_bom(old_text)
    old_lines = old_text_clean.splitlines()
    new_lines = new_raw.splitlines()
    if old_lines == new_lines:
        if blk.get("changedImages"):
            return {"ok": False, "error": "该块仅修改了外部图片文件，不支持从文本基线撤销"}
        return {"ok": False, "error": "该文件相对基线没有可撤销的文本改动"}

    b0 = max(0, int(blk.get("lineStart") or 1) - 1)
    b1 = min(len(new_lines), max(b0 + 1, int(blk.get("lineEnd") or (b0 + 1))))
    if b0 >= len(new_lines) or b1 <= b0:
        return {"ok": False, "error": "目标块行号超出文件范围，请刷新后再试"}

    ops = _fast_line_opcodes(old_lines, new_lines)
    hit_ops = [op for op in ops if op[0] != "equal" and not (op[4] <= b0 or op[3] >= b1)]
    if not hit_ops:
        if blk.get("changedImages"):
            return {"ok": False, "error": "该块仅修改了外部图片文件，不支持从文本基线撤销"}
        return {"ok": False, "error": "该块相对基线没有可撤销的文本改动"}

    file_blocks = [
        b for b in all_blocks
        if str(b.get("file") or "") == rel and b.get("kind") != "bibliography"
    ]
    touched, pure_insert, _o_start, _o_end = _map_range_hunk(ops, b0 + 1, b1)
    if not touched:
        if blk.get("changedImages"):
            return {"ok": False, "error": "该块仅修改了外部图片文件，不支持从文本基线撤销"}
        return {"ok": False, "error": "该块相对基线没有可撤销的文本改动"}

    def _pure_insert_remove() -> tuple[list[str] | None, int, int, str | None]:
        cand_lines = new_lines[:b0] + new_lines[b1:]
        if len(file_blocks) > 1 and not any(ln.strip() for ln in cand_lines):
            return None, 0, 0, "安全保护：撤销范围将清空多块文件，已取消自动撤销"
        if old_text_clean != "" and not any(ln.strip() for ln in cand_lines):
            return None, 0, 0, "安全保护：目标块范围覆盖了整个非空基线文件，已取消自动撤销"
        return cand_lines, b1 - b0, 0, None

    out_lines: list[str]
    reverted_new = 0
    reverted_old = 0

    if old_text_clean == "" or pure_insert:
        cand_lines, reverted_new, reverted_old, err = _pure_insert_remove()
        if err is not None or cand_lines is None:
            return {"ok": False, "error": err or "撤销失败"}
        out_lines = cand_lines
    else:
        old_blocks = _get_baseline_blocks(resolved_main, active_mode, baseline_texts)
        h_i1 = min(op[1] for op in hit_ops)
        h_i2 = max(op[2] for op in hit_ops)
        h_j1 = min(op[3] for op in hit_ops)
        h_j2 = max(op[4] for op in hit_ops)
        o_lo = h_i1 + 1
        o_hi = max(o_lo, h_i2)
        n_lo = h_j1 + 1
        n_hi = max(n_lo, h_j2)

        kind = str(blk.get("kind") or "")
        old_same_kind = [
            ob for ob in old_blocks
            if str(ob.get("file") or "") == rel
            and str(ob.get("kind") or "") == kind
            and int(ob.get("lineEnd") or 1) >= o_lo
            and int(ob.get("lineStart") or 1) <= o_hi
        ]
        new_same_kind = [
            nb for nb in file_blocks
            if str(nb.get("kind") or "") == kind
            and int(nb.get("lineEnd") or 1) >= n_lo
            and int(nb.get("lineStart") or 1) <= n_hi
        ]
        matched_map = _match_blocks_in_hunk(new_same_kind, old_same_kind, h_j1, h_j2, h_i1, h_i2)
        matched_old = matched_map.get(str(blk.get("id") or ""))

        if matched_old is not None:
            o0 = max(0, int(matched_old.get("lineStart") or 1) - 1)
            o1 = min(len(old_lines), max(o0 + 1, int(matched_old.get("lineEnd") or (o0 + 1))))
            if new_lines[b0:b1] == old_lines[o0:o1]:
                if blk.get("changedImages"):
                    return {"ok": False, "error": "该块仅修改了外部图片文件，不支持从文本基线撤销"}
                return {"ok": False, "error": "该块相对基线没有可撤销的文本改动"}
            out_lines = new_lines[:b0] + old_lines[o0:o1] + new_lines[b1:]
            reverted_new = b1 - b0
            reverted_old = o1 - o0
        elif all(b0 <= op[3] and op[4] <= b1 for op in hit_ops):
            # Safe hunk fallback: every overlapping opcode lies strictly inside [b0, b1).
            hit_set = set(hit_ops)
            out_lines = []
            for op in ops:
                _tag, i1, i2, j1, j2 = op
                if op in hit_set:
                    out_lines.extend(old_lines[i1:i2])
                    reverted_old += i2 - i1
                    reverted_new += j2 - j1
                else:
                    out_lines.extend(new_lines[j1:j2])
        else:
            # Check if every old block in the merged hunk is already accounted for by OTHER current blocks.
            old_all_hunk = [
                ob for ob in old_blocks
                if str(ob.get("file") or "") == rel
                and ob.get("kind") != "bibliography"
                and int(ob.get("lineEnd") or 1) >= o_lo
                and int(ob.get("lineStart") or 1) <= o_hi
            ]
            other_new_hunk = [
                nb for nb in file_blocks
                if str(nb.get("id") or "") != str(blk.get("id") or "")
                and int(nb.get("lineEnd") or 1) >= n_lo
                and int(nb.get("lineStart") or 1) <= n_hi
            ]
            all_old_accounted = True
            for okind in {str(ob.get("kind") or "") for ob in old_all_hunk}:
                o_k = [ob for ob in old_all_hunk if str(ob.get("kind") or "") == okind]
                n_k = [nb for nb in other_new_hunk if str(nb.get("kind") or "") == okind]
                m_k = _match_blocks_in_hunk(n_k, o_k, h_j1, h_j2, h_i1, h_i2)
                if len(m_k) < len(o_k):
                    all_old_accounted = False
                    break
            if all_old_accounted:
                cand_lines, reverted_new, reverted_old, err = _pure_insert_remove()
                if err is not None or cand_lines is None:
                    return {"ok": False, "error": err or "撤销失败"}
                out_lines = cand_lines
            else:
                return {
                    "ok": False,
                    "error": "该块与相邻改动合并在同一变更区间且无法唯一定位基线块，为避免误伤相邻修改已取消自动撤销",
                }

    rebuilt = (eol.join(out_lines) + (eol if trailing_nl else "")) if out_lines else ""
    out_bytes = (b"\xef\xbb\xbf" if has_bom else b"") + rebuilt.encode("utf-8")
    _atomic_write_bytes(disk_file, out_bytes)

    # Sync latest snapshot for this file so the revert itself is not misclassified as a new edit
    lat_dst = _safe_snap_file(root / "latest", rel)
    if lat_dst:
        _atomic_write_bytes(lat_dst, out_bytes)

    return {
        "ok": True,
        "revertedFile": rel,
        "linesReplaced": reverted_new,
        "linesRestored": reverted_old,
    }
