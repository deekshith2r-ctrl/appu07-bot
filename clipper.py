"""Automated YouTube Shorts clipper & uploader for 'Scroll with Appu07'.

Workflow:
1. Check YouTube RSS feeds for IShowSpeed, Techno Gamerz, Total Gaming, and CarryisLive.
2. Immediately skip Shorts (/shorts/ in URL or #short in title) and store them under
   skipped_shorts in processed.json so they are never checked again.
3. Keep only the top 10 newest non-Short videos per channel that are not in processed.json.
4. 2-Layer Viral Moment Detector:
   - Layer 1 (Heatmap First): Run fetch_watch_page_heatmap(video_id) / HTML watch-page check
     first; if duration >= 120s and a "Most replayed" heatmap peak >= 0.55 exists, use
     that exact 24-second window.
   - Layer 2 (Viral Transcript/Hype Fallback): If a long-form video (duration >= 120s) has
     no heatmap yet, download auto-captions and score sliding 24-second windows for speech
     density, [Laughter]/[Applause] tags, and English/Hinglish hype keywords.
5. Download only that 24-second section with yt-dlp --download-sections (trying
   mweb,web_safari,tv_embedded with cookies first, then default/android,tv,web,
   and automatically falling back to pytubefix + ffmpeg if yt-dlp hits bot checks).
6. Edit using the bundled /stream-clips pipeline (auto framing, Whisper captions,
   title card, -14 LUFS loudness mastering, and subtle background music).
7. Verify the output MP4 exists, has duration 20-30s, and file size > 500KB.
8. Upload as a private video via YouTube Data API videos.insert (auto-refreshing token.json).
9. Save the processed video ID to processed.json.
"""

from __future__ import annotations

import calendar
import gzip
import html as html_lib
import json
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

import feedparser
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

BASE_DIR = Path(__file__).resolve().parent
COOKIES_FILE = BASE_DIR / "cookies.txt"
TOKEN_FILE = BASE_DIR / "token.json"
PROCESSED_FILE = BASE_DIR / "processed.json"
STREAMCLIPS_SCRIPTS = BASE_DIR / ".agents" / "skills" / "stream-clips" / "scripts"
STREAMCLIPS_ASSETS = BASE_DIR / ".agents" / "skills" / "stream-clips" / "assets"

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]

CHANNELS: dict[str, str] = {
    "IShowSpeed": "UCWsDFcIhY2DBi3GB5uykGXA",
    "Techno Gamerz": "UCX8pnu3DYUnx8qy8V_c6oHg",
    "Total Gaming": "UC5c9VlYTSvBSCaoMu_GI6gQ",
    "CarryisLive": "UC0IWRLai-BAwci_e9MylNGw",
}

CLIP_DURATION_SEC = 24.0
MAX_VIDEOS_PER_CHANNEL = 10
MIN_SOURCE_DURATION_SEC = 120.0
MIN_HEATMAP_PEAK = 0.55
MIN_DURATION_SEC = 20.0
MAX_DURATION_SEC = 30.0
MIN_FILE_SIZE_BYTES = 500 * 1024  # 500 KB


def load_processed_state() -> dict[str, list[str]]:
    """Load processed and skipped_shorts video IDs from processed.json."""
    if not PROCESSED_FILE.is_file():
        return {"processed": [], "skipped_shorts": []}
    raw = PROCESSED_FILE.read_text(encoding="utf-8").strip()
    if not raw:
        return {"processed": [], "skipped_shorts": []}
    data = json.loads(raw)
    if isinstance(data, list):
        return {"processed": [str(vid) for vid in data], "skipped_shorts": []}
    if isinstance(data, dict):
        return {
            "processed": [str(vid) for vid in data.get("processed", [])],
            "skipped_shorts": [str(vid) for vid in data.get("skipped_shorts", [])],
        }
    raise ValueError(f"{PROCESSED_FILE.name} must contain a JSON object or list.")


def save_processed_state(state: dict[str, list[str]]) -> None:
    """Persist processed and skipped_shorts video IDs to processed.json."""
    PROCESSED_FILE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def _extract_video_id(entry: Any) -> str:
    video_id = getattr(entry, "yt_videoid", None) or ""
    if not video_id:
        link = entry.get("link", "")
        if "v=" in link:
            video_id = link.split("v=")[-1].split("&")[0]
        elif "/shorts/" in link:
            video_id = link.rstrip("/").split("/shorts/")[-1].split("?")[0]
    return video_id


def _is_short_entry(link: str, title: str) -> bool:
    return "/shorts/" in link.lower() or "#short" in title.lower()


