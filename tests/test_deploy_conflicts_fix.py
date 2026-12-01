"""Regression tests for Local-vs-Deploy Server Conflicts & YouTube MP3 Fix (docs/DEPLOY_CONFLICTS_AND_YT_MP3_FIX.md)."""

from __future__ import annotations

import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from backend import config
from backend.db import Database
from backend.providers import youtube_music
from backend.services import transcoder
from backend.services.catalog_service import CatalogService
from backend.services.stream_service import StreamService

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestDeployConflictsAndYTMP3Fix(unittest.TestCase):
    """Covers all 6 local-vs-deploy conflict fixes from docs/DEPLOY_CONFLICTS_AND_YT_MP3_FIX.md."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "deploy_conflicts.db")
        self.catalog = CatalogService(self.db)
        self.stream = StreamService(self.db)
        youtube_music.reset_cloud_anon_gate()

    def tearDown(self) -> None:
        youtube_music.reset_cloud_anon_gate()
        self.tmp.cleanup()

    def test_oembed_metadata_split_heals_poisoned_sqlite_and_never_persists_raw_stub(self) -> None:
        # 1. Artist - Title splitting
        self.assertEqual(
            youtube_music._split_oembed_artist_title(
                "SƠN TÙNG M-TP | ĐỪNG LÀM TRÁI TIM ANH ĐAU | OFFICIAL MUSIC VIDEO",
                "Sơn Tùng M-TP Official",
            )[1],
            "Sơn Tùng M-TP",
        )
        t_clean, a_clean = youtube_music._split_oembed_artist_title(
            "Rick Astley - Never Gonna Give You Up (Official Video)",
            "Rick Astley",
        )
        self.assertTrue(t_clean.startswith("Never Gonna Give You Up"))
        self.assertEqual(a_clean, "Rick Astley")

        # 2. Seed a poisoned SQLite stub (title == raw_id, artist == "YouTube Music")
        self.db.upsert_track(
            {
                "id": "yt:7u4g483WTzw",
                "title": "7u4g483WTzw",
                "artist": "YouTube Music",
                "duration": 0,
                "source": "youtube_music",
                "_extra": {"videoId": "7u4g483WTzw"},
            }
        )

        # Mock real YouTube Art Track oEmbed returning real metadata -> _load_track_metadata MUST heal the poisoned row!
        oembed_payload = {
            "title": "Đừng Làm Trái Tim Anh Đau",
            "author_name": "Sơn Tùng M-TP - Topic",
            "thumbnail_url": "https://i.ytimg.com/vi/7u4g483WTzw/hqdefault.jpg",
        }
        with mock.patch.dict(os.environ, {"RENDER": "true", "YTDLP_COOKIES_B64": ""}, clear=False), \
             mock.patch("backend.http_client.fetch_json", return_value=oembed_payload), \
             mock.patch("backend.providers.youtube_music.search_songs", return_value=[]):
            healed = self.stream._load_track_metadata("yt:7u4g483WTzw")
            self.assertIsNotNone(healed)
            self.assertTrue(healed["title"].startswith("Đừng Làm Trái Tim Anh Đau"))
            self.assertEqual(healed["artist"], "Sơn Tùng M-TP")
            # Persisted healed row in SQLite
            db_row = self.db.get_track("yt:7u4g483WTzw")
            self.assertTrue(db_row["title"].startswith("Đừng Làm Trái Tim Anh Đau"))

        # 3. If oEmbed & metadata fetch both fail on a brand-new uncached yt: ID, NEVER persist raw-ID stub!
        with mock.patch.dict(os.environ, {"RENDER": "true", "YTDLP_COOKIES_B64": ""}, clear=False), \
             mock.patch("backend.providers.youtube_music.get_track_metadata", return_value=None):
            res_stub = self.stream._load_track_metadata("yt:aBcDeFgHiJk")
            self.assertIsNone(self.db.get_track("yt:aBcDeFgHiJk"))
            self.assertIsNotNone(res_stub)

        # 4. Cloud anon resolve_stream("yt:7u4g483WTzw") uses healed metadata to resolve fallback full track (not 502!)
        sc_ok = {
            "type": "url",
            "url": "https://cf-media.sndcdn.com/dung_lam_trai_tim.m4a",
            "content_type": "audio/mp4",
            "headers": {"User-Agent": "Sonify"},
        }
        youtube_music.trip_cloud_anon_gate()
        with mock.patch.dict(os.environ, {"RENDER": "true", "YTDLP_COOKIES_B64": "", "YTDLP_PROXY": ""}, clear=False), \
             mock.patch("backend.providers.monochrome.find_best_stream", return_value=None), \
             mock.patch("backend.providers.soundcloud.find_best_stream", return_value=sc_ok):
            resolved = self.stream.resolve_stream("yt:7u4g483WTzw", force_refresh=True)
            self.assertEqual((resolved.mode, resolved.source), ("full", "soundcloud"))

    def test_cloud_anon_gate_circuit_breaker_trips_on_http_403_and_probe_failure(self) -> None:
        # Case A: InnerTube raises HTTP 403 on anonymous cloud IP -> trips cloud_anon_gate!
        youtube_music.reset_cloud_anon_gate()
        http_403 = urllib.error.HTTPError("https://www.youtube.com/youtubei/v1/player", 403, "Forbidden", {}, None)
        with mock.patch.dict(os.environ, {"RENDER": "true", "YTDLP_COOKIES_B64": "", "YTDLP_PROXY": ""}, clear=False), \
             mock.patch("backend.http_client.fetch_json", side_effect=http_403):
            self.assertIsNone(youtube_music._resolve_via_innertube_player("dQw4w9WgXcQ"))
            self.assertTrue(youtube_music.is_cloud_anon_gated())

        # Case B: InnerTube returns streamingData URLs, but probe_url rejects googlevideo -> ALSO trips cloud_anon_gate!
        youtube_music.reset_cloud_anon_gate()
        fake_player = {
            "playabilityStatus": {"status": "OK"},
            "streamingData": {
                "adaptiveFormats": [
                    {
                        "itag": 140,
                        "url": "https://rr1.googlevideo.com/videoplayback?itag=140",
                        "mimeType": 'audio/mp4; codecs="mp4a.40.2"',
                        "bitrate": 129000,
                    }
                ]
            },
        }
        with mock.patch.dict(os.environ, {"RENDER": "true", "YTDLP_COOKIES_B64": "", "YTDLP_PROXY": ""}, clear=False), \
             mock.patch("backend.http_client.fetch_json", return_value=fake_player), \
             mock.patch("backend.http_client.probe_url", return_value=(False, 403, {}, "")):
            self.assertIsNone(youtube_music._resolve_via_innertube_player("dQw4w9WgXcQ"))
            self.assertTrue(youtube_music.is_cloud_anon_gated())

        # Subsequent call skips InnerTube in 0ms without hitting fetch_json!
        with mock.patch.dict(os.environ, {"RENDER": "true", "YTDLP_COOKIES_B64": "", "YTDLP_PROXY": ""}, clear=False), \
             mock.patch("backend.http_client.fetch_json") as m_post:
            self.assertIsNone(youtube_music._resolve_via_innertube_player("7u4g483WTzw"))
            m_post.assert_not_called()

    def test_fast_cloud_ffmpeg_mp3_flags_and_authenticated_yt_dlp_timeout_budget(self) -> None:
        in_p = Path(self.tmp.name) / "in.flac"
        out_p = Path(self.tmp.name) / "out.part.mp3"

        with mock.patch.dict(os.environ, {"RENDER": "true"}, clear=False):
            cmd = transcoder._build_ffmpeg_cmd("/usr/bin/ffmpeg", in_p, out_p, "mp3")
            self.assertIn("-threads", cmd)
            self.assertEqual(cmd[cmd.index("-threads") + 1], "1")
            self.assertIn("-compression_level", cmd)
            self.assertEqual(cmd[cmd.index("-compression_level") + 1], "7")
            self.assertIn("-protocol_whitelist", cmd)
            self.assertEqual(cmd[cmd.index("-protocol_whitelist") + 1], "file,pipe")
            self.assertGreaterEqual(transcoder.CLOUD_TRANSCODE_TIMEOUT_SEC, 45.0)

        # Authenticated cloud yt-dlp uses >= 20s timeout
        fake_proc = mock.Mock(returncode=1, stdout="", stderr="")
        with mock.patch.dict(
            os.environ, {"RENDER": "true", "YTDLP_COOKIES_B64": "ZHVtbXk=", "YTDLP_PROXY": ""}, clear=False
        ), \
             mock.patch("shutil.which", return_value="/usr/bin/yt-dlp"), \
             mock.patch("backend.providers.youtube_music._get_ytdlp_extra_args", return_value=[]), \
             mock.patch("subprocess.run", return_value=fake_proc) as m_run:
            youtube_music._resolve_via_yt_dlp("dQw4w9WgXcQ")
            self.assertTrue(m_run.called)
            self.assertGreaterEqual(m_run.call_args.kwargs.get("timeout", 0), 20)
            self.assertFalse(m_run.call_args.kwargs.get("shell", False))

    def test_search_ranking_puts_the_weeknd_ahead_of_cover_quintet_for_blinding_lights(self) -> None:
        candidates = [
            {
                "id": "dz:99901",
                "title": "Blinding Lights",
                "artist": "The Northern Lights Quintet",
                "album": "String Tribute",
                "duration": 200,
                "source": "deezer",
            },
            {
                "id": "yt:fHI8X4OXluQ",
                "title": "Blinding Lights",
                "artist": "The Weeknd",
                "album": "After Hours",
                "duration": 200,
                "source": "youtube_music",
                "_extra": {"videoId": "fHI8X4OXluQ"},
            },
        ]
        ranked = self.catalog._dedup_and_rank_tracks(candidates, "blinding lights", 10)
        self.assertGreaterEqual(len(ranked), 2)
        self.assertEqual(ranked[0]["artist"], "The Weeknd")
        self.assertEqual(ranked[0]["id"], "yt:fHI8X4OXluQ")

    def test_frontend_api_credentials_and_server_stream_timeout_and_monochrome_grace(self) -> None:
        api_js = (PROJECT_ROOT / "frontend" / "js" / "api.js").read_text(encoding="utf-8")
        server_py = (PROJECT_ROOT / "backend" / "server.py").read_text(encoding="utf-8")
        stream_py = (PROJECT_ROOT / "backend" / "services" / "stream_service.py").read_text(encoding="utf-8")

        self.assertIn("credentials: 'same-origin'", api_js)
        self.assertIn("self.request.settimeout(60.0)", server_py)
        self.assertIn("MONOCHROME_PARALLEL_GRACE_SEC = 2.2", stream_py)


if __name__ == "__main__":
    unittest.main()
