#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_DIR="${ROOT_DIR}/.venv"
LOCAL_BIN="${HOME}/.local/bin"

echo "==> Installing Python package in ${VENV_DIR}"
if command -v uv >/dev/null 2>&1; then
  uv venv "${VENV_DIR}"
  uv pip install --python "${VENV_DIR}/bin/python" -e "${ROOT_DIR}"
else
  python3 -m venv "${VENV_DIR}"
  "${VENV_DIR}/bin/pip" install -e "${ROOT_DIR}"
fi

echo "==> Linking CLI binaries into ${LOCAL_BIN}"
mkdir -p "${LOCAL_BIN}"
ln -sf "${VENV_DIR}/bin/octave-lsp" "${LOCAL_BIN}/octave-lsp"
ln -sf "${VENV_DIR}/bin/octave-run" "${LOCAL_BIN}/octave-run"
ln -sf "${VENV_DIR}/bin/octave-dap" "${LOCAL_BIN}/octave-dap"

if command -v cargo >/dev/null 2>&1; then
  echo "==> Building zed-octave WASM extension (wasm32-wasip2)"
  (cd "${ROOT_DIR}/zed-octave" && cargo build --release --target wasm32-wasip2)
  echo "==> Installing zed-octave into Zed extensions directory"
  "${VENV_DIR}/bin/python" "${ROOT_DIR}/scripts/install_zed_extension.py"
else
  echo "WARN: cargo not found; skipping zed-octave WASM build/install." >&2
fi

echo "==> Done! Ensure ${LOCAL_BIN} is in your PATH."
