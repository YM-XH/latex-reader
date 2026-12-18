#!/usr/bin/env bash
set -euo pipefail

MODE="antigravity"
INSTALL_DIR="${HOME}/.gemini/config/plugins/latex-reader"
VENV_DIR="${HOME}/.local/share/latex-reader/.venv"
PYTHON_EXE=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode) MODE="$2"; shift 2 ;;
    --install-dir) INSTALL_DIR="$2"; shift 2 ;;
    --venv-dir) VENV_DIR="$2"; shift 2 ;;
    --python) PYTHON_EXE="$2"; shift 2 ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_PY="${VENV_DIR}/bin/python"

echo "[1/3] Setting up virtual environment at ${VENV_DIR} ..."
if command -v uv >/dev/null 2>&1; then
  uv venv "${VENV_DIR}" --allow-existing
  uv pip install --python "${VENV_PY}" -r "${REPO_ROOT}/requirements.txt"
else
  if [[ -z "${PYTHON_EXE}" ]]; then
    if command -v python3 >/dev/null 2>&1; then
      PYTHON_EXE="$(command -v python3)"
    elif command -v python >/dev/null 2>&1; then
      PYTHON_EXE="$(command -v python)"
    else
      echo "Python 3.10+ not found in PATH." >&2
      exit 1
    fi
  fi
  if [[ ! -x "${VENV_PY}" ]]; then
    "${PYTHON_EXE}" -m venv "${VENV_DIR}"
  fi
  "${VENV_PY}" -m pip install --upgrade pip
  "${VENV_PY}" -m pip install -r "${REPO_ROOT}/requirements.txt"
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
  for item in plugin.json mcp_config.json hooks.json rules hooks server sidecars ui; do
    if [[ -e "${REPO_ROOT}/${item}" ]]; then
      rm -rf "${INSTALL_DIR:?}/${item}"
      cp -R "${REPO_ROOT}/${item}" "${INSTALL_DIR}/${item}"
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
    "PostToolUse": [
      {
        "matcher": "edit_file|write_file|replace_file_content|multi_replace_file_content|write_to_file",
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
  "restart_policy": "on-failure",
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
echo "  Next step  : Restart Antigravity and open the LaTeX Reader side panel."