def fetch_unprocessed_videos(state: dict[str, list[str]]) -> list[dict[str, Any]]:
    """Fetch RSS feeds, record Shorts under skipped_shorts, and return up to top 10 newest
    unprocessed non-Short videos per channel sorted newest-first."""
    processed_set = set(state["processed"])
    skipped_set = set(state["skipped_shorts"])
    state_dirty = False
    candidates: list[dict[str, Any]] = []

    for creator, channel_id in CHANNELS.items():
        feed_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
        print(f"Checking RSS feed for {creator}...")
        feed = feedparser.parse(feed_url)

        if getattr(feed, "bozo", False) and not feed.entries:
            print(f"  Warning: Could not parse RSS feed for {creator}: {feed.bozo_exception}")
            continue

        entries_with_ts = []
        for entry in feed.entries:
            published_struct = entry.get("published_parsed")
            published_ts = calendar.timegm(published_struct) if published_struct else 0
            entries_with_ts.append((published_ts, entry))
        entries_with_ts.sort(key=lambda pair: pair[0], reverse=True)

        non_short_checked = 0
        for published_ts, entry in entries_with_ts:
            video_id = _extract_video_id(entry)
            if not video_id:
                continue

            link = entry.get("link", "") or f"https://www.youtube.com/watch?v={video_id}"
            title = entry.get("title", "Untitled")

            if video_id in skipped_set:
                continue

            if _is_short_entry(link, title):
                print(f"  Skipping Short immediately: {video_id} ({title})")
                state["skipped_shorts"].append(video_id)
                skipped_set.add(video_id)
                state_dirty = True
                continue

            if non_short_checked >= MAX_VIDEOS_PER_CHANNEL:
                continue
            non_short_checked += 1

            if video_id in processed_set:
                continue

            candidates.append(
                {
                    "creator": creator,
                    "channel_id": channel_id,
                    "video_id": video_id,
                    "title": title,
                    "url": f"https://www.youtube.com/watch?v={video_id}",
                    "published_ts": published_ts,
                    "published": entry.get("published", ""),
                }
            )

    if state_dirty:
        save_processed_state(state)

    candidates.sort(key=lambda item: item["published_ts"], reverse=True)
    return candidates


def _load_youtube_cookie_header() -> str:
    """Build a Cookie header for youtube.com from Netscape-format cookies.txt."""
    if not COOKIES_FILE.is_file():
        return ""
    pairs: list[str] = []
    for raw_line in COOKIES_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain = parts[0].lstrip(".").lower()
        if domain.endswith("youtube.com") or domain.endswith("google.com"):
            name, value = parts[5].strip(), parts[6].strip()
            if name:
                pairs.append(f"{name}={value}")
    return "; ".join(pairs)


def _extract_json_var(html: str, pattern: str) -> dict[str, Any] | None:
    """Locate and JSON-decode an embedded JS object variable from YouTube watch-page HTML."""
    decoder = json.JSONDecoder()
    for match in re.finditer(pattern, html):
        brace_idx = html.find("{", match.end())
        if brace_idx == -1:
            continue
        try:
            obj, _ = decoder.raw_decode(html, brace_idx)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def _extract_yt_initial_data(html: str) -> dict[str, Any] | None:
    """Locate and JSON-decode ytInitialData from YouTube watch-page HTML."""
    return _extract_json_var(html, r'(?:var\s+ytInitialData|window\["ytInitialData"\])\s*=\s*')


def _parse_heat_markers_from_data(data: Any) -> list[dict[str, float]]:
    """Recursively extract heatMarkers from ytInitialData into yt-dlp heatmap format."""
    heatmap: list[dict[str, float]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if isinstance(node.get("heatMarkers"), list):
                for item in node["heatMarkers"]:
                    if not isinstance(item, dict):
                        continue
                    renderer = item.get("heatMarkerRenderer", item)
                    if not isinstance(renderer, dict):
                        continue
                    start_ms = renderer.get("timeRangeStartMillis")
                    dur_ms = renderer.get("markerDurationMillis")
                    score = renderer.get("intensityScoreNormalized")
                    if start_ms is None or dur_ms is None or score is None:
                        continue
                    start_sec = float(start_ms) / 1000.0
                    end_sec = start_sec + float(dur_ms) / 1000.0
                    heatmap.append(
                        {
                            "start_time": start_sec,
                            "end_time": end_sec,
                            "value": float(score),
                        }
                    )
            if isinstance(node.get("macroMarkersListEntity"), dict):
                markers = (
                    node["macroMarkersListEntity"]
                    .get("markersList", {})
                    .get("markers", [])
                )
                if isinstance(markers, list):
                    for marker in markers:
                        if not isinstance(marker, dict):
                            continue
                        start_ms = marker.get("startMillis")
                        dur_ms = marker.get("durationMillis")
                        score = marker.get("intensityScoreNormalized")
                        if start_ms is None or dur_ms is None or score is None:
                            continue
                        start_sec = float(start_ms) / 1000.0
                        end_sec = start_sec + float(dur_ms) / 1000.0
                        heatmap.append(
                            {
                                "start_time": start_sec,
                                "end_time": end_sec,
                                "value": float(score),
                            }
                        )
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    walk(item)

    walk(data)
    heatmap.sort(key=lambda seg: seg["start_time"])
    return heatmap


def fetch_watch_page_info(video_id: str) -> dict[str, Any]:
    """Fetch watch-page HTML directly to extract duration, upcoming status, and heatMarkers."""
    url = f"https://www.youtube.com/watch?v={video_id}&hl=en"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip",
    }
    cookie_header = _load_youtube_cookie_header()
    if cookie_header:
        headers["Cookie"] = cookie_header
    else:
        headers["Cookie"] = "SOCS=CAESHAgBEhJnd3NfMjAyMzA4MTAtMF9SQzIaAmVuIAEaBgiA_LyaBg"

    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw_bytes = resp.read()
        if resp.headers.get("Content-Encoding", "").lower() == "gzip":
            raw_bytes = gzip.decompress(raw_bytes)
    html = raw_bytes.decode("utf-8", errors="ignore")

    duration: float | None = None
    is_upcoming = False
    player_resp = _extract_json_var(
        html, r'(?:var\s+ytInitialPlayerResponse|window\["ytInitialPlayerResponse"\])\s*=\s*'
    )
    if player_resp:
        video_details = player_resp.get("videoDetails") or {}
        if video_details.get("lengthSeconds") is not None:
            try:
                duration = float(video_details["lengthSeconds"])
            except (TypeError, ValueError):
                pass
        if video_details.get("isUpcoming"):
            is_upcoming = True
        playability = player_resp.get("playabilityStatus") or {}
        if playability.get("status") == "LIVE_STREAM_OFFLINE":
            is_upcoming = True
        if duration is None:
            micro = (player_resp.get("microformat") or {}).get("playerMicroformatRenderer") or {}
            if micro.get("lengthSeconds") is not None:
                try:
                    duration = float(micro["lengthSeconds"])
                except (TypeError, ValueError):
                    pass

    if duration is None:
        len_match = re.search(r'"lengthSeconds"\s*:\s*"(\d+)"', html)
        if len_match:
            duration = float(len_match.group(1))

    heatmap: list[dict[str, float]] = []
    initial_data = _extract_yt_initial_data(html)
    if initial_data is not None:
        heatmap = _parse_heat_markers_from_data(initial_data)

    if not heatmap:
        # Fallback: parse heatMarkers array directly if ytInitialData wrapper changed
        decoder = json.JSONDecoder()
        for match in re.finditer(r'"heatMarkers"\s*:\s*\[', html):
            arr_idx = html.find("[", match.start())
            if arr_idx == -1:
                continue
            try:
                arr, _ = decoder.raw_decode(html, arr_idx)
                markers = _parse_heat_markers_from_data({"heatMarkers": arr})
                if markers:
                    heatmap = markers
                    break
            except json.JSONDecodeError:
                continue

    return {"duration": duration, "is_upcoming": is_upcoming, "heatmap": heatmap}


