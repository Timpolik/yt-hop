#!/usr/bin/env python3
import json
import os
import re
import readline  # enables arrow keys and normal editing in prompts
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from typing import Any

_ = readline  # mark side-effect import as used

BASE_DIR = os.path.expanduser("~/Μουσική/Yt-Hop")
CHUNK_SIZE = 10 << 20  # 10 MiB, matching yt-dlp's YouTube DASH chunk size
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
                    "-f", "ba[ext=m4a][acodec^=mp4a][protocol=https]/ba[protocol=https]",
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


def parse_content_range(hdr_path: str) -> tuple[int, int, int | None] | None:
    if not os.path.exists(hdr_path):
        return None
    with open(hdr_path, encoding="latin-1") as f:
        text = f.read()
    matches = re.findall(
        r"(?im)^content-range:\s*bytes\s+(\d+)-(\d+)/(\d+|\*)\s*$", text
    )
    if not matches:
        return None
    start_s, end_s, total_s = matches[-1]
    total = None if total_s == "*" else int(total_s)
    return int(start_s), int(end_s), total


def download_chunked(
    url: str, dest: str, headers: dict[str, str], tmpdir: str
) -> bool:
    header_args: list[str] = []
    for k, v in headers.items():
        if k.lower() not in {"range", "accept-encoding"}:
            header_args += ["-H", f"{k}: {v}"]

    chunk_path = os.path.join(tmpdir, "chunk")
    hdr_path = os.path.join(tmpdir, "headers")
    if os.path.exists(dest):
        os.remove(dest)

    start = 0
    with open(dest, "wb") as out_f:
        while True:
            if os.path.exists(hdr_path):
                os.remove(hdr_path)
            end = start + CHUNK_SIZE - 1
            res = subprocess.run(
                [
                    "curl", "-4", "-fL",
                    "--connect-timeout", "2",
                    "-r", f"{start}-{end}",
                    *header_args,
                    "-D", hdr_path,
                    "-o", chunk_path,
                    url,
                ],
                check=False,
            )
            if res.returncode != 0:
                break

            chunk_len = os.path.getsize(chunk_path)
            if chunk_len == 0:
                if start > 0:
                    return True
                break

            with open(chunk_path, "rb") as chunk_f:
                shutil.copyfileobj(chunk_f, out_f)

            content_range = parse_content_range(hdr_path)
            if content_range is None:
                # Server ignored Range and returned the full body (HTTP 200)
                if start == 0:
                    return True
                break

            cr_start, cr_end, total = content_range
            if cr_start != start:
                break
            if total is not None:
                if cr_end + 1 >= total:
                    return True
                start = cr_end + 1
            else:
                if chunk_len < CHUNK_SIZE:
                    return True
                start += chunk_len

    if os.path.exists(dest):
        os.remove(dest)
    return False


def is_aac_stream(info: dict[str, Any]) -> bool:
    acodec = (info.get("acodec") or "").lower()
    return acodec.startswith("mp4a") or acodec == "aac"


def build_ffmpeg_cmd(
    src: str,
    dest: str,
    *,
    copy_stream: bool,
    title: str = "",
    artist: str = "",
    album: str = "",
) -> list[str]:
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
        "-i", src, "-vn",
    ]
    if copy_stream:
        cmd += ["-c:a", "copy"]
    else:
        cmd += ["-c:a", "aac", "-b:a", "128k"]
    cmd += ["-movflags", "+faststart"]
    if title:
        cmd += ["-metadata", f"title={title}"]
    if artist:
        cmd += ["-metadata", f"artist={artist}"]
    if album:
        cmd += ["-metadata", f"album={album}"]
    cmd.append(dest)
    return cmd


def download_track(
    video_url: str, sticky_artist: str = "", sticky_album: str = ""
) -> tuple[str, str]:
    print(f"\nFetching info for: {video_url}")
    info = fetch_track_info(video_url)
    if not info:
        print(f"Skipping unavailable track: {video_url}", file=sys.stderr)
        return sticky_artist, sticky_album

    headers: dict[str, str] = info.get("http_headers") or {}
    copy_stream = is_aac_stream(info)
    acodec = info.get("acodec") or "unknown"
    abr = info.get("abr")
    abr_str = f" (~{round(abr)} kbps)" if abr else ""
    mode = "copying stream" if copy_stream else "transcoding to AAC 128k"
    print(f"Audio: {acodec}{abr_str} ({mode})")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_audio = os.path.join(tmpdir, "audio")
        for url in build_candidates(info["url"]):
            host = urllib.parse.urlsplit(url).hostname
            print(f"Trying {host}...")
            if download_chunked(url, tmp_audio, headers, tmpdir):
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
        out_m4a = os.path.join(target_dir, f"{file_title}.m4a")

        cmd = build_ffmpeg_cmd(
            tmp_audio,
            out_m4a,
            copy_stream=copy_stream,
            title=title,
            artist=artist,
            album=album,
        )

        subprocess.run(cmd, check=True)
        print(f"Saved: {out_m4a}")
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
