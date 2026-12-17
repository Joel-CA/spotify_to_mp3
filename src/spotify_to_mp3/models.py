"""Core data models for spotify_to_mp3."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional


class DownloadStatus(str, Enum):
    DOWNLOADED = "downloaded"
    SKIPPED = "skipped"
    FAILED = "failed"


@dataclass(slots=True)
class Track:
    """Normalized representation of a music track from Spotify or CSV/JSON import."""

    title: str
    artists: list[str]
    spotify_id: Optional[str] = None
    album: Optional[str] = None
    duration_ms: Optional[int] = None
    track_number: Optional[int] = None
    release_year: Optional[str] = None
    cover_url: Optional[str] = None

    @property
    def primary_artist(self) -> str:
        return self.artists[0] if self.artists else "Unknown Artist"

    @property
    def artists_display(self) -> str:
        return ", ".join(self.artists) if self.artists else "Unknown Artist"

    @property
    def duration_seconds(self) -> Optional[float]:
        if self.duration_ms is None:
            return None
        return self.duration_ms / 1000.0

    @property
    def search_query(self) -> str:
        return f"{self.title} {self.artists_display}".strip()

    @property
    def cache_key(self) -> str:
        if self.spotify_id:
            return f"spotify:{self.spotify_id}"
        norm = f"{self.primary_artist.lower().strip()}::{self.title.lower().strip()}"
        return f"meta:{norm}"


@dataclass(slots=True)
class MatchCandidate:
    """A candidate YouTube / YouTube Music audio match."""

    video_id: str
    title: str
    artist: str = ""
    duration_seconds: Optional[float] = None
    source: str = "ytmusic"
    score: float = 0.0

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"


@dataclass(slots=True)
class PlaylistSummary:
    """Metadata summary for a Spotify playlist."""

    id: str
    name: str
    track_count: int
    owner: str = ""
    image_url: Optional[str] = None
    public: Optional[bool] = None


@dataclass(slots=True)
class TrackResult:
    """Result of processing a single track."""

    track: Track
    status: DownloadStatus
    output_path: Optional[Path] = None
    video_id: Optional[str] = None
    error: Optional[str] = None
    from_cache: bool = False
    skip_reason: Optional[str] = None
    reason: Optional[str] = None


@dataclass(slots=True)
class DownloadSummary:
    """Aggregate report for a playlist download run."""

    playlist_name: str
    output_dir: Path
    results: list[TrackResult] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def downloaded(self) -> list[TrackResult]:
        return [r for r in self.results if r.status == DownloadStatus.DOWNLOADED]

    @property
    def skipped(self) -> list[TrackResult]:
        return [r for r in self.results if r.status == DownloadStatus.SKIPPED]

    @property
    def failed(self) -> list[TrackResult]:
        return [r for r in self.results if r.status == DownloadStatus.FAILED]
