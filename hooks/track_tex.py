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


_CMD_TEX_QUOTED_RE = re.compile(r"""["']([^"'\r\n]{1,320}\.(?:tex|bib))["']""", re.I)
_CMD_TEX_BARE_RE = re.compile(
    r"""(?<![\w.])((?:[A-Za-z]:[\\/]|/)[^\s"'|<>();,=]{1,320}\.(?:tex|bib)|[^\s"'|<>();,=]{1,260}\.(?:tex|bib))\b""",
    re.I,
)


def _extract_path(args: dict[str, Any]) -> Path | None:
    for key in ("Path", "path", "TargetFile", "targetFile", "FilePath", "filePath"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return Path(val.strip())
    return None


def _extract_command_line(args: dict[str, Any]) -> str:
    for key in ("CommandLine", "commandLine", "command", "cmd"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _resolve_hook_cwd(payload: dict[str, Any], args: dict[str, Any]) -> Path | None:
    for cand in (
        args.get("Cwd"),
        args.get("cwd"),
        payload.get("cwd"),
    ):
        if isinstance(cand, str) and cand.strip():
            p = Path(cand.strip())
            if p.is_dir():
                return p
    ws = payload.get("workspacePaths") or payload.get("workspaceUris") or []
    if isinstance(ws, list):
        for item in ws:
            if not isinstance(item, str) or not item.strip():
                continue
            s = item.strip()
            if s.startswith("file:///"):
                s = s[8:]
            p = Path(s)
            if p.is_dir():
                return p
    return None


def _extract_tex_paths_from_text(text: str, cwd: Path | None = None) -> list[Path]:
    if not text or (".tex" not in text.lower() and ".bib" not in text.lower()):
        return []
    raw_matches: list[str] = []
    for m in _CMD_TEX_QUOTED_RE.finditer(text):
        raw_matches.append(m.group(1))
    for m in _CMD_TEX_BARE_RE.finditer(text):
        raw_matches.append(m.group(1))

    out: list[Path] = []
    seen: set[str] = set()
    for raw in raw_matches[:40]:
        s = raw.strip().strip("`'\"")
        if not s or "\x00" in s:
            continue
        # Handle Python escaped backslashes (e.g. "D:\\YM\\paper\\main.tex") without turning UNC \\server into \server
        if re.match(r"^[A-Za-z]:\\\\", s):
            s = s.replace("\\\\", "\\")
        elif s.startswith("\\\\") or s.startswith("//"):
            continue
        else:
            s = s.replace("\\\\", "\\")
        if any(ch in s for ch in ("*", "?", "<", ">", "|")):
            continue
        try:
            p = Path(s)
            if not p.is_absolute():
                if cwd is None:
                    continue
                p = cwd / p
            if p.suffix.lower() not in {".tex", ".bib"}:
                continue
            if p.name.lower().endswith("_backup.tex") or ".system_generated" in p.parts:
                continue
            rp = p.resolve()
            key = os.path.normcase(str(rp))
            if key not in seen:
                seen.add(key)
                out.append(rp)
        except (OSError, ValueError):
            continue
    return out


def _extract_result_text(payload: dict[str, Any]) -> str:
    res = payload.get("result")
    if isinstance(res, str):
        return res[:16384]
    if isinstance(res, dict):
        parts: list[str] = []
        for k in ("output", "stdout", "content", "text", "CommandOutput"):
            v = res.get(k)
            if isinstance(v, str) and v:
                parts.append(v[:8192])
        if parts:
            return "\n".join(parts)
    return ""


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


def _record_tracked_tex_change(
    path: Path,
    *,
    tool_name: str,
    tool_args: dict[str, Any],
    conv_id: str,
    step_idx: int,
) -> None:
    if not path.is_file():
        return
    _ensure_server_path()
    from comment_store import save_app_state  # noqa: E402
    from diff_tracker import record_ai_edit  # noqa: E402

    main_tex = _resolve_owning_main_tex(path)
    if main_tex is None or not main_tex.is_file() or main_tex.suffix.lower() != ".tex":
        return
    save_app_state(DEFAULT_DATA_DIR, str(main_tex))
    if path.suffix.lower() == ".tex":
        state = _load_turn_state()
        entry = state.get(conv_id) if conv_id else None
        turn_id = entry.get("turnId") if isinstance(entry, dict) else None
        record_ai_edit(
            DEFAULT_DATA_DIR,
            edited_path=path,
            main_tex=main_tex,
            tool_name=tool_name,
            tool_args=tool_args,
            conv_id=conv_id or None,
            turn_id=turn_id,
        )
        if conv_id:
            if not isinstance(entry, dict):
                entry = {"turnId": turn_id}
            entry["pendingPill"] = {
                "texPath": str(main_tex),
                "mainFile": main_tex.name,
                "editedStepIdx": step_idx,
            }
            entry["updatedAt"] = time.time()
            state[conv_id] = entry
            _save_turn_state(state)


def _handle_pre_tool_use(payload: dict[str, Any], conv_id: str) -> None:
    try:
        tool_call = payload.get("toolCall") or {}
        tool_name = str(tool_call.get("name") or "")
        args = tool_call.get("args") or {}
        if tool_name == "run_command" and isinstance(args, dict):
            cmdline = _extract_command_line(args)
            cwd = _resolve_hook_cwd(payload, args)
            cands = _extract_tex_paths_from_text(cmdline, cwd)
            if cands and conv_id:
                snap: dict[str, list[int] | None] = {}
                existing_mains: set[Path] = set()
                for p in cands:
                    key = str(p)
                    if p.is_file():
                        try:
                            st = p.stat()
                            snap[key] = [int(st.st_mtime_ns), int(st.st_size)]
                            if p.suffix.lower() == ".tex":
                                existing_mains.add(p)
                        except OSError:
                            snap[key] = None
                    else:
                        snap[key] = None
                if existing_mains:
                    try:
                        _ensure_server_path()
                        from diff_tracker import sync_latest_snapshots  # noqa: E402

                        seen_mains: set[str] = set()
                        for ep in existing_mains:
                            mt = _resolve_owning_main_tex(ep)
                            if mt and mt.is_file() and str(mt) not in seen_mains:
                                seen_mains.add(str(mt))
                                sync_latest_snapshots(DEFAULT_DATA_DIR, mt)
                    except Exception:
                        pass
                state = _load_turn_state()
                entry = state.get(conv_id)
                if not isinstance(entry, dict):
                    entry = {"turnId": None, "pendingPill": None}
                entry["preRunTex"] = snap
                entry["preRunTs"] = time.time()
                entry["updatedAt"] = time.time()
                state[conv_id] = entry
                _save_turn_state(state)
    except Exception:
        pass
    _emit_json({})


def _handle_post_tool_use(payload: dict[str, Any], conv_id: str) -> None:
    if not payload.get("error"):
        tool_call = payload.get("toolCall") or {}
        tool_name = str(tool_call.get("name") or "")
        args = tool_call.get("args") or {}
        step_idx = int(payload.get("stepIdx") or 0)
        if isinstance(args, dict):
            if tool_name == "run_command":
                try:
                    cmdline = _extract_command_line(args)
                    res_text = _extract_result_text(payload)
                    cwd = _resolve_hook_cwd(payload, args)
                    state = _load_turn_state()
                    entry = state.get(conv_id) if conv_id else None
                    pre_run = (entry.get("preRunTex") if isinstance(entry, dict) else None) or {}
                    pre_ts = float((entry.get("preRunTs") if isinstance(entry, dict) else 0.0) or 0.0)
                    if isinstance(entry, dict) and "preRunTex" in entry:
                        entry.pop("preRunTex", None)
                        entry.pop("preRunTs", None)
                        entry["updatedAt"] = time.time()
                        state[conv_id] = entry
                        _save_turn_state(state)

                    cands: list[Path] = []
                    seen: set[str] = set()
                    for p in (
                        _extract_tex_paths_from_text(cmdline, cwd)
                        + _extract_tex_paths_from_text(res_text, cwd)
                        + [Path(k) for k in pre_run.keys()]
                    ):
                        k = os.path.normcase(str(p))
                        if k not in seen:
                            seen.add(k)
                            cands.append(p)

                    now = time.time()
                    pre_norm = {os.path.normcase(k): v for k, v in pre_run.items()}
                    modified: list[Path] = []
                    for p in cands:
                        if not p.is_file():
                            continue
                        try:
                            st = p.stat()
                        except OSError:
                            continue
                        k = os.path.normcase(str(p))
                        if k in pre_norm:
                            prev_meta = pre_norm[k]
                            if prev_meta is None:
                                # File did not exist before run_command (newly created or moved here)
                                modified.append(p)
                            elif (
                                isinstance(prev_meta, list)
                                and len(prev_meta) == 2
                                and (int(st.st_mtime_ns) != int(prev_meta[0]) or int(st.st_size) != int(prev_meta[1]))
                            ):
                                modified.append(p)
                        else:
                            # Mentioned only in stdout/output (e.g. python script wrote it): require fresh mtime
                            cutoff = (pre_ts - 1.5) if pre_ts > 0 else (now - 15.0)
                            if st.st_mtime >= cutoff:
                                modified.append(p)

                    for mp in modified:
                        _record_tracked_tex_change(
                            mp,
                            tool_name=tool_name,
                            tool_args=args,
                            conv_id=conv_id,
                            step_idx=step_idx,
                        )
                except Exception:
                    pass
            else:
                path = _extract_path(args)
                if (
                    path
                    and path.suffix.lower() in {".tex", ".bib"}
                    and not path.name.lower().endswith("_backup.tex")
                    and ".system_generated" not in path.parts
                ):
                    try:
                        _record_tracked_tex_change(
                            path,
                            tool_name=tool_name,
                            tool_args=args,
                            conv_id=conv_id,
                            step_idx=step_idx,
                        )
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
        if hook_event == "PreToolUse":
            _handle_pre_tool_use(payload, conv_id)
            return
        _handle_post_tool_use(payload, conv_id)
    except Exception:
        if hook_event in {"PreInvocation", "PostInvocation"}:
            _emit_json({"injectSteps": [], "terminationBehavior": ""})
        else:
            _emit_json({})


if __name__ == "__main__":
    main()
