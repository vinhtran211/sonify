"""NhacCuaTui (NCT) cloud-safe full-track audio provider (Nuxt 3 SSR __NUXT_DATA__).

Fetches official non-VIP (onlyVIP=False, status=1) MP3 128k/320k and lossless FLAC
audio streams in 1 single keyless SSR request (~0.5-1.3s), covering Vietnamese indie,
V-Pop, and global tracks missed by Monochrome or DRM-locked on SoundCloud.

Streams MUST be proxied through Sonify's /api/stream/{id} (never exposed as directUrl).
"""

from __future__ import annotations

import json
import re
import unicodedata
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from backend import config, http_client, lrc_parser, security

NCT_SEARCH_URL = "https://www.nhaccuatui.com/tim-kiem/bai-hat"
NCT_REFERER = "https://www.nhaccuatui.com/"
_ALLOWED_STREAM_HOST_SUFFIXES = (".nct.vn", ".nixcdn.com")
MIN_TRACK_BYTES = 350_000

_NUXT_DATA_RE = re.compile(
    r'<script[^>]+id=["\']__NUXT_DATA__["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.S,
)
_DEVALUE_WRAPPERS = frozenset({"Reactive", "ShallowReactive", "Ref", "ShallowRef"})

is_valid_full_duration = lrc_parser.is_valid_full_duration


def _is_allowed_stream_url(url: str) -> bool:
    """Allow ONLY HTTPS URLs on official NCT CDN hosts that also pass SSRF validation."""
    raw = str(url or "").strip()
    if not raw.startswith("https://"):
        return False
    try:
        parsed = urllib.parse.urlsplit(raw)
    except Exception:
        return False
    if (parsed.scheme or "").lower() != "https":
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if not any(host == suffix.lstrip(".") or host.endswith(suffix) for suffix in _ALLOWED_STREAM_HOST_SUFFIXES):
        return False
    ok, _ = security.validate_outbound_url(raw)
    return bool(ok)


def _parse_nuxt_songs(html: str, max_depth: int = 12) -> List[Dict[str, Any]]:
    """Safely hydrate song objects from a Nuxt 3 devalue __NUXT_DATA__ payload."""
    if not html or not isinstance(html, str):
        return []
    match = _NUXT_DATA_RE.search(html)
    if not match:
        return []
    try:
        arr = json.loads(match.group(1))
    except Exception:
        return []
    if not isinstance(arr, list) or not arr:
        return []

    n = len(arr)
    memo: Dict[int, Any] = {}
    active: set[int] = set()

    def _hydrate(idx: int, depth: int = 0) -> Any:
        if depth > max_depth or idx < 0 or idx >= n:
            return None
        if idx in memo:
            return memo[idx]
        if idx in active:
            return None
        active.add(idx)
        try:
            raw = arr[idx]
            if isinstance(raw, list):
                if (
                    len(raw) == 2
                    and isinstance(raw[0], str)
                    and raw[0] in _DEVALUE_WRAPPERS
                    and type(raw[1]) is int
                    and 0 <= raw[1] < n
                ):
                    res = _hydrate(raw[1], depth + 1)
                elif len(raw) >= 1 and raw[0] == "EmptyRef":
                    res = None
                else:
                    res = [
                        _hydrate(el, depth + 1) if (type(el) is int and 0 <= el < n) else el
                        for el in raw
                    ]
            elif isinstance(raw, dict):
                res = {
                    k: (_hydrate(v, depth + 1) if (type(v) is int and 0 <= v < n) else v)
                    for k, v in raw.items()
                }
            else:
                # Primitive leaf (str, int, float, bool, None) — NEVER re-index!
                res = raw
            memo[idx] = res
            return res
        finally:
            active.discard(idx)

    songs: List[Dict[str, Any]] = []
    seen_keys: set[str] = set()
    required_fields = ("key", "name", "artistName", "duration", "streamURL")

    for idx, item in enumerate(arr):
        if not isinstance(item, dict):
            continue
        if not all(field in item for field in required_fields):
            continue
        hydrated = _hydrate(idx, 0)
        if not isinstance(hydrated, dict):
            continue
        key = str(hydrated.get("key") or "").strip()
        if not key or key in seen_keys:
            continue
        name = unicodedata.normalize("NFC", str(hydrated.get("name") or "").strip())
        if not name:
            continue
        artist_name = unicodedata.normalize("NFC", str(hydrated.get("artistName") or "").strip())
        if not artist_name and isinstance(hydrated.get("artist"), list):
            parts = [
                unicodedata.normalize("NFC", str(a.get("name") or "").strip())
                for a in hydrated["artist"]
                if isinstance(a, dict) and a.get("name")
            ]
            artist_name = ", ".join(p for p in parts if p)
        try:
            duration = max(0, int(hydrated.get("duration") or 0))
        except (TypeError, ValueError):
            duration = 0
        raw_streams = hydrated.get("streamURL")
        stream_urls = raw_streams if isinstance(raw_streams, list) else []

        seen_keys.add(key)
        songs.append(
            {
                "key": key,
                "name": name,
                "title": name,
                "artistName": artist_name,
                "artist": artist_name,
                "duration": duration,
                "streamURL": stream_urls,
            }
        )

    return songs


