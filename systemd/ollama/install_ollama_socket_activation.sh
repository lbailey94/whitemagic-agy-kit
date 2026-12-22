#!/usr/bin/env bash
set -euo pipefail

# W2.2-B On-Demand Ollama Socket Activation Installer & Verifier
# Safe by default: --dry-run prints exact commands without mutating systemd.
# Usage:
#   ./install_ollama_socket_activation.sh --dry-run
#   ./install_ollama_socket_activation.sh --verify
#   ./install_ollama_socket_activation.sh --user
#   sudo ./install_ollama_socket_activation.sh --system

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODE="dry-run"

case "${1:-}" in
  --user)   MODE="user" ;;
  --system) MODE="system" ;;
  --verify) MODE="verify" ;;
  --dry-run|"") MODE="dry-run" ;;
  *)
    echo "Usage: $0 [--dry-run|--verify|--user|--system]" >&2
    exit 2
    ;;
esac

if [[ "$MODE" == "verify" ]]; then
  echo "[verify] Checking staged unit syntax..."
  systemd-analyze --user verify \
    "$SCRIPT_DIR/user/ollama.socket" \
    "$SCRIPT_DIR/user/ollama-proxy.service" \
    "$SCRIPT_DIR/user/ollama.service" || true
  echo "[verify] Active unit status:"
  systemctl --user is-active ollama.socket ollama-proxy.service ollama.service 2>/dev/null || true
  systemctl is-active ollama.socket ollama-proxy.service ollama.service 2>/dev/null || true
  exit 0
fi

if [[ "$MODE" == "dry-run" ]]; then
  cat <<EOF
[dry-run] Detected user ollama.service: $(systemctl --user is-enabled ollama.service 2>/dev/null || echo 'not-installed')
[dry-run] Detected system ollama.service: $(systemctl is-enabled ollama.service 2>/dev/null || echo 'not-installed')

Exact 1-command USER install (recommended on T4800-S, no sudo required):
  $0 --user

Exact 1-command SYSTEM install (if using /etc/systemd/system/ollama.service):
  sudo $0 --system
EOF
  exit 0
fi

if [[ "$MODE" == "user" ]]; then
  USER_UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
  mkdir -p "$USER_UNIT_DIR"
  if [[ -f "$USER_UNIT_DIR/ollama.service" ]]; then
    cp -a "$USER_UNIT_DIR/ollama.service" "$USER_UNIT_DIR/ollama.service.bak.$(date +%Y%m%d%H%M%S)"
  fi
  install -m 0644 "$SCRIPT_DIR/user/ollama.socket" "$USER_UNIT_DIR/ollama.socket"
  install -m 0644 "$SCRIPT_DIR/user/ollama-proxy.service" "$USER_UNIT_DIR/ollama-proxy.service"
  install -m 0644 "$SCRIPT_DIR/user/ollama.service" "$USER_UNIT_DIR/ollama.service"
  systemctl --user daemon-reload
  systemctl --user disable --now ollama.service || true
  systemctl --user enable --now ollama.socket
  echo "[user] Installed and armed ollama.socket on 127.0.0.1:11434 (0 B idle RSS)."
  exit 0
fi

if [[ "$MODE" == "system" ]]; then
  if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    echo "ERROR: --system requires root (run with sudo)." >&2
    exit 1
  fi
  mkdir -p /etc/systemd/system/ollama.service.d
  install -m 0644 "$SCRIPT_DIR/system/ollama.socket" /etc/systemd/system/ollama.socket
  install -m 0644 "$SCRIPT_DIR/system/ollama-proxy.service" /etc/systemd/system/ollama-proxy.service
  install -m 0644 "$SCRIPT_DIR/system/ollama.service.d/override.conf" /etc/systemd/system/ollama.service.d/override.conf
  systemctl daemon-reload
  systemctl disable --now ollama.service || true
  systemctl enable --now ollama.socket
  echo "[system] Installed and armed ollama.socket on 127.0.0.1:11434 (0 B idle RSS)."
  exit 0
fi
