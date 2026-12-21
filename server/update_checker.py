"""Non-blocking GitHub release/tag update checker with disk cache, backoff, and allowlisted browser open."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import urlparse
from urllib.request import ProxyHandler, Request, build_opener

GITHUB_REPO = "YM-XH/latex-reader"
DEFAULT_RELEASES_PAGE_URL = f"https://github.com/{GITHUB_REPO}/releases"
RELEASES_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
TAGS_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/tags?per_page=10"

SUCCESS_TTL_SECONDS = 24 * 60 * 60
FAILURE_BACKOFF_SECONDS = 2 * 60 * 60
FETCH_TIMEOUT_SECONDS = 3.5
MAX_RESPONSE_BYTES = 512 * 1024

_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$")


def read_plugin_version(plugin_root: Path) -> str:
    """Read current plugin version from plugin.json without hardcoding."""
    for rel in ("plugin.json", "desktop/plugin/.codex-plugin/plugin.json"):
        p = plugin_root / rel
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                ver = str(data.get("version") or "").strip()
                if ver:
                    return ver
            except Exception:
                continue
    return "0.0.0-dev"


def normalize_semver(raw: Any) -> str | None:
    cleaned = str(raw or "").strip()
    cleaned = re.sub(r"^[vV]+", "", cleaned).split("+", 1)[0].strip()
    m = _SEMVER_RE.match(cleaned)
    if not m:
        return None
    core = f"{int(m.group(1))}.{int(m.group(2))}.{int(m.group(3))}"
    return f"{core}-{m.group(4)}" if m.group(4) else core


def compare_semver(a: str, b: str) -> int:
    """Return 1 if a > b, -1 if a < b, 0 if equal (SemVer 2.0.0 ordering)."""
    na = normalize_semver(a)
    nb = normalize_semver(b)
    if not na or not nb:
        if na == nb:
            return 0
        return 1 if na else -1

    def _split(v: str) -> tuple[list[int], str]:
        core, _, pre = v.partition("-")
        return [int(x) for x in core.split(".")], pre

    ca, pa = _split(na)
    cb, pb = _split(nb)
    for x, y in zip(ca, cb):
        if x != y:
            return 1 if x > y else -1

    if not pa and not pb:
        return 0
    if not pa:
        return 1
    if not pb:
        return -1

    ia = pa.split(".")
    ib = pb.split(".")
    for i in range(max(len(ia), len(ib))):
        if i >= len(ia):
            return -1
        if i >= len(ib):
            return 1
        xa, xb = ia[i], ib[i]
        da, db = xa.isdigit(), xb.isdigit()
        if da and db:
            if int(xa) != int(xb):
                return 1 if int(xa) > int(xb) else -1
        elif da != db:
            return -1 if da else 1
        elif xa != xb:
            return 1 if xa > xb else -1
    return 0


def normalize_allowed_release_url(raw_url: Any) -> str | None:
    """Allow strictly https://github.com/YM-XH/latex-reader and its subpaths."""
    if not isinstance(raw_url, str):
        return None
    raw = raw_url.strip()
    if not raw:
        return None
    try:
        u = urlparse(raw)
    except Exception:
        return None
    if u.scheme.lower() != "https":
        return None
    if (u.hostname or "").lower() != "github.com":
        return None
    if u.port or u.username or u.password:
        return None
    repo_prefix = f"/{GITHUB_REPO.lower()}"
    path_lower = (u.path or "").lower()
    if path_lower != repo_prefix and not path_lower.startswith(f"{repo_prefix}/"):
        return None
    return raw


def sanitize_release_url(raw_url: Any) -> str:
    return normalize_allowed_release_url(raw_url) or DEFAULT_RELEASES_PAGE_URL


def build_upgrade_prompt(target_version: str | None) -> str:
    ver_part = f"v{target_version}，" if target_version else ""
    return (
        f"请帮我把已安装的 LaTeX Reader 插件升级到最新版本（{ver_part}"
        f"仓库：https://github.com/{GITHUB_REPO} ）。请先阅读仓库里的 docs/INSTALL_AGENT.md，"
        "拉取最新代码或下载最新版本，运行 scripts/update.ps1（或 scripts/update.sh / install.ps1）"
        "完成就地覆盖升级，保留已有数据、修订记录和批注，不要强制关闭当前客户端；"
        "完成后核对版本号并告诉我结果。"
    )