def _pick_stream_url(
    stream_urls: Any, prefer_quality: str = "auto"
) -> Optional[Tuple[str, str]]:
    """Select the best non-VIP (onlyVIP is False, status == 1) HTTPS NCT stream URL."""
    if not isinstance(stream_urls, list) or not stream_urls:
        return None

    valid_by_type: Dict[str, Tuple[str, str]] = {}
    valid_fallback: List[Tuple[str, str]] = []

    for entry in stream_urls:
        if not isinstance(entry, dict):
            continue
        # STRICT: never touch VIP-gated or non-active streams
        if entry.get("onlyVIP") is not False:
            continue
        raw_status = entry.get("status")
        if isinstance(raw_status, bool):
            continue
        try:
            status_int = int(raw_status)
        except (TypeError, ValueError):
            continue
        if status_int != 1:
            continue

        url = str(entry.get("stream") or "").strip()
        if not _is_allowed_stream_url(url):
            continue

        stype = str(entry.get("type") or "").strip().lower()
        path_low = urllib.parse.urlsplit(url).path.lower()
        if stype == "lossless" or path_low.endswith(".flac"):
            mime = "audio/flac"
        elif path_low.endswith(".m4a") or path_low.endswith(".mp4"):
            mime = "audio/mp4"
        else:
            mime = "audio/mpeg"

        pair = (url, mime)
        if stype and stype not in valid_by_type:
            valid_by_type[stype] = pair
        valid_fallback.append(pair)

    if not valid_fallback:
        return None

    qual = str(prefer_quality or "auto").strip().lower()
    if qual in ("compact", "fast", "mp3"):
        priority = ("128", "320", "lossless")
    elif qual == "lossless":
        priority = ("lossless", "320", "128")
    else:
        priority = ("320", "128", "lossless")

    for key in priority:
        if key in valid_by_type:
            return valid_by_type[key]
    return valid_fallback[0]


def search_songs(query: str, limit: int = 12) -> List[Dict[str, Any]]:
    """Search NhacCuaTui songs via SSR __NUXT_DATA__ using NFC-normalized Vietnamese/global query."""
    q_nfc = unicodedata.normalize("NFC", (query or "").strip())
    if not q_nfc:
        return []
    url = f"{NCT_SEARCH_URL}?{urllib.parse.urlencode({'q': q_nfc})}"
    hdrs = {
        "User-Agent": config.BROWSER_USER_AGENT,
        "Accept-Language": "vi-VN,vi;q=0.9,en;q=0.8",
    }
    html = http_client.fetch_text(url, headers=hdrs, timeout=5.5)
    songs = _parse_nuxt_songs(html)
    return songs[: max(1, int(limit))]


def score_candidate(
    cand: Dict[str, Any],
    clean_title: str,
    primary_artist: str,
    full_artist: str,
    target_duration: int = 0,
    raw_target_title: str = "",
    relaxed: bool = False,
) -> float:
    """Score a NhacCuaTui candidate with strict anti-wrong-song duration, version, and artist gates."""
    if not isinstance(cand, dict):
        return 0.0

    cand_title = unicodedata.normalize("NFC", str(cand.get("name") or cand.get("title") or "").strip())
    cand_artist = unicodedata.normalize("NFC", str(cand.get("artistName") or cand.get("artist") or "").strip())
    if not cand_title:
        return 0.0

    try:
        cand_dur = max(0, int(cand.get("duration") or 0))
    except (TypeError, ValueError):
        cand_dur = 0

    # Gate 1: universal full-track duration compatibility
    if not lrc_parser.is_duration_compatible(
        cand_dur, target_duration, relaxed=relaxed, mv_capable=False
    ):
        return 0.0

    # Gate 2: unwanted version classification (block karaoke/sped-up/remix/cover unless requested)
    target_context = unicodedata.normalize(
        "NFC", f"{raw_target_title or clean_title} {full_artist or primary_artist}".strip()
    )
    cand_context = f"{cand_title} {cand_artist}"
    ver = lrc_parser.classify_unwanted_version(cand_context, target_context)
    if ver == "hard_reject":
        return 0.0
    if not relaxed and ver != "ok":
        return 0.0

    # Gate 3: title similarity (both cleaned and raw NFC)
    nfc_clean_target = unicodedata.normalize("NFC", clean_title or "")
    cand_clean = lrc_parser.clean_track_title(cand_title)
    title_sim = max(
        lrc_parser.token_similarity(cand_clean, nfc_clean_target),
        lrc_parser.token_similarity(cand_title, nfc_clean_target),
    )
    min_title = 0.60 if relaxed else 0.58
    if title_sim < min_title:
        return 0.0

    # Gate 4: artist identity with compact substring boost for multi-word / hyphenated names
    nfc_primary = unicodedata.normalize("NFC", primary_artist or "")
    nfc_full = unicodedata.normalize("NFC", full_artist or "")
    if nfc_primary or nfc_full:
        artist_sim = max(
            lrc_parser.token_similarity(cand_artist, nfc_primary) if nfc_primary else 0.0,
            lrc_parser.token_similarity(cand_artist, nfc_full) if nfc_full else 0.0,
        )
        ca_compact = lrc_parser.normalize_key(cand_artist).replace(" ", "")
        pa_compact = lrc_parser.normalize_key(nfc_primary or nfc_full).replace(" ", "")
        if len(pa_compact) >= 4 and len(ca_compact) >= 4:
            if pa_compact in ca_compact or ca_compact in pa_compact:
                artist_sim = max(artist_sim, 0.85)

        if not relaxed:
            if artist_sim < 0.40:
                return 0.0
        else:
            if not lrc_parser.passes_relaxed_artist_gate(
                artist_sim=artist_sim,
                primary_artist=nfc_primary or nfc_full,
                haystack=f"{cand_artist} {cand_title}",
                clean_title=nfc_clean_target,
                title_sim=title_sim,
                cand_dur=cand_dur,
                target_duration=target_duration,
            ):
                return 0.0
    else:
        artist_sim = 0.5

    if target_duration > 0 and cand_dur > 0:
        dur_prox = max(0.0, 1.0 - abs(cand_dur - target_duration) / 25.0)
    else:
        dur_prox = 0.65

    score = 0.55 * title_sim + 0.30 * artist_sim + 0.15 * dur_prox
    if target_duration > 0 and cand_dur > 0 and abs(cand_dur - target_duration) <= 4:
        score += 0.08
    if ver == "derivative":
        score -= 0.14
    elif ver == "live_acoustic":
        score -= 0.08
    return max(0.0, score)


