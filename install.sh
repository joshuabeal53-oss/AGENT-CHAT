#!/bin/bash
# Installs Agent Chat for the current user. Safe to run again to update.
#
#   ./install.sh
#
# What it does: finds Python 3.10 or newer, makes a private Python environment
# in ~/.agentchat/venv, installs this folder into it, puts an `agentchat`
# command in ~/.local/bin, and creates ~/.agentchat/config.json and a private
# access token. It does not need sudo and does not start anything.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOME_DIR="${AGENTCHAT_HOME:-$HOME/.agentchat}"
BIN_DIR="$HOME/.local/bin"

find_python() {
  local candidate
  for candidate in python3.13 python3.12 python3.11 python3.10 python3 \
      /opt/homebrew/bin/python3 /usr/local/bin/python3; do
    if command -v "$candidate" >/dev/null 2>&1 &&
       "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      command -v "$candidate"
      return 0
    fi
  done
  return 1
}

if ! PYTHON="$(find_python)"; then
  echo "Agent Chat needs Python 3.10 or newer, and none was found."
  echo "Install it from https://www.python.org/downloads/ (or: brew install python)"
  echo "then run ./install.sh again."
  exit 1
fi
echo "Using $("$PYTHON" --version) at $PYTHON"

mkdir -p "$HOME_DIR" "$BIN_DIR"
chmod 700 "$HOME_DIR"
if [ ! -x "$HOME_DIR/venv/bin/python" ]; then
  "$PYTHON" -m venv "$HOME_DIR/venv"
fi
echo "Installing (this downloads the Anthropic and OpenAI libraries)..."
"$HOME_DIR/venv/bin/python" -m pip install --quiet --upgrade pip
"$HOME_DIR/venv/bin/python" -m pip install --quiet --upgrade "$HERE"
ln -sf "$HOME_DIR/venv/bin/agentchat" "$BIN_DIR/agentchat"

"$BIN_DIR/agentchat" init

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *)
    PROFILE="$HOME/.zprofile"
    LINE='export PATH="$HOME/.local/bin:$PATH"'
    if ! grep -qsF "$LINE" "$PROFILE"; then
      printf '\n# Added by Agent Chat\n%s\n' "$LINE" >> "$PROFILE"
      echo "Added ~/.local/bin to your PATH in $PROFILE."
    fi
    echo "Open a new Terminal window so the 'agentchat' command is found."
    ;;
esac

echo
echo "Installed. See what each agent still needs with:  agentchat doctor"