def fetch_watch_page_heatmap(video_id: str) -> list[dict[str, float]]:
    """Directly fetch the YouTube watch page HTML and parse ytInitialData heatMarkers."""
    return fetch_watch_page_info(video_id)["heatmap"]


def fetch_video_metadata(video_url: str, video_id: str | None = None) -> dict[str, Any]:
    """Run yt-dlp --dump-json with --ignore-no-formats-error and client fallback."""
    base_args = [
        "yt-dlp",
        "--force-ipv4",
        "--socket-timeout",
        "20",
        "--sleep-requests",
        "1",
        "--ignore-no-formats-error",
        "--dump-json",
        "--no-playlist",
        "--no-warnings",
    ]
    attempts: list[list[str]] = []
    if COOKIES_FILE.is_file():
        attempts.append([*base_args, "--cookies", str(COOKIES_FILE), video_url])
        attempts.append(
            [
                *base_args,
                "--cookies",
                str(COOKIES_FILE),
                "--extractor-args",
                "youtube:player_client=android,tv,web",
                video_url,
            ]
        )
    attempts.append(
        [*base_args, "--extractor-args", "youtube:player_client=android,tv,web", video_url]
    )

    last_err = ""
    for cmd in attempts:
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if result.returncode == 0 and result.stdout.strip():
            # yt-dlp may output one JSON object per line
            first_line = result.stdout.strip().splitlines()[0]
            metadata = json.loads(first_line)
            duration = float(metadata.get("duration") or 0.0)
            resolved_id = video_id or str(metadata.get("id") or "")
            if duration >= MIN_SOURCE_DURATION_SEC and not metadata.get("heatmap") and resolved_id:
                try:
                    html_heatmap = fetch_watch_page_heatmap(resolved_id)
                    if html_heatmap:
                        print(
                            f"  Extracted {len(html_heatmap)} heatmap markers via watch-page HTML."
                        )
                        metadata["heatmap"] = html_heatmap
                except Exception as exc:
                    print(f"  Note: watch-page HTML heatmap check failed ({exc}).")
            return metadata
        last_err = result.stderr.strip()

    raise RuntimeError(f"yt-dlp --dump-json failed:\n{last_err}")


