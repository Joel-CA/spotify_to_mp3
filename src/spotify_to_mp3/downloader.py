"""Audio downloader and ID3v2 tagger using yt-dlp, FFmpeg, and mutagen."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import httpx

from .config import ProxyRotator, build_ytdlp_network_opts
from .models import MatchCandidate, Track

logger = logging.getLogger(__name__)

_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE_RE = re.compile(r"\s+")


def sanitize_filename(name: str, max_length: int = 140) -> str:
    """Produce a FAT32/Garmin-safe filename without extension."""
    cleaned = _INVALID_FILENAME_CHARS_RE.sub("", name)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(" .")
    if not cleaned:
        cleaned = "untitled"
    return cleaned[:max_length].rstrip(" .")


def build_track_filename(track: Track) -> str:
    """Return canonical '<Primary Artist> - <Title>.mp3' filename."""
    stem = sanitize_filename(f"{track.primary_artist} - {track.title}")
    return f"{stem}.mp3"


def embed_id3_tags(
    mp3_path: Path,
    track: Track,
    http_client: Optional[httpx.Client] = None,
) -> None:
    """Write ID3v2.3 metadata and album cover art into an MP3 file."""
    try:
        from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TALB, TDRC, TIT2, TPE1, TRCK
    except ImportError:
        logger.debug("mutagen not installed; skipping ID3 tagging for %s", mp3_path.name)
        return

    try:
        tags = ID3(str(mp3_path))
    except ID3NoHeaderError:
        tags = ID3()

    tags.add(TIT2(encoding=3, text=track.title))
    tags.add(TPE1(encoding=3, text=track.artists_display))
    if track.album:
        tags.add(TALB(encoding=3, text=track.album))
    if track.track_number is not None:
        tags.add(TRCK(encoding=3, text=str(track.track_number)))
    if track.release_year:
        tags.add(TDRC(encoding=3, text=track.release_year))

    if track.cover_url:
        try:
            if http_client is not None:
                resp = http_client.get(track.cover_url, timeout=10.0)
            else:
                with httpx.Client(timeout=10.0, follow_redirects=True) as client:
                    resp = client.get(track.cover_url)
            resp.raise_for_status()
            mime = resp.headers.get("content-type", "image/jpeg").split(";")[0]
            tags.add(
                APIC(
                    encoding=3,
                    mime=mime,
                    type=3,  # Front cover
                    desc="Cover",
                    data=resp.content,
                )
            )
        except Exception as exc:
            logger.debug("Could not embed album artwork for '%s': %s", track.title, exc)

    tags.save(str(mp3_path), v2_version=3)


class AudioDownloader:
    """Downloads candidate YouTube URLs to MP3 and applies Spotify ID3 metadata."""

    def __init__(
        self,
        audio_bitrate: str = "192",
        cookies_from_browser: Optional[str] = None,
        ytdlp_factory: Optional[Callable[[dict[str, Any]], Any]] = None,
        tag_fn: Optional[Callable[[Path, Track], None]] = None,
        cookies_file: Optional[Path] = None,
        proxies: Sequence[str] = (),
        pot_provider_url: Optional[str] = None,
    ) -> None:
        self.audio_bitrate = audio_bitrate
        self.cookies_from_browser = cookies_from_browser
        self.cookies_file = cookies_file
        self.pot_provider_url = pot_provider_url
        self._proxy_rotator = ProxyRotator(tuple(proxies))
        self._ytdlp_factory = ytdlp_factory
        self._tag_fn = tag_fn or embed_id3_tags

    def _build_ydl_opts(self, target_stem: Path) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "format": "bestaudio/best",
            "outtmpl": f"{target_stem}.%(ext)s",
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": self.audio_bitrate,
                }
            ],
        }
        opts.update(
            build_ytdlp_network_opts(
                cookies_from_browser=self.cookies_from_browser,
                cookies_file=self.cookies_file,
                proxy_rotator=self._proxy_rotator,
                pot_provider_url=self.pot_provider_url,
            )
        )
        return opts

    def download_track(
        self,
        track: Track,
        candidates: list[MatchCandidate],
        output_dir: Path,
        force: bool = False,
    ) -> tuple[Optional[Path], Optional[str], Optional[str], bool]:
        """Download the first working candidate to output_dir.

        Returns:
            (output_path, video_id, error_message, was_skipped)
        """
        output_dir.mkdir(parents=True, exist_ok=True)
        final_path = output_dir / build_track_filename(track)

        if final_path.exists() and not force:
            return final_path, None, None, True

        if not candidates:
            return None, None, "No matching YouTube audio candidates found.", False

        target_stem = final_path.with_suffix("")

        last_error: Optional[str] = None
        for candidate in candidates:
            ydl_opts = self._build_ydl_opts(target_stem)
            try:
                if self._ytdlp_factory is not None:
                    with self._ytdlp_factory(ydl_opts) as ydl:
                        ydl.download([candidate.url])
                else:
                    import yt_dlp

                    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                        ydl.download([candidate.url])

                if final_path.exists():
                    self._tag_fn(final_path, track)
                    return final_path, candidate.video_id, None, False

                last_error = f"Expected output file '{final_path.name}' was not created."
            except Exception as exc:
                last_error = str(exc)
                logger.warning(
                    "Candidate %s failed for '%s': %s", candidate.video_id, track.title, exc
                )

        return None, None, last_error or "All candidate URLs failed to download.", False
