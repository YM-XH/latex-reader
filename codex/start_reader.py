"""Standalone / Codex launcher for LaTeX Reader.

Starts the local HTTP viewer server on a fixed port (reusing an existing
healthy instance if already running) and opens it in a borderless browser app
window alongside Codex / your editor.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from urllib.parse import urlencode
from urllib.request import urlopen
import webbrowser

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_SCRIPT = REPO_ROOT / "sidecars" / "viewer" / "sidecar_server.py"


def _is_healthy(host: str, port: int) -> bool:
    try:
        with urlopen(f"http://{host}:{port}/health", timeout=0.6) as resp:
            return resp.status == 200
    except Exception:
        return False


def _find_app_browser() -> str | None:
    if sys.platform == "win32":
        candidates = [
            Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(os.environ.get("PROGRAMFILES", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(os.environ.get("PROGRAMFILES", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        ]
        for c in candidates:
            if c.is_file():
                return str(c)
        return shutil.which("msedge") or shutil.which("chrome")
    if sys.platform == "darwin":
        candidates = [
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
        ]
        for c in candidates:
            if c.is_file():
                return str(c)
        return None
    for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _open_viewer(url: str, app_mode: bool) -> None:
    if app_mode:
        browser = _find_app_browser()
        if browser:
            subprocess.Popen(
                [browser, f"--app={url}", "--window-size=960,960"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
    webbrowser.open(url)


def main() -> None:
    parser = argparse.ArgumentParser(description="Launch LaTeX Reader in standalone / Codex side-window mode")
    parser.add_argument("--tex", default="", help="Optional .tex file or paper directory to open immediately")
    parser.add_argument("--port", type=int, default=18765, help="Local HTTP port (default: 18765)")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--no-browser", action="store_true", help="Only run the local server without opening a window")
    parser.add_argument("--tab", action="store_true", help="Open as a regular browser tab instead of borderless --app window")
    args = parser.parse_args()

    url = f"http://{args.host}:{args.port}/ui.html"
    if args.tex.strip():
        resolved = str(Path(args.tex.strip()).expanduser().resolve())
        url = f"{url}?{urlencode({'tex': resolved})}"

    if _is_healthy(args.host, args.port):
        print(f"LaTeX Reader already running at http://{args.host}:{args.port}", flush=True)
        if not args.no_browser:
            _open_viewer(url, app_mode=not args.tab)
        return

    cmd = [sys.executable, "-X", "utf8", str(SERVER_SCRIPT), "--host", args.host, "--port", str(args.port)]
    proc = subprocess.Popen(cmd)
    try:
        for _ in range(50):
            if proc.poll() is not None:
                raise SystemExit(proc.returncode or 1)
            if _is_healthy(args.host, args.port):
                break
            time.sleep(0.1)
        else:
            raise RuntimeError(f"LaTeX Reader server failed to start on {args.host}:{args.port}")

        print(f"LaTeX Reader running at {url} (Ctrl+C to stop)", flush=True)
        if not args.no_browser:
            _open_viewer(url, app_mode=not args.tab)
        proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    main()
