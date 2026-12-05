#!/usr/bin/env bash
# Run on the Jetson from ~/kuro-chat: installs the web chat as a user service that starts on boot.
set -eu
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
[ -x .venv/bin/python ] || { python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt; }
# A transient unit from an earlier `systemd-run` blocks the name; stop it first.
systemctl --user stop kuro-chat 2>/dev/null || true
mkdir -p ~/.config/systemd/user
cp deploy/kuro-chat.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now kuro-chat
systemctl --user --no-pager status kuro-chat | head -5
loginctl show-user "$USER" -p Linger | grep -q yes ||
  echo "To start it at boot without anyone logging in, run once: sudo loginctl enable-linger $USER"
