"""Unit tests for core spotify_to_mp3 modules (importer, resolver, cache, downloader, pipeline, CLI)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from spotify_to_mp3.cache import TrackCache  # noqa: E402
from spotify_to_mp3.cli import build_parser  # noqa: E402
from spotify_to_mp3.config import Settings  # noqa: E402
from spotify_to_mp3.downloader import AudioDownloader, build_track_filename, sanitize_filename  # noqa: E402
from spotify_to_mp3.importer import parse_csv_tracks, parse_json_tracks  # noqa: E402
from spotify_to_mp3.models import DownloadStatus, MatchCandidate, Track  # noqa: E402
from spotify_to_mp3.pipeline import PlaylistPipeline  # noqa: E402
from spotify_to_mp3.youtube_resolver import (  # noqa: E402
    YouTubeResolver,
    parse_duration_string,
    score_candidate,
)


class TestImporter(unittest.TestCase):
    def test_parse_exportify_csv(self) -> None:
        csv_text = (
            "Track URI,Track Name,Artist Name(s),Album Name,Album Release Date,Duration (ms)\n"
            "spotify:track:1111111111111111111111,Blinding Lights,The Weeknd,After Hours,2020-03-20,200040\n"
            "spotify:track:2222222222222222222222,Starboy,\"The Weeknd; Daft Punk\",Starboy,2016-11-25,230453\n"
        )
        tracks = parse_csv_tracks(csv_text)
        self.assertEqual(len(tracks), 2)
        self.assertEqual(tracks[0].spotify_id, "1111111111111111111111")
        self.assertEqual(tracks[1].artists, ["The Weeknd", "Daft Punk"])
        self.assertEqual(tracks[1].release_year, "2016")

    def test_parse_json_tracks(self) -> None:
        json_text = '{"tracks": [{"title": "Dreams", "artists": ["Fleetwood Mac"], "duration_ms": 257000}]}'
        tracks = parse_json_tracks(json_text)
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0].primary_artist, "Fleetwood Mac")


class TestYouTubeResolver(unittest.TestCase):
    def test_duration_parsing_and_filtering(self) -> None:
        self.assertEqual(parse_duration_string("3:20"), 200.0)
        self.assertEqual(parse_duration_string("1:02:05"), 3725.0)
        self.assertIsNone(parse_duration_string("bad"))

        track = Track(title="Blinding Lights", artists=["The Weeknd"], duration_ms=200000)
        good = MatchCandidate("vid1", "Blinding Lights", "The Weeknd", 201.0, "ytmusic")
        one_hour_loop = MatchCandidate("vid2", "Blinding Lights 1 Hour Loop", "The Weeknd", 3600.0, "ytdlp")

        self.assertIsNotNone(score_candidate(track, good, max_duration_delta_sec=20.0))
        self.assertIsNone(score_candidate(track, one_hour_loop, max_duration_delta_sec=20.0))

    def test_resolver_falls_back_to_ytdlp_when_ytmusic_empty(self) -> None:
        fake_ytm = MagicMock()
        fake_ytm.search.return_value = []

        def fake_ytdlp_search(query: str, limit: int) -> list[MatchCandidate]:
            return [
                MatchCandidate("vid_short", "Wrong Short", "Unknown", 15.0, "ytdlp"),
                MatchCandidate("vid_ok", "Take Back the Night", "CaptainSparklez", 242.0, "ytdlp"),
            ]

        resolver = YouTubeResolver(
            max_duration_delta_sec=20.0,
            ytmusic_client=fake_ytm,
            ytdlp_search_fn=fake_ytdlp_search,
        )
        track = Track(title="Take Back the Night", artists=["CaptainSparklez"], duration_ms=240000)
        matches = resolver.resolve(track, max_results=3)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].video_id, "vid_ok")

    def test_resolver_rejects_zero_title_overlap_and_falls_back_to_ytdlp(self) -> None:
        fake_ytm = MagicMock()
        fake_ytm.search.return_value = [
            {
                "videoId": "vid_wrong_song",
                "title": "Hunger Games",
                "artists": [{"name": "Bajan Canadian"}],
                "duration": "3:16",
            }
        ]

        def fake_ytdlp_search(query: str, limit: int) -> list[MatchCandidate]:
            return [
                MatchCandidate("vid_endstone", "♪ Endstone", "Bajan Canadian", 554.0, "ytdlp"),
            ]

        resolver = YouTubeResolver(
            ytmusic_client=fake_ytm,
            ytdlp_search_fn=fake_ytdlp_search,
        )
        track = Track(title="Endstone", artists=["Bajan Canadian"])
        matches = resolver.resolve(track, max_results=3)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].video_id, "vid_endstone")


class TestDownloaderCacheAndPipeline(unittest.TestCase):
    def test_sanitize_filename(self) -> None:
        self.assertEqual(sanitize_filename('AC/DC: Back *In* "Black"?'), "ACDC Back In Black")
        track = Track(title="Song: Part 1?", artists=["Artist/Band"])
        self.assertEqual(build_track_filename(track), "ArtistBand - Song Part 1.mp3")

    def test_cache_and_pipeline_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cache = TrackCache(tmp_path / "cache.sqlite3")

            fake_ytm = MagicMock()
            fake_ytm.search.side_effect = [
                [{"videoId": "vid_a", "title": "Track A", "artists": [{"name": "Artist A"}], "duration": "3:00"}],
                [{"videoId": "vid_b", "title": "Track B", "artists": [{"name": "Artist B"}], "duration": "3:10"}],
            ]
            resolver = YouTubeResolver(ytmusic_client=fake_ytm, ytdlp_search_fn=lambda q, l: [])

            tagged_files: list[str] = []

            class FakeYDL:
                def __init__(self, opts: dict) -> None:
                    self.opts = opts

                def __enter__(self) -> FakeYDL:
                    return self

                def __exit__(self, *args) -> None:
                    return None

                def download(self, urls: list[str]) -> None:
                    if "vid_b" in urls[0]:
                        raise RuntimeError("Simulated video unavailable")
                    stem = Path(self.opts["outtmpl"].replace(".%(ext)s", ""))
                    stem.with_suffix(".mp3").write_bytes(b"FAKE_MP3_DATA")

            downloader = AudioDownloader(
                ytdlp_factory=FakeYDL,
                tag_fn=lambda path, trk: tagged_files.append(path.name),
            )
            pipeline = PlaylistPipeline(
                resolver=resolver,
                downloader=downloader,
                cache=cache,
                max_workers=2,
                max_results=2,
                request_jitter_sec=0.0,
            )

            tracks = [
                Track(spotify_id="1" * 22, title="Track A", artists=["Artist A"], duration_ms=180000),
                Track(spotify_id="2" * 22, title="Track B", artists=["Artist B"], duration_ms=190000),
            ]
            events: list[dict] = []
            summary = pipeline.run(
                playlist_name="My Workout",
                tracks=tracks,
                base_output_dir=tmp_path / "out",
                on_event=events.append,
            )

            self.assertEqual(len(summary.downloaded), 1)
            self.assertEqual(len(summary.failed), 1)
            self.assertEqual(tagged_files, ["Artist A - Track A.mp3"])
            self.assertIsNotNone(cache.get("spotify:" + "1" * 22))
            self.assertEqual(events[-1]["type"], "job_finished")

            # Second run should skip Track A because MP3 already exists
            events2: list[dict] = []
            summary2 = pipeline.run(
                playlist_name="My Workout",
                tracks=[tracks[0]],
                base_output_dir=tmp_path / "out",
                on_event=events2.append,
            )
            self.assertEqual(len(summary2.skipped), 1)
            self.assertEqual(summary2.results[0].status, DownloadStatus.SKIPPED)
            self.assertEqual(summary2.results[0].skip_reason, "already_exists")
            self.assertIn("Already in output folder", summary2.results[0].reason or "")
            self.assertEqual(events2[-1]["skipped_existing"], 1)
            self.assertEqual(events2[-1]["skipped_duplicates"], 0)

    def test_duplicate_tracks_in_same_run_and_friendly_failure_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cache = TrackCache(tmp_path / "cache.sqlite3")

            fake_ytm = MagicMock()
            fake_ytm.search.side_effect = [
                [{"videoId": "vid_a", "title": "Song A", "artists": [{"name": "Band A"}], "duration": "3:00"}],
                [{"videoId": "vid_bot", "title": "Song B", "artists": [{"name": "Band B"}], "duration": "3:00"}],
            ]
            resolver = YouTubeResolver(ytmusic_client=fake_ytm, ytdlp_search_fn=lambda q, l: [])

            class FakeYDL:
                def __init__(self, opts: dict) -> None:
                    self.opts = opts

                def __enter__(self) -> FakeYDL:
                    return self

                def __exit__(self, *args) -> None:
                    return None

                def download(self, urls: list[str]) -> None:
                    if "vid_bot" in urls[0]:
                        raise RuntimeError("ERROR: [youtube] vid_bot: Sign in to confirm you're not a bot.")
                    stem = Path(self.opts["outtmpl"].replace(".%(ext)s", ""))
                    stem.with_suffix(".mp3").write_bytes(b"FAKE_MP3_DATA")

            downloader = AudioDownloader(ytdlp_factory=FakeYDL, tag_fn=lambda p, t: None)
            pipeline = PlaylistPipeline(
                resolver=resolver,
                downloader=downloader,
                cache=cache,
                max_workers=2,
                max_results=1,
                request_jitter_sec=0.0,
            )

            tracks = [
                Track(spotify_id="1" * 22, title="Song A", artists=["Band A"], duration_ms=180000),
                Track(spotify_id="1" * 22, title="Song A", artists=["Band A"], duration_ms=180000),
                Track(spotify_id="2" * 22, title="Song B", artists=["Band B"], duration_ms=180000),
            ]
            events: list[dict] = []
            summary = pipeline.run(
                playlist_name="Dupes Test",
                tracks=tracks,
                base_output_dir=tmp_path / "out",
                on_event=events.append,
            )

            self.assertEqual(len(summary.downloaded), 1)
            self.assertEqual(len(summary.skipped), 1)
            self.assertEqual(len(summary.failed), 1)
            self.assertEqual(summary.skipped[0].skip_reason, "duplicate")
            self.assertIn("Duplicate in playlist", summary.skipped[0].reason or "")
            self.assertIn("Browser Cookies", summary.failed[0].reason or "")
            self.assertEqual(events[-1]["skipped_duplicates"], 1)
            self.assertEqual(events[-1]["skipped_existing"], 0)

    def test_cli_max_results_is_int(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["import", "my_playlist.csv", "--max_results", "5"])
        self.assertIsInstance(args.max_results, int)
        self.assertEqual(args.max_results, 5)

    def test_downloader_rotates_proxies_and_applies_cookiefile_and_pot_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cookies_path = tmp_path / "cookies.txt"
            cookies_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

            seen_opts: list[dict] = []

            class SpyYDL:
                def __init__(self, opts: dict) -> None:
                    seen_opts.append(opts)
                    self.opts = opts

                def __enter__(self) -> SpyYDL:
                    return self

                def __exit__(self, *args) -> None:
                    return None

                def download(self, urls: list[str]) -> None:
                    raise RuntimeError("Force next candidate")

            downloader = AudioDownloader(
                audio_bitrate="256",
                cookies_file=cookies_path,
                proxies=("socks5://p1:1080", "http://p2:8080"),
                pot_provider_url="http://bgutil-provider:4416",
                ytdlp_factory=SpyYDL,
                tag_fn=lambda p, t: None,
            )
            track = Track(title="Test", artists=["Artist"])
            cands = [
                MatchCandidate("v1", "Test", "Artist", 180.0, "ytmusic"),
                MatchCandidate("v2", "Test", "Artist", 180.0, "ytdlp"),
            ]
            downloader.download_track(track, cands, tmp_path / "out")

            self.assertEqual(len(seen_opts), 2)
            self.assertEqual(seen_opts[0]["proxy"], "socks5://p1:1080")
            self.assertEqual(seen_opts[1]["proxy"], "http://p2:8080")
            self.assertEqual(seen_opts[0]["cookiefile"], str(cookies_path))
            self.assertEqual(
                seen_opts[0]["extractor_args"],
                {"youtubepot-bgutilhttp": {"base_url": ["http://bgutil-provider:4416"]}},
            )


if __name__ == "__main__":
    unittest.main()
