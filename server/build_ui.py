"""Build offline single-file ui/app.html (KaTeX + MCP ext-apps) and extract offline ui/pdfjs assets."""

from __future__ import annotations

import base64
import io
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path

try:
    import httpx
except ImportError:
    httpx = None

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = PLUGIN_ROOT / ".build_cache"
TEMPLATE_PATH = PLUGIN_ROOT / "ui" / "app_template.html"
OUT_HTML = PLUGIN_ROOT / "ui" / "app.html"
PDFJS_OUT_DIR = PLUGIN_ROOT / "ui" / "pdfjs"

KATEX_TGZ_URL = "https://registry.npmjs.org/katex/-/katex-0.16.22.tgz"
EXT_APPS_TGZ_URL = "https://registry.npmjs.org/@modelcontextprotocol/ext-apps/-/ext-apps-2.2.0.tgz"
PDFJS_TGZ_URL = "https://registry.npmjs.org/pdfjs-dist/-/pdfjs-dist-4.10.38.tgz"


def _download_cached(url: str, filename: str) -> bytes:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached = CACHE_DIR / filename
    if cached.is_file() and cached.stat().st_size > 1000:
        return cached.read_bytes()
    data: bytes | None = None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "LaTeX-Reader-Build/1.5"})
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = resp.read()
    except Exception:
        if httpx is not None:
            with httpx.Client(follow_redirects=True, timeout=45.0) as client:
                resp = client.get(url)
                resp.raise_for_status()
                data = resp.content
        else:
            raise
    if not data:
        raise RuntimeError(f"Empty download from {url}")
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


def _build_ext_apps_js() -> str:
    """Bundle @modelcontextprotocol/ext-apps into a global IIFE (window.__McpExtApps)."""
    tgz_bytes = _download_cached(EXT_APPS_TGZ_URL, "ext-apps-2.2.0.tgz")
    raw_js = ""
    with tarfile.open(fileobj=io.BytesIO(tgz_bytes), mode="r:gz") as tf:
        f = tf.extractfile("package/dist/src/app-with-deps.js")
        if f is not None:
            raw_js = f.read().decode("utf-8")
    if not raw_js:
        raise RuntimeError("Missing package/dist/src/app-with-deps.js inside ext-apps tarball")

    # Convert trailing ESM `export{...};` into window.__McpExtApps assignment inside an IIFE
    m = re.search(r"export\s*\{([^}]+)\}\s*;?\s*$", raw_js)
    if not m:
        raise RuntimeError("Unexpected export format in ext-apps app-with-deps.js")
    mappings: list[str] = []
    for item in m.group(1).split(","):
        part = item.strip()
        if not part:
            continue
        if " as " in part:
            local_n, exp_n = [x.strip() for x in part.split(" as ", 1)]
            mappings.append(f"{exp_n}:{local_n}")
        else:
            mappings.append(f"{part}:{part}")
    body = raw_js[: m.start()]
    wrapped = f"(()=>{{{body}\nwindow.__McpExtApps={{{','.join(mappings)}}};}})();"
    return wrapped.replace("</script>", "<\\/script>")


def _extract_pdfjs_assets() -> None:
    """Extract offline pdf.min.mjs and pdf.worker.min.mjs into ui/pdfjs/."""
    tgz_bytes = _download_cached(PDFJS_TGZ_URL, "pdfjs-dist-4.10.38.tgz")
    PDFJS_OUT_DIR.mkdir(parents=True, exist_ok=True)
    targets = {
        "package/build/pdf.min.mjs": PDFJS_OUT_DIR / "pdf.min.mjs",
        "package/build/pdf.worker.min.mjs": PDFJS_OUT_DIR / "pdf.worker.min.mjs",
    }
    extracted = 0
    with tarfile.open(fileobj=io.BytesIO(tgz_bytes), mode="r:gz") as tf:
        for src_name, dst_path in targets.items():
            f = tf.extractfile(src_name)
            if f is None:
                raise RuntimeError(f"Missing {src_name} inside pdfjs-dist tarball")
            dst_path.write_bytes(f.read())
            extracted += 1
    if extracted != len(targets):
        raise RuntimeError("Failed to extract offline pdfjs-dist files")


def main() -> None:
    katex_css, katex_js = _build_katex_assets()
    ext_apps_js = _build_ext_apps_js()
    _extract_pdfjs_assets()
    template = TEMPLATE_PATH.read_text(encoding="utf-8")

    html = (
        template.replace("/*__KATEX_CSS__*/", katex_css)
        .replace("/*__KATEX_JS__*/", katex_js)
        .replace("/*__MCP_EXT_APPS_JS__*/", ext_apps_js)
    )
    OUT_HTML.write_text(html, encoding="utf-8")

    size_bytes = OUT_HTML.stat().st_size
    assert size_bytes < 4 * 1024 * 1024, f"Unexpectedly large bundle: {size_bytes}"
    assert not re.search(
        r"<script[^>]+src=|<link[^>]+href=|(?<!new\s)\burl\(['\"]?https?://|@import\s+['\"]?https?://",
        html,
        re.I,
    ), "Found external resource reference in bundled app.html"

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

    print(
        f"BUILD_OK path={OUT_HTML} size_kb={size_bytes / 1024:.1f} "
        f"pdfjs={(PDFJS_OUT_DIR / 'pdf.min.mjs').stat().st_size / 1024:.1f}KB+"
        f"{(PDFJS_OUT_DIR / 'pdf.worker.min.mjs').stat().st_size / 1024:.1f}KB"
    )


if __name__ == "__main__":
    main()
