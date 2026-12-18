"""Quota-free YouTube audio resolver using ytmusicapi (primary) and yt-dlp ytsearch (fallback).

Replaces the legacy YouTube Data API v3 search.list integration, eliminating the
Google Cloud API key requirement and the ~100 songs/day quota ceiling.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from .config import ProxyRotator, build_ytdlp_network_opts
from .models import MatchCandidate, Track

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


def _tokenize(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(text.lower()))


def parse_duration_string(duration_text: Optional[str]) -> Optional[float]:
    """Parse 'MM:SS' or 'HH:MM:SS' duration strings returned by ytmusicapi."""
    if not duration_text:
        return None
    parts = duration_text.strip().split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        return float(nums[0] * 60 + nums[1])
    if len(nums) == 3:
        return float(nums[0] * 3600 + nums[1] * 60 + nums[2])
    return None


def score_candidate(
    track: Track,
    candidate: MatchCandidate,
    max_duration_delta_sec: float = 20.0,
) -> Optional[float]:
    """Score a candidate match; returns None if duration mismatch exceeds threshold."""
    if track.duration_seconds is not None and candidate.duration_seconds is not None:
        delta = abs(track.duration_seconds - candidate.duration_seconds)
        if delta > max_duration_delta_sec:
            return None
        duration_score = max(0.0, 1.0 - (delta / max(max_duration_delta_sec, 1.0)))
    else:
        duration_score = 0.5

    track_title_tokens = _tokenize(track.title)
    cand_title_tokens = _tokenize(candidate.title)
    title_overlap = (
        len(track_title_tokens & cand_title_tokens) / max(len(track_title_tokens), 1)
    )
    if track_title_tokens and title_overlap == 0.0:
        return None

    track_artist_tokens = _tokenize(" ".join(track.artists))
    cand_artist_tokens = _tokenize(f"{candidate.artist} {candidate.title}")
    artist_overlap = (
        len(track_artist_tokens & cand_artist_tokens) / max(len(track_artist_tokens), 1)
    )

    source_bonus = 0.15 if candidate.source == "ytmusic" else 0.0
    score = (0.45 * title_overlap) + (0.30 * artist_overlap) + (0.25 * duration_score) + source_bonus
    return round(score, 4)


class YouTubeResolver:
    """Resolves Spotify Track metadata to ranked YouTube audio MatchCandidates."""

    def __init__(
        self,
        max_duration_delta_sec: float = 20.0,
        ytmusic_client: Any = None,
        ytdlp_search_fn: Optional[Callable[[str, int], list[MatchCandidate]]] = None,
        cookies_from_browser: Optional[str] = None,
        cookies_file: Optional[Path] = None,
        proxies: Sequence[str] = (),
        pot_provider_url: Optional[str] = None,
    ) -> None:
        self.max_duration_delta_sec = max_duration_delta_sec
        self._ytmusic = ytmusic_client
        self._ytdlp_search_fn = ytdlp_search_fn
        self._cookies_from_browser = cookies_from_browser
        self._cookies_file = cookies_file
        self._proxy_rotator = ProxyRotator(tuple(proxies))
        self._pot_provider_url = pot_provider_url

    def _get_ytmusic(self) -> Any:
        if self._ytmusic is not None:
            return self._ytmusic
        try:
            from ytmusicapi import YTMusic

            self._ytmusic = YTMusic()
        except Exception as exc:
            logger.debug("ytmusicapi unavailable, will fall back to yt-dlp ytsearch: %s", exc)
            return None
        return self._ytmusic

    def _search_ytmusic(self, query: str, limit: int) -> list[MatchCandidate]:
        ytm = self._get_ytmusic()
        if ytm is None:
            return []
        try:
            results = ytm.search(query, filter="songs", limit=max(limit, 5))
        except Exception as exc:
            logger.warning("ytmusicapi search failed for '%s': %s", query, exc)
            return []

        candidates: list[MatchCandidate] = []
        for item in results or []:
            video_id = item.get("videoId")
            if not video_id:
                continue
            artists = ", ".join(
                a.get("name", "") for a in (item.get("artists") or []) if isinstance(a, dict)
            )
            dur_sec = item.get("duration_seconds")
            if dur_sec is None:
                dur_sec = parse_duration_string(item.get("duration"))
            candidates.append(
                MatchCandidate(
                    video_id=video_id,
                    title=item.get("title") or "",
                    artist=artists,
                    duration_seconds=float(dur_sec) if dur_sec is not None else None,
                    source="ytmusic",
                )
            )
        return candidates

    def _search_ytdlp(self, query: str, limit: int) -> list[MatchCandidate]:
        if self._ytdlp_search_fn is not None:
            return self._ytdlp_search_fn(query, limit)

        import yt_dlp

        search_expr = f"ytsearch{max(limit, 5)}:{query}"
        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": True,
        }
        ydl_opts.update(
            build_ytdlp_network_opts(
                cookies_from_browser=self._cookies_from_browser,
                cookies_file=self._cookies_file,
                proxy_rotator=self._proxy_rotator,
                pot_provider_url=self._pot_provider_url,
            )
        )
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(search_expr, download=False)
        except Exception as exc:
            logger.warning("yt-dlp ytsearch failed for '%s': %s", query, exc)
            return []

        entries = (info or {}).get("entries") or []
        candidates: list[MatchCandidate] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            video_id = entry.get("id")
            if not video_id:
                continue
            duration = entry.get("duration")
            candidates.append(
                MatchCandidate(
                    video_id=video_id,
                    title=entry.get("title") or "",
                    artist=entry.get("uploader") or entry.get("channel") or "",
                    duration_seconds=float(duration) if duration is not None else None,
                    source="ytdlp",
                )
            )
        return candidates

    def resolve(self, track: Track, max_results: int = 3) -> list[MatchCandidate]:
        """Return up to max_results ranked MatchCandidates for the given track."""
        query = track.search_query
        raw_candidates = self._search_ytmusic(query, max_results)
        if not raw_candidates:
            raw_candidates = self._search_ytdlp(query, max_results)

        scored: list[MatchCandidate] = []
        seen_ids: set[str] = set()
        for cand in raw_candidates:
            if cand.video_id in seen_ids:
                continue
            seen_ids.add(cand.video_id)
            score = score_candidate(track, cand, self.max_duration_delta_sec)
            if score is None:
                continue
            cand.score = score
            scored.append(cand)

        best_ytm_score = max((c.score for c in scored), default=0.0)
        if (not scored or best_ytm_score < 0.75) and (
            not raw_candidates or raw_candidates[0].source == "ytmusic"
        ):
            for cand in self._search_ytdlp(query, max_results):
                if cand.video_id in seen_ids:
                    continue
                seen_ids.add(cand.video_id)
                score = score_candidate(track, cand, self.max_duration_delta_sec)
                if score is not None:
                    cand.score = score
                    scored.append(cand)

        scored.sort(key=lambda c: c.score, reverse=True)
        return scored[:max_results]
