"""FastAPI local web application with visual settings, Spotify PKCE OAuth, CSV/JSON import, SSE progress, and ZIP export."""

from __future__ import annotations

import asyncio
import io
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel

from ..cache import TrackCache
from ..config import Settings, check_system_dependencies
from ..downloader import AudioDownloader, sanitize_filename
from ..importer import parse_csv_tracks, parse_json_tracks
from ..models import DownloadSummary, Track
from ..pipeline import PlaylistPipeline
from ..spotify_client import (
    SpotifyClient,
    build_pkce_auth_url,
    exchange_pkce_code,
    generate_pkce_pair,
    parse_playlist_id,
    parse_spotify_ref,
)
from ..youtube_resolver import YouTubeResolver

STATIC_DIR = Path(__file__).parent / "static"
SESSION_COOKIE = "s2mp3_session"


@dataclass
class JobState:
    job_id: str
    playlist_name: str
    total: int
    playlist_ref: Optional[str] = None
    output_folder: str = ""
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


class SpotifyJobRequest(BaseModel):
    playlist_ref: str
    playlist_name: Optional[str] = None
    max_results: Optional[int] = None
    force: bool = False


class SettingsUpdateRequest(BaseModel):
    spotify_client_id: Optional[str] = None
    spotify_client_secret: Optional[str] = None
    spotify_redirect_uri: Optional[str] = None
    output_dir: Optional[str] = None
    audio_bitrate: Optional[str] = None
    max_workers: Optional[int] = None
    cookies_from_browser: Optional[str] = None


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
    spotify_client_factory: Optional[Callable[[Settings, Optional[str]], SpotifyClient]] = None,
    token_exchanger: Callable[..., dict[str, Any]] = exchange_pkce_code,
    folder_opener: Optional[Callable[[Path], None]] = None,
) -> FastAPI:
    """Create and configure the local-first FastAPI app."""
    cfg = settings or Settings.from_env()
    app = FastAPI(title="Spotify to MP3", version="2.0.0")

    sessions: dict[str, dict[str, Any]] = {}
    pending_oauth: dict[str, dict[str, str]] = {}
    jobs: dict[str, JobState] = {}

    def _get_session(request: Request) -> Optional[dict[str, Any]]:
        sid = request.cookies.get(SESSION_COOKIE)
        if not sid:
            return None
        return sessions.get(sid)

    def _make_spotify_client(access_token: Optional[str] = None) -> SpotifyClient:
        if spotify_client_factory is not None:
            return spotify_client_factory(cfg, access_token)
        return SpotifyClient(settings=cfg, access_token=access_token)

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

    def _normalize_ref(playlist_ref: Optional[str]) -> Optional[str]:
        if not playlist_ref:
            return None
        cleaned = playlist_ref.strip()
        if not cleaned:
            return None
        if cleaned.lower() == "liked":
            return "liked"
        try:
            kind, ref_id = parse_spotify_ref(cleaned)
            return f"{kind}:{ref_id}" if kind == "track" else ref_id
        except ValueError:
            return cleaned.lower()

    def _serialize_job(job: JobState) -> dict[str, Any]:
        return {
            "job_id": job.job_id,
            "playlist_name": job.playlist_name,
            "playlist_ref": job.playlist_ref,
            "output_folder": job.output_folder,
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
        playlist_ref: Optional[str] = None,
        output_subdir: Optional[str] = None,
        allow_shared_folder: bool = False,
    ) -> JobState:
        resolved_subdir = sanitize_filename(output_subdir or playlist_name) or "playlist"
        output_folder = resolved_subdir.lower()
        normalized_ref = _normalize_ref(playlist_ref)
        for existing in jobs.values():
            if existing.status != "running":
                continue
            same_folder = not allow_shared_folder and existing.output_folder.lower() == output_folder
            same_ref = normalized_ref is not None and existing.playlist_ref == normalized_ref
            if same_folder or same_ref:
                raise HTTPException(
                    status_code=409,
                    detail=f"'{playlist_name}' is already downloading.",
                )

        job_id = uuid.uuid4().hex[:12]
        job = JobState(
            job_id=job_id,
            playlist_name=playlist_name,
            total=len(tracks),
            playlist_ref=normalized_ref,
            output_folder=resolved_subdir,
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

    def _serialize_config(request: Request) -> dict[str, Any]:
        session = _get_session(request)
        safe_client_id = (
            cfg.spotify_client_id
            if cfg.has_spotify_client_id
            else ""
        )
        return {
            "version": "2.0.0",
            "spotify_configured": cfg.has_spotify_credentials,
            "spotify_client_id": safe_client_id,
            "has_spotify_client_secret": bool(
                cfg.spotify_client_secret
                and not cfg.spotify_client_secret.startswith("replace_")
            ),
            "authenticated": bool(session and session.get("access_token")),
            "redirect_uri": cfg.spotify_redirect_uri,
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
    def get_config(request: Request) -> dict[str, Any]:
        return _serialize_config(request)

    @app.post("/api/settings")
    def update_settings(payload: SettingsUpdateRequest, request: Request) -> dict[str, Any]:
        if payload.spotify_client_id is not None:
            cleaned_id = payload.spotify_client_id.strip()
            cfg.spotify_client_id = cleaned_id or None

        # Only overwrite client secret if user explicitly typed a non-empty value
        if payload.spotify_client_secret is not None:
            cleaned_secret = payload.spotify_client_secret.strip()
            if cleaned_secret:
                cfg.spotify_client_secret = cleaned_secret

        if payload.spotify_redirect_uri is not None and payload.spotify_redirect_uri.strip():
            uri = payload.spotify_redirect_uri.strip()
            if "localhost" in uri.lower():
                raise HTTPException(
                    status_code=400,
                    detail="Spotify no longer allows 'localhost' redirect URIs. Use 'http://127.0.0.1:8000/auth/callback'.",
                )
            cfg.spotify_redirect_uri = uri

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
        return {"saved": True, "config": _serialize_config(request)}

    @app.get("/auth/login")
    def auth_login() -> RedirectResponse:
        if not cfg.has_spotify_client_id:
            raise HTTPException(
                status_code=400,
                detail="Spotify Client ID is not configured. Open Settings in the web UI to add it.",
            )
        verifier, challenge = generate_pkce_pair()
        state = secrets.token_urlsafe(24)
        pending_oauth[state] = {"code_verifier": verifier}
        url = build_pkce_auth_url(
            client_id=cfg.spotify_client_id or "",
            redirect_uri=cfg.spotify_redirect_uri,
            code_challenge=challenge,
            state=state,
        )
        return RedirectResponse(url=url, status_code=302)

    @app.get("/auth/callback")
    def auth_callback(
        code: Optional[str] = None,
        state: Optional[str] = None,
        error: Optional[str] = None,
    ) -> RedirectResponse:
        if error:
            raise HTTPException(status_code=400, detail=f"Spotify authorization error: {error}")
        if not code or not state or state not in pending_oauth:
            raise HTTPException(status_code=400, detail="Invalid or expired OAuth state.")

        verifier = pending_oauth.pop(state)["code_verifier"]
        token_data = token_exchanger(
            client_id=cfg.spotify_client_id or "",
            code=code,
            redirect_uri=cfg.spotify_redirect_uri,
            code_verifier=verifier,
        )
        sid = secrets.token_urlsafe(32)
        sessions[sid] = {
            "access_token": token_data["access_token"],
            "refresh_token": token_data.get("refresh_token"),
        }
        resp = RedirectResponse(url="/", status_code=302)
        resp.set_cookie(SESSION_COOKIE, sid, httponly=True, samesite="lax")
        return resp

    @app.post("/auth/logout")
    def auth_logout(request: Request, response: Response) -> dict[str, bool]:
        sid = request.cookies.get(SESSION_COOKIE)
        if sid:
            sessions.pop(sid, None)
        response.delete_cookie(SESSION_COOKIE)
        return {"ok": True}

    @app.get("/api/playlists")
    def list_playlists(request: Request) -> dict[str, Any]:
        session = _get_session(request)
        if not session or not session.get("access_token"):
            raise HTTPException(status_code=401, detail="Not logged in with Spotify.")
        client = _make_spotify_client(access_token=session["access_token"])
        playlists = client.get_current_user_playlists()
        return {
            "playlists": [
                {
                    "id": p.id,
                    "name": p.name,
                    "track_count": p.track_count,
                    "owner": p.owner,
                    "image_url": p.image_url,
                    "public": p.public,
                }
                for p in playlists
            ]
        }

    @app.post("/api/jobs/spotify")
    def create_spotify_job(payload: SpotifyJobRequest, request: Request) -> dict[str, Any]:
        session = _get_session(request)
        token = session.get("access_token") if session else None
        client = _make_spotify_client(access_token=token)
        is_single_track = False
        try:
            if payload.playlist_ref.strip().lower() == "liked":
                playlist_name, tracks = client.get_liked_songs()
            else:
                ref_kind, ref_id = parse_spotify_ref(payload.playlist_ref)
                if ref_kind == "track":
                    is_single_track = True
                    playlist_name, tracks = client.get_track(ref_id)
                else:
                    playlist_name, tracks = client.get_playlist_tracks(payload.playlist_ref)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        effective_name = payload.playlist_name or playlist_name
        output_subdir = (
            (payload.playlist_name or "Singles") if is_single_track else effective_name
        )
        job = _start_job(
            playlist_name=effective_name,
            tracks=tracks,
            max_results=payload.max_results or cfg.max_results,
            force=payload.force,
            playlist_ref=payload.playlist_ref,
            output_subdir=output_subdir,
            allow_shared_folder=is_single_track,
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