def open_release_url(raw_url: str) -> str:
    """Open an allowlisted GitHub release/tag URL in the system default browser."""
    cleaned = normalize_allowed_release_url(raw_url)
    if not cleaned:
        raise ValueError("仅允许打开官方 GitHub 仓库或 Release 页面链接")

    if sys.platform == "win32":
        os.startfile(cleaned)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", cleaned], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.Popen(["xdg-open", cleaned], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return cleaned


def _is_disabled() -> bool:
    return os.environ.get("LATEX_READER_DISABLE_UPDATE_CHECK", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{int(time.time() * 1000)}.tmp")
    raw = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp.write_text(raw, encoding="utf-8")
    try:
        for attempt in range(4):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.03 * (attempt + 1))
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _fetch_json(url: str, timeout: float = FETCH_TIMEOUT_SECONDS) -> Any:
    host = (urlparse(url).hostname or "").strip().lower()
    handler = ProxyHandler({}) if host in {"127.0.0.1", "localhost", "::1"} else ProxyHandler()
    opener = build_opener(handler)
    req = Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"latex-reader-update-checker/1.0 ({GITHUB_REPO})",
        },
    )
    with opener.open(req, timeout=timeout) as resp:
        data = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(data) > MAX_RESPONSE_BYTES:
            raise ValueError("Update check response exceeds size limit")
        return json.loads(data.decode("utf-8", errors="replace"))


