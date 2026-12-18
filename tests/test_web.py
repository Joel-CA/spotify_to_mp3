"""Integration tests for the FastAPI local web UI (visual settings, Exportify import, SSE stream, ZIP download)."""

from __future__ import annotations

import io
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from spotify_to_mp3.config import Settings  # noqa: E402
from spotify_to_mp3.downloader import AudioDownloader  # noqa: E402
from spotify_to_mp3.models import MatchCandidate  # noqa: E402
from spotify_to_mp3.pipeline import PlaylistPipeline  # noqa: E402
from spotify_to_mp3.web.app import create_app  # noqa: E402
from spotify_to_mp3.youtube_resolver import YouTubeResolver  # noqa: E402


class TestWebApp(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.env_file = self.tmp_path / ".env"
        self.settings = Settings(
            output_dir=self.tmp_path / "downloads",
            cache_db_path=self.tmp_path / "cache.sqlite3",
            request_jitter_sec=0.0,
            env_file=self.env_file,
        )

        class FakeYDL:
            def __init__(self, opts: dict) -> None:
                self.opts = opts

            def __enter__(self) -> FakeYDL:
                return self

            def __exit__(self, *args) -> None:
                return None

            def download(self, urls: list[str]) -> None:
                stem = Path(self.opts["outtmpl"].replace(".%(ext)s", ""))
                stem.with_suffix(".mp3").write_bytes(b"ID3_FAKE_MP3")

        def pipeline_factory(cfg: Settings, max_results: int) -> PlaylistPipeline:
            resolver = YouTubeResolver(
                ytmusic_client=MagicMock(search=MagicMock(return_value=[])),
                ytdlp_search_fn=lambda q, l: [MatchCandidate("vid123", q, "", 200.0, "ytdlp")],
            )
            downloader = AudioDownloader(
                ytdlp_factory=FakeYDL,
                tag_fn=lambda p, t: None,
            )
            return PlaylistPipeline(
                resolver=resolver,
                downloader=downloader,
                max_workers=1,
                max_results=max_results,
                request_jitter_sec=0.0,
            )

        self.opened_folders: list[Path] = []
        self.app = create_app(
            settings=self.settings,
            pipeline_factory=pipeline_factory,
            folder_opener=self.opened_folders.append,
        )
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_index_has_exportify_guide_and_settings_panel(self) -> None:
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("https://exportify.net/", res.text)
        self.assertNotIn("https://developer.spotify.com/dashboard", res.text)
        self.assertIn(">Settings<", res.text)
        self.assertIn('id="tab-exportify"', res.text)
        self.assertIn("Spotify Playlist Download", res.text)
        self.assertIn('id="tab-single"', res.text)
        self.assertIn('id="panel-exportify"', res.text)
        self.assertIn('id="panel-single"', res.text)
        self.assertIn('id="import-form"', res.text)
        self.assertIn('id="single-song-form"', res.text)
        self.assertIn('id="jobs-section"', res.text)
        self.assertIn('id="jobs-list"', res.text)
        self.assertIn('id="clear-finished-btn"', res.text)
        self.assertIn("Open Downloads Folder", res.text)
        self.assertIn("Download as ZIP", res.text)
        self.assertIn("SKIPPED - DUPLICATE", res.text)
        self.assertIn("SKIPPED - ALREADY EXISTS", res.text)
        self.assertIn('id="workers-hint"', res.text)
        self.assertIn("Values above 3", res.text)

        cfg = self.client.get("/api/config").json()
        self.assertEqual(cfg["audio_bitrate"], "192")
        self.assertNotIn("spotify_configured", cfg)

    def test_visual_settings_update_persists_to_env(self) -> None:
        res = self.client.post(
            "/api/settings",
            json={
                "audio_bitrate": "320",
                "max_workers": 4,
                "cookies_from_browser": "chrome",
            },
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["saved"])
        self.assertEqual(body["config"]["audio_bitrate"], "320")
        self.assertEqual(body["config"]["max_workers"], 4)
        self.assertEqual(body["config"]["cookies_from_browser"], "chrome")

        env_text = self.env_file.read_text(encoding="utf-8")
        self.assertIn("320", env_text)
        self.assertIn("chrome", env_text)

    def test_csv_import_job_sse_and_zip(self) -> None:
        csv_content = (
            "Track Name,Artist Name(s),Duration (ms)\n"
            "Blinding Lights,The Weeknd,200000\n"
        )
        res = self.client.post(
            "/api/jobs/import",
            files={"file": ("run_mix.csv", csv_content.encode("utf-8"), "text/csv")},
        )
        self.assertEqual(res.status_code, 200)
        job_id = res.json()["job_id"]

        for _ in range(50):
            status = self.client.get(f"/api/jobs/{job_id}").json()
            if status["status"] == "completed":
                break
            time.sleep(0.05)

        self.assertEqual(status["status"], "completed")
        self.assertEqual(status["downloaded"], 1)

        sse_res = self.client.get(f"/api/jobs/{job_id}/events")
        self.assertEqual(sse_res.status_code, 200)
        self.assertIn("job_finished", sse_res.text)

        zip_res = self.client.get(f"/api/jobs/{job_id}/zip")
        self.assertEqual(zip_res.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(zip_res.content)) as zf:
            self.assertEqual(zf.namelist(), ["The Weeknd - Blinding Lights.mp3"])

        open_res = self.client.post(f"/api/jobs/{job_id}/open-folder")
        self.assertEqual(open_res.status_code, 200)
        self.assertEqual(self.opened_folders, [self.settings.output_dir / "run_mix"])

    def test_concurrent_jobs_duplicate_guard_cancel_and_dismiss(self) -> None:
        import threading

        gate = threading.Event()

        class GatedYDL:
            def __init__(self, opts: dict) -> None:
                self.opts = opts

            def __enter__(self) -> GatedYDL:
                return self

            def __exit__(self, *args) -> None:
                return None

            def download(self, urls: list[str]) -> None:
                gate.wait(timeout=3.0)
                stem = Path(self.opts["outtmpl"].replace(".%(ext)s", ""))
                stem.with_suffix(".mp3").write_bytes(b"ID3_FAKE_MP3")

        def gated_pipeline_factory(cfg: Settings, max_results: int) -> PlaylistPipeline:
            resolver = YouTubeResolver(
                ytmusic_client=MagicMock(search=MagicMock(return_value=[])),
                ytdlp_search_fn=lambda q, l: [MatchCandidate("vid123", q, "", 200.0, "ytdlp")],
            )
            downloader = AudioDownloader(ytdlp_factory=GatedYDL, tag_fn=lambda p, t: None)
            return PlaylistPipeline(
                resolver=resolver,
                downloader=downloader,
                max_workers=1,
                max_results=max_results,
                request_jitter_sec=0.0,
            )

        app = create_app(settings=self.settings, pipeline_factory=gated_pipeline_factory)
        client = TestClient(app)

        csv1 = "Track Name,Artist Name(s),Duration (ms)\nSong One,Artist A,200000\nSong Two,Artist B,200000\n"
        csv2 = "Track Name,Artist Name(s),Duration (ms)\nSong Three,Artist C,200000\n"

        r1 = client.post("/api/jobs/import", files={"file": ("mix_one.csv", csv1.encode("utf-8"), "text/csv")})
        self.assertEqual(r1.status_code, 200)
        job1 = r1.json()["job_id"]

        # Duplicate running playlist with same name/folder is rejected with 409
        dup = client.post("/api/jobs/import", files={"file": ("mix_one.csv", csv1.encode("utf-8"), "text/csv")})
        self.assertEqual(dup.status_code, 409)

        # Different playlist runs concurrently
        r2 = client.post("/api/jobs/import", files={"file": ("mix_two.csv", csv2.encode("utf-8"), "text/csv")})
        self.assertEqual(r2.status_code, 200)
        job2 = r2.json()["job_id"]

        listed = client.get("/api/jobs").json()["jobs"]
        self.assertEqual([j["job_id"] for j in listed], [job2, job1])

        # Running job cannot be dismissed before cancel/completion
        self.assertEqual(client.delete(f"/api/jobs/{job1}").status_code, 409)

        # Cancel job1 while gated, then release gate
        cancel_res = client.post(f"/api/jobs/{job1}/cancel")
        self.assertEqual(cancel_res.status_code, 200)
        gate.set()

        for jid in (job1, job2):
            for _ in range(50):
                st = client.get(f"/api/jobs/{jid}").json()
                if st["status"] != "running":
                    break
                time.sleep(0.05)

        st1 = client.get(f"/api/jobs/{job1}").json()
        st2 = client.get(f"/api/jobs/{job2}").json()
        self.assertEqual(st1["status"], "cancelled")
        self.assertEqual(st2["status"], "completed")

        # Dismiss job1 individually, then clear remaining finished jobs
        self.assertEqual(client.delete(f"/api/jobs/{job1}").status_code, 200)
        self.assertEqual([j["job_id"] for j in client.get("/api/jobs").json()["jobs"]], [job2])
        cleared = client.post("/api/jobs/clear-finished").json()
        self.assertEqual(cleared["cleared"], 1)
        self.assertEqual(client.get("/api/jobs").json()["jobs"], [])

    def test_single_song_concurrent_downloads_and_duplicate_guard(self) -> None:
        import threading

        gate = threading.Event()

        class GatedYDL:
            def __init__(self, opts: dict) -> None:
                self.opts = opts

            def __enter__(self) -> GatedYDL:
                return self

            def __exit__(self, *args) -> None:
                return None

            def download(self, urls: list[str]) -> None:
                gate.wait(timeout=3.0)
                stem = Path(self.opts["outtmpl"].replace(".%(ext)s", ""))
                stem.with_suffix(".mp3").write_bytes(b"ID3_FAKE_MP3")

        def gated_pipeline_factory(cfg: Settings, max_results: int) -> PlaylistPipeline:
            resolver = YouTubeResolver(
                ytmusic_client=MagicMock(search=MagicMock(return_value=[])),
                ytdlp_search_fn=lambda q, l: [MatchCandidate("vid123", q, "", 200.0, "ytdlp")],
            )
            downloader = AudioDownloader(ytdlp_factory=GatedYDL, tag_fn=lambda p, t: None)
            return PlaylistPipeline(
                resolver=resolver,
                downloader=downloader,
                max_workers=1,
                max_results=max_results,
                request_jitter_sec=0.0,
            )

        app = create_app(settings=self.settings, pipeline_factory=gated_pipeline_factory)
        client = TestClient(app)

        # Rejects raw Spotify track links cleanly
        bad = client.post(
            "/api/jobs/song",
            json={"title": "https://open.spotify.com/track/0VjIjW4GlUZAMYd2vXMi3b"},
        )
        self.assertEqual(bad.status_code, 400)

        r1 = client.post(
            "/api/jobs/song",
            json={"title": "Blinding Lights", "artist": "The Weeknd"},
        )
        self.assertEqual(r1.status_code, 200)
        job1 = r1.json()
        self.assertEqual(job1["playlist_name"], "The Weeknd - Blinding Lights")
        self.assertEqual(job1["output_folder"], "Singles")
        self.assertTrue(job1["is_single"])

        # Duplicate concurrent request for the same song is rejected
        dup = client.post(
            "/api/jobs/song",
            json={"title": "Blinding Lights", "artist": "The Weeknd"},
        )
        self.assertEqual(dup.status_code, 409)

        # Different song runs concurrently into Singles/
        r2 = client.post(
            "/api/jobs/song",
            json={"title": "Instant Crush", "artist": "Daft Punk"},
        )
        self.assertEqual(r2.status_code, 200)
        job2 = r2.json()
        self.assertEqual(job2["output_folder"], "Singles")

        gate.set()
        for jid in (job1["job_id"], job2["job_id"]):
            for _ in range(50):
                if client.get(f"/api/jobs/{jid}").json()["status"] == "completed":
                    break
                time.sleep(0.05)

        self.assertTrue((self.settings.output_dir / "Singles" / "The Weeknd - Blinding Lights.mp3").exists())
        self.assertTrue((self.settings.output_dir / "Singles" / "Daft Punk - Instant Crush.mp3").exists())

        from urllib.parse import unquote

        file_res = client.get(f"/api/jobs/{job1['job_id']}/file")
        self.assertEqual(file_res.status_code, 200)
        self.assertEqual(file_res.content, b"ID3_FAKE_MP3")
        self.assertIn(
            "The Weeknd - Blinding Lights.mp3",
            unquote(file_res.headers.get("content-disposition", "")),
        )

    def test_hosted_mode_sessions_fifo_queue_limits_and_cleanup(self) -> None:
        import threading

        gate = threading.Event()
        seen_bitrates: list[str] = []

        class GatedYDL:
            def __init__(self, opts: dict) -> None:
                self.opts = opts

            def __enter__(self) -> GatedYDL:
                return self

            def __exit__(self, *args) -> None:
                return None

            def download(self, urls: list[str]) -> None:
                gate.wait(timeout=3.0)
                stem = Path(self.opts["outtmpl"].replace(".%(ext)s", ""))
                stem.with_suffix(".mp3").write_bytes(b"ID3_HOSTED_MP3")

        def hosted_pipeline_factory(cfg: Settings, max_results: int) -> PlaylistPipeline:
            seen_bitrates.append(cfg.audio_bitrate)
            resolver = YouTubeResolver(
                ytmusic_client=MagicMock(search=MagicMock(return_value=[])),
                ytdlp_search_fn=lambda q, l: [MatchCandidate("vid123", q, "", 200.0, "ytdlp")],
            )
            downloader = AudioDownloader(
                audio_bitrate=cfg.audio_bitrate,
                ytdlp_factory=GatedYDL,
                tag_fn=lambda p, t: None,
            )
            return PlaylistPipeline(
                resolver=resolver,
                downloader=downloader,
                max_workers=1,
                max_results=max_results,
                request_jitter_sec=0.0,
            )

        hosted_settings = Settings(
            output_dir=self.tmp_path / "hosted_downloads",
            cache_db_path=self.tmp_path / "hosted_cache.sqlite3",
            request_jitter_sec=0.0,
            env_file=self.env_file,
            hosted_mode=True,
            max_concurrent_jobs=2,
            max_active_jobs_per_session=1,
            max_tracks_per_job=3,
            job_ttl_minutes=45,
            session_secret="test-secret",
        )
        app = create_app(settings=hosted_settings, pipeline_factory=hosted_pipeline_factory)
        c1 = TestClient(app)
        c2 = TestClient(app)
        c3 = TestClient(app)

        # Settings & open-folder are locked in hosted mode
        self.assertTrue(c1.get("/api/config").json()["hosted_mode"])
        self.assertEqual(c1.post("/api/settings", json={"audio_bitrate": "320"}).status_code, 403)

        # Track limit (>3) is rejected
        too_big_csv = (
            "Track Name,Artist Name(s)\n"
            "S1,A1\nS2,A2\nS3,A3\nS4,A4\n"
        )
        over = c1.post(
            "/api/jobs/import",
            files={"file": ("big.csv", too_big_csv.encode("utf-8"), "text/csv")},
        )
        self.assertEqual(over.status_code, 400)

        # Visitor 1 starts job1 (slot 1/2) with custom 320 kbps
        r1 = c1.post(
            "/api/jobs/song",
            json={"title": "Song One", "artist": "Artist One", "audio_bitrate": "320"},
        )
        self.assertEqual(r1.status_code, 200)
        j1 = r1.json()
        self.assertEqual(j1["status"], "running")
        self.assertEqual(j1["audio_bitrate"], "320")

        # Visitor 1 cannot hog a second active slot while job1 is running
        dup_session = c1.post(
            "/api/jobs/song",
            json={"title": "Song Extra", "artist": "Artist Extra"},
        )
        self.assertEqual(dup_session.status_code, 429)

        # Visitor 2 fills slot 2/2 and cannot see Visitor 1's job
        r2 = c2.post(
            "/api/jobs/song",
            json={"title": "Song Two", "artist": "Artist Two", "audio_bitrate": "128"},
        )
        self.assertEqual(r2.status_code, 200)
        j2 = r2.json()
        self.assertEqual(j2["status"], "running")
        self.assertEqual([j["job_id"] for j in c2.get("/api/jobs").json()["jobs"]], [j2["job_id"]])
        self.assertEqual(c2.get(f"/api/jobs/{j1['job_id']}").status_code, 404)

        # Visitor 3 is placed in FIFO queue (position #1)
        r3 = c3.post(
            "/api/jobs/song",
            json={"title": "Song Three", "artist": "Artist Three"},
        )
        self.assertEqual(r3.status_code, 200)
        j3 = r3.json()
        self.assertEqual(j3["status"], "queued")
        self.assertEqual(j3["queue_position"], 1)

        # Release gate so j1 & j2 finish and j3 automatically dispatches & finishes
        gate.set()
        for client, jid in ((c1, j1["job_id"]), (c2, j2["job_id"]), (c3, j3["job_id"])):
            for _ in range(60):
                if client.get(f"/api/jobs/{jid}").json()["status"] == "completed":
                    break
                time.sleep(0.05)

        self.assertEqual(c1.get(f"/api/jobs/{j1['job_id']}").json()["status"], "completed")
        self.assertEqual(c3.get(f"/api/jobs/{j3['job_id']}").json()["status"], "completed")
        self.assertIn("320", seen_bitrates)
        self.assertIn("128", seen_bitrates)
        self.assertEqual(c1.post(f"/api/jobs/{j1['job_id']}/open-folder").status_code, 403)

        # Downloading ZIP works and dismissing cleans up the isolated job folder
        zip_res = c1.get(f"/api/jobs/{j1['job_id']}/zip")
        self.assertEqual(zip_res.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(zip_res.content)) as zf:
            self.assertEqual(zf.namelist(), ["Artist One - Song One.mp3"])

        job1_dir = hosted_settings.output_dir / "jobs" / j1["job_id"]
        self.assertTrue(job1_dir.exists())
        self.assertEqual(c1.delete(f"/api/jobs/{j1['job_id']}").status_code, 200)
        self.assertFalse(job1_dir.exists())


if __name__ == "__main__":
    unittest.main()
