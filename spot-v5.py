#!/usr/bin/env python3
"""
Spotify Playlist MP3 Downloader (No Premium Required)
======================================================
Downloads every track from any Spotify playlist as tagged MP3 files
with embedded album art — no Spotify Premium needed.

How it works:
  1. Scrapes the public Spotify embed page for playlist metadata & tracks
  2. Uses the anonymous access token from the embed for pagination via spclient
  3. Fetches each track's page for album art, album name, track #, year (OG tags)
  4. Searches YouTube via yt-dlp and downloads best audio
  5. Converts to MP3 with ffmpeg, embedding all ID3 tags + album art via mutagen

Requirements:
  pip install yt-dlp mutagen requests
  ffmpeg must be installed and on PATH

Usage:
  python spotify_downloader.py "https://open.spotify.com/playlist/6xQagxiLFGCHhaNWczIWYs"
  python spotify_downloader.py "37i9dQZF1DXcBWIGoYBM5M" -o ~/Music

Features:
  • No Spotify Premium or API keys needed
  • Never skips — every track is attempted with configurable retries
  • Embedded metadata: title, artist, album, track number, disc, year
  • Embedded album art as ID3 attached picture (front cover)
  • Resume-friendly — skips already-downloaded tracks
"""

import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import requests

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("spotify_dl")


# ═══════════════════════════════════════════════════════════════════════════════
#  CONFIGURATION
# ═══════════════════════════════════════════════════════════════════════════════

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

SPCLIENT_BASE = "https://spclient.wg.spotify.com"
EMBED_BASE = "https://open.spotify.com/embed"
TRACK_BASE = "https://open.spotify.com/track"

MAX_RETRIES = 3
INTER_TRACK_DELAY = 2.0
REQUEST_TIMEOUT = 20


# ═══════════════════════════════════════════════════════════════════════════════
#  UTILITY FUNCTIONS
# ═══════════════════════════════════════════════════════════════════════════════

def sanitize_filename(name: str) -> str:
    """Strip characters unsafe for filenames, collapse whitespace."""
    name = re.sub(r'[\\/*?:"<>|]', "", name)
    return re.sub(r"\s+", " ", name).strip()


def parse_playlist_id(input_str: str) -> str:
    """Extract a Spotify playlist ID from a URL or raw ID string."""
    input_str = input_str.strip()
    if re.match(r"^[a-zA-Z0-9]{22}$", input_str):
        return input_str
    parsed = urlparse(input_str)
    if parsed.netloc and "spotify" in parsed.netloc:
        m = re.search(r"/playlist/([a-zA-Z0-9]+)", parsed.path)
        if m:
            return m.group(1)
    raise ValueError(f"Cannot extract playlist ID from: {input_str!r}")


def fetch_page(url: str, timeout: int = REQUEST_TIMEOUT) -> requests.Response:
    """GET a page with retries and consistent headers."""
    headers = {"User-Agent": USER_AGENT}
    for attempt in range(3):
        try:
            resp = requests.get(url, headers=headers, timeout=timeout)
            resp.raise_for_status()
            return resp
        except requests.RequestException as exc:
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
            else:
                raise exc


# ═══════════════════════════════════════════════════════════════════════════════
#  SPOTIFY DATA EXTRACTION — Embed page & spclient
# ═══════════════════════════════════════════════════════════════════════════════

