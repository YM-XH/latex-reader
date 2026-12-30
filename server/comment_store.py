"""Sidecar comment storage and active paper state management."""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

COMMENTS_FILENAME = ".latex-reader-comments.json"
DEFAULT_DATA_DIR = Path.home() / ".local" / "share" / "latex-reader"
_WRITE_LOCKS = tuple(threading.Lock() for _ in range(64))


def _path_lock(path: Path) -> threading.Lock:
    key = str(path.resolve()).lower()
    return _WRITE_LOCKS[hash(key) & 63]


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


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


def _comments_file(paper_dir: Path) -> Path:
    return paper_dir.resolve() / COMMENTS_FILENAME


def _load_comments_doc(paper_dir: Path) -> dict[str, Any]:
    path = _comments_file(paper_dir)
    if not path.is_file():
        return {"comments": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("comments"), list):
            return data
    except (ValueError, OSError) as exc:
        raise ValueError(f"Cannot safely read comments: {path}") from exc
    raise ValueError(f"Invalid comment file: {path}")


def list_comments(paper_dir: Path, status: str | None = None) -> list[dict[str, Any]]:
    items = _load_comments_doc(paper_dir)["comments"]
    if status in {"open", "resolved"}:
        return [c for c in items if c.get("status") == status]
    return items


def add_comment(
    paper_dir: Path,
    file: str,
    line_start: int,
    line_end: int,
    block_id: str,
    quote: str,
    note: str,
    section_hint: str = "",
) -> dict[str, Any]:
    doc = _load_comments_doc(paper_dir)
    now = _now_iso()
    item = {
        "id": f"c_{secrets.token_hex(4)}",
        "status": "open",
        "file": file,
        "lineStart": int(line_start),
        "lineEnd": int(line_end),
        "blockId": block_id,
        "quote": quote.strip(),
        "note": note.strip(),
        "replies": [],
        "createdAt": now,
        "updatedAt": now,
    }
    if section_hint.strip():
        item["sectionHint"] = section_hint.strip()
    doc["comments"].append(item)
    _atomic_write_json(_comments_file(paper_dir), doc)
    return item


def update_comment(
    paper_dir: Path,
    comment_id: str,
    status: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    doc = _load_comments_doc(paper_dir)
    for item in doc["comments"]:
        if item.get("id") == comment_id:
            if status in {"open", "resolved"}:
                item["status"] = status
            if note is not None:
                item["note"] = note.strip()
            item["updatedAt"] = _now_iso()
            _atomic_write_json(_comments_file(paper_dir), doc)
            return item
    raise KeyError(f"Comment not found: {comment_id}")


def reply_comment(
    paper_dir: Path,
    comment_id: str,
    text: str,
    author: str = "agent",
    resolve: bool = False,
) -> dict[str, Any]:
    doc = _load_comments_doc(paper_dir)
    for item in doc["comments"]:
        if item.get("id") == comment_id:
            now = _now_iso()
            item.setdefault("replies", []).append(
                {"author": author, "text": text.strip(), "at": now}
            )
            if resolve:
                item["status"] = "resolved"
            item["updatedAt"] = now
            _atomic_write_json(_comments_file(paper_dir), doc)
            return item
    raise KeyError(f"Comment not found: {comment_id}")


def delete_comment(paper_dir: Path, comment_id: str) -> bool:
    doc = _load_comments_doc(paper_dir)
    before = len(doc["comments"])
    doc["comments"] = [c for c in doc["comments"] if c.get("id") != comment_id]
    if len(doc["comments"]) == before:
        return False
    if not doc["comments"]:
        cpath = _comments_file(paper_dir)
        if cpath.exists():
            cpath.unlink()
    else:
        _atomic_write_json(_comments_file(paper_dir), doc)
    return True


def _state_file(data_dir: Path) -> Path:
    return data_dir.resolve() / "state.json"


def _norm_path_key(raw: str) -> str:
    return os.path.normcase(os.path.normpath(raw))


def _valid_existing_tex(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        p = Path(cleaned)
        if p.suffix.lower() != ".tex" or not p.is_file():
            return None
        return str(p.resolve())
    except OSError:
        return None


def load_app_state(data_dir: Path) -> dict[str, Any]:
    path = _state_file(data_dir)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                raw_active = data.get("activeTex")
                raw_recent = data.get("recent") if isinstance(data.get("recent"), list) else []
                seen: set[str] = set()
                cleaned_recent: list[str] = []
                for item in raw_recent:
                    valid = _valid_existing_tex(item)
                    if not valid:
                        continue
                    key = _norm_path_key(valid)
                    if key not in seen:
                        seen.add(key)
                        cleaned_recent.append(valid)
                cleaned_active = _valid_existing_tex(raw_active)
                if cleaned_active:
                    akey = _norm_path_key(cleaned_active)
                    if akey not in seen:
                        cleaned_recent.insert(0, cleaned_active)
                elif cleaned_recent:
                    cleaned_active = cleaned_recent[0]
                cleaned_recent = cleaned_recent[:10]
                cleaned = {"activeTex": cleaned_active, "recent": cleaned_recent}
                if cleaned_active != raw_active or cleaned_recent != raw_recent:
                    try:
                        _atomic_write_json(path, cleaned)
                    except OSError:
                        pass
                return cleaned
        except Exception:
            pass
    return {"activeTex": None, "recent": []}


def save_app_state(data_dir: Path, active_tex: str) -> dict[str, Any]:
    state = load_app_state(data_dir)
    resolved = _valid_existing_tex(active_tex)
    if not resolved:
        return state
    rkey = _norm_path_key(resolved)
    recent = [
        p
        for p in (state.get("recent") or [])
        if isinstance(p, str) and _norm_path_key(p) != rkey
    ]
    recent.insert(0, resolved)
    state["activeTex"] = resolved
    state["recent"] = recent[:10]
    _atomic_write_json(_state_file(data_dir), state)
    return state


def discover_default_tex(data_dir: Path, *, remember: bool = True) -> str | None:
    state = load_app_state(data_dir)
    active = state.get("activeTex")
    if isinstance(active, str):
        p_active = Path(active)
        if p_active.suffix.lower() == ".tex" and p_active.is_file():
            return active

    for item in state.get("recent") or []:
        if isinstance(item, str):
            p_item = Path(item)
            if p_item.suffix.lower() == ".tex" and p_item.is_file():
                if remember:
                    save_app_state(data_dir, item)
                return str(p_item.resolve())

    env_default = os.environ.get("LATEX_READER_DEFAULT_TEX", "").strip()
    if env_default:
        cand = Path(env_default).expanduser()
        if cand.suffix.lower() == ".tex" and cand.is_file():
            if remember:
                save_app_state(data_dir, str(cand))
            return str(cand.resolve())
    return None
