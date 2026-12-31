#!/usr/bin/env bash
set -euo pipefail

MODE="antigravity"
INSTALL_DIR="${HOME}/.gemini/config/plugins/latex-reader"
VENV_DIR="${HOME}/.local/share/latex-reader/.venv"
PYTHON_EXE=""
FORCE_REINSTALL="0"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode) MODE="$2"; shift 2 ;;
    --install-dir) INSTALL_DIR="$2"; shift 2 ;;
    --venv-dir) VENV_DIR="$2"; shift 2 ;;
    --python) PYTHON_EXE="$2"; shift 2 ;;
    --force) FORCE_REINSTALL="1"; shift 1 ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_ROOT="$(dirname "${VENV_DIR}")"
VENV_PY="${VENV_DIR}/bin/python"
PORTABLE_UV="${DATA_ROOT}/bin/uv"
MANAGED_PY_DIR="${DATA_ROOT}/python"
PROBE_CODE="import sys, mcp, pymupdf, httpx; from mcp.types import ToolAnnotations; from importlib.metadata import version; v = tuple(map(int, version('mcp').split('.')[:2])); assert sys.version_info >= (3, 10) and (1, 30) <= v < (2, 0)"

python_version_ok() {
  local py="$1"
  [[ -n "${py}" && -x "${py}" ]] && "${py}" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1
}

venv_ready() {
  [[ -x "${VENV_PY}" ]] && "${VENV_PY}" -X utf8 -c "${PROBE_CODE}" >/dev/null 2>&1
}

find_system_python() {
  if [[ -n "${PYTHON_EXE}" ]]; then
    if python_version_ok "${PYTHON_EXE}"; then
      printf '%s\n' "${PYTHON_EXE}"
      return 0
    fi
    echo "Provided --python is missing or older than Python 3.10: ${PYTHON_EXE}" >&2
    exit 1
  fi
  if [[ "${LATEX_READER_SKIP_SYSTEM_PYTHON:-0}" == "1" ]]; then
    return 1
  fi
  for cmd in python3 python; do
    if command -v "${cmd}" >/dev/null 2>&1; then
      local found
      found="$(command -v "${cmd}")"
      if python_version_ok "${found}"; then
        printf '%s\n' "${found}"
        return 0
      fi
    fi
  done
  return 1
}

ensure_portable_uv() {
  if command -v uv >/dev/null 2>&1; then
    command -v uv
    return 0
  fi
  if [[ -x "${PORTABLE_UV}" ]]; then
    printf '%s\n' "${PORTABLE_UV}"
    return 0
  fi

  local os arch target url
  os="$(uname -s)"
  arch="$(uname -m)"
  case "${os}:${arch}" in
    Darwin:arm64|Darwin:aarch64) target="aarch64-apple-darwin" ;;
    Darwin:x86_64) target="x86_64-apple-darwin" ;;
    Linux:x86_64|Linux:amd64) target="x86_64-unknown-linux-gnu" ;;
    Linux:aarch64|Linux:arm64) target="aarch64-unknown-linux-gnu" ;;
    *) echo "Unsupported platform for automatic uv download: ${os}/${arch}. Please install Python 3.10+." >&2; exit 1 ;;
  esac

  url="${LATEX_READER_UV_URL:-https://github.com/astral-sh/uv/releases/latest/download/uv-${target}.tar.gz}"
  echo "    Python 3.10+ not found; downloading portable uv (${target})..." >&2
  mkdir -p "$(dirname "${PORTABLE_UV}")"
  local tmpdir
  tmpdir="$(mktemp -d)"
  trap 'rm -rf "${tmpdir}"' RETURN
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "${url}" -o "${tmpdir}/uv.tar.gz"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO "${tmpdir}/uv.tar.gz" "${url}"
  else
    echo "Neither curl nor wget is available to download portable uv." >&2
    exit 1
  fi
  tar -xzf "${tmpdir}/uv.tar.gz" -C "${tmpdir}"
  local found_uv
  found_uv="$(find "${tmpdir}" -type f -name uv | head -n 1)"
  if [[ -z "${found_uv}" ]]; then
    echo "Downloaded archive did not contain uv binary." >&2
    exit 1
  fi
  cp "${found_uv}" "${PORTABLE_UV}"
  chmod +x "${PORTABLE_UV}"
  printf '%s\n' "${PORTABLE_UV}"
}

echo "[1/3] Setting up Python runtime at ${VENV_DIR} ..."
if [[ "${FORCE_REINSTALL}" != "1" ]] && venv_ready; then
  echo "    Existing environment already satisfies all dependencies."
elif [[ -x "${REPO_ROOT}/portable/venv/bin/python" ]]; then
  echo "    Bundled offline portable Python runtime detected; installing without network..."
  mkdir -p "${VENV_DIR}"
  cp -R "${REPO_ROOT}/portable/venv/." "${VENV_DIR}/"
  venv_ready || { echo "Bundled portable Python runtime failed verification." >&2; exit 1; }
