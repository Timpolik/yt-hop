import contextlib
import json
import os
import re
import readline  # enables arrow keys and normal editing in prompts
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from yt_hop.audio import (
    OPUS_MAX_KBPS_PER_CHANNEL,
    EncodingDecision,
    build_ffmpeg_cmd,
    decide_encoding,
    exceeds_target_bitrate,
    extract_audio_channels,
    extract_source_bitrate_kbps,
    format_audio_status,
    probe_audio_bitrate,
    probe_audio_channels,
    run_ffmpeg_atomic,
    stream_matches_format,
)
from yt_hop.config import (
    DEFAULT_CHUNK_SIZE_MIB,
    DEFAULT_CONNECT_TIMEOUT,
    DEFAULT_OUTPUT_FORMAT,
    Config,
    parse_bitrate_kbps,
)
from yt_hop.deps import has_active_cli_flag, iter_cli_flag_values

_ = readline  # mark side-effect import as used

_FORMAT_SELECTORS: dict[str, str] = {
    "m4a": "ba[ext=m4a][acodec^=mp4a][protocol=https]/ba[protocol=https]",
    "opus": "ba[acodec=opus][protocol=https]/ba[protocol=https]",
    "mp3": "ba[protocol=https]",
}
_INVALID_FILENAME_RE = re.compile(r'[\\/:*?"<>|]')
_TRIMMED_FILENAME_RE = re.compile(r"\A[\s.]*+(.*[^\s.])", re.DOTALL)


@dataclass(frozen=True)
class TrackMetadata:
    title: str
    artist: str
    album: str


@dataclass(frozen=True)
class TrackResult:
    artist: str
    album: str
    succeeded: bool


def sanitize(name: str, fallback: str) -> str:
    cleaned = _INVALID_FILENAME_RE.sub("_", name)
    match = _TRIMMED_FILENAME_RE.match(cleaned)
    return match.group(1) if match else fallback


def prompt_field(label: str, default: str) -> str:
    hint = f" [{default}]" if default else ""
    val = input(f"{label}{hint}: ").strip()
    return "" if val == "-" else (val or default)


def extract_default_metadata(
    info: dict[str, Any],
    sticky_artist: str = "",
    sticky_album: str = "",
) -> TrackMetadata:
    default_title = info.get("track") or info.get("title") or "Unknown"
    artists = info.get("artists")
    uploader = re.sub(r" - Topic$", "", info.get("uploader") or "")
    detected_artist = (
        ", ".join(artists) if artists else (info.get("artist") or uploader)
    )
    detected_album = info.get("album") or info.get("playlist_title") or ""
    return TrackMetadata(
        title=default_title,
        artist=sticky_artist or detected_artist,
        album=sticky_album or detected_album,
    )


def prompt_track_metadata(defaults: TrackMetadata) -> TrackMetadata:
    print('\nEnter metadata (Enter keeps [default], "-" clears field):')
    return TrackMetadata(
        title=prompt_field("Song title", defaults.title),
        artist=prompt_field("Artist", defaults.artist),
        album=prompt_field("Album", defaults.album),
    )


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


def _has_youtube_extractor_args(yt_dlp_cmd: Sequence[str]) -> bool:
    return any(
        ":" in val and val.split(":", 1)[0].strip().lower() == "youtube"
        for val in iter_cli_flag_values(yt_dlp_cmd, "--extractor-args")
    )


def _has_cookie_override(yt_dlp_cmd: Sequence[str]) -> bool:
    return has_active_cli_flag(
        yt_dlp_cmd, "--cookies-from-browser", "--no-cookies-from-browser"
    ) or has_active_cli_flag(yt_dlp_cmd, "--cookies", "--no-cookies")


def fetch_playlist_urls(
    playlist_url: str,
    yt_dlp_cmd: Sequence[str],
) -> list[str] | None:
    """Expand a YouTube / YouTube Music playlist URL into individual watch URLs."""
    try:
        ids = subprocess.check_output(
            [
                *yt_dlp_cmd,
                "--flat-playlist",
                "--print", "id",
                "--",
                playlist_url,
            ],
            text=True,
        ).splitlines()
    except subprocess.CalledProcessError:
        return None
    host = (
        "music.youtube.com"
        if "music.youtube.com" in playlist_url
        else "www.youtube.com"
    )
    return [f"https://{host}/watch?v={vid.strip()}" for vid in ids if vid.strip()]


