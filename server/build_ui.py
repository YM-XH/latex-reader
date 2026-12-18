"""Build offline single-file ui/app.html with bundled KaTeX assets."""

from __future__ import annotations

import base64
import io
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

import httpx

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = PLUGIN_ROOT / ".build_cache"
TEMPLATE_PATH = PLUGIN_ROOT / "ui" / "app_template.html"
OUT_HTML = PLUGIN_ROOT / "ui" / "app.html"

KATEX_TGZ_URL = "https://registry.npmjs.org/katex/-/katex-0.16.22.tgz"


def _download_cached(url: str, filename: str) -> bytes:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached = CACHE_DIR / filename
    if cached.is_file() and cached.stat().st_size > 1000:
        return cached.read_bytes()
    with httpx.Client(follow_redirects=True, timeout=30.0) as client:
        resp = client.get(url)
        resp.raise_for_status()
        data = resp.content
    cached.write_bytes(data)
    return data


def _build_katex_assets() -> tuple[str, str]:
    tgz_bytes = _download_cached(KATEX_TGZ_URL, "katex-0.16.22.tgz")
    katex_js = ""
    katex_css = ""
    fonts: dict[str, bytes] = {}

    with tarfile.open(fileobj=io.BytesIO(tgz_bytes), mode="r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            f = tf.extractfile(member)
            if f is None:
                continue
            raw = f.read()
            if member.name == "package/dist/katex.min.js":
                katex_js = raw.decode("utf-8")
            elif member.name == "package/dist/katex.min.css":
                katex_css = raw.decode("utf-8")
            elif member.name.startswith("package/dist/fonts/") and member.name.endswith(".woff2"):
                fonts[Path(member.name).name] = raw

    if not katex_js or not katex_css or not fonts:
        raise RuntimeError("Missing KaTeX dist files inside tarball")

    # Remove non-woff2 fallbacks and inline woff2 fonts as base64 data URIs
    katex_css = re.sub(
        r",url\(fonts/[^)]+\.(?:woff|ttf)\)\s*format\(\"(?:woff|truetype)\"\)",
        "",
        katex_css,
    )

    def _sub_font(match: re.Match[str]) -> str:
        fname = match.group(1)
        data = fonts.get(fname)
        if data is None:
            return match.group(0)
        b64 = base64.b64encode(data).decode("ascii")
        return f"url(data:font/woff2;base64,{b64})"

    katex_css = re.sub(r"url\(fonts/(KaTeX_[^)]+\.woff2)\)", _sub_font, katex_css)
    katex_js = katex_js.replace("</script>", "<\\/script>")
    return katex_css, katex_js


def main() -> None:
    katex_css, katex_js = _build_katex_assets()
    template = TEMPLATE_PATH.read_text(encoding="utf-8")

    html = (
        template.replace("/*__KATEX_CSS__*/", katex_css)
        .replace("/*__KATEX_JS__*/", katex_js)
    )
    OUT_HTML.write_text(html, encoding="utf-8")

    size_bytes = OUT_HTML.stat().st_size
    assert size_bytes < 4 * 1024 * 1024, f"Unexpectedly large bundle: {size_bytes}"
    assert not re.search(r"<script[^>]+src=|<link[^>]+href=|url\(['\"]?https?://|@import\s+['\"]?https?://", html, re.I), (
        "Found external resource reference in bundled app.html"
    )

    # Syntax-check inline module script via node --check (optional if node is installed)
    mod_match = re.search(r"<script type=\"module\">\s*(.*?)\s*</script>", html, re.S)
    assert mod_match, "Missing module script in generated app.html"
    node_exe = shutil.which("node")
    if node_exe:
        with tempfile.NamedTemporaryFile("w", suffix=".mjs", encoding="utf-8", delete=False) as tf:
            tf.write(mod_match.group(1))
            tmp_mjs = Path(tf.name)
        try:
            proc = subprocess.run([node_exe, "--check", str(tmp_mjs)], capture_output=True, text=True)
            if proc.returncode != 0:
                raise RuntimeError(f"node --check failed:\n{proc.stderr}")
        finally:
            tmp_mjs.unlink(missing_ok=True)

    print(f"BUILD_OK path={OUT_HTML} size_kb={size_bytes / 1024:.1f}")


if __name__ == "__main__":
    main()