class UpdateChecker:
    """Checks GitHub releases and tags for newer versions with 24h cache and 2h failure backoff."""

    def __init__(
        self,
        data_dir: Path,
        current_version: str,
        releases_api_url: str = RELEASES_API_URL,
        tags_api_url: str = TAGS_API_URL,
        timeout_seconds: float = FETCH_TIMEOUT_SECONDS,
    ) -> None:
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.cache_path = self.data_dir / "update-check.json"
        self.current_version = normalize_semver(current_version) or str(current_version or "0.0.0-dev")
        self.releases_api_url = releases_api_url
        self.tags_api_url = tags_api_url
        self.timeout_seconds = timeout_seconds
        self._lock = threading.Lock()

    def _read_cache(self) -> dict[str, Any] | None:
        if not self.cache_path.is_file():
            return None
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return None

    def _write_cache(self, rec: dict[str, Any]) -> None:
        try:
            _atomic_write_json(self.cache_path, rec)
        except Exception:
            pass

    def _build_status(
        self,
        *,
        enabled: bool,
        latest_version: str | None,
        release_url: str,
        release_name: str,
        published_at: str | None,
        checked_at: float | None,
        source: str,
        error: str | None = None,
    ) -> dict[str, Any]:
        norm_latest = normalize_semver(latest_version) if latest_version else None
        has_update = bool(
            enabled
            and norm_latest
            and normalize_semver(self.current_version)
            and compare_semver(norm_latest, self.current_version) > 0
        )
        checked_iso = (
            datetime.fromtimestamp(checked_at, timezone.utc).astimezone().isoformat(timespec="seconds")
            if checked_at
            else None
        )
        out: dict[str, Any] = {
            "ok": True,
            "enabled": enabled,
            "currentVersion": self.current_version,
            "latestVersion": norm_latest,
            "hasUpdate": has_update,
            "releaseUrl": sanitize_release_url(release_url),
            "releaseName": release_name or (f"v{norm_latest}" if norm_latest else ""),
            "publishedAt": published_at,
            "checkedAt": checked_iso,
            "upgradePrompt": build_upgrade_prompt(norm_latest),
            "source": source,
        }
        if error:
            out["error"] = error
        return out

    def _fetch_latest_remote(self) -> tuple[str | None, str, str, str | None]:
        best_ver: str | None = None
        best_url = DEFAULT_RELEASES_PAGE_URL
        best_name = ""
        best_pub: str | None = None
        errors: list[str] = []

        # 1. Check GitHub latest release
        try:
            rel = _fetch_json(self.releases_api_url, timeout=self.timeout_seconds)
            if isinstance(rel, dict):
                tag_raw = str(rel.get("tag_name") or "").strip()
                ver = normalize_semver(tag_raw)
                if ver:
                    best_ver = ver
                    best_url = sanitize_release_url(rel.get("html_url"))
                    best_name = str(rel.get("name") or tag_raw).strip()
                    pub = rel.get("published_at")
                    best_pub = str(pub) if isinstance(pub, str) and pub else None
        except Exception as exc:
            errors.append(str(exc))

        # 2. Check recent GitHub tags (catches tag-only releases when Release page lags behind)
        try:
            tags = _fetch_json(self.tags_api_url, timeout=self.timeout_seconds)
            if isinstance(tags, list):
                for item in tags:
                    if not isinstance(item, dict):
                        continue
                    tag_raw = str(item.get("name") or "").strip()
                    ver = normalize_semver(tag_raw)
                    if not ver:
                        continue
                    if best_ver is None or compare_semver(ver, best_ver) > 0:
                        best_ver = ver
                        best_url = f"https://github.com/{GITHUB_REPO}/releases/tag/{tag_raw}"
                        best_name = tag_raw
                        best_pub = None
        except Exception as exc:
            errors.append(str(exc))

        if best_ver is None and errors:
            raise RuntimeError("; ".join(errors))
        return best_ver, best_url, best_name, best_pub

    def check(self, force: bool = False) -> dict[str, Any]:
        if _is_disabled():
            return self._build_status(
                enabled=False,
                latest_version=None,
                release_url=DEFAULT_RELEASES_PAGE_URL,
                release_name="",
                published_at=None,
                checked_at=None,
                source="disabled",
            )

        with self._lock:
            now = time.time()
            cached = self._read_cache()
            if cached and not force:
                checked_at = float(cached.get("checkedAt") or 0.0)
                ok = bool(cached.get("ok"))
                ttl = SUCCESS_TTL_SECONDS if ok else FAILURE_BACKOFF_SECONDS
                if checked_at > 0 and (now - checked_at) < ttl:
                    return self._build_status(
                        enabled=True,
                        latest_version=cached.get("latestVersion"),
                        release_url=str(cached.get("releaseUrl") or DEFAULT_RELEASES_PAGE_URL),
                        release_name=str(cached.get("releaseName") or ""),
                        published_at=cached.get("publishedAt"),
                        checked_at=checked_at,
                        source="cache",
                    )

            try:
                latest_ver, release_url, release_name, published_at = self._fetch_latest_remote()
                rec = {
                    "ok": True,
                    "latestVersion": latest_ver,
                    "releaseUrl": release_url,
                    "releaseName": release_name,
                    "publishedAt": published_at,
                    "checkedAt": now,
                }
                self._write_cache(rec)
                return self._build_status(
                    enabled=True,
                    latest_version=latest_ver,
                    release_url=release_url,
                    release_name=release_name,
                    published_at=published_at,
                    checked_at=now,
                    source="network",
                )
            except Exception as exc:
                prev_ver = cached.get("latestVersion") if cached else None
                prev_url = str((cached or {}).get("releaseUrl") or DEFAULT_RELEASES_PAGE_URL)
                prev_name = str((cached or {}).get("releaseName") or "")
                prev_pub = (cached or {}).get("publishedAt")
                self._write_cache(
                    {
                        "ok": False,
                        "latestVersion": prev_ver,
                        "releaseUrl": prev_url,
                        "releaseName": prev_name,
                        "publishedAt": prev_pub,
                        "checkedAt": now,
                    }
                )
                return self._build_status(
                    enabled=True,
                    latest_version=prev_ver,
                    release_url=prev_url,
                    release_name=prev_name,
                    published_at=prev_pub,
                    checked_at=now,
                    source="fallback",
                    error=str(exc),
                )
