#!/usr/bin/env bash
set -euo pipefail

TARGET="auto"
TAG=""
BRANCH="main"
REPO_SLUG="YM-XH/latex-reader"
SKIP_PULL="0"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --target) TARGET="$2"; shift 2 ;;
    --tag) TAG="$2"; shift 2 ;;
    --branch) BRANCH="$2"; shift 2 ;;
    --skip-pull) SKIP_PULL="1"; shift 1 ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AG_DIR="${HOME}/.gemini/config/plugins/latex-reader"

if [[ "${SKIP_PULL}" != "1" ]]; then
  if [[ -d "${REPO_ROOT}/.git" ]]; then
    echo "[1/3] Pulling latest source via Git (${BRANCH})..."
    if [[ -n "$(git -C "${REPO_ROOT}" status --porcelain | grep -v '^?? desktop/plugin/\.mcp\.json$' || true)" ]]; then
      echo "Uncommitted local changes found in ${REPO_ROOT}. Commit/stash them or use --skip-pull." >&2
      exit 1
    fi
    git -C "${REPO_ROOT}" fetch origin --tags
    if [[ -n "${TAG}" ]]; then
      git -C "${REPO_ROOT}" checkout "tags/${TAG}"
    else
      git -C "${REPO_ROOT}" pull --ff-only origin "${BRANCH}"
    fi
  else
    echo "[1/3] Downloading latest source tarball..."
    if [[ -z "${TAG}" ]]; then
      FINAL_URL="$(curl -fsSLI -o /dev/null -w '%{url_effective}' "https://github.com/${REPO_SLUG}/releases/latest" || true)"
      if [[ "${FINAL_URL}" =~ /releases/tag/([^/?#]+)$ ]]; then
        TAG="${BASH_REMATCH[1]}"
      fi
    fi
    URL="https://github.com/${REPO_SLUG}/archive/refs/heads/${BRANCH}.tar.gz"
    [[ -n "${TAG}" ]] && URL="https://github.com/${REPO_SLUG}/archive/refs/tags/${TAG}.tar.gz"
    TMPDIR="$(mktemp -d)"
    trap 'rm -rf "${TMPDIR}"' EXIT
    curl -fsSL "${URL}" -o "${TMPDIR}/src.tar.gz"
    tar -xzf "${TMPDIR}/src.tar.gz" -C "${TMPDIR}"
    SRC_DIR="$(find "${TMPDIR}" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
    for item in .agents LICENSE README.md codex desktop hooks hooks.json install.ps1 install.sh mcp_config.json plugin.json requirements.txt rules scripts server sidecars ui; do
      if [[ -e "${SRC_DIR}/${item}" ]]; then
        if [[ -d "${SRC_DIR}/${item}" ]]; then
          mkdir -p "${REPO_ROOT}/${item}"
          cp -R "${SRC_DIR}/${item}/." "${REPO_ROOT}/${item}/"
        else
          cp "${SRC_DIR}/${item}" "${REPO_ROOT}/${item}"
        fi
      fi
    done
  fi
else
  echo "[1/3] Skipping source pull (--skip-pull)."
fi

echo "[2/3] Syncing installed hosts..."
if [[ "${TARGET}" == "antigravity" || "${TARGET}" == "all" || ( "${TARGET}" == "auto" && -f "${AG_DIR}/plugin.json" ) ]]; then
  bash "${REPO_ROOT}/install.sh" --mode antigravity
else
  bash "${REPO_ROOT}/install.sh" --mode standalone
fi

echo "[3/3] Update finished. Restart Antigravity if installed."