def find_best_stream(
    title: str,
    artist: str,
    duration: int = 0,
    relaxed: bool = False,
    prefer_quality: str = "auto",
) -> Optional[Tuple[str, str, Dict[str, str]]]:
    """Find and probe the best playable non-VIP NhacCuaTui stream URL for a track."""
    nfc_title = unicodedata.normalize("NFC", (title or "").strip())
    nfc_artist = unicodedata.normalize("NFC", (artist or "").strip())
    clean_title = lrc_parser.clean_track_title(nfc_title)
    primary_artist = lrc_parser.extract_primary_artist(nfc_artist)
    if not clean_title:
        return None

    queries: List[str] = []
    if primary_artist:
        q1 = f"{clean_title} {primary_artist}".strip()
        queries.append(q1)
        folded = lrc_parser.normalize_key(q1)
        if folded and folded != q1.lower():
            queries.append(folded)
    else:
        queries.append(clean_title)
        folded = lrc_parser.normalize_key(clean_title)
        if folded and folded != clean_title.lower():
            queries.append(folded)
    if relaxed and clean_title not in queries:
        queries.append(clean_title)

    min_score = 0.48 if relaxed else 0.62
    stream_hdrs = {
        "User-Agent": config.BROWSER_USER_AGENT,
        "Referer": NCT_REFERER,
    }

    seen_keys: set[str] = set()
    probed_keys: set[str] = set()
    scored: List[Tuple[float, Dict[str, Any]]] = []

    for q in queries:
        try:
            results = search_songs(q, limit=12)
        except Exception:
            continue
        for cand in results:
            key = str(cand.get("key") or "")
            if key and key in seen_keys:
                continue
            if key:
                seen_keys.add(key)
            sc = score_candidate(
                cand=cand,
                clean_title=clean_title,
                primary_artist=primary_artist,
                full_artist=nfc_artist,
                target_duration=duration,
                raw_target_title=nfc_title,
                relaxed=relaxed,
            )
            if sc >= min_score:
                scored.append((sc, cand))

        if scored:
            scored.sort(key=lambda item: item[0], reverse=True)
            for _, best_cand in scored[:3]:
                ckey = str(best_cand.get("key") or id(best_cand))
                if ckey in probed_keys:
                    continue
                probed_keys.add(ckey)
                picked = _pick_stream_url(best_cand.get("streamURL"), prefer_quality=prefer_quality)
                if not picked:
                    continue
                cand_url, picked_mime = picked
                ok, _, resp_hdrs, final_url = http_client.probe_url(
                    cand_url,
                    headers=stream_hdrs,
                    timeout=config.STREAM_PROBE_TIMEOUT,
                    verify_tail=False,
                    min_total_bytes=MIN_TRACK_BYTES,
                )
                if not ok:
                    continue
                probed_ct = (resp_hdrs.get("content-type") or "").split(";", 1)[0].strip().lower()
                if picked_mime == "audio/flac" and probed_ct in (
                    "",
                    "application/octet-stream",
                    "binary/octet-stream",
                ):
                    final_mime = "audio/flac"
                elif probed_ct.startswith("audio/"):
                    final_mime = probed_ct
                else:
                    final_mime = picked_mime
                return final_url, final_mime, stream_hdrs

    return None
