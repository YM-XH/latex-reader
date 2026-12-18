"""Sidecar comment storage and active paper state management."""

from __future__ import annotations

import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

COMMENTS_FILENAME = ".latex-reader-comments.json"
DEFAULT_DATA_DIR = Path.home() / ".local" / "share" / "latex-reader"


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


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


def load_app_state(data_dir: Path) -> dict[str, Any]:
    path = _state_file(data_dir)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"activeTex": None, "recent": []}


def save_app_state(data_dir: Path, active_tex: str) -> dict[str, Any]:
    state = load_app_state(data_dir)
    resolved = str(Path(active_tex).resolve())
    recent = [p for p in (state.get("recent") or []) if isinstance(p, str) and p != resolved]
    recent.insert(0, resolved)
    state["activeTex"] = resolved
    state["recent"] = recent[:10]
    _atomic_write_json(_state_file(data_dir), state)
    return state


def discover_default_tex(data_dir: Path, *, remember: bool = True) -> str | None:
    state = load_app_state(data_dir)
    active = state.get("activeTex")
    if isinstance(active, str) and Path(active).is_file():
        return active

    for item in state.get("recent") or []:
        if isinstance(item, str) and Path(item).is_file():
            if remember:
                save_app_state(data_dir, item)
            return str(Path(item).resolve())

    env_default = os.environ.get("LATEX_READER_DEFAULT_TEX", "").strip()
    if env_default:
        cand = Path(env_default).expanduser()
        if cand.is_file():
            if remember:
                save_app_state(data_dir, str(cand))
            return str(cand.resolve())
    return None