def find_peak_window(metadata: dict[str, Any]) -> tuple[float, float, float] | None:
    """Find the peak 24s heatmap window if peak >= MIN_HEATMAP_PEAK; else return None."""
    duration = float(metadata.get("duration") or 0.0)
    heatmap = metadata.get("heatmap") or []

    if duration < MIN_SOURCE_DURATION_SEC:
        print(
            f"  Skipping: video duration ({duration:.1f}s) is under "
            f"{MIN_SOURCE_DURATION_SEC:.0f}s (long-form required)."
        )
        return None

    if not heatmap:
        print("  Skipping: no 'Most replayed' heatmap data yet.")
        return None

    peak_seg = max(heatmap, key=lambda seg: float(seg.get("value", 0.0)))
    peak_value = float(peak_seg.get("value", 0.0))
    peak_start = float(peak_seg.get("start_time", 0.0))
    peak_end = float(peak_seg.get("end_time", 0.0))
    if peak_value < MIN_HEATMAP_PEAK:
        print(
            f"  Skipping: heatmap peak {peak_value:.3f} is below "
            f"threshold {MIN_HEATMAP_PEAK:.2f}."
        )
        return None

    max_start = (
        max(0.0, duration - CLIP_DURATION_SEC)
        if duration > 0
        else max(0.0, float(heatmap[-1].get("end_time", 0.0)) - CLIP_DURATION_SEC)
    )

    # Evaluate candidate start times every 1 second across the video
    candidate_starts = [float(sec) for sec in range(int(max_start) + 1)]
    if max_start > 0 and max_start not in candidate_starts:
        candidate_starts.append(max_start)

    best_start = max(0.0, min(peak_start, max_start))
    best_score = -1.0

    for start in candidate_starts:
        end = start + CLIP_DURATION_SEC
        # Ensure the 24s cut overlaps the Most Replayed peak segment
        if min(end, peak_end) - max(start, peak_start) <= 0:
            continue
        score = 0.0
        for seg in heatmap:
            seg_start = float(seg.get("start_time", 0.0))
            seg_end = float(seg.get("end_time", 0.0))
            value = float(seg.get("value", 0.0))
            overlap = min(end, seg_end) - max(start, seg_start)
            if overlap > 0:
                score += overlap * value
        if score > best_score:
            best_score = score
            best_start = start

    end_time = best_start + CLIP_DURATION_SEC
    if duration > 0 and end_time > duration:
        end_time = duration
        best_start = max(0.0, end_time - CLIP_DURATION_SEC)

    return round(best_start, 2), round(end_time, 2), round(peak_value, 3)


HYPE_PHRASES = (
    "no way",
    "oh my god",
    "what the",
    "let's go",
    "lets go",
    "are you serious",
    "kya baat",
)
HYPE_WORDS = {
    "what",
    "bro",
    "chat",
    "insane",
    "crazy",
    "omg",
    "wtf",
    "clutch",
    "bhai",
    "kya",
    "arre",
    "arey",
    "pagal",
    "abe",
    "abey",
    "gaya",
    "maza",
    "op",
}
REACTION_TAGS = ("[laughter]", "[applause]", "[cheering]", "[screaming]")


def _parse_timestamp_sec(ts: str) -> float:
    parts = ts.replace(",", ".").split(":")
    if len(parts) == 3:
        return float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return float(parts[0]) * 60 + float(parts[1])
    return float(parts[0])


def _parse_subtitle_cues(sub_path: Path) -> list[dict[str, Any]]:
    """Parse json3, vtt, or srt subtitle files into [{start, end, text}] cues."""
    raw = sub_path.read_text(encoding="utf-8", errors="ignore")
    cues: list[dict[str, Any]] = []

    if sub_path.suffix == ".json3":
        data = json.loads(raw)
        for ev in data.get("events", []):
            segs = ev.get("segs") or []
            text = "".join(str(s.get("utf8", "")) for s in segs).replace("\n", " ").strip()
            if not text or ev.get("tStartMs") is None:
                continue
            start = float(ev["tStartMs"]) / 1000.0
            dur = float(ev.get("dDurationMs") or 2000.0) / 1000.0
            cues.append({"start": start, "end": start + max(0.2, dur), "text": text})
        return cues

    # VTT / SRT parser
    ts_re = re.compile(
        r"(\d{1,2}:?\d{2}:\d{2}[.,]\d{3})\s*-->\s*(\d{1,2}:?\d{2}:\d{2}[.,]\d{3})"
    )
    lines = raw.splitlines()
    i = 0
    while i < len(lines):
        m = ts_re.search(lines[i])
        if m:
            start = _parse_timestamp_sec(m.group(1))
            end = _parse_timestamp_sec(m.group(2))
            i += 1
            text_lines = []
            while i < len(lines) and lines[i].strip():
                cleaned = re.sub(r"<[^>]+>", "", lines[i]).strip()
                if cleaned:
                    text_lines.append(html_lib.unescape(cleaned))
                i += 1
            text = " ".join(text_lines).strip()
            if text:
                cues.append({"start": start, "end": max(start + 0.2, end), "text": text})
        i += 1
    return cues


def _score_cue_text(text: str) -> tuple[float, int]:
    """Return (hype_bonus_score, word_count) for a single transcript cue."""
    lower = text.lower()
    words = re.findall(r"[a-zA-Z0-9']+", lower)
    word_count = len(words)

    score = 0.0
    for tag in REACTION_TAGS:
        if tag in lower:
            score += 6.0
    for phrase in HYPE_PHRASES:
        if phrase in lower:
            score += 5.0 * lower.count(phrase)
    for word in words:
        if word in HYPE_WORDS:
            score += 3.5
    score += min(3.0, float(text.count("!")))
    return score, word_count


