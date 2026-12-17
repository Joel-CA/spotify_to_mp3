"""Modern CLI for spotify-to-mp3 (download, import, and local web server)."""

from __future__ import annotations

import argparse
import sys
import webbrowser
from pathlib import Path
from typing import Optional

from rich.console import Console
from rich.progress import BarColumn, Progress, SpinnerColumn, TaskProgressColumn, TextColumn
from rich.table import Table

from .cache import TrackCache
from .config import Settings, check_system_dependencies
from .downloader import AudioDownloader
from .importer import load_tracks_from_file
from .models import DownloadSummary, Track
from .pipeline import PlaylistPipeline
from .spotify_client import SpotifyClient, parse_spotify_ref, parse_track_id
from .youtube_resolver import YouTubeResolver

console = Console()


def _print_dependency_warnings() -> None:
    deps = check_system_dependencies()
    if not deps["ffmpeg"]:
        console.print(
            "[yellow]Warning:[/yellow] FFmpeg was not found on PATH. "
            "MP3 conversion will fail until FFmpeg is installed."
        )
    if not deps["js_runtime"]:
        console.print(
            "[yellow]Warning:[/yellow] No JS runtime (Deno/Node/Bun/QuickJS) found on PATH. "
            "Install Deno 2.0+ for reliable YouTube downloads with yt-dlp."
        )


