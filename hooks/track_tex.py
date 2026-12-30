"""Antigravity lifecycle hooks for LaTeX Reader: track .tex edits, preserve turn snapshots, and ensure a clickable Sidecar pill."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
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
    tmp = TURN_STATE_PATH.with_name(
        f"{TURN_STATE_PATH.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
    )
    data = json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        tmp.write_bytes(data)
        for attempt in range(8):
            try:
                os.replace(tmp, TURN_STATE_PATH)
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
        pre_fig_tex: str | None = None
        pre_fig_rev = ""
        try:
            _ensure_server_path()
            from comment_store import discover_default_tex  # noqa: E402
            from diff_tracker import sync_latest_snapshots  # noqa: E402
            from latex_parser import get_figure_revision, resolve_main_tex  # noqa: E402

            active = discover_default_tex(DEFAULT_DATA_DIR)
            if active:
                main_tex = resolve_main_tex(active)
                if main_tex.is_file():
                    pre_fig_tex = str(main_tex)
                    pre_fig_rev = get_figure_revision(main_tex)
                    if pre_fig_rev:
                        sync_latest_snapshots(DEFAULT_DATA_DIR, main_tex)
        except Exception:
            pre_fig_tex = None
            pre_fig_rev = ""
        state = _load_turn_state()
        state[conv_id] = {
            "turnId": f"{conv_id}:{init_steps}",
            "pendingPill": None,
            "preFigTex": pre_fig_tex,
            "preFigRev": pre_fig_rev,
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
    if not isinstance(entry, dict):
        _emit_json(empty)
        return
    pending = entry.get("pendingPill")
    has_tex_pending = isinstance(pending, dict) and bool(pending.get("texPath"))
    pre_fig_tex = str(entry.get("preFigTex") or "").strip()
    pre_fig_rev = str(entry.get("preFigRev") or "")
    if not has_tex_pending and not pre_fig_tex:
        _emit_json(empty)
        return

    model_output = str(payload.get("modelOutput") or "").strip()
    edited_step_idx = int(pending.get("editedStepIdx") or 0) if has_tex_pending else 0
    resp = _find_latest_planner_response(payload, edited_step_idx)
    if resp is not None and resp.get("tool_calls"):
        _emit_json(empty)
        return

    reply_text = model_output or (str(resp.get("content") or "").strip() if resp else "")
    if not reply_text:
        _emit_json(empty)
        return

    fig_only_change = False
    if has_tex_pending:
        entry["pendingPill"] = None
        entry["preFigRev"] = ""
        entry["preFigTex"] = None
        entry["updatedAt"] = time.time()
        state[conv_id] = entry
        _save_turn_state(state)
        tex_path = Path(str(pending["texPath"])).resolve()
        main_file = str(pending.get("mainFile") or tex_path.name)
    else:
        # No .tex file was edited; check whether any referenced figure of the active paper changed on disk
        entry["preFigRev"] = ""
        entry["preFigTex"] = None
        entry["updatedAt"] = time.time()
        state[conv_id] = entry
        _save_turn_state(state)
        try:
            _ensure_server_path()
            from diff_tracker import _baseline_root, _load_meta, detect_figure_changes  # noqa: E402
            from latex_parser import get_figure_revision, resolve_main_tex  # noqa: E402

            tex_path = resolve_main_tex(pre_fig_tex)
            if not tex_path.is_file():
                _emit_json(empty)
                return
            cur_fig_rev = get_figure_revision(tex_path)
            if cur_fig_rev == pre_fig_rev:
                _emit_json(empty)
                return
            turn_id = str(entry.get("turnId") or "") or None
            detected = detect_figure_changes(DEFAULT_DATA_DIR, tex_path, turn_id=turn_id, conv_id=conv_id)
            if not detected:
                root = _baseline_root(DEFAULT_DATA_DIR, tex_path.parent.resolve())
                meta = _load_meta(root, tex_path.parent.resolve(), tex_path)
                if not turn_id or meta.get("lastAiTurnId") != turn_id:
                    _emit_json(empty)
                    return
            fig_only_change = True
            main_file = tex_path.name
        except Exception:
            _emit_json(empty)
            return

    if _SIDECAR_URL in reply_text:
        _emit_json(empty)
        return

    changed_count: int | None = None
    try:
        _ensure_server_path()
        from diff_tracker import annotate_paper_diff, detect_figure_changes  # noqa: E402
        from latex_parser import parse_latex_paper  # noqa: E402

        if has_tex_pending:
            turn_id = str(entry.get("turnId") or "") or None
            detect_figure_changes(DEFAULT_DATA_DIR, tex_path, turn_id=turn_id, conv_id=conv_id)
        parsed = parse_latex_paper(tex_path)
        annotate_paper_diff(DEFAULT_DATA_DIR, tex_path, parsed)
        changed_count = int((parsed.get("diff") or {}).get("changedCount") or 0)
    except Exception:
        changed_count = None

    if fig_only_change and (changed_count is None or changed_count <= 0):
        _emit_json(empty)
        return

    file_uri = tex_path.as_uri()
    if changed_count is not None and changed_count > 0:
        label = "已追踪本次论文图表修改" if fig_only_change else "已追踪本次论文修改"
        md = (
            f"{label}（**{changed_count} 处变动已标色**）："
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


def _resolve_owning_main_tex(edited_path: Path) -> Path | None:
    """Resolve an edited subfile or .bib file back to its owning main .tex."""
    from latex_parser import collect_paper_tex_files, resolve_main_tex  # noqa: E402

    cur = edited_path.resolve()
    if cur.suffix.lower() != ".tex":
        bib_stem = cur.stem
        bib_name = cur.name
        bib_ref_re = re.compile(
            r"\\(?:bibliography|addbibresource)\s*(?:\[[^\]]*\])?\s*\{[^}]*\b(?:"
            + re.escape(bib_name)
            + r"|"
            + re.escape(bib_stem)
            + r")(?:\.bib)?\b[^}]*\}",
            re.I,
        )
        for cand_dir in list(cur.parents)[:3]:
            if not cand_dir.is_dir():
                continue
            if cur.suffix.lower() == ".bib":
                tex_files = sorted(
                    (
                        p
                        for p in cand_dir.glob("*.tex")
                        if p.is_file() and not p.name.lower().endswith("_backup.tex")
                    ),
                    key=lambda p: (p.name.lower() != "main.tex", p.name.lower()),
                )
                for cand_main in tex_files[:40]:
                    try:
                        txt = cand_main.read_text(encoding="utf-8", errors="replace")
                        if "\\documentclass" in txt[:8192] and bib_ref_re.search(txt):
                            return cand_main.resolve()
                    except OSError:
                        continue
            try:
                cand = resolve_main_tex(str(cand_dir))
                if cand.is_file() and cand.suffix.lower() == ".tex":
                    return cand.resolve()
            except (FileNotFoundError, ValueError, OSError):
                continue
        return None

    if not cur.is_file():
        return None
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
                        if (
                            main_tex is not None
                            and main_tex.is_file()
                            and main_tex.suffix.lower() == ".tex"
                        ):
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