def find_transcript_hype_window(
    video_url: str, video_id: str, duration: float
) -> tuple[float, float, float] | None:
    """Download auto-captions and score sliding 24s windows for viral/hype moments."""
    subs_dir = BASE_DIR / f"_subs_{video_id}"
    if subs_dir.exists():
        shutil.rmtree(subs_dir)
    subs_dir.mkdir(parents=True, exist_ok=True)

    try:
        base_cmd = [
            "yt-dlp",
            "--force-ipv4",
            "--socket-timeout",
            "20",
            "--sleep-requests",
            "1",
            "--ignore-no-formats-error",
            "--skip-download",
            "--write-auto-subs",
            "--write-subs",
            "--sub-langs",
            "en,hi",
            "--sub-format",
            "json3/vtt/srt",
            "--no-playlist",
            "--no-warnings",
            "-o",
            str(subs_dir / "%(id)s.%(ext)s"),
        ]
        attempts: list[list[str]] = []
        if COOKIES_FILE.is_file():
            attempts.append([*base_cmd, "--cookies", str(COOKIES_FILE), video_url])
            attempts.append(
                [
                    *base_cmd,
                    "--cookies",
                    str(COOKIES_FILE),
                    "--extractor-args",
                    "youtube:player_client=android,tv,web",
                    video_url,
                ]
            )
        attempts.append(
            [*base_cmd, "--extractor-args", "youtube:player_client=android,tv,web", video_url]
        )

        sub_files: list[Path] = []
        for cmd in attempts:
            subprocess.run(cmd, capture_output=True, text=True, check=False)
            sub_files = sorted(
                p for p in subs_dir.iterdir() if p.suffix in (".json3", ".vtt", ".srt")
            )
            if sub_files:
                break

        if not sub_files:
            print("  Skipping: no auto-captions available for transcript fallback.")
            return None

        cues = _parse_subtitle_cues(sub_files[0])
        if not cues:
            print("  Skipping: downloaded captions contained no usable cues.")
            return None

        # Precompute per-cue hype score & word count, sorted by start time
        scored_cues = []
        for cue in cues:
            hype_pts, wc = _score_cue_text(cue["text"])
            scored_cues.append((cue["start"], cue["end"], hype_pts, wc))
        scored_cues.sort(key=lambda item: item[0])

        max_end = max(duration, max(c[1] for c in scored_cues))
        max_start = max(0.0, max_end - CLIP_DURATION_SEC)
        best_start = 0.0
        best_score = 0.0
        best_words = 0
        cue_cursor = 0
        n_cues = len(scored_cues)

        for sec in range(int(max_start) + 1):
            w_start = float(sec)
            w_end = w_start + CLIP_DURATION_SEC
            while cue_cursor < n_cues and scored_cues[cue_cursor][1] <= w_start:
                cue_cursor += 1

            hype_total = 0.0
            word_total = 0
            idx = cue_cursor
            while idx < n_cues:
                c_start, c_end, hype_pts, wc = scored_cues[idx]
                if c_start >= w_end:
                    break
                if c_end > w_start:
                    hype_total += hype_pts
                    word_total += wc
                idx += 1

            if word_total < 6:
                continue
            density_score = word_total * 0.4 + (4.0 if word_total >= 55 else 0.0)
            total_score = hype_total + density_score
            if total_score > best_score:
                best_score = total_score
                best_start = w_start
                best_words = word_total

        if best_score <= 0 or best_words < 6:
            print("  Skipping: no strong viral speech/hype window found in captions.")
            return None

        end_time = min(max_end, best_start + CLIP_DURATION_SEC)
        best_start = max(0.0, end_time - CLIP_DURATION_SEC)
        return round(best_start, 2), round(end_time, 2), round(best_score, 2)
    finally:
        if subs_dir.exists():
            shutil.rmtree(subs_dir, ignore_errors=True)


def _parse_resolution(res: str | None) -> int:
    if not res:
        return 0
    digits = "".join(ch for ch in res if ch.isdigit())
    return int(digits) if digits else 0


def _download_section_pytubefix(
    video_url: str, start_sec: float, end_sec: float, raw_output: Path
) -> None:
    """Fallback using pytubefix stream URLs + ffmpeg -ss/-t slicing."""
    from pytubefix import YouTube

    clip_len = max(1.0, end_sec - start_sec)
    client_attempts: list[tuple[str, str | None]] = [
        ("WEB", "WEB"),
        ("MWEB", "MWEB"),
        ("ANDROID", "ANDROID"),
        ("default (VISION_OS)", None),
    ]

    last_err = ""
    for label, client_name in client_attempts:
        try:
            print(f"Downloading section via pytubefix ({label})...")
            yt = YouTube(video_url, client_name) if client_name else YouTube(video_url)
            streams = yt.streams

            # Prefer adaptive <=1080p video + audio for best quality
            video_candidates = [
                s
                for s in streams.filter(adaptive=True, only_video=True)
                if _parse_resolution(getattr(s, "resolution", None)) <= 1080
            ]
            video_candidates.sort(
                key=lambda s: (
                    _parse_resolution(getattr(s, "resolution", None)),
                    1 if getattr(s, "subtype", "") == "mp4" else 0,
                ),
                reverse=True,
            )
            audio_candidates = sorted(
                list(streams.filter(adaptive=True, only_audio=True)),
                key=lambda s: int(getattr(s, "abr", "0kbps").replace("kbps", "") or 0)
                if isinstance(getattr(s, "abr", None), str)
                else 0,
                reverse=True,
            )

            if video_candidates and audio_candidates:
                v_url = video_candidates[0].url
                a_url = audio_candidates[0].url
                cmd = [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-nostdin",
                    "-ss",
                    f"{start_sec:.2f}",
                    "-t",
                    f"{clip_len:.2f}",
                    "-i",
                    v_url,
                    "-ss",
                    f"{start_sec:.2f}",
                    "-t",
                    f"{clip_len:.2f}",
                    "-i",
                    a_url,
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "fast",
                    "-crf",
                    "18",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    "-movflags",
                    "+faststart",
                    str(raw_output),
                ]
            else:
                prog = (
                    streams.filter(progressive=True, file_extension="mp4")
                    .order_by("resolution")
                    .desc()
                    .first()
                )
                if not prog:
                    raise RuntimeError("No usable video/audio streams returned by pytubefix.")
                cmd = [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-nostdin",
                    "-ss",
                    f"{start_sec:.2f}",
                    "-t",
                    f"{clip_len:.2f}",
                    "-i",
                    prog.url,
                    "-c:v",
                    "libx264",
                    "-preset",
                    "fast",
                    "-crf",
                    "18",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    "-movflags",
                    "+faststart",
                    str(raw_output),
                ]

            if raw_output.exists():
                raw_output.unlink()
            res = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if res.returncode == 0 and raw_output.is_file() and raw_output.stat().st_size > 10_000:
                return
            last_err = (res.stderr or res.stdout or "ffmpeg produced no output").strip()
        except Exception as exc:
            last_err = str(exc)

    raise RuntimeError(f"pytubefix fallback failed:\n{last_err}")


