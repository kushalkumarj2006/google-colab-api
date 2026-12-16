#!/usr/bin/env bash
# google-colab-api — setup & dev runner.
#
# Workspace rule (2026-12-16): the project directory holds SOURCE ONLY.
# Every install, venv, and build artifact lives under /tmp. This script syncs
# the source into a /tmp work dir and does all work there.
#
# Usage:
#   ./setup.sh           install: sync source + install deps (first run downloads CPython 3.14 to /tmp/uv-python)
#   ./setup.sh test      run the unit test suite
#   ./setup.sh dev       run the local dev server (pywrangler dev, port 8787)
#   ./setup.sh deploy    deploy the worker (needs CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_API_TOKEN in env)
#   ./setup.sh clean     delete the /tmp work dir entirely
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK_DIR="${COLAB_API_WORK_DIR:-/tmp/google-colab-api-work}"

# Keep every uv/npm artifact out of $HOME (/kaggle/working):
export UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-/tmp/uv-python}"
export UV_TOOL_DIR="${UV_TOOL_DIR:-/tmp/uv-tools}"
export UV_CACHE_DIR="${UV_CACHE_DIR:-/tmp/uv-cache}"
export npm_config_cache="${npm_config_cache:-/tmp/npm-cache}"

# This image sets UV_SYSTEM_PYTHON=true globally, which makes uv ignore venvs
# and breaks pywrangler's python_modules install (root cause + evidence:
# HANDOFF.md section 7). Unset it for everything this script runs.
unset UV_SYSTEM_PYTHON

sync_source() {
    mkdir -p "$WORK_DIR"
    rsync -a --delete \
        --exclude '.venv' --exclude '.venv-workers' --exclude 'python_modules' \
        --exclude 'pylock.toml' --exclude '.wrangler' --exclude '.pytest_cache' \
        --exclude '__pycache__' --exclude '.git' \
        "$PROJECT_DIR/" "$WORK_DIR/"
}

case "${1:-install}" in
    install)
        sync_source
        cd "$WORK_DIR"
        uv sync
        echo "[setup] done: deps in $WORK_DIR/.venv, work dir $WORK_DIR"
        ;;
    test)
        sync_source
        cd "$WORK_DIR"
        uv run pytest -q
        ;;
    dev)
        sync_source
        cd "$WORK_DIR"
        uv run pywrangler dev --port "${PORT:-8787}" --ip 127.0.0.1
        ;;
    deploy)
        sync_source
        cd "$WORK_DIR"
        uv run pywrangler deploy
        ;;
    clean)
        rm -rf "$WORK_DIR"
        echo "[setup] removed $WORK_DIR"
        ;;
    *)
        echo "usage: ./setup.sh [install|test|dev|deploy|clean]" >&2
        exit 2
        ;;
esac