else
  SYS_PY=""
  if SYS_PY="$(find_system_python)"; then :; else SYS_PY=""; fi

  UV_BIN=""
  if command -v uv >/dev/null 2>&1; then
    UV_BIN="$(command -v uv)"
  elif [[ -x "${PORTABLE_UV}" ]]; then
    UV_BIN="${PORTABLE_UV}"
  elif [[ -z "${SYS_PY}" ]]; then
    UV_BIN="$(ensure_portable_uv)"
  fi

  if [[ -n "${UV_BIN}" ]]; then
    export UV_PYTHON_INSTALL_DIR="${MANAGED_PY_DIR}"
    if ! python_version_ok "${VENV_PY}"; then
      if [[ -n "${SYS_PY}" ]]; then
        "${UV_BIN}" venv "${VENV_DIR}" --python "${SYS_PY}" --allow-existing
      else
        echo "    Downloading standalone Python 3.12 via portable uv..."
        "${UV_BIN}" venv "${VENV_DIR}" --python 3.12 --managed-python --allow-existing
      fi
    fi
    "${UV_BIN}" pip install --python "${VENV_PY}" -r "${REPO_ROOT}/requirements.txt"
  else
    if ! python_version_ok "${VENV_PY}"; then
      "${SYS_PY}" -m venv "${VENV_DIR}"
    fi
    if ! "${VENV_PY}" -m pip --version >/dev/null 2>&1; then
      "${VENV_PY}" -m ensurepip --upgrade
    fi
    "${VENV_PY}" -m pip install -r "${REPO_ROOT}/requirements.txt"
  fi
  venv_ready || { echo "Python runtime verification failed after installation." >&2; exit 1; }
fi

if [[ "${MODE}" == "standalone" ]]; then
  echo "[2/3] Standalone mode selected (skipping Antigravity plugin installation)."
  echo "[3/3] Done! Launch alongside Codex or any editor with:"
  echo "      \"${VENV_PY}\" -X utf8 \"${REPO_ROOT}/codex/start_reader.py\" --tex path/to/main.tex"
  exit 0
fi

echo "[2/3] Installing Antigravity plugin files to ${INSTALL_DIR} ..."
mkdir -p "${INSTALL_DIR}"
if [[ "$(cd "${REPO_ROOT}" && pwd -P)" != "$(cd "${INSTALL_DIR}" && pwd -P)" ]]; then
  for item in plugin.json mcp_config.json hooks.json assets rules hooks server sidecars ui; do
    if [[ -e "${REPO_ROOT}/${item}" ]]; then
      if [[ -d "${REPO_ROOT}/${item}" ]]; then
        mkdir -p "${INSTALL_DIR}/${item}"
        cp -R "${REPO_ROOT}/${item}/." "${INSTALL_DIR}/${item}/"
      else
        cp "${REPO_ROOT}/${item}" "${INSTALL_DIR}/${item}"
      fi
    fi
  done
fi

echo "[3/3] Binding virtual environment Python path in plugin manifests ..."
cat > "${INSTALL_DIR}/mcp_config.json" <<EOF
{
  "mcpServers": {
    "reader": {
      "command": "${VENV_PY}",
      "args": [
        "-X",
        "utf8",
        "\${PLUGIN_ROOT}/server/mcp_server.py"
      ]
    }
  }
}
EOF

cat > "${INSTALL_DIR}/hooks.json" <<EOF
{
  "latex-reader": {
    "PreInvocation": [
      {
        "type": "command",
        "command": "${VENV_PY} -X utf8 hooks/track_tex.py",
        "timeout": 5
      }
    ],
    "PreToolUse": [
      {
        "matcher": "run_command",
        "hooks": [
          {
            "type": "command",
            "command": "${VENV_PY} -X utf8 hooks/track_tex.py",
            "timeout": 5
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": "edit_file|write_file|replace_file_content|multi_replace_file_content|write_to_file|run_command",
        "hooks": [
          {
            "type": "command",
            "command": "${VENV_PY} -X utf8 hooks/track_tex.py",
            "timeout": 5
          }
        ]
      }
    ],
    "PostInvocation": [
      {
        "type": "command",
        "command": "${VENV_PY} -X utf8 hooks/track_tex.py",
        "timeout": 5
      }
    ]
  }
}
EOF

cat > "${INSTALL_DIR}/sidecars/viewer/sidecar.json" <<EOF
{
  "command": "${VENV_PY}",
  "args": [
    "-X",
    "utf8",
    "sidecar_server.py"
  ],
  "restart_policy": "always",
  "display_name": "LaTeX Reader",
  "description": "Vector KaTeX LaTeX reader and line-anchored review comment panel.",
  "has_web_ui": true,
  "ui_config": {
    "display_name": "LaTeX Reader",
    "views": [
      {
        "path": "/ui.html",
        "entrypoint": "SIDECAR_UI_ENTRYPOINT_AUX_PANE",
        "title": "LaTeX Reader"
      }
    ]
  }
}
EOF

echo ""
echo "Installation complete!"
echo "  Plugin dir : ${INSTALL_DIR}"
echo "  Venv Python: ${VENV_PY}"
echo "  Next step  : Upgrades hot-restart automatically in ~1-4s; restart Antigravity only on first install."
