"""Concurrent playlist download pipeline with caching, jitter, and progress events."""

from __future__ import annotations

import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Optional

from .cache import TrackCache
from .downloader import AudioDownloader, build_track_filename, sanitize_filename
from .models import DownloadStatus, DownloadSummary, MatchCandidate, Track, TrackResult
from .youtube_resolver import YouTubeResolver

EventCallback = Callable[[dict[str, Any]], None]


def _skip_details(filename: str, preexisting_files: set[str]) -> tuple[str, str]:
    """Classify why a track was skipped and return (skip_code, human_reason)."""
    if filename not in preexisting_files:
        return "duplicate", "Duplicate in playlist — already downloaded earlier in this run"
    return "already_exists", f"Already in output folder ({filename})"


def _format_failure_reason(error: Optional[str]) -> str:
    """Turn raw resolver/yt-dlp errors into clearer user-facing failure reasons."""
    raw = (error or "").strip()
    if not raw:
        return "Download failed due to an unknown error."
    lowered = raw.lower()
    if "sign in to confirm" in lowered or "not a bot" in lowered:
        return "YouTube bot check blocked download — try selecting Browser Cookies in Settings."
    if "confirm your age" in lowered or "age-restricted" in lowered:
        return "YouTube video is age-restricted — try selecting Browser Cookies in Settings."
    if "video unavailable" in lowered or "this video is not available" in lowered:
        return "Matched YouTube video is unavailable."
    if "private video" in lowered:
        return "Matched YouTube video is private."
    if "no matching youtube audio candidates found" in lowered:
        return "No matching YouTube audio found within the allowed duration tolerance."
    return raw