def get_embed_data(playlist_id: str) -> dict:
    """
    Fetch the Spotify embed page and extract:
      - accessToken (anonymous, for spclient API)
      - playlist metadata (name, cover art)
      - trackList (first 50-100 tracks with title, artist, uri, duration)
    """
    url = f"{EMBED_BASE}/playlist/{playlist_id}"
    log.info("Fetching embed page…")
    resp = fetch_page(url)
    html = resp.text

    # Extract access token
    m = re.search(r'"accessToken"\s*:\s*"([^"]+)"', html)
    token = m.group(1) if m else None
    if not token:
        raise RuntimeError("Could not extract anonymous access token from embed page.")

    # Extract __NEXT_DATA__
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.+?)</script>', html)
    if not m:
        raise RuntimeError("Could not find __NEXT_DATA__ in embed page.")
    ndata = json.loads(m.group(1))
    entity = ndata["props"]["pageProps"]["state"]["data"]["entity"]

    # Extract track list
    track_list = entity.get("trackList", [])
    tracks = []
    for t in track_list:
        uri = t.get("uri", "")
        track_id = uri.replace("spotify:track:", "") if uri.startswith("spotify:track:") else ""
        tracks.append({
            "id": track_id,
            "uri": uri,
            "title": t.get("title", "Unknown"),
            "artist": t.get("subtitle", "Unknown"),
            "duration_ms": t.get("duration", 0),
            "is_explicit": t.get("isExplicit", False),
        })

    result = {
        "playlist_name": entity.get("name", playlist_id),
        "playlist_uri": entity.get("uri", ""),
        "cover_art_url": _extract_cover_art(entity),
        "tracks": tracks,
        "token": token,
    }
    log.info("Embed page → %d tracks, token acquired.", len(tracks))
    return result


def _extract_cover_art(entity: dict) -> str | None:
    """Get the highest-quality cover art URL from the entity."""
    sources = entity.get("coverArt", {}).get("sources", [])
    if not sources:
        return None
    best = max(sources, key=lambda s: (s.get("width", 0), s.get("height", 0)))
    return best.get("url")


def fetch_spclient_all(playlist_id: str, token: str) -> tuple[list[dict], int]:
    """
    Fetch ALL track URIs from Spotify's internal spclient API.
    The spclient endpoint returns everything at once (up to its internal cap).
    Returns (tracks, total_count).
    """
    url = f"{SPCLIENT_BASE}/playlist/v2/playlist/{playlist_id}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    resp = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()

    total = data.get("length", 0)
    items = data.get("contents", {}).get("items", [])
    truncated = data.get("contents", {}).get("truncated", False)

    tracks = []
    for item in items:
        uri = item.get("uri", "")
        track_id = uri.replace("spotify:track:", "") if uri.startswith("spotify:track:") else ""
        if track_id:
            tracks.append({"uri": uri, "id": track_id})

    if truncated:
        log.warning("spclient response was truncated (%d of %d returned). "
                     "Large playlists may be incomplete.", len(tracks), total)

    return tracks, total


def get_all_track_ids(playlist_id: str, embed_tracks: list[dict], token: str) -> list[dict]:
    """
    Build the complete track list:
      1. Start with embed tracks (already have title, artist, duration)
      2. Fetch ALL URIs from spclient
      3. Match by URI to avoid duplicates; spclient-only tracks get metadata later
    """
    embed_by_uri = {t["uri"]: t for t in embed_tracks if t.get("uri")}

    try:
        sp_tracks, total = fetch_spclient_all(playlist_id, token)
        log.info("spclient reports %d total tracks; got %d URIs.", total, len(sp_tracks))
    except Exception as exc:
        log.warning("spclient unavailable: %s — using embed data only.", exc)
        log.info("Working with %d tracks from embed.", len(embed_tracks))
        return list(embed_tracks)

    merged = []
    seen_uris = set()
    for sp in sp_tracks:
        uri = sp["uri"]
        if uri in seen_uris:
            continue
        seen_uris.add(uri)
        if uri in embed_by_uri:
            merged.append(embed_by_uri[uri])
        else:
            merged.append(sp)

    for uri, t in embed_by_uri.items():
        if uri not in seen_uris:
            merged.append(t)

    log.info("Final track list: %d unique tracks.", len(merged))
    return merged


# ═══════════════════════════════════════════════════════════════════════════════
#  TRACK METADATA — Open Graph tags from open.spotify.com/track/{id}
# ═══════════════════════════════════════════════════════════════════════════════

