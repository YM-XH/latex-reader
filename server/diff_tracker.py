"""Snapshot tracking, Git HEAD fallback, and LaTeX-aware inline diff annotation."""

from __future__ import annotations

from datetime import datetime, timezone
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from typing import Any
import zlib

from latex_parser import collect_paper_tex_files, parse_blocks_with_overrides

MARK_START = "\uE002"
MARK_END = "\uE003"

_MODE_LABELS = {
    "review": "自上次审阅",
    "turn": "最近一次 AI 修改",
    "git": "相对 Git HEAD",
    "none": "无对比基线",
}
_VALID_MODES = {"auto", "review", "turn", "git"}
_TURN_GAP_SECONDS = 600.0

_GIT_ROOT_CACHE: dict[str, str | None] = {}
_BASELINE_BLOCKS_CACHE: dict[tuple[str, str, str], list[dict[str, Any]]] = {}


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


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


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
    key = str(paper_dir.resolve()).lower()
    if key in _GIT_ROOT_CACHE:
        cached = _GIT_ROOT_CACHE[key]
        return Path(cached) if cached else None
    git_bin = _git_exe()
    if not git_bin:
        _GIT_ROOT_CACHE[key] = None
        return None
    try:
        top = _git_output([git_bin, "-C", str(paper_dir.resolve()), "rev-parse", "--show-toplevel"], 3)
        if top and top.strip():
            root = str(Path(top.strip()).resolve())
            _GIT_ROOT_CACHE[key] = root
            return Path(root)
    except Exception:
        pass
    _GIT_ROOT_CACHE[key] = None
    return None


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


def sync_latest_snapshots(data_dir: Path, main_tex: Path) -> None:
    """Prime or refresh `latest/` snapshots for all .tex files in the paper."""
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
            meta["turnStartedAt"] = _now_iso()
        else:
            t_file = _safe_snap_file(turn_dir, rel)
            if t_file and not t_file.is_file():
                _atomic_write_text(t_file, pre_text)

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

    meta = _load_meta(root, paper_dir, resolved_main)
    meta["preferredMode"] = "auto"
    meta["reviewMarkedAt"] = _now_iso()
    meta["reviewMarkedTs"] = time.time()
    meta["turnStartedAt"] = None
    meta["aiRevision"] = int(meta.get("aiRevision") or 0) + 1
    _atomic_write_json(root / "meta.json", meta)
    return meta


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
    return (
        f"{max_mtime:.6f}:{int(meta.get('aiRevision') or 0)}:"
        f"{meta.get('preferredMode') or 'auto'}:{comments_mtime:.6f}"
    )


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
                out[rel] = snap_file.read_text(encoding="utf-8", errors="replace")
                continue
            lat_file = _safe_snap_file(latest_dir, rel)
            if lat_file and lat_file.is_file():
                out[rel] = lat_file.read_text(encoding="utf-8", errors="replace")
                continue
            disk_file = (paper_dir / rel).resolve()
            out[rel] = disk_file.read_text(encoding="utf-8", errors="replace") if disk_file.is_file() else ""
    elif mode == "git":
        for rel in sorted(files):
            head_txt = _read_git_head_text(paper_dir, (paper_dir / rel).resolve())
            out[rel] = head_txt if head_txt is not None else ""
    return out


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
        elif tag == "equal":
            all_insert = False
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


