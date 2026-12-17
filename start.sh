#!/usr/bin/env bash
set -euo pipefail

# Always run from the folder containing this script
cd "$(dirname "$0")"

echo "=================================================="
echo "  Spotify to MP3 - One-Click Setup & Launcher"
echo "=================================================="
echo ""

# 1. Locate Python 3
if command -v python3 >/dev/null 2>&1; then
    PY_CMD="python3"
elif command -v python >/dev/null 2>&1; then
    PY_CMD="python"
else
    echo "[ERROR] Python 3.11+ was not found."
    echo "  macOS:  brew install python@3.12"
    echo "  Ubuntu: sudo apt update && sudo apt install -y python3 python3-venv python3-pip"
    exit 1
fi

# 2. Check FFmpeg and JS runtime
if ! command -v ffmpeg >/dev/null 2>&1; then
    echo "[NOTICE] FFmpeg is not installed yet (required to convert downloads to MP3)."
    echo "  macOS:  brew install ffmpeg"
    echo "  Ubuntu: sudo apt update && sudo apt install -y ffmpeg"
    echo ""
fi

if ! command -v deno >/dev/null 2>&1 && ! command -v node >/dev/null 2>&1 && ! command -v bun >/dev/null 2>&1; then
    echo "[NOTICE] No JavaScript runtime (Deno or Node) detected (needed by yt-dlp for YouTube)."
    echo "  macOS:       brew install deno"
    echo "  Linux/macOS: curl -fsSL https://deno.land/install.sh | sh"
    echo ""
fi

# 3. Create virtual environment if missing
if [ ! -x ".venv/bin/python" ]; then
    echo "Creating local virtual environment (.venv)..."
    "$PY_CMD" -m venv .venv
fi

# 4. Install package if CLI entrypoint is not installed yet
if [ ! -x ".venv/bin/spotify-to-mp3" ]; then
    echo "Installing Spotify to MP3 and dependencies (first-time setup)..."
    .venv/bin/python -m pip install --upgrade pip
    .venv/bin/python -m pip install -e .
fi

echo ""
echo "Launching Spotify to MP3 web app at http://127.0.0.1:8000 ..."
echo "Press Ctrl+C to stop."
echo ""
exec .venv/bin/spotify-to-mp3 serve