def download_section(video_url: str, start_sec: float, end_sec: float, raw_output: Path) -> None:
    """Download only the target section via yt-dlp, falling back to pytubefix + ffmpeg."""
    section_spec = f"*{start_sec:.2f}-{end_sec:.2f}"
    base_cmd = [
        "yt-dlp",
        "--force-ipv4",
        "--socket-timeout",
        "20",
        "--sleep-requests",
        "1",
        "--no-playlist",
        "--download-sections",
        section_spec,
        "--force-keyframes-at-cuts",
        "-f",
        "bv*[height<=1080]+ba/b[height<=1080]/best",
        "--merge-output-format",
        "mp4",
        "-o",
        str(raw_output),
    ]

    attempts: list[tuple[str, list[str]]] = []
    if COOKIES_FILE.is_file():
        attempts.append(
            (
                "cookies + mweb,web_safari,tv_embedded",
                [
                    *base_cmd,
                    "--cookies",
                    str(COOKIES_FILE),
                    "--extractor-args",
                    "youtube:player_client=mweb,web_safari,tv_embedded",
                    video_url,
                ],
            )
        )
        attempts.append(("cookies + default client", [*base_cmd, "--cookies", str(COOKIES_FILE), video_url]))
    attempts.append(
        (
            "android,tv,web (no cookies)",
            [*base_cmd, "--extractor-args", "youtube:player_client=android,tv,web", video_url],
        )
    )

    last_err = ""
    for label, cmd in attempts:
        if raw_output.exists():
            raw_output.unlink()
        print(f"Downloading section {section_spec} ({label})...")
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if result.returncode == 0 and raw_output.is_file():
            return
        last_err = (result.stderr or result.stdout or "").strip()

    print(f"yt-dlp failed ({last_err[:240]}). Trying pytubefix fallback...")
    try:
        _download_section_pytubefix(video_url, start_sec, end_sec, raw_output)
    except Exception as exc:
        raise RuntimeError(
            f"Both yt-dlp and pytubefix failed to download section {section_spec}.\n"
            f"yt-dlp error: {last_err}\n"
            f"pytubefix error: {exc}"
        ) from exc


