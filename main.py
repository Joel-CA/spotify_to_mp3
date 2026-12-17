"""Backward-compatible root entrypoint.

Preserves `python3 main.py <playlist_id> [--playlist_name ...] [--max_results ...]`
while delegating to the modernized `spotify_to_mp3` package.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running directly from a cloned repo without `pip install -e .`
_SRC_DIR = Path(__file__).resolve().parent / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from spotify_to_mp3.cli import main as cli_main  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    known_subcommands = {"download", "import", "serve", "-h", "--help"}
    if args and args[0] not in known_subcommands:
        args = ["download", *args]
    return cli_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
