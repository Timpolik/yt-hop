import json
import subprocess
import sys
from collections.abc import Sequence
from typing import Any

from yt_hop.config import DEFAULT_OUTPUT_FORMAT
from yt_hop.deps import has_active_cli_flag, iter_cli_flag_values

_FORMAT_SELECTORS: dict[str, str] = {
    "m4a": "ba[ext=m4a][acodec^=mp4a][protocol=https]/ba[protocol=https]",
    "opus": "ba[acodec=opus][protocol=https]/ba[protocol=https]",
    "mp3": "ba[protocol=https]",
}


def _has_youtube_extractor_args(yt_dlp_cmd: Sequence[str]) -> bool:
    return any(
        ":" in arg_value and arg_value.split(":", 1)[0].strip().lower() == "youtube"
        for arg_value in iter_cli_flag_values(yt_dlp_cmd, "--extractor-args")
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
        video_ids = subprocess.check_output(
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
    return [
        f"https://{host}/watch?v={video_id.strip()}"
        for video_id in video_ids
        if video_id.strip()
    ]


def fetch_track_info(
    video_url: str,
    yt_dlp_cmd: Sequence[str],
    *,
    output_format: str = DEFAULT_OUTPUT_FORMAT,
) -> dict[str, Any] | None:
    base_yt_dlp = list(yt_dlp_cmd)
    format_selector = _FORMAT_SELECTORS[output_format]
    # Prefer the lightweight visionos client when no cookies or custom youtube: extractor args are set, avoiding extra JS runtime overhead.
    if _has_youtube_extractor_args(base_yt_dlp) or _has_cookie_override(base_yt_dlp):
        attempts = [base_yt_dlp]
    else:
        attempts = [
            [*base_yt_dlp, "--extractor-args", "youtube:player_client=visionos"],
            base_yt_dlp,
        ]
    for idx, base_cmd in enumerate(attempts):
        try:
            raw_json = subprocess.check_output(
                [
                    *base_cmd,
                    "-f", format_selector,
                    "-j",
                    "--no-playlist",
                    "--",
                    video_url,
                ],
                text=True,
            )
            info = json.loads(raw_json)
            if isinstance(info, dict) and info.get("url"):
                return info
        except (subprocess.CalledProcessError, json.JSONDecodeError):
            if idx == 0 and len(attempts) > 1:
                print(
                    "visionos client failed, retrying with default clients...",
                    file=sys.stderr,
                )
    return None
