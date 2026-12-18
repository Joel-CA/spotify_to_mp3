"""FastAPI local web application with visual settings, Exportify CSV/JSON import, SSE progress, and ZIP export."""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel

from ..cache import TrackCache
from ..config import Settings, check_system_dependencies
from ..downloader import AudioDownloader, build_track_filename, sanitize_filename
from ..importer import parse_csv_tracks, parse_json_tracks, split_artists
from ..models import DownloadSummary, Track
from ..pipeline import PlaylistPipeline
from ..youtube_resolver import YouTubeResolver

STATIC_DIR = Path(__file__).parent / "static"


@dataclass
class JobState:
    job_id: str
    playlist_name: str
    total: int
    output_folder: str = ""
    job_key: Optional[str] = None
    is_single: bool = False
    created_at: float = field(default_factory=time.time)
    status: str = "running"  # running | completed | cancelled | failed
    events: list[dict[str, Any]] = field(default_factory=list)
    summary: Optional[DownloadSummary] = None
    error: Optional[str] = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    condition: threading.Condition = field(default_factory=threading.Condition)

    def push_event(self, event: dict[str, Any]) -> None:
        with self.condition:
            self.events.append(event)
            self.condition.notify_all()

    def finish(
        self,
        summary: Optional[DownloadSummary] = None,
        error: Optional[str] = None,
    ) -> None:
        with self.condition:
            self.summary = summary
            self.error = error
            if error:
                self.status = "failed"
                self.events.append({"type": "job_error", "error": error})
            elif self.cancel_event.is_set():
                self.status = "cancelled"
            else:
                self.status = "completed"
            self.condition.notify_all()


class SettingsUpdateRequest(BaseModel):
    output_dir: Optional[str] = None
    audio_bitrate: Optional[str] = None
    max_workers: Optional[int] = None
    cookies_from_browser: Optional[str] = None


class SingleSongJobRequest(BaseModel):
    title: str
    artist: Optional[str] = None
    album: Optional[str] = None
    output_folder: Optional[str] = None
    max_results: Optional[int] = None
    force: bool = False


def _open_local_folder(path: Path) -> None:
    """Open a local directory in the OS file explorer."""
    resolved = path.resolve()
    if sys.platform == "win32":
        os.startfile(str(resolved))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(resolved)])
    else:
        subprocess.Popen(["xdg-open", str(resolved)])


