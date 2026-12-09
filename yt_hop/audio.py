import contextlib
import errno
import json
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from yt_hop.config import (
    DEFAULT_AUDIO_BITRATE,
    DEFAULT_OUTPUT_FORMAT,
    parse_bitrate_kbps,
)

_DEFAULT_TRANSCODE_BITRATES: dict[str, str] = {
    "m4a": "128k",
    "mp3": "192k",
    "opus": "160k",
}
_BITRATE_VBR_TOLERANCE = 0.08
OPUS_MAX_KBPS_PER_CHANNEL = 256
_OPUS_MAX_CHANNELS = 8
_UNSET: Any = object()


@dataclass(frozen=True)
class EncodingDecision:
    copy_stream: bool
    output_format: str
    target_bitrate: str
    reason: str


def is_aac_stream(info: dict[str, Any]) -> bool:
    acodec = (info.get("acodec") or "").lower()
    return acodec.startswith("mp4a") or acodec == "aac"


def stream_matches_format(info: dict[str, Any], output_format: str) -> bool:
    if output_format == "m4a":
        return is_aac_stream(info)
    if output_format == "opus":
        return (info.get("acodec") or "").lower().startswith("opus")
    return False


def _has_video_stream(info: dict[str, Any]) -> bool:
    vcodec = info.get("vcodec")
    return isinstance(vcodec, str) and vcodec.strip().lower() not in ("", "none")


def extract_source_bitrate_kbps(info: dict[str, Any]) -> float | None:
    fields = ("abr",) if _has_video_stream(info) else ("abr", "tbr")
    for field in fields:
        val = info.get(field)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            kbps = float(val)
            if math.isfinite(kbps) and kbps > 0:
                return kbps
    return None


def extract_audio_channels(info: dict[str, Any]) -> int | None:
    val = info.get("audio_channels")
    return val if isinstance(val, int) and not isinstance(val, bool) and val >= 1 else None


def _safe_ffmpeg_path(path: str) -> str:
    if not os.path.isabs(path) and (
        path.startswith("-") or ":" in path.split(os.sep, 1)[0]
    ):
        return os.path.join(".", path)
    return path