def _pick_matching_old_block(
    cur: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    cur_sig = str(
        cur.get("title")
        or cur.get("caption")
        or cur.get("text")
        or cur.get("tex")
        or ""
    )[:120]
    best = candidates[0]
    best_score = -1.0
    for cand in candidates:
        cand_sig = str(
            cand.get("title")
            or cand.get("caption")
            or cand.get("text")
            or cand.get("tex")
            or ""
        )[:120]
        score = difflib.SequenceMatcher(None, cur_sig, cand_sig).ratio()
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
    if kind == "list":
        return "\n".join(f"• {_strip_diff_markers(str(it))}" for it in (blk.get("items") or []))
    if kind in {"theorem", "abstract"}:
        parts: list[str] = []
        for ch in blk.get("children") or []:
            ck = ch.get("kind")
            if ck == "paragraph":
                parts.append(_strip_diff_markers(str(ch.get("text") or "")))
            elif ck == "math":
                parts.append(f"$$ {ch.get('tex') or ''} $$")
            elif ck == "list":
                parts.append(_block_plain_text(ch))
        return "\n".join(p for p in parts if p)
    if kind == "figure":
        return _strip_diff_markers(str(blk.get("caption") or ""))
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
        if any_changed:
            cur["items"] = out_items
        return any_changed

    if kind in {"theorem", "abstract"}:
        old_children = (old or {}).get("children") or []
        new_children = cur.get("children") or []
        any_changed = old is None or len(old_children) != len(new_children)
        for idx, ch in enumerate(new_children):
            old_ch = old_children[idx] if idx < len(old_children) and old_children[idx].get("kind") == ch.get("kind") else None
            if ch.get("kind") == "paragraph":
                marked, chg = _mark_inline_diff((old_ch or {}).get("text", ""), ch.get("text", ""))
                if chg:
                    ch["text"] = marked
                    any_changed = True
            elif ch.get("kind") == "list":
                if _annotate_block(ch, old_ch):
                    any_changed = True
            elif ch.get("kind") == "math":
                if old_ch is None or ch.get("tex", "") != old_ch.get("tex", ""):
                    ch["changed"] = True
                    any_changed = True
        return any_changed

    if kind == "figure":
        old_cap = (old or {}).get("caption", "")
        marked, chg = _mark_inline_diff(old_cap, cur.get("caption", ""))
        if chg:
            cur["caption"] = marked
        imgs_changed = old is None or (cur.get("images") or []) != (old.get("images") or [])
        return chg or imgs_changed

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

    if active_mode == "none":
        parsed["diff"] = base_meta
        return parsed

    blocks: list[dict[str, Any]] = parsed.get("blocks") or []
    files = {str(b.get("file")) for b in blocks if b.get("file")}
    if not files:
        parsed["diff"] = base_meta
        return parsed

    baseline_texts = _load_baseline_texts(paper_dir, root, active_mode, files)

    opcodes_by_file: dict[str, list[tuple[str, int, int, int, int]]] = {}
    any_file_diff = False
    for rel in sorted(files):
        disk_file = (paper_dir / rel).resolve()
        new_lines = disk_file.read_text(encoding="utf-8", errors="replace").splitlines() if disk_file.is_file() else []
        old_lines = baseline_texts.get(rel, "").splitlines()
        if new_lines == old_lines:
            continue
        sm = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
        ops = sm.get_opcodes()
        if any(tag in {"replace", "insert"} for tag, *_ in ops):
            opcodes_by_file[rel] = ops
            any_file_diff = True

    if not any_file_diff:
        parsed["diff"] = base_meta
        return parsed

    digest_hash = hashlib.sha1(
        "\0".join(f"{k}:{baseline_texts[k]}" for k in sorted(baseline_texts)).encode("utf-8")
    ).hexdigest()[:16]
    cache_key = (str(resolved_main), active_mode, digest_hash)
    old_blocks = _BASELINE_BLOCKS_CACHE.get(cache_key)
    if old_blocks is None:
        old_blocks = parse_blocks_with_overrides(resolved_main, baseline_texts)
        if len(_BASELINE_BLOCKS_CACHE) >= 8:
            _BASELINE_BLOCKS_CACHE.pop(next(iter(_BASELINE_BLOCKS_CACHE)))
        _BASELINE_BLOCKS_CACHE[cache_key] = old_blocks

    old_index: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for ob in old_blocks:
        ok = (str(ob.get("file") or ""), str(ob.get("kind") or ""))
        old_index.setdefault(ok, []).append(ob)

    changed_ids: list[str] = []
    for blk in blocks:
        kind = blk.get("kind")
        if kind == "bibliography":
            continue
        rel = str(blk.get("file") or "")
        ops = opcodes_by_file.get(rel)
        if not ops:
            continue
        l_start = int(blk.get("lineStart") or 1)
        l_end = int(blk.get("lineEnd") or l_start)
        touched, pure_insert, o_start, o_end = _map_range_hunk(ops, l_start, l_end)
        if not touched:
            continue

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

    base_meta["changedBlockIds"] = changed_ids
    base_meta["changedCount"] = len(changed_ids)
    parsed["diff"] = base_meta
    return parsed
