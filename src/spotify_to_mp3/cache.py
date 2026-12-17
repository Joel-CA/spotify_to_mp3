"""SQLite cache mapping Spotify tracks to resolved YouTube video IDs and output files."""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional


@dataclass(slots=True)
class CachedTrack:
    cache_key: str
    video_id: str
    title: str
    artist: str
    output_path: Optional[str] = None
    updated_at: float = 0.0


class TrackCache:
    """Thread-safe SQLite store for resolved YouTube matches and downloaded paths."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        """Open a SQLite connection, commit/rollback its transaction, and close it."""
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._session() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS track_cache (
                    cache_key TEXT PRIMARY KEY,
                    video_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    artist TEXT NOT NULL,
                    output_path TEXT,
                    updated_at REAL NOT NULL
                )
                """
            )

    def get(self, cache_key: str) -> Optional[CachedTrack]:
        with self._lock, self._session() as conn:
            row = conn.execute(
                """
                SELECT cache_key, video_id, title, artist, output_path, updated_at
                FROM track_cache
                WHERE cache_key = ?
                """,
                (cache_key,),
            ).fetchone()
            if row is None:
                return None
            return CachedTrack(
                cache_key=row["cache_key"],
                video_id=row["video_id"],
                title=row["title"],
                artist=row["artist"],
                output_path=row["output_path"],
                updated_at=row["updated_at"],
            )

    def put(
        self,
        cache_key: str,
        video_id: str,
        title: str,
        artist: str,
        output_path: Optional[str] = None,
    ) -> None:
        now = time.time()
        with self._lock, self._session() as conn:
            conn.execute(
                """
                INSERT INTO track_cache (cache_key, video_id, title, artist, output_path, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    video_id = excluded.video_id,
                    title = excluded.title,
                    artist = excluded.artist,
                    output_path = COALESCE(excluded.output_path, track_cache.output_path),
                    updated_at = excluded.updated_at
                """,
                (cache_key, video_id, title, artist, output_path, now),
            )

    def delete(self, cache_key: str) -> None:
        with self._lock, self._session() as conn:
            conn.execute("DELETE FROM track_cache WHERE cache_key = ?", (cache_key,))
