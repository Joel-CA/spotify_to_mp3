#!/usr/bin/env python3
"""Cross-platform one-command setup and launcher for Spotify to MP3.

Runs directly via the signed `py` / `python3` interpreter so Windows 11 Smart App Control
does not block it the way it blocks unsigned downloaded .bat scripts.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _venv_paths() -> tuple[Path, Path]:
    if platform.system() == "Windows":
        return ROOT / ".venv" / "Scripts" / "python.exe", ROOT / ".venv" / "Scripts" / "spotify-to-mp3.exe"
    return ROOT / ".venv" / "bin" / "python", ROOT / ".venv" / "bin" / "spotify-to-mp3"


def _check_prereqs() -> None:
    is_win = platform.system() == "Windows"
    is_mac = platform.system() == "Darwin"

    if not shutil.which("ffmpeg"):
        print("[NOTICE] FFmpeg is not installed yet (required to convert audio to MP3).")
        if is_win:
            print("         Run in PowerShell, then open a new terminal:")
            print("             winget install --id Gyan.FFmpeg -e")
        elif is_mac:
            print("         Run: brew install ffmpeg")
        else:
            print("         Run: sudo apt update && sudo apt install -y ffmpeg")
        print()

    if not any(shutil.which(rt) for rt in ("deno", "node", "bun", "qjs")):
        print("[NOTICE] No JavaScript runtime (Deno or Node) detected (needed by yt-dlp for YouTube).")
        if is_win:
            print("         Run in PowerShell, then open a new terminal:")
            print("             winget install --id DenoLand.Deno -e")
        elif is_mac:
            print("         Run: brew install deno")
        else:
            print("         Run: curl -fsSL https://deno.land/install.sh | sh")
        print()


def main() -> int:
    os.chdir(ROOT)
    print("==================================================")
    print("  Spotify to MP3 - Setup & Launcher")
    print("==================================================\n")

    if sys.version_info < (3, 11):
        print(f"[ERROR] Python 3.11+ is required (found {platform.python_version()}).")
        return 1

    _check_prereqs()

    venv_python, cli_exe = _venv_paths()

    if not venv_python.exists():
        print("Creating local virtual environment (.venv)...")
        subprocess.run([sys.executable, "-m", "venv", str(ROOT / ".venv")], check=True)

    if not cli_exe.exists():
        print("Installing Spotify to MP3 and dependencies (first-time setup)...")
        subprocess.run([str(venv_python), "-m", "pip", "install", "--upgrade", "pip"], check=True)
        subprocess.run([str(venv_python), "-m", "pip", "install", "-e", "."], check=True)

    print("\nLaunching Spotify to MP3 web app at http://127.0.0.1:8000 ...")
    print("Keep this window open while using the app. Press Ctrl+C to stop.\n")
    return subprocess.call([str(cli_exe), "serve", *sys.argv[1:]])


if __name__ == "__main__":
    raise SystemExit(main())
