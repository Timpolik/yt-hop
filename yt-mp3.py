#!/usr/bin/env python3
import json
import os
import re
import readline  # enables arrow keys and normal editing in prompts
import subprocess
import sys
import tempfile
import urllib.parse
from typing import Any

_ = readline  # mark side-effect import as used

BASE_DIR = os.path.expanduser("~/Μουσική/clipgrab")
YT_DLP_CMD = [
    "yt-dlp",
    "--js-runtimes", "node",
    "--remote-components", "ejs:github",
]


def sanitize(name: str, fallback: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]', "_", name).strip().strip(".")
    return cleaned or fallback


def prompt_field(label: str, default: str) -> str:
    hint = f" [{default}]" if default else ""
    val = input(f"{label}{hint}: ").strip()
    if val == "-":
        return ""
    return val if val else default


def build_candidates(primary_url: str) -> list[str]:
    u = urllib.parse.urlsplit(primary_url)
    qs = urllib.parse.parse_qs(u.query)
    mn = qs.get("mn", [""])[0].split(",")
    fvip = qs.get("fvip", [""])[0]

    candidates = [primary_url]
    hostname = u.hostname
    if not hostname:
        return candidates

    cur = next((h for h in mn if h and h in hostname), None)
    alt = next((h for h in mn if h and h not in hostname), None)
    if cur and alt:
        alt_query = f"{u.query}&fallback_count=1"
        if fvip:
            alt_host = re.sub(
                r"^rr\d+---", f"rr{fvip}---", hostname.replace(cur, alt, 1)
            )
            candidates.append(
                urllib.parse.urlunsplit(
                    (u.scheme, alt_host, u.path, alt_query, u.fragment)
                )
            )
        same_rr = urllib.parse.urlunsplit(
            (u.scheme, hostname.replace(cur, alt, 1), u.path, alt_query, u.fragment)
        )
        if same_rr not in candidates:
            candidates.append(same_rr)
    return candidates


def fetch_track_info(video_url: str) -> dict[str, Any] | None:
    attempts = [
        [*YT_DLP_CMD, "--extractor-args", "youtube:player_client=visionos"],
        YT_DLP_CMD,
    ]
    for idx, base_cmd in enumerate(attempts):
        try:
            raw = subprocess.check_output(
                [
                    *base_cmd,
                    "-f", "ba[protocol=https]",
                    "-j",
                    "--no-playlist",
                    video_url,
                ],
                text=True,
            )
            info = json.loads(raw)
            if info.get("url"):
                return info
        except subprocess.CalledProcessError:
            if idx == 0:
                print(
                    "visionos client failed, retrying with default clients...",
                    file=sys.stderr,
                )
    return None


def download_track(
    video_url: str, sticky_artist: str = "", sticky_album: str = ""
) -> tuple[str, str]:
    print(f"\nFetching info for: {video_url}")
    info = fetch_track_info(video_url)
    if not info:
        print(f"Skipping unavailable track: {video_url}", file=sys.stderr)
        return sticky_artist, sticky_album

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_audio = os.path.join(tmpdir, "audio")
        for url in build_candidates(info["url"]):
            host = urllib.parse.urlsplit(url).hostname
            print(f"Trying {host}...")
            res = subprocess.run(
                ["curl", "-4", "-fL", "--connect-timeout", "2", "-o", tmp_audio, url],
                check=False,
            )
            if res.returncode == 0:
                break
        else:
            print(f"ERROR: All hosts failed for {video_url}", file=sys.stderr)
            return sticky_artist, sticky_album

        default_title = info.get("track") or info.get("title") or "Unknown"
        artists = info.get("artists")
        uploader = re.sub(r" - Topic$", "", info.get("uploader") or "")
        detected_artist = (
            ", ".join(artists) if artists else (info.get("artist") or uploader)
        )
        detected_album = info.get("album") or info.get("playlist_title") or ""

        print('\nEnter metadata (Enter keeps [default], "-" clears field):')
        title = prompt_field("Song title", default_title)
        artist = prompt_field("Artist", sticky_artist or detected_artist)
        album = prompt_field("Album", sticky_album or detected_album)

        folder_artist = sanitize(artist, "Unknown Artist")
        file_title = sanitize(title, "Unknown Title")
        target_dir = os.path.join(BASE_DIR, folder_artist)
        os.makedirs(target_dir, exist_ok=True)
        out_mp3 = os.path.join(target_dir, f"{file_title}.mp3")

        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
            "-i", tmp_audio, "-vn",
            "-c:a", "libmp3lame", "-q:a", "2", "-id3v2_version", "3",
        ]
        if title:
            cmd += ["-metadata", f"title={title}"]
        if artist:
            cmd += ["-metadata", f"artist={artist}"]
        if album:
            cmd += ["-metadata", f"album={album}"]
        cmd.append(out_mp3)

        subprocess.run(cmd, check=True)
        print(f"Saved: {out_mp3}")
        return artist, album


def main() -> None:
    if len(sys.argv) < 2:
        print(f"Usage: {os.path.basename(sys.argv[0])} <youtube-video-or-playlist-url>")
        sys.exit(1)

    input_url = sys.argv[1]
    if "/playlist" in input_url:
        ids = subprocess.check_output(
            [
                *YT_DLP_CMD,
                "--flat-playlist",
                "--print", "id",
                input_url,
            ],
            text=True,
        ).splitlines()
        host = (
            "music.youtube.com"
            if "music.youtube.com" in input_url
            else "www.youtube.com"
        )
        urls = [f"https://{host}/watch?v={vid.strip()}" for vid in ids if vid.strip()]
        print(f"Found {len(urls)} tracks in playlist.")
    else:
        urls = [input_url]

    sticky_artist = ""
    sticky_album = ""
    for idx, url in enumerate(urls, 1):
        if len(urls) > 1:
            print(f"\n--- Track {idx}/{len(urls)} ---")
        sticky_artist, sticky_album = download_track(url, sticky_artist, sticky_album)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nCancelled.")
        sys.exit(130)
