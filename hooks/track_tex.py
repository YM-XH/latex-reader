"""Antigravity lifecycle hooks for LaTeX Reader: track .tex edits, preserve turn snapshots, and ensure a clickable Sidecar pill."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time
from typing import Any

HOOKS_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = HOOKS_DIR.parent
SERVER_DIR = PLUGIN_ROOT / "server"
DEFAULT_DATA_DIR = Path.home() / ".local" / "share" / "latex-reader"
TURN_STATE_PATH = DEFAULT_DATA_DIR / "turn_state.json"
_SIDECAR_URL = "sidecar://latex-reader/viewer/ui.html"


def _emit_json(payload: dict[str, Any]) -> None:
    sys.stdout.buffer.write((json.dumps(payload, ensure_ascii=True) + "\n").encode("ascii"))
    sys.stdout.buffer.flush()


def _load_turn_state() -> dict[str, Any]:
    if TURN_STATE_PATH.is_file():
        try:
            data = json.loads(TURN_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _save_turn_state(state: dict[str, Any]) -> None:
    if len(state) > 30:
        ranked = sorted(
            state.items(),
            key=lambda kv: float((kv[1] or {}).get("updatedAt") or 0.0),
            reverse=True,
        )[:30]
        state = dict(ranked)
    TURN_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = TURN_STATE_PATH.with_name(f"{TURN_STATE_PATH.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, TURN_STATE_PATH)


def _extract_path(args: dict[str, Any]) -> Path | None:
    for key in ("Path", "path", "TargetFile", "targetFile", "FilePath", "filePath"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return Path(val.strip())
    return None


def _ensure_server_path() -> None:
    s = str(SERVER_DIR)
    if s not in sys.path:
        sys.path.insert(0, s)


def _find_latest_planner_response(payload: dict[str, Any], edited_step_idx: int) -> dict[str, Any] | None:
    raw_tp = str(payload.get("transcriptPath") or "").strip()
    if raw_tp:
        tp = Path(raw_tp)
    else:
        art_dir = str(payload.get("artifactDirectoryPath") or "").strip()
        if not art_dir:
            return None
        tp = Path(art_dir) / ".system_generated" / "logs" / "transcript.jsonl"
    if not tp.is_file():
        return None

    max_tail = 262144
    size = tp.stat().st_size
    with tp.open("rb") as fh:
        if size > max_tail:
            fh.seek(size - max_tail)
            fh.readline()
        raw_text = fh.read().decode("utf-8", errors="replace")

    for line in reversed(raw_text.splitlines()):
        s = line.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("source") == "MODEL" and rec.get("type") == "PLANNER_RESPONSE":
            rec_idx = int(rec.get("step_index") or 0)
            if edited_step_idx > 0 and rec_idx <= edited_step_idx:
                return None
            return rec
    return None


def _handle_pre_invocation(payload: dict[str, Any], conv_id: str) -> None:
    try:
        inv_num = int(payload.get("invocationNum", -1))
    except (TypeError, ValueError):
        inv_num = -1
    if inv_num == 0 and conv_id:
        init_steps = payload.get("initialNumSteps", 0)
        state = _load_turn_state()
        state[conv_id] = {
            "turnId": f"{conv_id}:{init_steps}",
            "pendingPill": None,
            "updatedAt": time.time(),
        }
        _save_turn_state(state)
    _emit_json({"injectSteps": [], "terminationBehavior": ""})


def _handle_post_invocation(payload: dict[str, Any], conv_id: str) -> None:
    empty = {"injectSteps": [], "terminationBehavior": ""}
    if not conv_id:
        _emit_json(empty)
        return
    state = _load_turn_state()
    entry = state.get(conv_id)
    pending = entry.get("pendingPill") if isinstance(entry, dict) else None
    if not isinstance(pending, dict) or not pending.get("texPath"):
        _emit_json(empty)
        return

    model_output = str(payload.get("modelOutput") or "").strip()
    edited_step_idx = int(pending.get("editedStepIdx") or 0)
    resp = _find_latest_planner_response(payload, edited_step_idx)
    if resp is not None and resp.get("tool_calls"):
        _emit_json(empty)
        return

    reply_text = model_output or (str(resp.get("content") or "").strip() if resp else "")
    if not reply_text:
        _emit_json(empty)
        return

    entry["pendingPill"] = None
    entry["updatedAt"] = time.time()
    state[conv_id] = entry
    _save_turn_state(state)

    if _SIDECAR_URL in reply_text:
        _emit_json(empty)
        return

    tex_path = Path(str(pending["texPath"])).resolve()
    main_file = str(pending.get("mainFile") or tex_path.name)
    changed_count: int | None = None
    try:
        _ensure_server_path()
        from diff_tracker import annotate_paper_diff  # noqa: E402
        from latex_parser import parse_latex_paper  # noqa: E402

        parsed = parse_latex_paper(tex_path)
        annotate_paper_diff(DEFAULT_DATA_DIR, tex_path, parsed)
        changed_count = int((parsed.get("diff") or {}).get("changedCount") or 0)
    except Exception:
        changed_count = None

    file_uri = tex_path.as_uri()
    if changed_count is not None and changed_count > 0:
        md = (
            f"已追踪本次论文修改（**{changed_count} 处变动已标色**）："
            f"[{main_file}]({file_uri}) · [LaTeX Reader]({_SIDECAR_URL})"
        )
    else:
        md = (
            f"已更新论文审阅定位："
            f"[{main_file}]({file_uri}) · [LaTeX Reader]({_SIDECAR_URL})"
        )

    _emit_json(
        {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": md,
                        "renderInfo": {
                            "title": "LaTeX Reader",
                            "markdown": md,
                        },
                    }
                }
            ],
            "terminationBehavior": "",
        }
    )


def _resolve_owning_main_tex(edited_path: Path) -> Path:
    """Resolve an edited subfile (e.g. sections/method.tex) back to its owning main .tex."""
    from latex_parser import collect_paper_tex_files, resolve_main_tex  # noqa: E402

    cur = edited_path.resolve()
    if cur.suffix.lower() != ".tex" or not cur.is_file():
        return resolve_main_tex(str(cur))
    try:
        head = cur.read_text(encoding="utf-8", errors="replace")[:8192]
        if "\\documentclass" in head:
            return cur
    except OSError:
        return cur

    for cand_dir in [cur.parent, *list(cur.parents)[:4]]:
        if not cand_dir.is_dir():
            continue
        tex_files = sorted(
            (p for p in cand_dir.glob("*.tex") if p.is_file() and not p.name.lower().endswith("_backup.tex")),
            key=lambda p: (p.name.lower() != "main.tex", p.name.lower()),
        )
        for cand_main in tex_files[:40]:
            if cand_main.resolve() == cur:
                continue
            try:
                if "\\documentclass" not in cand_main.read_text(encoding="utf-8", errors="replace")[:8192]:
                    continue
                rel_target = cur.relative_to(cand_dir.resolve()).as_posix()
                if rel_target in collect_paper_tex_files(cand_main):
                    return cand_main.resolve()
            except Exception:
                continue
    return cur


def _handle_post_tool_use(payload: dict[str, Any], conv_id: str) -> None:
    if not payload.get("error"):
        tool_call = payload.get("toolCall") or {}
        args = tool_call.get("args") or {}
        if isinstance(args, dict):
            path = _extract_path(args)
            if (
                path
                and path.suffix.lower() in {".tex", ".bib"}
                and not path.name.lower().endswith("_backup.tex")
                and ".system_generated" not in path.parts
            ):
                try:
                    if path.is_file():
                        _ensure_server_path()
                        from comment_store import save_app_state  # noqa: E402
                        from diff_tracker import record_ai_edit  # noqa: E402

                        main_tex = _resolve_owning_main_tex(path)
                        if main_tex.is_file():
                            save_app_state(DEFAULT_DATA_DIR, str(main_tex))
                            if path.suffix.lower() == ".tex":
                                state = _load_turn_state()
                                entry = state.get(conv_id) if conv_id else None
                                turn_id = entry.get("turnId") if isinstance(entry, dict) else None
                                record_ai_edit(
                                    DEFAULT_DATA_DIR,
                                    edited_path=path,
                                    main_tex=main_tex,
                                    tool_name=str(tool_call.get("name") or ""),
                                    tool_args=args,
                                    conv_id=conv_id or None,
                                    turn_id=turn_id,
                                )
                                if conv_id:
                                    if not isinstance(entry, dict):
                                        entry = {"turnId": turn_id}
                                    entry["pendingPill"] = {
                                        "texPath": str(main_tex),
                                        "mainFile": main_tex.name,
                                        "editedStepIdx": int(payload.get("stepIdx") or 0),
                                    }
                                    entry["updatedAt"] = time.time()
                                    state[conv_id] = entry
                                    _save_turn_state(state)
                except Exception:
                    pass
    _emit_json({})


def main() -> None:
    hook_event = "PostToolUse"
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace").strip()
        payload = json.loads(raw) if raw else {}
    except Exception:
        payload = {}

    if not isinstance(payload, dict):
        payload = {}

    hook_event = str(payload.get("hookEventName") or "PostToolUse")
    conv_id = str(payload.get("conversationId") or "").strip()

    try:
        if hook_event == "PreInvocation":
            _handle_pre_invocation(payload, conv_id)
            return
        if hook_event == "PostInvocation":
            _handle_post_invocation(payload, conv_id)
            return
        _handle_post_tool_use(payload, conv_id)
    except Exception:
        if hook_event in {"PreInvocation", "PostInvocation"}:
            _emit_json({"injectSteps": [], "terminationBehavior": ""})
        else:
            _emit_json({})


if __name__ == "__main__":
    main()
