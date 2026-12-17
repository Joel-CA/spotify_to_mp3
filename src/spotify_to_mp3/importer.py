"""Playlist import from CSV (Exportify-compatible) or JSON files.

Provides a first-class fallback for users without a Spotify Premium developer app.
"""

from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path
from typing import Iterable

from .models import Track

_SPOTIFY_TRACK_URI_RE = re.compile(r"(?:spotify:track:|open\.spotify\.com/track/)([A-Za-z0-9]{22})")


def _extract_track_id(value: str | None) -> str | None:
    if not value:
        return None
    val = value.strip()
    match = _SPOTIFY_TRACK_URI_RE.search(val)
    if match:
        return match.group(1)
    if re.fullmatch(r"[A-Za-z0-9]{22}", val):
        return val
    return None


def _parse_int(value: str | int | None) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (ValueError, TypeError):
        return None


def _split_artists(raw: str | Iterable[str] | None) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        # Exportify uses "; " or ", " depending on version
        sep = ";" if ";" in raw else ","
        return [part.strip() for part in raw.split(sep) if part.strip()]
    return [str(a).strip() for a in raw if str(a).strip()]


def _first_present(row: dict[str, str], keys: tuple[str, ...]) -> str:
    lowered = {k.strip().lower(): v for k, v in row.items() if k is not None}
    for key in keys:
        val = lowered.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def parse_csv_tracks(content: str) -> list[Track]:
    """Parse tracks from an Exportify or generic CSV string."""
    reader = csv.DictReader(io.StringIO(content.lstrip("\ufeff")))
    tracks: list[Track] = []
    for idx, row in enumerate(reader, start=1):
        title = _first_present(row, ("track name", "title", "name", "song"))
        artist_raw = _first_present(
            row, ("artist name(s)", "artist names", "artist", "artists")
        )
        if not title:
            continue

        artists = _split_artists(artist_raw) or ["Unknown Artist"]
        uri_or_id = _first_present(row, ("track uri", "spotify_id", "id", "track id"))
        album = _first_present(row, ("album name", "album")) or None
        duration_ms = _parse_int(
            _first_present(row, ("duration (ms)", "duration_ms", "duration"))
        )
        release_date = _first_present(
            row, ("album release date", "release_date", "release_year", "year")
        )
        release_year = release_date[:4] if len(release_date) >= 4 else None
        cover_url = _first_present(row, ("album image url", "cover_url", "image")) or None
        track_num = _parse_int(_first_present(row, ("track number", "track_number"))) or idx

        tracks.append(
            Track(
                title=title,
                artists=artists,
                spotify_id=_extract_track_id(uri_or_id),
                album=album,
                duration_ms=duration_ms,
                track_number=track_num,
                release_year=release_year,
                cover_url=cover_url,
            )
        )
    return tracks


def parse_json_tracks(content: str) -> list[Track]:
    """Parse tracks from a JSON array or {"tracks": [...]} object."""
    data = json.loads(content)
    if isinstance(data, dict):
        items = data.get("tracks") or data.get("items") or []
    elif isinstance(data, list):
        items = data
    else:
        raise ValueError("JSON must be a list of tracks or an object with a 'tracks' list.")

    tracks: list[Track] = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or item.get("name") or "").strip()
        if not title:
            continue
        artists = _split_artists(item.get("artists") or item.get("artist")) or ["Unknown Artist"]
        tracks.append(
            Track(
                title=title,
                artists=artists,
                spotify_id=_extract_track_id(
                    str(item.get("spotify_id") or item.get("uri") or item.get("id") or "")
                ),
                album=item.get("album") or None,
                duration_ms=_parse_int(item.get("duration_ms")),
                track_number=_parse_int(item.get("track_number")) or idx,
                release_year=(
                    str(item["release_year"])[:4] if item.get("release_year") else None
                ),
                cover_url=item.get("cover_url") or None,
            )
        )
    return tracks


def load_tracks_from_file(file_path: Path | str) -> tuple[str, list[Track]]:
    """Load tracks from a CSV or JSON file and return (playlist_name, tracks)."""
    path = Path(file_path)
    content = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()
    if suffix == ".json":
        tracks = parse_json_tracks(content)
    elif suffix == ".csv":
        tracks = parse_csv_tracks(content)
    else:
        raise ValueError(f"Unsupported import format '{suffix}'. Use .csv or .json.")
    return path.stem, tracks