def _run_pipeline_with_progress(
    playlist_name: str,
    tracks: list[Track],
    settings: Settings,
    output_dir: Path,
    max_results: int,
    workers: int,
    bitrate: str,
    cookies_from_browser: Optional[str],
    force: bool,
    use_cache: bool,
    output_subdir: Optional[str] = None,
) -> DownloadSummary:
    cache = TrackCache(settings.cache_db_path) if use_cache else None
    resolver = YouTubeResolver(max_duration_delta_sec=settings.max_duration_delta_sec)
    downloader = AudioDownloader(
        audio_bitrate=bitrate,
        cookies_from_browser=cookies_from_browser,
    )
    pipeline = PlaylistPipeline(
        resolver=resolver,
        downloader=downloader,
        cache=cache,
        max_workers=workers,
        max_results=max_results,
        request_jitter_sec=settings.request_jitter_sec,
    )

    with Progress(
        SpinnerColumn(),
        TextColumn("[bold cyan]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        console=console,
    ) as progress:
        task_id = progress.add_task(f"Syncing '{playlist_name}'", total=len(tracks))

        def _on_event(event: dict) -> None:
            if event.get("type") == "track_done":
                progress.advance(task_id, 1)

        summary = pipeline.run(
            playlist_name=playlist_name,
            tracks=tracks,
            base_output_dir=output_dir,
            force=force,
            use_cache=use_cache,
            on_event=_on_event,
            output_subdir=output_subdir,
        )

    _print_summary(summary)
    return summary


def _print_summary(summary: DownloadSummary) -> None:
    table = Table(title=f"Summary: {summary.playlist_name}")
    table.add_column("Metric", style="bold")
    table.add_column("Count", justify="right")
    table.add_row("Total tracks", str(summary.total))
    table.add_row("[green]Downloaded[/green]", str(len(summary.downloaded)))
    table.add_row("[cyan]Skipped (already exists)[/cyan]", str(len(summary.skipped)))
    table.add_row("[red]Failed[/red]", str(len(summary.failed)))
    console.print(table)
    console.print(f"Output directory: [bold]{summary.output_dir}[/bold]")

    if summary.failed:
        console.print("\n[bold red]Failed tracks:[/bold red]")
        for item in summary.failed:
            console.print(
                f"  - {item.track.primary_artist} - {item.track.title}: {item.error}"
            )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="spotify-to-mp3",
        description="Download Spotify playlists as ID3-tagged MP3 files via YouTube Music / yt-dlp.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    def _add_common_download_flags(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--playlist-name",
            "--playlist_name",
            dest="playlist_name",
            default=None,
            help="Override output folder name (defaults to Spotify playlist name or filename).",
        )
        sub.add_argument(
            "--output",
            "-o",
            type=Path,
            default=None,
            help="Base output directory (default: downloads).",
        )
        sub.add_argument(
            "--max-results",
            "--max_results",
            dest="max_results",
            type=int,
            default=None,
            help="Maximum YouTube audio candidates to try per song (default: 3).",
        )
        sub.add_argument(
            "--workers",
            "-w",
            type=int,
            default=None,
            help="Concurrent download workers (default: 3).",
        )
        sub.add_argument(
            "--bitrate",
            default=None,
            help="MP3 bitrate in kbps (default: 192).",
        )
        sub.add_argument(
            "--cookies-from-browser",
            default=None,
            help="Browser name for yt-dlp cookies (e.g. chrome, firefox, safari).",
        )
        sub.add_argument(
            "--force",
            action="store_true",
            help="Re-download tracks even if the MP3 file already exists.",
        )
        sub.add_argument(
            "--no-cache",
            action="store_true",
            help="Bypass the SQLite track match cache.",
        )

    dl = subparsers.add_parser(
        "download", help="Download a Spotify song or playlist by URL, URI, or ID."
    )
    dl.add_argument(
        "playlist_id", type=str, help="Spotify track or playlist URL, URI, or 22-char ID."
    )
    dl.add_argument(
        "--track",
        action="store_true",
        help="Treat a bare 22-char ID as a single track instead of a playlist.",
    )
    _add_common_download_flags(dl)

    imp = subparsers.add_parser(
        "import",
        help="Download tracks from an Exportify CSV or JSON file (no Spotify API required).",
    )
    imp.add_argument("file_path", type=Path, help="Path to a .csv or .json playlist export.")
    _add_common_download_flags(imp)

    srv = subparsers.add_parser(
        "serve",
        help="Launch the local-first web UI (with Spotify PKCE login & CSV/JSON import).",
    )
    srv.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    srv.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000).")
    srv.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically open the browser.",
    )

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = Settings.from_env()

    if args.command == "serve":
        import uvicorn

        from .web.app import create_app

        _print_dependency_warnings()
        url = f"http://{args.host}:{args.port}"
        console.print(f"[bold green]Starting Spotify to MP3 web UI at {url}[/bold green]")
        if not args.no_browser and args.host in ("127.0.0.1", "localhost"):
            webbrowser.open(url)
        uvicorn.run(create_app(settings=settings), host=args.host, port=args.port)
        return 0

    _print_dependency_warnings()
    output_dir = args.output or settings.output_dir
    max_results = args.max_results or settings.max_results
    workers = args.workers or settings.max_workers
    bitrate = args.bitrate or settings.audio_bitrate
    cookies = args.cookies_from_browser or settings.cookies_from_browser

    if args.command == "download":
        client = SpotifyClient(settings=settings)
        ref_kind, ref_id = parse_spotify_ref(args.playlist_id)
        if getattr(args, "track", False):
            ref_kind = "track"
            ref_id = parse_track_id(args.playlist_id)
        if ref_kind == "track":
            playlist_name, tracks = client.get_track(ref_id)
            effective_name = args.playlist_name or playlist_name
            output_subdir = args.playlist_name or "Singles"
        else:
            playlist_name, tracks = client.get_playlist_tracks(args.playlist_id)
            effective_name = args.playlist_name or playlist_name
            output_subdir = effective_name
    elif args.command == "import":
        playlist_name, tracks = load_tracks_from_file(args.file_path)
        effective_name = args.playlist_name or playlist_name
        output_subdir = effective_name
    else:
        parser.print_help()
        return 1

    summary = _run_pipeline_with_progress(
        playlist_name=effective_name,
        tracks=tracks,
        settings=settings,
        output_dir=output_dir,
        max_results=max_results,
        workers=workers,
        bitrate=bitrate,
        cookies_from_browser=cookies,
        force=args.force,
        use_cache=not args.no_cache,
        output_subdir=output_subdir,
    )
    return 0 if not summary.failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