def edit_with_streamclips(raw_input: Path, final_output: Path, creator: str) -> None:
    """Edit raw clip using the bundled /stream-clips pipeline (auto framing, Whisper captions,
    title card, -14 LUFS loudness normalization, and subtle background music)."""
    if final_output.exists():
        final_output.unlink()

    if str(STREAMCLIPS_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(STREAMCLIPS_SCRIPTS))

    from sc import common, frame, listen, music, produce, settings, subs, titlecard

    cfg = settings.load()
    info = common.probe(raw_input)
    if not info["width"]:
        raise RuntimeError("Downloaded clip has no video stream.")

    length = min(float(info["duration"]), CLIP_DURATION_SEC)
    if length < MIN_DURATION_SEC:
        raise RuntimeError(f"Downloaded clip too short ({length:.2f}s < {MIN_DURATION_SEC:.0f}s).")

    work_dir = BASE_DIR / f"_work_{raw_input.stem}"
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    try:
        bundled_font = STREAMCLIPS_ASSETS / "fonts" / "Arial Black.ttf"
        if bundled_font.is_file():
            shutil.copy2(bundled_font, work_dir / "Arial Black.ttf")

        # 1. Word-by-word Whisper captions
        words: list[dict[str, Any]] = []
        has_audio = True
        try:
            (common.MODELS / "whisper").mkdir(parents=True, exist_ok=True)
            samples = common.decode(raw_input, 16000, 0.0, length)
            words, detected_lang = listen.transcribe(cfg["caption_model"], samples, cfg["language"])
            print(f"Transcribed {len(words)} words (language: {detected_lang}) for captions.")
        except common.Problem as exc:
            print(f"Note: Skipping speech captions/audio track ({exc}).")
            has_audio = False

        ass_path = subs.write(words, length, work_dir / "clip.ass", cfg)

        # 2. Auto 9:16 framing (stack / crop / blur) via YuNet/OpenCV
        graph, look, seam = frame.plan(raw_input, 0.0, length, info, cfg, memory={})
        print(f"Selected /stream-clips layout: {look}")

        inputs = ["-ss", "0.000", "-t", f"{length:.3f}", "-i", str(raw_input)]
        chain = f"{graph};[framed]ass={ass_path.name}:fontsdir=.[subbed]"
        out_label = "subbed"

        # 3. Title bar overlay
        bar_title = f"{creator} INSANE Moment! 😱"
        try:
            png, _, th = titlecard.render(bar_title, cfg, work_dir / "title.png")
            y = int(seam - th / 2) if seam else int(cfg["height"] * cfg["title_top"])
            inputs += ["-i", str(png)]
            chain += f";[subbed][1:v]overlay=(W-w)/2:{max(0, y)}[titled]"
            out_label = "titled"
        except (OSError, ValueError) as exc:
            print(f"Note: Title bar skipped ({exc}).")

        # 4. Audio mastering (-14 LUFS) + subtle background music bed
        if has_audio:
            if cfg["loudness"] is not None:
                chain += f";[0:a]loudnorm=I={cfg['loudness']}:TP=-1.5:LRA=11,aresample=48000[voice]"
            else:
                chain += ";[0:a]aresample=48000[voice]"

            music_added = False
            if cfg.get("bg_music", True):
                track, label = music.pick_track("reaction", work_dir, cfg.get("bg_music_file"))
                if track:
                    m_idx = inputs.count("-i")
                    inputs += ["-stream_loop", "-1", "-t", f"{length:.3f}", "-i", str(track)]
                    db = float(cfg.get("bg_music_db", -26))
                    fade_out = max(0.0, length - 0.8)
                    chain += (
                        f";[{m_idx}:a]aresample=48000,lowpass=f=4500,volume={db:.1f}dB,"
                        f"afade=t=in:st=0:d=0.4,afade=t=out:st={fade_out:.2f}:d=0.8[bgm];"
                        f"[voice][bgm]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aud]"
                    )
                    music_added = True
                    print(f"Mixed subtle background music: {label} ({db:.0f} dB).")
            if not music_added:
                chain += ";[voice]acopy[aud]"
            audio_map = ["-map", "[aud]", "-c:a", "aac", "-b:a", f"{cfg['audio_kbps']}k"]
        else:
            audio_map = []

        # 5. Render final 1080x1920 Short
        enc = produce.video_encoder(False)
        enc_args = produce._encode_args(enc, cfg)
        temp_out = work_dir / final_output.name
        cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-nostdin",
            *inputs,
            "-filter_complex",
            chain,
            "-map",
            f"[{out_label}]",
            *audio_map,
            *enc_args,
            "-r",
            f"{min(60.0, info['fps']):.3f}",
            "-movflags",
            "+faststart",
            temp_out.name,
        ]
        print("Rendering edited Short with /stream-clips + ffmpeg...")
        result = subprocess.run(cmd, cwd=str(work_dir), capture_output=True, text=True, check=False)
        if result.returncode != 0 or not temp_out.is_file():
            raise RuntimeError(f"ffmpeg failed:\n{result.stderr.strip()}")
        temp_out.replace(final_output)
    finally:
        if work_dir.exists():
            shutil.rmtree(work_dir, ignore_errors=True)


