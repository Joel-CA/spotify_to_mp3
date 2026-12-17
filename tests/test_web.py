"""Integration tests for the FastAPI local web UI (visual settings, OAuth PKCE, CSV import, SSE stream, ZIP download)."""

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
from spotify_to_mp3.models import MatchCandidate, PlaylistSummary  # noqa: E402
from spotify_to_mp3.pipeline import PlaylistPipeline  # noqa: E402
from spotify_to_mp3.web.app import create_app  # noqa: E402
from spotify_to_mp3.youtube_resolver import YouTubeResolver  # noqa: E402


class TestWebApp(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.env_file = self.tmp_path / ".env"
        self.settings = Settings(
            spotify_client_id="test_client_id",
            spotify_client_secret="test_client_secret",
            spotify_redirect_uri="http://127.0.0.1:8000/auth/callback",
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

        fake_spotify = MagicMock()
        fake_spotify.get_current_user_playlists.return_value = [
            PlaylistSummary(id="1" * 22, name="Road Trip", track_count=12, owner="Alice", public=False)
        ]

        self.opened_folders: list[Path] = []
        self.app = create_app(
            settings=self.settings,
            pipeline_factory=pipeline_factory,
            spotify_client_factory=lambda cfg, tok: fake_spotify,
            token_exchanger=lambda **kwargs: {"access_token": "tok_123", "refresh_token": "ref_123"},
            folder_opener=self.opened_folders.append,
        )
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_index_has_exportify_guide_and_settings_panel(self) -> None:
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("https://exportify.net/", res.text)
        self.assertIn("https://developer.spotify.com/dashboard", res.text)
        self.assertIn("Settings &amp; Credentials", res.text)
        self.assertIn('id="tab-exportify"', res.text)
        self.assertIn('id="tab-spotify"', res.text)
        self.assertIn('id="panel-exportify"', res.text)
        self.assertIn('id="panel-spotify"', res.text)
        self.assertIn('id="jobs-section"', res.text)
        self.assertIn('id="jobs-list"', res.text)
        self.assertIn('id="clear-finished-btn"', res.text)
        self.assertIn("Open Downloads Folder", res.text)
        self.assertIn("Download as ZIP", res.text)
        self.assertIn("SKIPPED - DUPLICATE", res.text)
        self.assertIn("SKIPPED - ALREADY EXISTS", res.text)

        # PKCE Login appears inside the Spotify tab before Direct Spotify Song or Playlist Link
        panel_spotify_idx = res.text.index('id="panel-spotify"')
        pkce_idx = res.text.index("Browse Your Spotify Library (PKCE Login)")
        direct_idx = res.text.index("Direct Spotify Song or Playlist Link")
        self.assertGreater(pkce_idx, panel_spotify_idx)
        self.assertLess(pkce_idx, direct_idx)

        cfg = self.client.get("/api/config").json()
        self.assertTrue(cfg["spotify_configured"])
        self.assertTrue(cfg["has_spotify_client_secret"])
        self.assertNotIn("spotify_client_secret", cfg)
        self.assertFalse(cfg["authenticated"])

    def test_visual_settings_update_persists_to_env_without_leaking_secret(self) -> None:
        res = self.client.post(
            "/api/settings",
            json={
                "spotify_client_id": "new_client_id_123",
                "spotify_client_secret": "super_secret_xyz",
                "audio_bitrate": "320",
                "max_workers": 4,
                "cookies_from_browser": "chrome",
            },
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["saved"])
        self.assertEqual(body["config"]["spotify_client_id"], "new_client_id_123")
        self.assertEqual(body["config"]["audio_bitrate"], "320")
        self.assertEqual(body["config"]["max_workers"], 4)
        self.assertEqual(body["config"]["cookies_from_browser"], "chrome")
        self.assertTrue(body["config"]["has_spotify_client_secret"])
        self.assertNotIn("spotify_client_secret", body["config"])

        env_text = self.env_file.read_text(encoding="utf-8")
        self.assertIn("new_client_id_123", env_text)
        self.assertIn("super_secret_xyz", env_text)
        self.assertIn("320", env_text)

        # Rejects deprecated localhost redirect URIs
        bad = self.client.post(
            "/api/settings",
            json={"spotify_redirect_uri": "http://localhost:8000/auth/callback"},
        )
        self.assertEqual(bad.status_code, 400)

    def test_pkce_oauth_flow_and_playlists(self) -> None:
        login_res = self.client.get("/auth/login", follow_redirects=False)
        self.assertEqual(login_res.status_code, 302)
        loc = login_res.headers["location"]
        self.assertIn("code_challenge_method=S256", loc)
        state = loc.split("state=")[1].split("&")[0]

        cb_res = self.client.get(
            f"/auth/callback?code=auth_code_1&state={state}", follow_redirects=False
        )
        self.assertEqual(cb_res.status_code, 302)

        pl_res = self.client.get("/api/playlists")
        self.assertEqual(pl_res.status_code, 200)
        playlists = pl_res.json()["playlists"]
        self.assertEqual(len(playlists), 1)
        self.assertEqual(playlists[0]["name"], "Road Trip")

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

    def test_individual_spotify_song_downloads_concurrently_into_singles(self) -> None:
        import threading
        from spotify_to_mp3.models import Track

        gate = threading.Event()
        t1 = "1" * 22
        t2 = "2" * 22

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

        fake_spotify = MagicMock()
        fake_spotify.get_track.side_effect = [
            ("Artist One - Song One", [Track(spotify_id=t1, title="Song One", artists=["Artist One"])]),
            ("Artist One - Song One", [Track(spotify_id=t1, title="Song One", artists=["Artist One"])]),
            ("Artist Two - Song Two", [Track(spotify_id=t2, title="Song Two", artists=["Artist Two"])]),
        ]

        app = create_app(
            settings=self.settings,
            pipeline_factory=gated_pipeline_factory,
            spotify_client_factory=lambda cfg, tok: fake_spotify,
        )
        client = TestClient(app)

        r1 = client.post("/api/jobs/spotify", json={"playlist_ref": f"https://open.spotify.com/track/{t1}"})
        self.assertEqual(r1.status_code, 200)
        job1 = r1.json()
        self.assertEqual(job1["playlist_name"], "Artist One - Song One")
        self.assertEqual(job1["output_folder"], "Singles")

        # Same track cannot be launched twice concurrently
        dup = client.post("/api/jobs/spotify", json={"playlist_ref": f"spotify:track:{t1}"})
        self.assertEqual(dup.status_code, 409)

        # Different single song CAN run concurrently into Singles/
        r2 = client.post("/api/jobs/spotify", json={"playlist_ref": f"https://open.spotify.com/track/{t2}"})
        self.assertEqual(r2.status_code, 200)
        job2 = r2.json()
        self.assertEqual(job2["output_folder"], "Singles")

        gate.set()
        for jid in (job1["job_id"], job2["job_id"]):
            for _ in range(50):
                if client.get(f"/api/jobs/{jid}").json()["status"] == "completed":
                    break
                time.sleep(0.05)

        self.assertTrue((self.settings.output_dir / "Singles" / "Artist One - Song One.mp3").exists())
        self.assertTrue((self.settings.output_dir / "Singles" / "Artist Two - Song Two.mp3").exists())

        zip_res = client.get(f"/api/jobs/{job1['job_id']}/zip")
        self.assertEqual(zip_res.status_code, 200)
        self.assertIn("Artist One - Song One.zip", zip_res.headers.get("content-disposition", ""))


if __name__ == "__main__":
    unittest.main()
