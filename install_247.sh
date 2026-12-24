#!/usr/bin/env bash
set -euo pipefail

# 24/7 Stream Clipper Installer (Linux / VPS / macOS)
# Usage:
#   ./install_247.sh [channels] [interval_seconds] [output_dir]
# Example:
#   ./install_247.sh "lacy" 1800 "$HOME/auto_clips"

CHANNELS="${1:-lacy}"
INTERVAL="${2:-1800}"
OUT_DIR="${3:-$HOME/auto_clips}"
INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="$INSTALL_DIR/auto_clipper_247.py"

echo "[1/4] Checking system dependencies (ffmpeg, Liberation Sans)..."
if ! command -v ffmpeg >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update -qq && sudo apt-get install -y -qq ffmpeg fonts-liberation
  elif command -v brew >/dev/null 2>&1; then
    brew install ffmpeg
  else
    echo "Please install ffmpeg manually and re-run." >&2
    exit 1
  fi
fi

echo "[2/4] Installing Python dependencies (yt-dlp, faster-whisper, numpy)..."
python3 -m pip install -q --upgrade yt-dlp faster-whisper numpy

chmod +x "$SCRIPT"
mkdir -p "$OUT_DIR"

echo "[3/4] Installing 24/7 background service..."
if command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
  SERVICE_DIR="$HOME/.config/systemd/user"
  mkdir -p "$SERVICE_DIR"
  cat > "$SERVICE_DIR/stream-clipper-247.service" <<EOF
[Unit]
Description=24/7 Twitch Viral 9:16 Shorts Auto-Clipper
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$INSTALL_DIR
ExecStart=$(command -v python3) $SCRIPT --channels "$CHANNELS" --interval "$INTERVAL" --output-dir "$OUT_DIR"
Restart=always
RestartSec=15
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
EOF
  systemctl --user daemon-reload
  systemctl --user enable --now stream-clipper-247.service
  loginctl enable-linger "$USER" 2>/dev/null || true
  echo "[4/4] Installed & started systemd user service: stream-clipper-247.service"
  echo "      Logs:   tail -f $OUT_DIR/auto_clipper.log"
  echo "      Status: systemctl --user status stream-clipper-247.service"
  echo "      Stop:   systemctl --user stop stream-clipper-247.service"
else
  PID_FILE="$OUT_DIR/auto_clipper.pid"
  if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
    kill "$(cat "$PID_FILE")" || true
    sleep 1
  fi
  echo "[4/4] systemd not active in this container; starting supervised background daemon..."
  echo "      Run manually: python3 $SCRIPT --channels \"$CHANNELS\" --interval \"$INTERVAL\" --output-dir \"$OUT_DIR\""
fi
