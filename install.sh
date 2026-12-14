#!/usr/bin/env bash
# Install Tau for the current user on Fedora. Safe to re-run.
set -euo pipefail
cd "$(dirname "$0")"

MODEL="${TAU_MODEL:-qwen3:8b}"

echo "==> Checking Python"
python3 -c 'import sys; assert sys.version_info >= (3, 11), "need Python 3.11+"'

echo "==> Checking Ollama"
if ! command -v ollama >/dev/null; then
  echo "Ollama is not installed. Install it with:"
  echo "  curl -fsSL https://ollama.com/install.sh | sh"
  echo "then re-run this script."
  exit 1
fi
if ! ollama list >/dev/null 2>&1; then
  echo "Ollama isn't running. Start it with: sudo systemctl enable --now ollama"
  exit 1
fi
ollama list | grep -q "^${MODEL}" || ollama pull "$MODEL"

echo "==> Installing the tau command"
python3 -m pip install --user --upgrade .

echo "==> Config"
mkdir -p ~/.config/tau
if [ ! -f ~/.config/tau/config.toml ]; then
  sed "s/^model = .*/model = \"${MODEL}\"/" config.example.toml > ~/.config/tau/config.toml
  echo "Created ~/.config/tau/config.toml"
fi
chmod 600 ~/.config/tau/config.toml

echo "==> Background service"
mkdir -p ~/.config/systemd/user
cp systemd/tau.service ~/.config/systemd/user/
systemctl --user daemon-reload
# Always on: start now, start at every boot, keep running when logged out.
systemctl --user enable tau
loginctl enable-linger "$USER"
systemctl --user restart tau   # starts it, or picks up a new version on re-install
echo "Tau is running and watching. Turn him off any time with: tau off"

echo
echo "Done. Try:  tau doctor   then   tau status"