def fetch_track_info(
    video_url: str,
    yt_dlp_cmd: Sequence[str],
    *,
    output_format: str = DEFAULT_OUTPUT_FORMAT,
) -> dict[str, Any] | None:
    base_yt_dlp = list(yt_dlp_cmd)
    fmt_selector = _FORMAT_SELECTORS[output_format]
    if _has_youtube_extractor_args(base_yt_dlp) or _has_cookie_override(base_yt_dlp):
        attempts = [base_yt_dlp]
    else:
        attempts = [
            [*base_yt_dlp, "--extractor-args", "youtube:player_client=visionos"],
            base_yt_dlp,
        ]
    for idx, base_cmd in enumerate(attempts):
        try:
            raw = subprocess.check_output(
                [
                    *base_cmd,
                    "-f", fmt_selector,
                    "-j",
                    "--no-playlist",
                    "--",
                    video_url,
                ],
                text=True,
            )
            info = json.loads(raw)
            if isinstance(info, dict) and info.get("url"):
                return info
        except (subprocess.CalledProcessError, json.JSONDecodeError):
            if idx == 0 and len(attempts) > 1:
                print(
                    "visionos client failed, retrying with default clients...",
                    file=sys.stderr,
                )
    return None


def _parse_response_headers(
    hdr_path: str,
) -> tuple[int | None, tuple[int, int, int | None] | None]:
    if not os.path.exists(hdr_path):
        return None, None
    with open(hdr_path, encoding="latin-1") as f:
        text = f.read()
    blocks = [b for b in re.split(r"\r?\n\r?\n", text.strip()) if b.strip()]
    block = blocks[-1] if blocks else ""
    status_match = re.match(r"(?i)^HTTP/\S+\s+(\d{3})\b", block)
    status = int(status_match.group(1)) if status_match else None
    matches = re.findall(
        r"(?im)^content-range:\s*bytes\s+(\d+)-(\d+)/(\d+|\*)\s*$", block
    )
    if not matches:
        return status, None
    start_s, end_s, total_s = matches[-1]
    total = None if total_s == "*" else int(total_s)
    return status, (int(start_s), int(end_s), total)


def parse_content_range(hdr_path: str) -> tuple[int, int, int | None] | None:
    return _parse_response_headers(hdr_path)[1]


def _extract_proxy_arg(args: Sequence[str]) -> str | None:
    """Return the last --proxy value specified in yt-dlp args, or None if unset."""
    values = iter_cli_flag_values(args, "--proxy")
    return values[-1] if values else None


def download_chunked(
    url: str,
    dest: str,
    headers: dict[str, str],
    tmpdir: str,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE_MIB << 20,
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT,
    proxy: str | None = None,
) -> bool:
    proxy_args: list[str] = ["--proxy", proxy] if proxy is not None else []

    header_args: list[str] = []
    for k, v in headers.items():
        if k.lower() not in {"range", "accept-encoding"}:
            header_args += ["-H", f"{k}: {v}"]

    chunk_path = os.path.join(tmpdir, "chunk")
    hdr_path = os.path.join(tmpdir, "headers")
    with contextlib.suppress(FileNotFoundError):
        os.remove(dest)

    start = 0
    expected_total: int | None = None
    with open(dest, "wb") as out_f:
        while True:
            for tmp_path in (hdr_path, chunk_path):
                with contextlib.suppress(FileNotFoundError):
                    os.remove(tmp_path)
            end = start + chunk_size - 1
            res = subprocess.run(
                [
                    "curl", "-4", "-fLg",
                    "--connect-timeout", str(connect_timeout),
                    *proxy_args,
                    "-r", f"{start}-{end}",
                    *header_args,
                    "-D", hdr_path,
                    "-o", chunk_path,
                    "--",
                    url,
                ],
                check=False,
            )
            if res.returncode != 0:
                break

            status, content_range = _parse_response_headers(hdr_path)
            chunk_len = os.path.getsize(chunk_path) if os.path.exists(chunk_path) else 0
            if chunk_len == 0:
                if start > 0 and expected_total is None and status in (None, 200, 204):
                    return True
                break

            with open(chunk_path, "rb") as chunk_f:
                shutil.copyfileobj(chunk_f, out_f)

            if content_range is None:
                # Server ignored Range and returned the full body (HTTP 200)
                if start == 0 and (status is None or status == 200):
                    return True
                break

            cr_start, cr_end, total = content_range
            if (
                (status is not None and status != 206)
                or cr_start != start
                or cr_end < cr_start
                or chunk_len != cr_end - cr_start + 1
                or (total is not None and cr_end >= total)
                or (expected_total is not None and total != expected_total)
            ):
                break
            if total is not None:
                expected_total = total
                if cr_end + 1 == total:
                    return True
                start = cr_end + 1
            else:
                if chunk_len < chunk_size:
                    return True
                start += chunk_len

    with contextlib.suppress(FileNotFoundError):
        os.remove(dest)
    return False