class PlaylistPipeline:
    """Coordinates track resolution, caching, and concurrent MP3 downloads."""

    def __init__(
        self,
        resolver: YouTubeResolver,
        downloader: AudioDownloader,
        cache: Optional[TrackCache] = None,
        max_workers: int = 3,
        max_results: int = 3,
        request_jitter_sec: float = 0.4,
    ) -> None:
        self.resolver = resolver
        self.downloader = downloader
        self.cache = cache
        self.max_workers = max(1, max_workers)
        self.max_results = max(1, max_results)
        self.request_jitter_sec = max(0.0, request_jitter_sec)

    def _emit(self, on_event: Optional[EventCallback], payload: dict[str, Any]) -> None:
        if on_event is not None:
            on_event(payload)

    def _process_single(
        self,
        index: int,
        total: int,
        track: Track,
        output_dir: Path,
        force: bool,
        use_cache: bool,
        cancel_event: Optional[threading.Event],
        on_event: Optional[EventCallback],
        preexisting_files: Optional[set[str]] = None,
        file_lock: Optional[threading.Lock] = None,
    ) -> TrackResult:
        if cancel_event is not None and cancel_event.is_set():
            reason = "Cancelled by user."
            result = TrackResult(
                track=track,
                status=DownloadStatus.FAILED,
                error=reason,
                reason=reason,
            )
            self._emit(
                on_event,
                {
                    "type": "track_done",
                    "index": index,
                    "total": total,
                    "title": track.title,
                    "artist": track.primary_artist,
                    "status": result.status.value,
                    "file": None,
                    "error": reason,
                    "skip_reason": None,
                    "reason": reason,
                },
            )
            return result

        preexisting = preexisting_files if preexisting_files is not None else set()
        if file_lock is not None:
            with file_lock:
                return self._process_single_locked(
                    index=index,
                    total=total,
                    track=track,
                    output_dir=output_dir,
                    force=force,
                    use_cache=use_cache,
                    on_event=on_event,
                    preexisting_files=preexisting,
                )
        return self._process_single_locked(
            index=index,
            total=total,
            track=track,
            output_dir=output_dir,
            force=force,
            use_cache=use_cache,
            on_event=on_event,
            preexisting_files=preexisting,
        )

    def _process_single_locked(
        self,
        index: int,
        total: int,
        track: Track,
        output_dir: Path,
        force: bool,
        use_cache: bool,
        on_event: Optional[EventCallback],
        preexisting_files: set[str],
    ) -> TrackResult:
        filename = build_track_filename(track)
        expected_path = output_dir / filename
        if expected_path.exists() and not force:
            skip_code, reason = _skip_details(filename, preexisting_files)
            result = TrackResult(
                track=track,
                status=DownloadStatus.SKIPPED,
                output_path=expected_path,
                from_cache=True,
                skip_reason=skip_code,
                reason=reason,
            )
            self._emit(
                on_event,
                {
                    "type": "track_done",
                    "index": index,
                    "total": total,
                    "title": track.title,
                    "artist": track.primary_artist,
                    "status": result.status.value,
                    "file": expected_path.name,
                    "skip_reason": skip_code,
                    "reason": reason,
                },
            )
            return result

        cached = self.cache.get(track.cache_key) if (self.cache and use_cache) else None
        candidates: list[MatchCandidate] = []
        from_cache = False

        if cached is not None:
            candidates.append(
                MatchCandidate(
                    video_id=cached.video_id,
                    title=cached.title,
                    artist=cached.artist,
                    source="cache",
                    score=1.0,
                )
            )
            from_cache = True
        else:
            self._emit(
                on_event,
                {
                    "type": "track_resolving",
                    "index": index,
                    "total": total,
                    "title": track.title,
                    "artist": track.primary_artist,
                },
            )
            candidates = self.resolver.resolve(track, max_results=self.max_results)

        if self.request_jitter_sec > 0:
            time.sleep(random.uniform(0.0, self.request_jitter_sec))

        self._emit(
            on_event,
            {
                "type": "track_downloading",
                "index": index,
                "total": total,
                "title": track.title,
                "artist": track.primary_artist,
                "from_cache": from_cache,
            },
        )

        out_path, video_id, error, was_skipped = self.downloader.download_track(
            track=track,
            candidates=candidates,
            output_dir=output_dir,
            force=force,
        )

        # If a cached video_id became unavailable, re-resolve fresh candidates once.
        if out_path is None and from_cache and not was_skipped:
            fresh_candidates = self.resolver.resolve(track, max_results=self.max_results)
            out_path, video_id, error, was_skipped = self.downloader.download_track(
                track=track,
                candidates=fresh_candidates,
                output_dir=output_dir,
                force=force,
            )
            from_cache = False

        skip_code: Optional[str] = None
        reason: Optional[str] = None
        if was_skipped and out_path is not None:
            status = DownloadStatus.SKIPPED
            skip_code, reason = _skip_details(out_path.name, preexisting_files)
        elif out_path is not None:
            status = DownloadStatus.DOWNLOADED
            if self.cache and video_id:
                self.cache.put(
                    cache_key=track.cache_key,
                    video_id=video_id,
                    title=track.title,
                    artist=track.primary_artist,
                    output_path=str(out_path),
                )
        else:
            status = DownloadStatus.FAILED
            reason = _format_failure_reason(error)

        result = TrackResult(
            track=track,
            status=status,
            output_path=out_path,
            video_id=video_id,
            error=error,
            from_cache=from_cache,
            skip_reason=skip_code,
            reason=reason,
        )
        self._emit(
            on_event,
            {
                "type": "track_done",
                "index": index,
                "total": total,
                "title": track.title,
                "artist": track.primary_artist,
                "status": result.status.value,
                "file": out_path.name if out_path else None,
                "error": error,
                "skip_reason": skip_code,
                "reason": reason,
            },
        )
        return result

    def run(
        self,
        playlist_name: str,
        tracks: list[Track],
        base_output_dir: Path,
        force: bool = False,
        use_cache: bool = True,
        cancel_event: Optional[threading.Event] = None,
        on_event: Optional[EventCallback] = None,
        output_subdir: Optional[str] = None,
    ) -> DownloadSummary:
        safe_folder = sanitize_filename(output_subdir or playlist_name) or "playlist"
        output_dir = base_output_dir / safe_folder
        output_dir.mkdir(parents=True, exist_ok=True)

        summary = DownloadSummary(playlist_name=playlist_name, output_dir=output_dir)
        total = len(tracks)
        self._emit(
            on_event,
            {
                "type": "job_started",
                "playlist_name": playlist_name,
                "total": total,
                "output_dir": str(output_dir),
            },
        )

        if total == 0:
            self._emit(
                on_event,
                {
                    "type": "job_finished",
                    "playlist_name": playlist_name,
                    "downloaded": 0,
                    "skipped": 0,
                    "skipped_duplicates": 0,
                    "skipped_existing": 0,
                    "failed": 0,
                    "total": 0,
                },
            )
            return summary

        preexisting_files = {p.name for p in output_dir.glob("*.mp3")}
        file_locks: dict[str, threading.Lock] = {}
        for track in tracks:
            fname = build_track_filename(track)
            if fname not in file_locks:
                file_locks[fname] = threading.Lock()

        indexed_results: dict[int, TrackResult] = {}
        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            future_map = {
                executor.submit(
                    self._process_single,
                    idx,
                    total,
                    track,
                    output_dir,
                    force,
                    use_cache,
                    cancel_event,
                    on_event,
                    preexisting_files,
                    file_locks[build_track_filename(track)],
                ): idx
                for idx, track in enumerate(tracks, start=1)
            }
            for future in as_completed(future_map):
                idx = future_map[future]
                indexed_results[idx] = future.result()

        summary.results = [indexed_results[i] for i in sorted(indexed_results)]
        skipped_duplicates = sum(1 for r in summary.skipped if r.skip_reason == "duplicate")
        skipped_existing = len(summary.skipped) - skipped_duplicates
        self._emit(
            on_event,
            {
                "type": "job_finished",
                "playlist_name": playlist_name,
                "downloaded": len(summary.downloaded),
                "skipped": len(summary.skipped),
                "skipped_duplicates": skipped_duplicates,
                "skipped_existing": skipped_existing,
                "failed": len(summary.failed),
                "total": summary.total,
                "cancelled": bool(cancel_event is not None and cancel_event.is_set()),
            },
        )
        return summary
