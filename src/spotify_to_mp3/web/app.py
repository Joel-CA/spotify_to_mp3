"""FastAPI web application with local and hosted modes, session isolation, FIFO queue, and SSE progress."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

from ..cache import TrackCache
from ..config import Settings, check_system_dependencies
from ..downloader import AudioDownloader, build_track_filename, sanitize_filename
from ..importer import parse_csv_tracks, parse_json_tracks, split_artists
from ..models import DownloadSummary, Track
from ..pipeline import PlaylistPipeline
from ..youtube_resolver import YouTubeResolver

STATIC_DIR = Path(__file__).parent / "static"
VALID_BITRATES = {"128", "192", "256", "320"}
SESSION_COOKIE_NAME = "stmp3_sid"


@dataclass
class JobState:
    job_id: str
    playlist_name: str
    tracks: list[Track]
    max_results: int
    audio_bitrate: str
    base_output_dir: Path
    output_subdir: str
    output_folder: str = ""
    force: bool = False
    session_id: Optional[str] = None
    job_key: Optional[str] = None
    is_single: bool = False
    created_at: float = field(default_factory=time.time)
    expires_at: Optional[float] = None
    status: str = "running"  # queued | running | completed | cancelled | failed
    events: list[dict[str, Any]] = field(default_factory=list)
    summary: Optional[DownloadSummary] = None
    error: Optional[str] = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    condition: threading.Condition = field(default_factory=threading.Condition)

    @property
    def total(self) -> int:
        return len(self.tracks)

    @property
    def target_dir(self) -> Path:
        if self.summary is not None:
            return self.summary.output_dir
        safe_folder = sanitize_filename(self.output_subdir or self.playlist_name) or "playlist"
        return self.base_output_dir / safe_folder

    def push_event(self, event: dict[str, Any]) -> None:
        with self.condition:
            self.events.append(event)
            self.condition.notify_all()

    def finish(
        self,
        summary: Optional[DownloadSummary] = None,
        error: Optional[str] = None,
        ttl_seconds: Optional[float] = None,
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
            if ttl_seconds is not None:
                self.expires_at = time.time() + ttl_seconds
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
    audio_bitrate: Optional[str] = None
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


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _validate_bitrate(value: Optional[str], default: str) -> str:
    if value is None or not value.strip():
        return default
    cleaned = value.strip()
    if cleaned not in VALID_BITRATES:
        raise HTTPException(
            status_code=400,
            detail="Audio bitrate must be 128, 192, 256, or 320.",
        )
    return cleaned


def create_app(
    settings: Optional[Settings] = None,
    pipeline_factory: Optional[Callable[[Settings, int], PlaylistPipeline]] = None,
    folder_opener: Optional[Callable[[Path], None]] = None,
) -> FastAPI:
    """Create and configure the FastAPI app (local-first or hosted mode)."""
    cfg = settings or Settings.from_env()
    app = FastAPI(title="Spotify to MP3", version="2.0.0")

    session_secret = (cfg.session_secret or secrets.token_hex(32)).encode("utf-8")
    jobs: dict[str, JobState] = {}
    pending_queue: deque[str] = deque()
    running_job_ids: set[str] = set()
    state_lock = threading.Lock()

    def _sign_session(sid: str) -> str:
        sig = hmac.new(session_secret, sid.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{sid}.{sig}"

    def _verify_session(cookie_val: Optional[str]) -> Optional[str]:
        if not cookie_val or "." not in cookie_val:
            return None
        sid, sig = cookie_val.rsplit(".", 1)
        if not sid or not sig:
            return None
        expected = hmac.new(session_secret, sid.encode("utf-8"), hashlib.sha256).hexdigest()
        if hmac.compare_digest(sig, expected):
            return sid
        return None

    def _read_session(request: Request) -> Optional[str]:
        if not cfg.hosted_mode:
            return None
        return _verify_session(request.cookies.get(SESSION_COOKIE_NAME))

    def _ensure_session(request: Request, response: Response) -> Optional[str]:
        if not cfg.hosted_mode:
            return None
        sid = _verify_session(request.cookies.get(SESSION_COOKIE_NAME))
        if sid is None:
            sid = uuid.uuid4().hex
            response.set_cookie(
                key=SESSION_COOKIE_NAME,
                value=_sign_session(sid),
                httponly=True,
                samesite="lax",
                max_age=60 * 60 * 24 * 7,
            )
        return sid

    def _require_job(job_id: str, request: Request) -> JobState:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found.")
        if cfg.hosted_mode:
            sid = _read_session(request)
            if not sid or job.session_id != sid:
                raise HTTPException(status_code=404, detail="Job not found.")
        return job

    def _prune_orphaned_hosted_dirs() -> None:
        if not cfg.hosted_mode:
            return
        jobs_root = cfg.output_dir / "jobs"
        if not jobs_root.exists():
            return
        cutoff = time.time() - (cfg.job_ttl_minutes * 60)
        for entry in jobs_root.iterdir():
            if not entry.is_dir():
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                pass

    def _cleanup_expired_jobs() -> None:
        if not cfg.hosted_mode:
            return
        now = time.time()
        expired: list[JobState] = []
        with state_lock:
            for jid in list(jobs.keys()):
                job = jobs[jid]
                if job.expires_at is not None and now >= job.expires_at and job.status not in {"queued", "running"}:
                    expired.append(jobs.pop(jid))
        for job in expired:
            shutil.rmtree(job.target_dir, ignore_errors=True)

    if cfg.hosted_mode:
        _prune_orphaned_hosted_dirs()

        def _reaper_loop() -> None:
            while True:
                time.sleep(15.0)
                try:
                    _cleanup_expired_jobs()
                except Exception:
                    pass

        threading.Thread(target=_reaper_loop, daemon=True).start()

    def _make_pipeline(max_results: int, audio_bitrate: Optional[str] = None) -> PlaylistPipeline:
        effective_bitrate = audio_bitrate or cfg.audio_bitrate
        if pipeline_factory is not None:
            effective_cfg = (
                replace(cfg, audio_bitrate=effective_bitrate)
                if effective_bitrate != cfg.audio_bitrate
                else cfg
            )
            return pipeline_factory(effective_cfg, max_results)
        cache = TrackCache(cfg.cache_db_path)
        resolver = YouTubeResolver(
            max_duration_delta_sec=cfg.max_duration_delta_sec,
            cookies_from_browser=cfg.cookies_from_browser,
            cookies_file=cfg.cookies_file,
            proxies=cfg.ytdlp_proxies,
            pot_provider_url=cfg.pot_provider_url,
        )
        downloader = AudioDownloader(
            audio_bitrate=effective_bitrate,
            cookies_from_browser=cfg.cookies_from_browser,
            cookies_file=cfg.cookies_file,
            proxies=cfg.ytdlp_proxies,
            pot_provider_url=cfg.pot_provider_url,
        )
        return PlaylistPipeline(
            resolver=resolver,
            downloader=downloader,
            cache=cache,
            max_workers=cfg.max_workers,
            max_results=max_results,
            request_jitter_sec=cfg.request_jitter_sec,
        )

    def _queue_position_locked(job_id: str) -> Optional[int]:
        try:
            return list(pending_queue).index(job_id) + 1
        except ValueError:
            return None

    def _serialize_job(job: JobState, queue_position: Optional[int] = None) -> dict[str, Any]:
        return {
            "job_id": job.job_id,
            "playlist_name": job.playlist_name,
            "output_folder": job.output_folder,
            "audio_bitrate": job.audio_bitrate,
            "is_single": job.is_single,
            "status": job.status,
            "queue_position": queue_position,
            "total": job.total,
            "downloaded": len(job.summary.downloaded) if job.summary else 0,
            "skipped": len(job.summary.skipped) if job.summary else 0,
            "failed": len(job.summary.failed) if job.summary else 0,
            "error": job.error,
            "created_at": job.created_at,
            "expires_at": job.expires_at,
        }

    def _notify_queue_positions_locked() -> None:
        for idx, qid in enumerate(pending_queue, start=1):
            qjob = jobs.get(qid)
            if qjob is not None and qjob.status == "queued":
                qjob.push_event({"type": "job_queued", "queue_position": idx})

    def _launch_job_locked(job: JobState) -> None:
        job.status = "running"
        running_job_ids.add(job.job_id)
        ttl_sec = float(cfg.job_ttl_minutes * 60) if cfg.hosted_mode else None

        def _worker() -> None:
            try:
                pipeline = _make_pipeline(job.max_results, audio_bitrate=job.audio_bitrate)
                summary = pipeline.run(
                    playlist_name=job.playlist_name,
                    tracks=job.tracks,
                    base_output_dir=job.base_output_dir,
                    force=job.force,
                    use_cache=True,
                    cancel_event=job.cancel_event,
                    on_event=job.push_event,
                    output_subdir=job.output_subdir,
                )
                job.finish(summary=summary, ttl_seconds=ttl_sec)
            except Exception as exc:
                job.finish(error=str(exc), ttl_seconds=ttl_sec)
            finally:
                with state_lock:
                    running_job_ids.discard(job.job_id)
                    _dispatch_queue_locked()

        threading.Thread(target=_worker, daemon=True).start()

    def _dispatch_queue_locked() -> None:
        if not cfg.hosted_mode:
            return
        launched_any = False
        while len(running_job_ids) < cfg.max_concurrent_jobs and pending_queue:
            next_id = pending_queue.popleft()
            next_job = jobs.get(next_id)
            if next_job is None or next_job.status != "queued" or next_job.cancel_event.is_set():
                continue
            _launch_job_locked(next_job)
            launched_any = True
        if launched_any:
            _notify_queue_positions_locked()

    def _start_job(
        playlist_name: str,
        tracks: list[Track],
        max_results: int,
        force: bool = False,
        output_subdir: Optional[str] = None,
        allow_shared_folder: bool = False,
        job_key: Optional[str] = None,
        is_single: bool = False,
        session_id: Optional[str] = None,
        audio_bitrate: Optional[str] = None,
    ) -> tuple[JobState, Optional[int]]:
        _cleanup_expired_jobs()
        effective_bitrate = audio_bitrate or cfg.audio_bitrate
        job_id = uuid.uuid4().hex[:12]

        if cfg.hosted_mode:
            base_output_dir = cfg.output_dir / "jobs"
            resolved_subdir = job_id
            visible_folder = sanitize_filename(output_subdir or playlist_name) or "playlist"
        else:
            base_output_dir = cfg.output_dir
            resolved_subdir = sanitize_filename(output_subdir or playlist_name) or "playlist"
            visible_folder = resolved_subdir

        with state_lock:
            if cfg.hosted_mode:
                active_for_session = sum(
                    1
                    for existing in jobs.values()
                    if existing.session_id == session_id and existing.status in {"queued", "running"}
                )
                if active_for_session >= cfg.max_active_jobs_per_session:
                    raise HTTPException(
                        status_code=429,
                        detail=(
                            "You already have an active download in progress or queued. "
                            "Wait for it to finish or cancel it before starting another."
                        ),
                    )
            else:
                output_folder_key = resolved_subdir.lower()
                for existing in jobs.values():
                    if existing.status != "running":
                        continue
                    same_folder = (
                        not allow_shared_folder and existing.output_folder.lower() == output_folder_key
                    )
                    same_key = job_key is not None and existing.job_key == job_key
                    if same_folder or same_key:
                        raise HTTPException(
                            status_code=409,
                            detail=f"'{playlist_name}' is already downloading.",
                        )

            job = JobState(
                job_id=job_id,
                playlist_name=playlist_name,
                tracks=tracks,
                max_results=max_results,
                audio_bitrate=effective_bitrate,
                base_output_dir=base_output_dir,
                output_subdir=resolved_subdir,
                output_folder=visible_folder,
                force=force,
                session_id=session_id,
                job_key=job_key,
                is_single=is_single,
                status="queued" if cfg.hosted_mode else "running",
            )
            jobs[job_id] = job

            if cfg.hosted_mode:
                if len(running_job_ids) < cfg.max_concurrent_jobs:
                    _launch_job_locked(job)
                    qpos = None
                else:
                    pending_queue.append(job_id)
                    qpos = len(pending_queue)
                    job.push_event({"type": "job_queued", "queue_position": qpos})
            else:
                _launch_job_locked(job)
                qpos = None

        return job, qpos

    def _serialize_config() -> dict[str, Any]:
        return {
            "version": "2.0.0",
            "hosted_mode": cfg.hosted_mode,
            "output_dir": "" if cfg.hosted_mode else str(cfg.output_dir),
            "audio_bitrate": cfg.audio_bitrate,
            "max_workers": cfg.max_workers,
            "cookies_from_browser": "" if cfg.hosted_mode else (cfg.cookies_from_browser or ""),
            "max_concurrent_jobs": cfg.max_concurrent_jobs,
            "max_active_jobs_per_session": cfg.max_active_jobs_per_session,
            "max_tracks_per_job": cfg.max_tracks_per_job,
            "max_upload_mb": cfg.max_upload_mb,
            "job_ttl_minutes": cfg.job_ttl_minutes,
            "dependencies": check_system_dependencies(),
        }

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        html_path = STATIC_DIR / "index.html"
        resp = HTMLResponse(html_path.read_text(encoding="utf-8"))
        _ensure_session(request, resp)
        return resp

    @app.get("/api/config")
    def get_config(request: Request, response: Response) -> dict[str, Any]:
        _ensure_session(request, response)
        return _serialize_config()

    @app.post("/api/settings")
    def update_settings(payload: SettingsUpdateRequest) -> dict[str, Any]:
        if cfg.hosted_mode:
            raise HTTPException(
                status_code=403,
                detail="Global server settings are disabled in hosted mode.",
            )

        if payload.output_dir is not None and payload.output_dir.strip():
            cfg.output_dir = Path(payload.output_dir.strip())

        if payload.audio_bitrate is not None and payload.audio_bitrate.strip():
            cfg.audio_bitrate = _validate_bitrate(payload.audio_bitrate, cfg.audio_bitrate)

        if payload.max_workers is not None:
            cfg.max_workers = max(1, min(6, int(payload.max_workers)))

        if payload.cookies_from_browser is not None:
            cleaned_browser = payload.cookies_from_browser.strip().lower()
            cfg.cookies_from_browser = cleaned_browser or None

        cfg.save_to_env()
        return {"saved": True, "config": _serialize_config()}

    @app.post("/api/jobs/song")
    def create_single_song_job(
        payload: SingleSongJobRequest,
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        sid = _ensure_session(request, response)
        title = payload.title.strip()
        if not title:
            raise HTTPException(status_code=400, detail="Song title cannot be empty.")
        lowered = title.lower()
        if "open.spotify.com/" in lowered or "spotify:track:" in lowered:
            raise HTTPException(
                status_code=400,
                detail="Direct Spotify links are archived (see v2.0.0). Enter the song title and artist instead.",
            )

        bitrate = _validate_bitrate(payload.audio_bitrate, cfg.audio_bitrate)
        artists = split_artists(payload.artist) or ["Unknown Artist"]
        album = (payload.album or "").strip() or None
        track = Track(title=title, artists=artists, album=album)
        display_name = f"{track.primary_artist} - {track.title}"
        output_subdir = (payload.output_folder or "").strip() or "Singles"
        resolved_folder = (sanitize_filename(output_subdir) or "Singles").lower()
        job_key = f"{resolved_folder}/{build_track_filename(track).lower()}"

        job, qpos = _start_job(
            playlist_name=display_name,
            tracks=[track],
            max_results=payload.max_results or cfg.max_results,
            force=payload.force,
            output_subdir=output_subdir,
            allow_shared_folder=True,
            job_key=job_key,
            is_single=True,
            session_id=sid,
            audio_bitrate=bitrate,
        )
        return _serialize_job(job, queue_position=qpos)

    @app.post("/api/jobs/import")
    async def create_import_job(
        request: Request,
        response: Response,
        file: UploadFile = File(...),
        playlist_name: Optional[str] = Form(default=None),
        audio_bitrate: Optional[str] = Form(default=None),
        max_results: Optional[int] = Form(default=None),
        force: bool = Form(default=False),
    ) -> dict[str, Any]:
        sid = _ensure_session(request, response)
        bitrate = _validate_bitrate(audio_bitrate, cfg.audio_bitrate)
        filename = file.filename or "imported_playlist.csv"
        raw_bytes = await file.read()

        if cfg.hosted_mode:
            max_bytes = cfg.max_upload_mb * 1024 * 1024
            if len(raw_bytes) > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"Uploaded file exceeds the {cfg.max_upload_mb} MB limit.",
                )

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

        if cfg.hosted_mode and len(tracks) > cfg.max_tracks_per_job:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Playlist contains {len(tracks)} tracks, which exceeds the hosted limit "
                    f"of {cfg.max_tracks_per_job} tracks per import."
                ),
            )

        effective_name = playlist_name or Path(filename).stem
        job, qpos = _start_job(
            playlist_name=effective_name,
            tracks=tracks,
            max_results=max_results or cfg.max_results,
            force=force,
            session_id=sid,
            audio_bitrate=bitrate,
        )
        return _serialize_job(job, queue_position=qpos)

    @app.get("/api/jobs")
    def list_jobs(request: Request) -> dict[str, Any]:
        _cleanup_expired_jobs()
        sid = _read_session(request)
        if cfg.hosted_mode and sid is None:
            return {"jobs": []}
        with state_lock:
            visible = [
                job
                for job in jobs.values()
                if (not cfg.hosted_mode or job.session_id == sid)
            ]
            ordered = sorted(visible, key=lambda j: j.created_at, reverse=True)
            serialized = [
                _serialize_job(
                    job,
                    queue_position=_queue_position_locked(job.job_id) if job.status == "queued" else None,
                )
                for job in ordered
            ]
        return {"jobs": serialized}

    @app.get("/api/jobs/{job_id}")
    def get_job_status(job_id: str, request: Request) -> dict[str, Any]:
        _cleanup_expired_jobs()
        with state_lock:
            job = _require_job(job_id, request)
            qpos = _queue_position_locked(job_id) if job.status == "queued" else None
            return _serialize_job(job, queue_position=qpos)

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: str, request: Request) -> dict[str, Any]:
        with state_lock:
            job = _require_job(job_id, request)
            if job.status == "queued":
                job.cancel_event.set()
                try:
                    pending_queue.remove(job_id)
                except ValueError:
                    pass
                ttl_sec = float(cfg.job_ttl_minutes * 60) if cfg.hosted_mode else None
                summary = DownloadSummary(playlist_name=job.playlist_name, output_dir=job.target_dir)
                job.push_event(
                    {
                        "type": "job_finished",
                        "playlist_name": job.playlist_name,
                        "downloaded": 0,
                        "skipped": 0,
                        "skipped_duplicates": 0,
                        "skipped_existing": 0,
                        "failed": len(job.tracks),
                        "total": len(job.tracks),
                        "cancelled": True,
                    }
                )
                job.finish(summary=summary, ttl_seconds=ttl_sec)
                _notify_queue_positions_locked()
            elif job.status == "running":
                job.cancel_event.set()
            return {"ok": True, **_serialize_job(job)}

    @app.post("/api/jobs/clear-finished")
    def clear_finished_jobs(request: Request) -> dict[str, int]:
        sid = _read_session(request)
        if cfg.hosted_mode and sid is None:
            return {"cleared": 0}
        removed: list[JobState] = []
        with state_lock:
            for jid in list(jobs.keys()):
                job = jobs[jid]
                if cfg.hosted_mode and job.session_id != sid:
                    continue
                if job.status not in {"queued", "running"}:
                    removed.append(jobs.pop(jid))
        if cfg.hosted_mode:
            for job in removed:
                shutil.rmtree(job.target_dir, ignore_errors=True)
        return {"cleared": len(removed)}

    @app.delete("/api/jobs/{job_id}")
    def dismiss_job(job_id: str, request: Request) -> dict[str, bool]:
        with state_lock:
            job = _require_job(job_id, request)
            if job.status in {"queued", "running"}:
                raise HTTPException(
                    status_code=409,
                    detail="Cannot dismiss a running or queued job. Cancel it first.",
                )
            jobs.pop(job_id, None)
        if cfg.hosted_mode:
            shutil.rmtree(job.target_dir, ignore_errors=True)
        return {"ok": True}

    @app.get("/api/jobs/{job_id}/events")
    async def stream_job_events(job_id: str, request: Request) -> StreamingResponse:
        job = _require_job(job_id, request)

        async def _event_stream():
            cursor = 0
            while True:
                batch: list[dict[str, Any]] = []
                done = False
                with job.condition:
                    if cursor < len(job.events):
                        batch = job.events[cursor:]
                        cursor = len(job.events)
                    done = job.status not in {"queued", "running"} and cursor >= len(job.events)

                for event in batch:
                    yield f"data: {json.dumps(event)}\n\n"

                if done:
                    break
                await asyncio.sleep(0.1)

        return StreamingResponse(_event_stream(), media_type="text/event-stream")

    @app.post("/api/jobs/{job_id}/open-folder")
    def open_job_folder(job_id: str, request: Request) -> dict[str, Any]:
        if cfg.hosted_mode:
            raise HTTPException(
                status_code=403,
                detail="Opening server folders is disabled in hosted mode. Download the MP3 or ZIP instead.",
            )
        job = _require_job(job_id, request)
        target_dir = job.target_dir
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
    def download_job_file(job_id: str, request: Request) -> FileResponse:
        _cleanup_expired_jobs()
        job = _require_job(job_id, request)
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
    def download_job_zip(job_id: str, request: Request) -> FileResponse:
        _cleanup_expired_jobs()
        job = _require_job(job_id, request)
        if job.status not in {"completed", "cancelled"} or job.summary is None:
            raise HTTPException(status_code=409, detail="Job has not finished yet.")

        fd, tmp_name = tempfile.mkstemp(prefix=f"stmp3_{job_id}_", suffix=".zip")
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            seen_names: set[str] = set()
            with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED) as zf:
                for item in job.summary.results:
                    if item.output_path and item.output_path.exists() and item.output_path.name not in seen_names:
                        seen_names.add(item.output_path.name)
                        zf.write(item.output_path, arcname=item.output_path.name)
        except Exception:
            _unlink_quietly(tmp_path)
            raise

        safe_zip_name = f"{sanitize_filename(job.playlist_name) or job.summary.output_dir.name}.zip"
        return FileResponse(
            path=tmp_path,
            media_type="application/zip",
            filename=safe_zip_name,
            background=BackgroundTask(_unlink_quietly, tmp_path),
        )

    return app