def get_video_duration(video_path: Path) -> float:
    """Return video duration in seconds via ffprobe."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(video_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe failed:\n{result.stderr.strip()}")
    return float(result.stdout.strip())


def verify_output(output_path: Path) -> None:
    """Verify output MP4 exists, duration is 20-30s, and file size > 500KB."""
    if not output_path.is_file():
        raise FileNotFoundError(f"Verification failed: {output_path.name} does not exist.")

    size_bytes = output_path.stat().st_size
    if size_bytes <= MIN_FILE_SIZE_BYTES:
        raise ValueError(
            f"Verification failed: {output_path.name} is too small "
            f"({size_bytes / 1024:.1f} KB <= 500 KB)."
        )

    duration = get_video_duration(output_path)
    if not (MIN_DURATION_SEC <= duration <= MAX_DURATION_SEC):
        raise ValueError(
            f"Verification failed: duration {duration:.2f}s is outside "
            f"{MIN_DURATION_SEC:.0f}-{MAX_DURATION_SEC:.0f}s."
        )

    print(
        f"Checks passed! File: {output_path.name} | "
        f"Duration: {duration:.2f}s | Size: {size_bytes / (1024 * 1024):.2f} MB"
    )


def get_youtube_client():
    """Load credentials from token.json (refreshing if needed) and return YouTube client."""
    if not TOKEN_FILE.is_file():
        raise FileNotFoundError(
            f"{TOKEN_FILE.name} not found. Run 'python3 auth.py' first to log in."
        )

    creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if not creds.valid:
        if creds.refresh_token:
            print("Access token expired or invalid; refreshing token.json...")
            creds.refresh(Request())
            TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
        else:
            raise RuntimeError(
                f"Credentials in {TOKEN_FILE.name} are invalid and cannot be refreshed. "
                "Run 'python3 auth.py' again."
            )

    return build("youtube", "v3", credentials=creds)


def upload_short(video_path: Path, video_info: dict[str, Any]) -> str:
    """Upload the formatted Short to YouTube with privacyStatus='private'."""
    creator = video_info["creator"]
    creator_tag = creator.replace(" ", "")
    original_title = video_info["title"]
    original_url = video_info["url"]

    title = f"{creator} INSANE Moment! 😱 #Shorts"
    if len(title) > 100:
        title = title[:97] + "..."

    description = (
        f"Wait till the end! 🔥 {creator} had an unbelievable moment!\n\n"
        f"Original video: {original_title}\n"
        f"Watch full video: {original_url}\n\n"
        f"Subscribe to Scroll with Appu07 for daily viral gaming moments!\n\n"
        f"#Shorts #{creator_tag} #Gaming #Viral #ScrollWithAppu07"
    )

    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": ["Shorts", creator, "Gaming", "Viral", "Scroll with Appu07"],
            "categoryId": "20",  # Gaming
        },
        "status": {
            "privacyStatus": "private",
            "selfDeclaredMadeForKids": False,
        },
    }

    youtube = get_youtube_client()
    media = MediaFileUpload(str(video_path), mimetype="video/mp4", chunksize=-1, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    print(f"Uploading '{title}' to YouTube (privacyStatus: private)...")
    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            print(f"  Upload progress: {int(status.progress() * 100)}%")

    uploaded_id = response["id"]
    print(f"Upload complete! Video ID: {uploaded_id}")
    print(f"URL: https://www.youtube.com/shorts/{uploaded_id}")
    return uploaded_id


def main() -> int:
    state = load_processed_state()
    candidates = fetch_unprocessed_videos(state)

    if not candidates:
        print("No new unprocessed non-Short videos found across all channels.")
        return 0

    for target in candidates:
        video_id = target["video_id"]
        print(f"\nChecking candidate video:")
        print(f"  Creator: {target['creator']}")
        print(f"  Title:   {target['title']}")
        print(f"  ID:      {video_id}")
        print(f"  URL:     {target['url']}")

        # Layer 1: Check watch-page HTML first (independent of yt-dlp --dump-json)
        watch_info: dict[str, Any] = {"duration": None, "is_upcoming": False, "heatmap": []}
        try:
            watch_info = fetch_watch_page_info(video_id)
        except Exception as exc:
            print(f"  Note: direct watch-page check failed ({exc}); trying yt-dlp metadata...")

        if watch_info["is_upcoming"]:
            print("  Skipping: upcoming livestream/premiere.")
            continue

        duration = watch_info["duration"]
        if duration is not None and duration < MIN_SOURCE_DURATION_SEC:
            print(
                f"  Skipping: video duration ({duration:.1f}s) is under "
                f"{MIN_SOURCE_DURATION_SEC:.0f}s (long-form required)."
            )
            continue

        heatmap = watch_info["heatmap"]
        window: tuple[float, float, float] | None = None
        window_source = ""

        if heatmap and duration is not None:
            window = find_peak_window({"duration": duration, "heatmap": heatmap})
            if window is None:
                continue
            window_source = f"heatmap peak {window[2]:.3f} >= {MIN_HEATMAP_PEAK:.2f}"
        else:
            # Fetch metadata with --ignore-no-formats-error if duration/heatmap missing
            try:
                metadata = fetch_video_metadata(target["url"], video_id=video_id)
            except Exception as exc:
                if duration is None:
                    print(f"  Skipping: could not fetch metadata ({exc}).")
                    continue
                metadata = {"duration": duration, "heatmap": heatmap}

            duration = float(metadata.get("duration") or duration or 0.0)
            if duration < MIN_SOURCE_DURATION_SEC:
                print(
                    f"  Skipping: video duration ({duration:.1f}s) is under "
                    f"{MIN_SOURCE_DURATION_SEC:.0f}s (long-form required)."
                )
                continue

            heatmap = metadata.get("heatmap") or heatmap
            if heatmap:
                window = find_peak_window({"duration": duration, "heatmap": heatmap})
                if window is None:
                    continue
                window_source = f"heatmap peak {window[2]:.3f} >= {MIN_HEATMAP_PEAK:.2f}"
            else:
                # Layer 2: Viral Transcript / Hype Fallback
                print("  No heatmap yet; running Layer 2 viral transcript/hype detector...")
                window = find_transcript_hype_window(target["url"], video_id, duration)
                if window is None:
                    continue
                window_source = f"transcript hype score {window[2]:.2f}"

        start_sec, end_sec, _ = window
        print(f"  Qualified ({window_source}) | Clip window: {start_sec:.2f}s -> {end_sec:.2f}s\n")

        raw_clip = BASE_DIR / f"raw_{video_id}.mp4"
        final_short = BASE_DIR / f"short_{video_id}.mp4"

        try:
            download_section(target["url"], start_sec, end_sec, raw_clip)
            edit_with_streamclips(raw_clip, final_short, target["creator"])
            verify_output(final_short)
            upload_short(final_short, target)
            if video_id not in state["processed"]:
                state["processed"].append(video_id)
            save_processed_state(state)
            print(f"Saved {video_id} to {PROCESSED_FILE.name}.")
        finally:
            if raw_clip.exists():
                raw_clip.unlink()

        return 0

    print(
        f"\nNo candidate videos had a 'Most replayed' heatmap peak >= "
        f"{MIN_HEATMAP_PEAK:.2f}. Nothing uploaded."
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