def _run_ffprobe_json(
    safe_path: str, extra_args: Sequence[str]
) -> dict[str, Any] | None:
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return None
    try:
        res = subprocess.run(
            [ffprobe_bin, "-v", "error", *extra_args, "-of", "json", safe_path],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if res.returncode == 0 and res.stdout:
            data = json.loads(res.stdout)
            if isinstance(data, dict):
                return data
    except (OSError, json.JSONDecodeError):
        pass
    return None


def _run_ffmpeg_stderr(safe_path: str) -> str:
    try:
        res = subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-i", safe_path],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return res.stderr or ""
    except OSError:
        return ""


def probe_audio_bitrate(path: str) -> float | None:
    """Probe actual audio bitrate in kbps from a downloaded file."""
    safe_path = _safe_ffmpeg_path(path)
    data = _run_ffprobe_json(
        safe_path, ("-show_entries", "stream=codec_type,bit_rate:format=bit_rate")
    )
    if data:
        candidates: list[Any] = []
        streams = data.get("streams")
        has_video = False
        if isinstance(streams, list):
            audio_added = False
            for stream in streams:
                if not isinstance(stream, dict):
                    continue
                codec_type = stream.get("codec_type")
                if codec_type == "video":
                    has_video = True
                elif not audio_added and codec_type in (None, "audio"):
                    candidates.append(stream.get("bit_rate"))
                    audio_added = True
        fmt = data.get("format")
        if not has_video and isinstance(fmt, dict):
            candidates.append(fmt.get("bit_rate"))
        for raw_rate in candidates:
            if raw_rate is None:
                continue
            try:
                bps = float(raw_rate)
            except (ValueError, TypeError):
                continue
            if math.isfinite(bps) and bps > 0:
                return bps / 1000.0

    stderr = _run_ffmpeg_stderr(safe_path)
    patterns = (
        (r"Audio:.*?(\d+)\s*kb/s",)
        if "Video:" in stderr
        else (r"Audio:.*?(\d+)\s*kb/s", r"bitrate:\s*(\d+)\s*kb/s")
    )
    for pattern in patterns:
        if match := re.search(pattern, stderr):
            if (kbps := float(match.group(1))) > 0:
                return kbps
    return None


def probe_audio_channels(path: str) -> int | None:
    """Probe audio channel count from a downloaded file."""
    safe_path = _safe_ffmpeg_path(path)
    data = _run_ffprobe_json(
        safe_path, ("-select_streams", "a:0", "-show_entries", "stream=channels")
    )
    if data:
        streams = data.get("streams")
        if isinstance(streams, list) and streams and isinstance(streams[0], dict):
            channels = streams[0].get("channels")
            if isinstance(channels, int) and not isinstance(channels, bool) and channels >= 1:
                return channels

    stderr = _run_ffmpeg_stderr(safe_path)
    if audio_line := re.search(r"Audio:[^\n]+", stderr):
        line = audio_line.group(0).lower()
        for token, count in (("mono", 1), ("stereo", 2), ("quad", 4), ("5.1", 6), ("7.1", 8)):
            if token in line:
                return count
        if ch_match := re.search(r"\b(\d+)\s*channels\b", line):
            if (channels := int(ch_match.group(1))) >= 1:
                return channels
    return None


def exceeds_target_bitrate(
    source_kbps: float | None, target_kbps: float | None
) -> bool:
    return (
        source_kbps is not None
        and target_kbps is not None
        and source_kbps > target_kbps * (1.0 + _BITRATE_VBR_TOLERANCE)
    )


def _clamp_opus_bitrate(
    bitrate: str, target_kbps: float, channels: int | None
) -> tuple[str, bool]:
    effective_channels = min(channels or 2, _OPUS_MAX_CHANNELS)
    max_kbps = effective_channels * OPUS_MAX_KBPS_PER_CHANNEL
    if target_kbps > max_kbps:
        return f"{max_kbps}k", True
    return bitrate, False


def decide_encoding(
    info: dict[str, Any],
    output_format: str = DEFAULT_OUTPUT_FORMAT,
    audio_bitrate: str = DEFAULT_AUDIO_BITRATE,
    *,
    source_kbps: float | None = _UNSET,
    audio_channels: int | None = _UNSET,
) -> EncodingDecision:
    src_kbps = (
        extract_source_bitrate_kbps(info) if source_kbps is _UNSET else source_kbps
    )
    target_kbps = parse_bitrate_kbps(audio_bitrate)
    codec_label = "AAC" if output_format == "m4a" else output_format.upper()

    if stream_matches_format(info, output_format):
        if target_kbps is None:
            return EncodingDecision(True, output_format, "", "copying stream")
        if src_kbps is None:
            return EncodingDecision(
                True,
                output_format,
                "",
                f"copying native stream; source bitrate unknown, requested {audio_bitrate} not verified",
            )
        if not exceeds_target_bitrate(src_kbps, target_kbps):
            if src_kbps < target_kbps * (1.0 - _BITRATE_VBR_TOLERANCE):
                return EncodingDecision(
                    True,
                    output_format,
                    "",
                    f"copying native stream; source (~{round(src_kbps)} kbps) is below requested {audio_bitrate}, skipping upsample",
                )
            return EncodingDecision(True, output_format, "", "copying stream")
        verb = "re-encoding"
    else:
        if target_kbps is None:
            rate = _DEFAULT_TRANSCODE_BITRATES[output_format]
            return EncodingDecision(
                False, output_format, rate, f"transcoding to {codec_label} {rate}"
            )
        verb = "transcoding"

    rate, clamped = audio_bitrate, False
    if output_format == "opus":
        channels = (
            extract_audio_channels(info) if audio_channels is _UNSET else audio_channels
        )
        rate, clamped = _clamp_opus_bitrate(rate, target_kbps, channels)
    suffix = f" (clamped from {audio_bitrate} for libopus limit)" if clamped else ""
    return EncodingDecision(
        False, output_format, rate, f"{verb} to {codec_label} {rate}{suffix}"
    )


def build_ffmpeg_cmd(
    src: str,
    dest: str,
    *,
    copy_stream: bool,
    title: str = "",
    artist: str = "",
    album: str = "",
    output_format: str = DEFAULT_OUTPUT_FORMAT,
    bitrate: str | None = None,
) -> list[str]:
    cmd = [
        "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "warning",
        "-i", _safe_ffmpeg_path(src), "-vn",
    ]
    if copy_stream:
        cmd += ["-c:a", "copy"]
    else:
        effective_bitrate = bitrate or _DEFAULT_TRANSCODE_BITRATES[output_format]
        if output_format == "m4a":
            cmd += ["-c:a", "aac", "-b:a", effective_bitrate]
        elif output_format == "mp3":
            cmd += ["-c:a", "libmp3lame", "-b:a", effective_bitrate, "-id3v2_version", "3"]
        else:
            cmd += [
                "-af", "aformat=channel_layouts=7.1|6.1|5.1|5.0|quad|3.0|stereo|mono",
                "-c:a", "libopus", "-b:a", effective_bitrate,
            ]
    if output_format == "m4a":
        cmd += ["-movflags", "+faststart"]
    for key, val in (("title", title), ("artist", artist), ("album", album)):
        if val:
            cmd += ["-metadata", f"{key}={val}"]
    cmd.append(_safe_ffmpeg_path(dest))
    return cmd


def run_ffmpeg_atomic(
    dest: str | os.PathLike[str],
    build_cmd: Callable[[str], Sequence[str]],
) -> None:
    """Run an ffmpeg command writing to a staged file in dest's directory, then atomically replace dest."""
    dest_path = os.fspath(dest)
    dest_dir = os.path.dirname(dest_path) or "."
    ext = os.path.splitext(dest_path)[1]
    existing_mode: int | None = None
    try:
        st = os.lstat(dest_path)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(errno.EISDIR, "Is a directory", dest_path)
        if stat.S_ISREG(st.st_mode):
            existing_mode = stat.S_IMODE(st.st_mode)

    with tempfile.TemporaryDirectory(dir=dest_dir, prefix=".yt-hop-") as stage_dir:
        tmp_dest = os.path.join(stage_dir, f"output{ext}")
        cmd = list(build_cmd(tmp_dest))
        subprocess.run(cmd, check=True)
        if existing_mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(tmp_dest, existing_mode)
        os.replace(tmp_dest, dest_path)


def format_audio_status(
    acodec: str, source_kbps: float | None, decision: EncodingDecision
) -> str:
    abr_str = f" (~{round(source_kbps)} kbps)" if source_kbps else ""
    return f"Audio: {acodec}{abr_str} ({decision.reason})"
