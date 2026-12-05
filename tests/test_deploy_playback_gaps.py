"""Tests for Deploy Playback Gaps Fix & NhacCuaTui Cloud Provider (docs/DEPLOY_PLAYBACK_GAPS_FIX.md)."""

from __future__ import annotations

import json
import os
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from backend import lrc_parser
from backend.db import Database
from backend.providers import apple_itunes, nhaccuatui, youtube_music
from backend.services.catalog_service import CatalogService
from backend.services.stream_service import StreamService

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestNhacCuaTuiParserSecurityAndMatching(unittest.TestCase):
    """Suites 1 & 2: Nuxt 3 devalue hydration, strict non-VIP + host/SSRF filtering, & anti-wrong-song gates."""

    def test_nuxt_devalue_parser_handles_wrappers_numeric_duration_and_cycles(self) -> None:
        # Build realistic Nuxt 3 devalue __NUXT_DATA__ array with Reactive wrapper, integer duration 276,
        # and a cyclic dict reference to ensure cycle-safe bounded hydration.
        arr = [
            ["Reactive", 1],  # 0
            {"songs": 2, "selfCycle": 1},  # 1 (cycle back to 1!)
            [3],  # 2
            {
                "key": 4,
                "name": 5,
                "artistName": 6,
                "duration": 7,
                "streamURL": 8,
            },  # 3
            "nct_key_tinhco",  # 4
            "Ti\u0300nh Co\u031b\u0300",  # 5 (decomposed NFD -> must normalize to NFC!)
            "Lope Dope",  # 6
            276,  # 7 (leaf int! MUST stay 276, NOT re-indexed)
            [9, 10],  # 8
            {"type": 11, "stream": 12, "onlyVIP": 13, "status": 14},  # 9
            {"type": 15, "stream": 16, "onlyVIP": 17, "status": 14},  # 10
            "128",  # 11
            "https://a01.nct.vn/tinhco_128.mp3",  # 12
            False,  # 13
            1,  # 14
            "320",  # 15
            "https://a01.nct.vn/tinhco_320.mp3",  # 16
            True,  # 17 (VIP -> rejected by _pick_stream_url)
        ]
        html = f'<html><body><script id="__NUXT_DATA__" type="application/json">{json.dumps(arr)}</script></body></html>'
        songs = nhaccuatui._parse_nuxt_songs(html)
        self.assertEqual(len(songs), 1)
        s = songs[0]
        self.assertEqual(s["key"], "nct_key_tinhco")
        self.assertEqual(s["name"], "Tình Cờ")
        self.assertTrue(unicodedata.is_normalized("NFC", s["name"]))
        self.assertEqual(s["artistName"], "Lope Dope")
        self.assertEqual(s["duration"], 276)
        self.assertEqual(len(s["streamURL"]), 2)

    def test_pick_stream_url_enforces_non_vip_status_host_allowlist_and_quality_priority(self) -> None:
        # Reject VIP, bad status, http://, private IPs, and untrusted hosts
        bad_streams = [
            {"type": "320", "stream": "https://a01.nct.vn/vip.mp3", "onlyVIP": True, "status": 1},
            {"type": "320", "stream": "https://a01.nct.vn/inactive.mp3", "onlyVIP": False, "status": 0},
            {"type": "320", "stream": "https://a01.nct.vn/boolstat.mp3", "onlyVIP": False, "status": True},
            {"type": "320", "stream": "http://a01.nct.vn/plain.mp3", "onlyVIP": False, "status": 1},
            {"type": "320", "stream": "http://127.0.0.1/ssrf.mp3", "onlyVIP": False, "status": 1},
            {"type": "320", "stream": "https://evil.example/a.mp3", "onlyVIP": False, "status": 1},
        ]
        self.assertIsNone(nhaccuatui._pick_stream_url(bad_streams, prefer_quality="auto"))

        # Valid non-VIP streams across 128, 320, and lossless FLAC
        valid_streams = [
            {"type": "128", "stream": "https://a01.nct.vn/s_128.mp3", "onlyVIP": False, "status": 1},
            {"type": "320", "stream": "https://a01.nixcdn.com/s_320.mp3", "onlyVIP": False, "status": 1},
            {"type": "lossless", "stream": "https://a01.nct.vn/s.flac", "onlyVIP": False, "status": 1},
        ]
        with mock.patch("backend.security.validate_outbound_url", return_value=(True, "")):
            self.assertEqual(
                nhaccuatui._pick_stream_url(valid_streams, prefer_quality="compact"),
                ("https://a01.nct.vn/s_128.mp3", "audio/mpeg"),
            )
            self.assertEqual(
                nhaccuatui._pick_stream_url(valid_streams, prefer_quality="auto"),
                ("https://a01.nixcdn.com/s_320.mp3", "audio/mpeg"),
            )
            self.assertEqual(
                nhaccuatui._pick_stream_url(valid_streams, prefer_quality="lossless"),
                ("https://a01.nct.vn/s.flac", "audio/flac"),
            )

    def test_score_candidate_accepts_nfd_exact_match_and_rejects_wrong_artist_remix_and_short_clip(self) -> None:
        exact = {"key": "k1", "name": "Tình Cờ", "artistName": "Lope Dope", "duration": 276}
        wrong_artist = {"key": "k2", "name": "Tình Cờ", "artistName": "Phương Thanh", "duration": 276}
        remix = {"key": "k3", "name": "Tình Cờ Đẹp Nhất (Remix)", "artistName": "Lope Dope", "duration": 276}
        short_30s = {"key": "k4", "name": "Tình Cờ", "artistName": "Lope Dope", "duration": 30}

        # NFD target title 'Ti\u0300nh Co\u031b\u0300' must match NFC candidate cleanly!
        nfd_title = "Ti\u0300nh Co\u031b\u0300"
        sc_ok = nhaccuatui.score_candidate(
            exact, lrc_parser.clean_track_title(nfd_title), "Lope Dope", "Lope Dope", target_duration=276, raw_target_title=nfd_title
        )
        self.assertGreaterEqual(sc_ok, 0.85)

        for bad in (wrong_artist, remix, short_30s):
            self.assertLessEqual(
                nhaccuatui.score_candidate(
                    bad, "Tình Cờ", "Lope Dope", "Lope Dope", target_duration=276, raw_target_title="Tình Cờ", relaxed=False
                ),
                0.0,
                f"Expected rejection for {bad}",
            )