def fetch_track_metadata(track_id: str) -> dict | None:
    """
    Fetch the open.spotify.com/track/{id} page and extract:
      title, artist, album name, album art URL, track number, year, duration.
    Uses OG/music: meta tags (server-rendered — simple UA required).
    """
    url = f"{TRACK_BASE}/{track_id}"
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        resp.raise_for_status()
    except Exception as exc:
        log.debug("Track page fetch failed for %s: %s", track_id, exc)
        return None

    html = resp.text
    meta = {}

    if m := re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', html):
        meta["title"] = m.group(1).replace("&#x27;", "'").replace("&amp;", "&")

    if m := re.search(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', html):
        meta["art_url"] = m.group(1)

    if m := re.search(r'<meta[^>]+name="music:release_date"[^>]+content="([^"]+)"', html):
        meta["release_date"] = m.group(1)

    if m := re.search(r'<meta[^>]+name="music:duration"[^>]+content="(\d+)"', html):
        meta["duration_s"] = int(m.group(1))

    if m := re.search(r'<meta[^>]+name="music:album:track"[^>]+content="(\d+)"', html):
        meta["track_number"] = int(m.group(1))

    if m := re.search(r'<meta[^>]+name="music:album"[^>]+content="([^"]+)"', html):
        album_url = m.group(1)
        if album_m := re.search(r"/album/([a-zA-Z0-9]+)", album_url):
            meta["album_id"] = album_m.group(1)

    if m := re.search(r'<meta[^>]+property="og:description"[^>]+content="([^"]+)"', html):
        desc = m.group(1).replace("&#x27;", "'").replace("&amp;", "&")
        meta["og_description"] = desc
        parts = [p.strip() for p in desc.split("·")]
        if len(parts) >= 2 and "artist" not in meta:
            meta["artist"] = parts[0]
        if len(parts) >= 3 and "album" not in meta:
            meta["album"] = parts[1]

    if m := re.search(r'<meta[^>]+property="og:url"[^>]+content="([^"]+)"', html):
        meta["url"] = m.group(1)

    if m := re.search(r'<meta[^>]+name="music:musician_description"[^>]+content="([^"]+)"', html):
        meta["artist"] = m.group(1).replace("&#x27;", "'").replace("&amp;", "&")

    if "album" not in meta:
        if m := re.search(r'"album"\s*:\s*\{[^}]*"name"\s*:\s*"([^"]+)"', html):
            meta["album"] = m.group(1)

    return meta


# ═══════════════════════════════════════════════════════════════════════════════
#  YOUTUBE SEARCH & DOWNLOAD  (yt-dlp)
# ═══════════════════════════════════════════════════════════════════════════════

def find_ytdlp() -> str | None:
    """Locate yt-dlp binary; fall back to Python module."""
    for candidate in ("yt-dlp",):
        try:
            subprocess.run([candidate, "--version"], capture_output=True, timeout=5)
            return candidate
        except Exception:
            pass
    return None


def find_ffmpeg() -> str:
    """Locate ffmpeg; raise if missing."""
    for candidate in ("ffmpeg", "/usr/local/bin/ffmpeg",
                      os.path.expanduser("~/bin/ffmpeg")):
        try:
            subprocess.run([candidate, "-version"], capture_output=True, timeout=5)
            return candidate
        except Exception:
            pass
    raise RuntimeError("ffmpeg not found. Install it or place ffmpeg in ~/bin/")


def download_track(
    track: dict,
    output_dir: Path,
    ffmpeg_bin: str,
    ytdlp_bin: str | None,
    retry_count: int = MAX_RETRIES,
) -> Path | None:
    """
    Search YouTube for the track, download best audio, convert to MP3
    with embedded metadata and album art.
    """
    title = track.get("title", "Unknown")
    artist = track.get("artist", "Unknown")
    track_id = track.get("id", "")

    safe_name = sanitize_filename(f"{artist} - {title}")
    final_mp3 = output_dir / f"{safe_name}.mp3"

    # Skip if already downloaded
    if final_mp3.exists() and final_mp3.stat().st_size > 50_000:
        log.info("  ✓ Already exists: %s", final_mp3.name)
        return final_mp3

    # ── Fetch rich metadata from track page if missing ──
    album = track.get("album", "")
    art_url = track.get("art_url", "")
    track_num = track.get("track_number", 0)
    year = ""

    if track_id and (not album or not art_url or not track_num):
        log.debug("  Fetching track page metadata for %s…", track_id)
        meta = fetch_track_metadata(track_id)
        if meta:
            album = album or meta.get("album", "")
            art_url = art_url or meta.get("art_url", "")
            track_num = track_num or meta.get("track_number", 0)
            year = meta.get("release_date", "")[:4]
            if not title or title == "Unknown":
                title = meta.get("title", title)
            if not artist or artist == "Unknown":
                artist = meta.get("artist", artist)
        time.sleep(0.4)

    # ── Download album art ──
    art_path = None
    if art_url:
        art_path = output_dir / f".art_{track_id}.jpg"
        try:
            r = requests.get(art_url, headers={"User-Agent": USER_AGENT}, timeout=15)
            if r.status_code == 200 and len(r.content) > 1000:
                art_path.write_bytes(r.content)
            else:
                art_path = None
        except Exception:
            art_path = None

    # ── Build search query ──
    query = f"{artist} - {title} official audio"

    # ── Build yt-dlp command ──
    tmp_template = str(output_dir / f".tmp_{track_id}.%(ext)s")

    if ytdlp_bin:
        ytdlp_cmd = [ytdlp_bin]
    else:
        ytdlp_cmd = [sys.executable, "-m", "yt_dlp"]

    cmd_dl = ytdlp_cmd + [
        f"ytsearch1:{query}",
        "--no-playlist",
        "--no-simulate",
        "--quiet",
        "--no-warnings",
        "--no-check-certificates",
        "--format", "bestaudio/best",
        "--output", tmp_template,
        "--retries", str(retry_count),
        "--fragment-retries", str(retry_count),
        "--sleep-requests", "0.5",
        "--sleep-interval", "1",
        "--max-sleep-interval", "3",
        "--socket-timeout", "30",
        "--user-agent", USER_AGENT,
    ]

    for attempt in range(1, retry_count + 1):
        try:
            log.info("  [attempt %d/%d] Searching: %s", attempt, retry_count, query)
            proc = subprocess.run(
                cmd_dl,
                capture_output=True,
                text=True,
                timeout=300,
                cwd=str(output_dir),
            )
            if proc.returncode != 0:
                stderr_tail = proc.stderr.strip()[-300:] if proc.stderr else "(no stderr)"
                log.debug("  yt-dlp exit %d: %s", proc.returncode, stderr_tail)

            # Find what yt-dlp downloaded
            downloaded = None
            for f in sorted(output_dir.iterdir(), key=os.path.getmtime, reverse=True):
                if f.name.startswith(f".tmp_{track_id}") or f.name.startswith(".tmp_"):
                    downloaded = f
                    break

            if not downloaded:
                for f in sorted(output_dir.iterdir(), key=os.path.getmtime, reverse=True):
                    if f.suffix.lower() in (".webm", ".m4a", ".opus", ".ogg", ".mp3", ".mkv"):
                        if f != final_mp3:
                            downloaded = f
                            break

            if downloaded:
                _download_and_convert(
                    downloaded, final_mp3, ffmpeg_bin,
                    title, artist, album, track_num, year,
                )
                _ensure_metadata_mutagen(
                    final_mp3, title, artist, album,
                    track_num, year, art_path,
                )
                file_size_mb = final_mp3.stat().st_size / (1024 * 1024)
                log.info("  ✓ Downloaded: %s (%.1f MB)", final_mp3.name, file_size_mb)
                if downloaded.exists() and downloaded != final_mp3:
                    try:
                        downloaded.unlink()
                    except Exception:
                        pass
                return final_mp3

            log.warning("  ✗ No audio output for: %s", query)

        except subprocess.TimeoutExpired:
            log.warning("  ⏱ Timed out (attempt %d/%d)", attempt, retry_count)
        except Exception as exc:
            log.warning("  ✗ Error (attempt %d/%d): %s", attempt, retry_count, exc)

        if attempt < retry_count:
            time.sleep(3 * attempt)

    # ── Cleanup temp art ──
    if art_path and art_path.exists():
        try:
            art_path.unlink()
        except Exception:
            pass

    return None


def _download_and_convert(
    src: Path, dest: Path, ffmpeg_bin: str,
    title: str, artist: str, album: str,
    track_num: int, year: str,
) -> None:
    """Convert downloaded audio to MP3 with metadata via ffmpeg."""
    cmd = [
        ffmpeg_bin, "-y",
        "-i", str(src),
        "-map_metadata", "-1",
        "-metadata", f"title={title}",
        "-metadata", f"artist={artist}",
    ]
    if album:
        cmd += ["-metadata", f"album={album}"]
    if track_num:
        cmd += ["-metadata", f"track={track_num}"]
    if year:
        cmd += ["-metadata", f"date={year}"]

    cmd += [
        "-id3v2_version", "3",
        "-codec:a", "libmp3lame",
        "-q:a", "0",
        str(dest),
    ]

    result = subprocess.run(cmd, capture_output=True, timeout=180)
    if result.returncode != 0:
        log.debug("ffmpeg stderr: %s", result.stderr.decode(errors="replace")[-400:])
        raise RuntimeError(f"ffmpeg failed with code {result.returncode}")


def _ensure_metadata_mutagen(
    mp3_path: Path, title: str, artist: str, album: str,
    track_num: int, year: str, art_path: Path | None,
) -> None:
    """Use mutagen to ensure metadata + correct album art type (front cover)."""
    try:
        from mutagen.id3 import ID3, APIC, TIT2, TPE1, TALB, TRCK, TDRC
        from mutagen.mp3 import MP3

        audio = MP3(str(mp3_path), ID3=ID3)
        if audio.tags is None:
            audio.add_tags()
        tags = audio.tags

        if "TIT2" not in tags:
            tags.add(TIT2(encoding=3, text=title))
        if "TPE1" not in tags:
            tags.add(TPE1(encoding=3, text=artist))
        if album and "TALB" not in tags:
            tags.add(TALB(encoding=3, text=album))
        if track_num and "TRCK" not in tags:
            tags.add(TRCK(encoding=3, text=str(track_num)))
        if year and "TDRC" not in tags:
            tags.add(TDRC(encoding=3, text=year))

        if art_path and art_path.exists():
            for key in [k for k in tags.keys() if k.startswith("APIC")]:
                del tags[key]
            tags.add(APIC(
                encoding=3, mime="image/jpeg", type=3,
                desc="Cover", data=art_path.read_bytes(),
            ))

        audio.save(v2_version=3)
    except Exception as exc:
        log.debug("mutagen post-processing error (non-fatal): %s", exc)


# ═══════════════════════════════════════════════════════════════════════════════
#  MAIN PIPELINE
# ═══════════════════════════════════════════════════════════════════════════════

def download_playlist(
    playlist_url: str,
    output_dir: Path,
    ffmpeg_bin: str = "ffmpeg",
    ytdlp_bin: str | None = None,
) -> dict:
    """
    Download every track from a Spotify playlist as tagged MP3s.
    Returns summary dict: {total, downloaded, failed, skipped}
    """
    playlist_id = parse_playlist_id(playlist_url)

    # Step 1: Fetch embed data (tracks + token)
    embed = get_embed_data(playlist_id)
    playlist_name = sanitize_filename(embed["playlist_name"])
    token = embed["token"]

    # Step 2: Paginate to get ALL tracks
    all_tracks = get_all_track_ids(playlist_id, embed["tracks"], token)
    total = len(all_tracks)

    log.info("─" * 55)
    log.info('Playlist: "%s" — %d tracks total', playlist_name, total)
    log.info("─" * 55)

    # Step 3: Prepare output directory
    dl_dir = output_dir / playlist_name
    dl_dir.mkdir(parents=True, exist_ok=True)

    # Step 4: Enrich spclient-only tracks with metadata from track pages
    for i, track in enumerate(all_tracks):
        if track.get("title") and track.get("artist"):
            continue
        track_id = track.get("id", "")
        if not track_id:
            continue
        log.info("  Enriching metadata for track %d/%d: %s", i + 1, total, track_id)
        meta = fetch_track_metadata(track_id)
        if meta:
            track["title"] = meta.get("title", track.get("title", "Unknown"))
            track["artist"] = meta.get("artist", track.get("artist", "Unknown"))
            track["album"] = meta.get("album", "")
            track["art_url"] = meta.get("art_url", "")
            track["track_number"] = meta.get("track_number", 0)
            track["release_date"] = meta.get("release_date", "")
            track["duration_s"] = meta.get("duration_s", 0)
        time.sleep(0.3)

    # Step 5: Download each track
    success = 0
    failed = 0
    skipped = 0

    for i, track in enumerate(all_tracks, 1):
        tname = track.get("title", "Unknown")
        tartist = track.get("artist", "Unknown")
        log.info("[%3d/%3d] %s — %s", i, total, tartist, tname)

        result = download_track(track, dl_dir, ffmpeg_bin, ytdlp_bin)

        if result:
            success += 1
        else:
            safe = sanitize_filename(f"{tartist} - {tname}")
            if (dl_dir / f"{safe}.mp3").exists():
                skipped += 1
            else:
                failed += 1
                log.warning("  ✗ FAILED after all retries: %s — %s", tartist, tname)

        # Clean up temp files
        for tmpf in dl_dir.glob(".tmp_*"):
            try:
                tmpf.unlink()
            except Exception:
                pass
        for tmpf in dl_dir.glob(".art_*"):
            try:
                tmpf.unlink()
            except Exception:
                pass

        time.sleep(INTER_TRACK_DELAY)

    # Summary
    summary = {"total": total, "downloaded": success, "failed": failed, "skipped": skipped}
    log.info("═" * 55)
    log.info(
        "DONE  |  ✓ %d downloaded  |  ✗ %d failed  |  ⏭ %d skipped  |  of %d total",
        success, failed, skipped, total,
    )
    log.info("Files saved to: %s", dl_dir)
    return summary


# ═══════════════════════════════════════════════════════════════════════════════
#  CLI
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(
        description="Download every track from a Spotify playlist as MP3 "
                    "(no Premium required) with embedded metadata & album art.",
    )
    parser.add_argument(
        "playlist",
        help="Spotify playlist URL or ID",
    )
    parser.add_argument(
        "-o", "--output-dir",
        default=os.path.expanduser("~/Downloads/Spotify"),
        help="Output directory (default: ~/Downloads/Spotify)",
    )
    parser.add_argument(
        "--yt-dlp-bin",
        default=None,
        help="Path to yt-dlp binary (auto-detected if omitted)",
    )
    parser.add_argument(
        "--ffmpeg-bin",
        default=None,
        help="Path to ffmpeg binary (auto-detected if omitted)",
    )

    args = parser.parse_args()

    ffmpeg_bin = args.ffmpeg_bin or find_ffmpeg()
    ytdlp_bin = args.yt_dlp_bin or find_ytdlp()

    log.info("ffmpeg : %s", ffmpeg_bin)
    log.info("yt-dlp : %s", ytdlp_bin or "python -m yt_dlp")

    download_playlist(
        playlist_url=args.playlist,
        output_dir=Path(args.output_dir),
        ffmpeg_bin=ffmpeg_bin,
        ytdlp_bin=ytdlp_bin,
    )


if __name__ == "__main__":
    import argparse
    main()