def create_app(
    settings: Optional[Settings] = None,
    pipeline_factory: Optional[Callable[[Settings, int], PlaylistPipeline]] = None,
    folder_opener: Optional[Callable[[Path], None]] = None,
) -> FastAPI:
    """Create and configure the local-first FastAPI app."""
    cfg = settings or Settings.from_env()
    app = FastAPI(title="Spotify to MP3", version="2.0.0")

    jobs: dict[str, JobState] = {}

    def _make_pipeline(max_results: int) -> PlaylistPipeline:
        if pipeline_factory is not None:
            return pipeline_factory(cfg, max_results)
        cache = TrackCache(cfg.cache_db_path)
        resolver = YouTubeResolver(max_duration_delta_sec=cfg.max_duration_delta_sec)
        downloader = AudioDownloader(
            audio_bitrate=cfg.audio_bitrate,
            cookies_from_browser=cfg.cookies_from_browser,
        )
        return PlaylistPipeline(
            resolver=resolver,
            downloader=downloader,
            cache=cache,
            max_workers=cfg.max_workers,
            max_results=max_results,
            request_jitter_sec=cfg.request_jitter_sec,
        )

    def _serialize_job(job: JobState) -> dict[str, Any]:
        return {
            "job_id": job.job_id,
            "playlist_name": job.playlist_name,
            "output_folder": job.output_folder,
            "is_single": job.is_single,
            "status": job.status,
            "total": job.total,
            "downloaded": len(job.summary.downloaded) if job.summary else 0,
            "skipped": len(job.summary.skipped) if job.summary else 0,
            "failed": len(job.summary.failed) if job.summary else 0,
            "error": job.error,
            "created_at": job.created_at,
        }

    def _start_job(
        playlist_name: str,
        tracks: list[Track],
        max_results: int,
        force: bool = False,
        output_subdir: Optional[str] = None,
        allow_shared_folder: bool = False,
        job_key: Optional[str] = None,
        is_single: bool = False,
    ) -> JobState:
        resolved_subdir = sanitize_filename(output_subdir or playlist_name) or "playlist"
        output_folder = resolved_subdir.lower()
        for existing in jobs.values():
            if existing.status != "running":
                continue
            same_folder = (
                not allow_shared_folder and existing.output_folder.lower() == output_folder
            )
            same_key = job_key is not None and existing.job_key == job_key
            if same_folder or same_key:
                raise HTTPException(
                    status_code=409,
                    detail=f"'{playlist_name}' is already downloading.",
                )

        job_id = uuid.uuid4().hex[:12]
        job = JobState(
            job_id=job_id,
            playlist_name=playlist_name,
            total=len(tracks),
            output_folder=resolved_subdir,
            job_key=job_key,
            is_single=is_single,
        )
        jobs[job_id] = job

        def _worker() -> None:
            try:
                pipeline = _make_pipeline(max_results)
                summary = pipeline.run(
                    playlist_name=playlist_name,
                    tracks=tracks,
                    base_output_dir=cfg.output_dir,
                    force=force,
                    use_cache=True,
                    cancel_event=job.cancel_event,
                    on_event=job.push_event,
                    output_subdir=resolved_subdir,
                )
                job.finish(summary=summary)
            except Exception as exc:
                job.finish(error=str(exc))

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        return job

    def _serialize_config() -> dict[str, Any]:
        return {
            "version": "2.0.0",
            "output_dir": str(cfg.output_dir),
            "audio_bitrate": cfg.audio_bitrate,
            "max_workers": cfg.max_workers,
            "cookies_from_browser": cfg.cookies_from_browser or "",
            "dependencies": check_system_dependencies(),
        }

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        html_path = STATIC_DIR / "index.html"
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    @app.get("/api/config")
    def get_config() -> dict[str, Any]:
        return _serialize_config()

    @app.post("/api/settings")
    def update_settings(payload: SettingsUpdateRequest) -> dict[str, Any]:
        if payload.output_dir is not None and payload.output_dir.strip():
            cfg.output_dir = Path(payload.output_dir.strip())

        if payload.audio_bitrate is not None and payload.audio_bitrate.strip():
            if payload.audio_bitrate.strip() not in {"128", "192", "256", "320"}:
                raise HTTPException(
                    status_code=400,
                    detail="Audio bitrate must be 128, 192, 256, or 320.",
                )
            cfg.audio_bitrate = payload.audio_bitrate.strip()

        if payload.max_workers is not None:
            cfg.max_workers = max(1, min(6, int(payload.max_workers)))

        if payload.cookies_from_browser is not None:
            cleaned_browser = payload.cookies_from_browser.strip().lower()
            cfg.cookies_from_browser = cleaned_browser or None

        cfg.save_to_env()
        return {"saved": True, "config": _serialize_config()}

    @app.post("/api/jobs/song")
    def create_single_song_job(payload: SingleSongJobRequest) -> dict[str, Any]:
        title = payload.title.strip()
        if not title:
            raise HTTPException(status_code=400, detail="Song title cannot be empty.")
        lowered = title.lower()
        if "open.spotify.com/" in lowered or "spotify:track:" in lowered:
            raise HTTPException(
                status_code=400,
                detail="Direct Spotify links are archived (see v2.0.0). Enter the song title and artist instead.",
            )

        artists = split_artists(payload.artist) or ["Unknown Artist"]
        album = (payload.album or "").strip() or None
        track = Track(title=title, artists=artists, album=album)
        display_name = f"{track.primary_artist} - {track.title}"
        output_subdir = (payload.output_folder or "").strip() or "Singles"
        resolved_folder = (sanitize_filename(output_subdir) or "Singles").lower()
        job_key = f"{resolved_folder}/{build_track_filename(track).lower()}"

        job = _start_job(
            playlist_name=display_name,
            tracks=[track],
            max_results=payload.max_results or cfg.max_results,
            force=payload.force,
            output_subdir=output_subdir,
            allow_shared_folder=True,
            job_key=job_key,
            is_single=True,
        )
        return _serialize_job(job)

    @app.post("/api/jobs/import")
    async def create_import_job(
        file: UploadFile = File(...),
        playlist_name: Optional[str] = Form(default=None),
        max_results: Optional[int] = Form(default=None),
        force: bool = Form(default=False),
    ) -> dict[str, Any]:
        filename = file.filename or "imported_playlist.csv"
        raw_bytes = await file.read()
        try:
            content = raw_bytes.decode("utf-8")
            if filename.lower().endswith(".json"):
                tracks = parse_json_tracks(content)
            elif filename.lower().endswith(".csv"):
                tracks = parse_csv_tracks(content)
            else:
                raise ValueError("Please upload a .csv (e.g. Exportify) or .json file.")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        effective_name = playlist_name or Path(filename).stem
        job = _start_job(
            playlist_name=effective_name,
            tracks=tracks,
            max_results=max_results or cfg.max_results,
            force=force,
        )
        return _serialize_job(job)

    @app.get("/api/jobs")
    def list_jobs() -> dict[str, Any]:
        ordered = sorted(jobs.values(), key=lambda j: j.created_at, reverse=True)
        return {"jobs": [_serialize_job(job) for job in ordered]}

    @app.get("/api/jobs/{job_id}")
    def get_job_status(job_id: str) -> dict[str, Any]:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found.")
        return _serialize_job(job)

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: str) -> dict[str, Any]:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found.")
        if job.status == "running":
            job.cancel_event.set()
        return {"ok": True, **_serialize_job(job)}

    @app.post("/api/jobs/clear-finished")
    def clear_finished_jobs() -> dict[str, int]:
        finished_ids = [jid for jid, job in jobs.items() if job.status != "running"]
        for jid in finished_ids:
            jobs.pop(jid, None)
        return {"cleared": len(finished_ids)}

    @app.delete("/api/jobs/{job_id}")
    def dismiss_job(job_id: str) -> dict[str, bool]:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found.")
        if job.status == "running":
            raise HTTPException(status_code=409, detail="Cannot dismiss a running job. Cancel it first.")
        jobs.pop(job_id, None)
        return {"ok": True}

    @app.get("/api/jobs/{job_id}/events")
    async def stream_job_events(job_id: str) -> StreamingResponse:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found.")

        async def _event_stream():
            cursor = 0
            while True:
                batch: list[dict[str, Any]] = []
                done = False
                with job.condition:
                    if cursor < len(job.events):
                        batch = job.events[cursor:]
                        cursor = len(job.events)
                    done = job.status != "running" and cursor >= len(job.events)

                for event in batch:
                    yield f"data: {json.dumps(event)}\n\n"

                if done:
                    break
                await asyncio.sleep(0.1)

        return StreamingResponse(_event_stream(), media_type="text/event-stream")

    @app.post("/api/jobs/{job_id}/open-folder")
    def open_job_folder(job_id: str) -> dict[str, Any]:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found.")
        target_dir = (
            job.summary.output_dir
            if job.summary is not None
            else (cfg.output_dir / (job.output_folder or sanitize_filename(job.playlist_name) or "playlist"))
        )
        if not target_dir.exists():
            raise HTTPException(
                status_code=404,
                detail=f"Download folder does not exist yet: {target_dir}",
            )
        opener = folder_opener or _open_local_folder
        try:
            opener(target_dir)
        except Exception as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Could not open folder automatically ({exc}). Path: {target_dir.resolve()}",
            ) from exc
        return {"ok": True, "path": str(target_dir.resolve())}

    @app.get("/api/jobs/{job_id}/file")
    def download_job_file(job_id: str) -> FileResponse:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found.")
        if job.status not in {"completed", "cancelled"} or job.summary is None:
            raise HTTPException(status_code=409, detail="Job has not finished yet.")
        mp3_path = next(
            (
                item.output_path
                for item in job.summary.results
                if item.output_path and item.output_path.exists()
            ),
            None,
        )
        if mp3_path is None:
            raise HTTPException(status_code=404, detail="Downloaded MP3 file not found.")
        return FileResponse(
            path=mp3_path,
            media_type="audio/mpeg",
            filename=mp3_path.name,
        )

    @app.get("/api/jobs/{job_id}/zip")
    def download_job_zip(job_id: str) -> StreamingResponse:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found.")
        if job.status not in {"completed", "cancelled"} or job.summary is None:
            raise HTTPException(status_code=409, detail="Job has not finished yet.")

        buf = io.BytesIO()
        seen_names: set[str] = set()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
            for item in job.summary.results:
                if item.output_path and item.output_path.exists() and item.output_path.name not in seen_names:
                    seen_names.add(item.output_path.name)
                    zf.write(item.output_path, arcname=item.output_path.name)
        buf.seek(0)
        safe_zip_name = f"{sanitize_filename(job.playlist_name) or job.summary.output_dir.name}.zip"
        return StreamingResponse(
            buf,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{safe_zip_name}"'},
        )

    return app