def download_track(
    video_url: str,
    sticky_artist: str = "",
    sticky_album: str = "",
    *,
    yt_dlp_cmd: Sequence[str],
    config: Config,
    metadata_prompter: Callable[[TrackMetadata], TrackMetadata] = prompt_track_metadata,
) -> TrackResult:
    base_dir = os.fspath(config.output_dir_path)
    proxy = _extract_proxy_arg(config.yt_dlp_args)

    print(f"\nFetching info for: {video_url}")
    info = fetch_track_info(
        video_url, yt_dlp_cmd=yt_dlp_cmd, output_format=config.output_format
    )
    if not info:
        print(f"Skipping unavailable track: {video_url}", file=sys.stderr)
        return TrackResult(sticky_artist, sticky_album, False)

    headers: dict[str, str] = info.get("http_headers") or {}
    acodec = info.get("acodec") or "unknown"
    source_kbps = extract_source_bitrate_kbps(info)
    audio_channels = extract_audio_channels(info)
    target_kbps = parse_bitrate_kbps(config.audio_bitrate)
    matches_format = stream_matches_format(info, config.output_format)
    needs_bitrate_probe = (
        source_kbps is None
        and matches_format
        and target_kbps is not None
    )
    will_reencode = not matches_format or exceeds_target_bitrate(
        source_kbps, target_kbps
    )
    needs_channel_probe = (
        config.output_format == "opus"
        and audio_channels is None
        and target_kbps is not None
        and target_kbps > OPUS_MAX_KBPS_PER_CHANNEL
        and (will_reencode or needs_bitrate_probe)
    )
    decision: EncodingDecision | None = None
    if not (needs_bitrate_probe or needs_channel_probe):
        decision = decide_encoding(
            info,
            config.output_format,
            config.audio_bitrate,
            source_kbps=source_kbps,
            audio_channels=audio_channels,
        )
        print(format_audio_status(acodec, source_kbps, decision))

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_audio = os.path.join(tmpdir, "audio")
        for url in build_candidates(info["url"]):
            host = urllib.parse.urlsplit(url).hostname
            print(f"Trying {host}...")
            if download_chunked(
                url,
                tmp_audio,
                headers,
                tmpdir,
                chunk_size=config.chunk_size_bytes,
                connect_timeout=config.connect_timeout,
                proxy=proxy,
            ):
                break
        else:
            print(f"ERROR: All hosts failed for {video_url}", file=sys.stderr)
            return TrackResult(sticky_artist, sticky_album, False)

        if decision is None:
            if needs_bitrate_probe:
                source_kbps = probe_audio_bitrate(tmp_audio)
            if needs_channel_probe and (
                not matches_format or exceeds_target_bitrate(source_kbps, target_kbps)
            ):
                audio_channels = probe_audio_channels(tmp_audio)
            decision = decide_encoding(
                info,
                config.output_format,
                config.audio_bitrate,
                source_kbps=source_kbps,
                audio_channels=audio_channels,
            )
            print(format_audio_status(acodec, source_kbps, decision))

        defaults = extract_default_metadata(info, sticky_artist, sticky_album)
        meta = metadata_prompter(defaults)

        folder_artist = sanitize(meta.artist, "Unknown Artist")
        file_title = sanitize(meta.title, "Unknown Title")
        target_dir = os.path.join(base_dir, folder_artist)
        target_existed = os.path.lexists(target_dir)
        try:
            os.makedirs(target_dir, exist_ok=True)
        except OSError as exc:
            print(
                f"ERROR: Failed to create output directory {target_dir}: {exc}",
                file=sys.stderr,
            )
            return TrackResult(sticky_artist, sticky_album, False)
        out_file = os.path.join(target_dir, f"{file_title}.{config.output_format}")

        try:
            try:
                run_ffmpeg_atomic(
                    out_file,
                    lambda staged_dest: build_ffmpeg_cmd(
                        tmp_audio,
                        staged_dest,
                        copy_stream=decision.copy_stream,
                        title=meta.title,
                        artist=meta.artist,
                        album=meta.album,
                        output_format=config.output_format,
                        bitrate=decision.target_bitrate or None,
                    ),
                )
            except BaseException:
                if not target_existed:
                    with contextlib.suppress(OSError):
                        os.rmdir(target_dir)
                raise
        except subprocess.CalledProcessError:
            print(f"ERROR: ffmpeg failed for {video_url}", file=sys.stderr)
            return TrackResult(sticky_artist, sticky_album, False)
        except OSError as exc:
            print(
                f"ERROR: Failed to write output file {out_file}: {exc}",
                file=sys.stderr,
            )
            return TrackResult(sticky_artist, sticky_album, False)
        print(f"Saved: {out_file}")
        return TrackResult(meta.artist, meta.album, True)
