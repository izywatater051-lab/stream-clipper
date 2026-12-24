#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "ffmpeg not found. Installing..."
  if [[ "$(uname -s)" == "Darwin" ]]; then
    brew install ffmpeg
  elif command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update && sudo apt-get install -y ffmpeg
  else
    echo "Please install ffmpeg first, then re-run this script." >&2
    exit 1
  fi
fi

python3 -m pip install -r "${SCRIPT_DIR}/requirements.txt"

python3 "${SCRIPT_DIR}/clipper.py" \
  --input "https://www.youtube.com/live/VnK2QEnDGjw" \
  --output-dir "${SCRIPT_DIR}/clips" \
  --clips 5 \
  --duration 35 \
  --layout crop \
  --credit "Credit: @IShowSpeed" \
  --captions \
  --timestamps "02:18:57,01:51:45,00:53:10,00:05:01,01:29:10"
