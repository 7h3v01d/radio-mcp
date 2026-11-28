#!/usr/bin/env bash
# RADIO//MCP installer for macOS and Linux.
#   ./install.sh            install / upgrade
#   ./install.sh --uninstall
# Installs into ~/.radio-mcp/venv and links `radio-mcp` into ~/.local/bin. No sudo needed.
set -euo pipefail

HOME_DIR="${RADIO_MCP_HOME:-$HOME/.radio-mcp}"
VENV="$HOME_DIR/venv"
BIN="$HOME/.local/bin"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
A=$'\033[38;5;214m'; G=$'\033[32m'; R=$'\033[31m'; D=$'\033[2m'; X=$'\033[0m'

if [[ "${1:-}" == "--uninstall" ]]; then
  rm -f "$BIN/radio-mcp"; rm -rf "$VENV"
  echo "${G}Removed${X} the app. Your settings and presets are kept in $HOME_DIR (delete it to remove them too)."
  exit 0
fi

echo "${A}RADIO//MCP installer${X}"
PY=""
for c in python3.13 python3.12 python3.11 python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    PY="$c"; break
  fi
done
if [[ -z "$PY" ]]; then
  echo "${R}Python 3.11+ not found.${X} Install it (macOS: brew install python · Debian/Ubuntu: sudo apt install python3 python3-venv) and rerun."
  exit 1
fi
echo "  python   $("$PY" --version)"

mkdir -p "$HOME_DIR" "$BIN"
if [[ ! -x "$VENV/bin/python" ]]; then
  "$PY" -m venv "$VENV" || { echo "${R}venv failed.${X} On Debian/Ubuntu: sudo apt install python3-venv"; exit 1; }
fi
"$VENV/bin/python" -m pip install --upgrade --quiet pip
"$VENV/bin/python" -m pip install --upgrade --quiet "$SRC"
ln -sf "$VENV/bin/radio-mcp" "$BIN/radio-mcp"
echo "  ${G}installed${X} $("$VENV/bin/radio-mcp" version)  →  $BIN/radio-mcp"

"$VENV/bin/radio-mcp" init >/dev/null || true
case ":$PATH:" in
  *":$BIN:"*) ;;
  *) echo "  ${A}note${X}    $BIN is not on your PATH. Add this to ~/.bashrc or ~/.zshrc:"
     echo "            export PATH=\"\$HOME/.local/bin:\$PATH\"" ;;
esac

echo
"$VENV/bin/radio-mcp" doctor || true
echo
echo "${G}Done.${X} Start the radio with:  ${A}radio-mcp${X}     ${D}(then: radio-mcp connect · radio-mcp dj · radio-mcp help)${X}"