class TestCloudWaterfallNFCAndSearchRanking(unittest.TestCase):
    """Suites 3 & 4: Cloud waterfall NhacCuaTui proxy-only integration, NFC normalization, & search ranking."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "gaps.db")
        self.catalog = CatalogService(self.db)
        self.stream = StreamService(self.db)
        youtube_music.reset_cloud_anon_gate()

    def tearDown(self) -> None:
        youtube_music.reset_cloud_anon_gate()
        self.tmp.cleanup()

    def test_cloud_waterfall_resolves_nhaccuatui_proxy_only_and_passes_compact_quality(self) -> None:
        self.db.upsert_track(
            {
                "id": "it:6803301747",
                "title": "Ti\u0300nh Co\u031b\u0300",
                "artist": "Lope Dope",
                "duration": 276,
                "source": "itunes",
            }
        )
        youtube_music.trip_cloud_anon_gate()
        nct_ret = (
            "https://a01.nct.vn/tinhco_320.mp3",
            "audio/mpeg",
            {"User-Agent": "Sonify", "Referer": nhaccuatui.NCT_REFERER},
        )
        with mock.patch.dict(os.environ, {"RENDER": "true", "YTDLP_COOKIES_B64": "", "YTDLP_PROXY": ""}, clear=False), \
             mock.patch("backend.providers.monochrome.find_best_stream", return_value=None), \
             mock.patch("backend.providers.soundcloud.find_best_stream", return_value=None), \
             mock.patch("backend.providers.nhaccuatui.find_best_stream", return_value=nct_ret) as m_nct:
            res = self.stream.resolve_stream("it:6803301747", force_refresh=True, quality="auto")
            self.assertEqual((res.mode, res.source, res.content_type), ("full", "nhaccuatui", "audio/mpeg"))

            info = self.stream.get_stream_info("it:6803301747", quality="auto")
            self.assertEqual(info["streamSource"], "nhaccuatui")
            self.assertEqual(info["contentType"], "audio/mpeg")
            self.assertNotIn("directUrl", info)
            self.assertNotIn("hlsUrl", info)

            # Verify quality="compact" forwards prefer_quality="compact"
            self.stream.resolve_stream("it:6803301747", force_refresh=True, quality="compact")
            self.assertEqual(m_nct.call_args.kwargs.get("prefer_quality"), "compact")

    def test_nfc_normalization_search_ranking_and_player_bar_badge(self) -> None:
        nfd = "Ti\u0300nh Co\u031b\u0300"
        self.assertEqual(lrc_parser.clean_track_title(nfd), "Tình Cờ")
        self.assertTrue(unicodedata.is_normalized("NFC", lrc_parser.clean_track_title(nfd)))
        norm_it = apple_itunes._normalize_itunes_song(
            {
                "trackId": 6803301747,
                "trackName": nfd,
                "artistName": "Lope Dope",
                "collectionName": "Ti\u0300nh Ca Tha\u0300nh Pho\u0302\u0301 Vi\u0323nh",
                "trackTimeMillis": 276000,
            }
        )
        self.assertEqual(norm_it["title"], "Tình Cờ")
        self.assertTrue(unicodedata.is_normalized("NFC", norm_it["album"]))

        # Search ranking: official Son Tung M-TP track MUST beat Audius bamboo flute upload for "sơn tùng"
        candidates = [
            {
                "id": "au:flute1",
                "title": "Love Comes to Nothing (Bamboo Flute)",
                "artist": "Son Tung",
                "album": "",
                "duration": 210,
                "source": "audius",
            },
            {
                "id": "dz:2001",
                "title": "Come My Way",
                "artist": "Son Tung M-TP",
                "album": "Single",
                "duration": 192,
                "source": "deezer",
            },
        ]
        ranked = self.catalog._dedup_and_rank_tracks(candidates, "sơn tùng", 10)
        self.assertEqual(ranked[0]["id"], "dz:2001")
        self.assertEqual(ranked[0]["artist"], "Son Tung M-TP")

        # Web playerBar.js badge support for nhaccuatui
        bar_js = (PROJECT_ROOT / "frontend" / "js" / "components" / "playerBar.js").read_text(encoding="utf-8")
        self.assertIn("nhaccuatui", bar_js)
        self.assertIn("Studio MP3", bar_js)


if __name__ == "__main__":
    unittest.main()
