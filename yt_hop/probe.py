import json
import math
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

# Split strictly on CR/LF (not str.splitlines()) so Unicode line separators inside metadata values cannot escape Metadata blocks.
_FFMPEG_LINE_SPLIT_RE = re.compile(r"\r?\n")
_FFMPEG_STREAM_RE = re.compile(
    r"^\s*Stream #\d+:\d+(?:\[[^\]]*\])?(?:\([^)]*\))?(?:,[^:\r\n]*)?:\s*(Video|Audio):\s*(.+)$"
)
_FFMPEG_DURATION_RE = re.compile(
    r"^\s*Duration:[^\r\n]*,\s*bitrate:\s*(\d+)\s*kb/s\b"
)
_FFMPEG_BITRATE_RE = re.compile(r"\b(\d+)\s*kb/s\b")
_FFMPEG_CHANNEL_LAYOUTS: dict[str, int] = {
    "mono": 1,
    "stereo": 2,
    "binaural": 2,
    "downmix": 2,
    "2.1": 3,
    "3.0": 3,
    "3.1": 4,
    "4.0": 4,
    "quad": 4,
    "4.1": 5,
    "5.0": 5,
    "5.1": 6,
    "6.0": 6,
    "hexagonal": 6,
    "6.1": 7,
    "7.0": 7,
    "7.1": 8,
    "octagonal": 8,
    "cube": 8,
    "hexadecagonal": 16,
    "22.2": 24,
}
_FFMPEG_TRAILING_PARENS_RE = re.compile(r"(?:\s*\([^)]*\))+$")
_FFMPEG_CHANNELS_COUNT_RE = re.compile(r"(\d+)\s*channels?")
_FFMPEG_IMMERSIVE_LAYOUT_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_FFMPEG_AMBISONIC_LAYOUT_RE = re.compile(r"ambisonic\s+(\d+)(?:\+(.+))?")


@dataclass(frozen=True)
class AudioProbeResult:
    bitrate_kbps: float | None = None
    channels: int | None = None


@dataclass(frozen=True)
class _FfmpegProbeInfo:
    has_video: bool = False
    audio_bitrate_kbps: float | None = None
    container_bitrate_kbps: float | None = None
    audio_channels: int | None = None


def safe_ffmpeg_path(path: str) -> str:
    # Prefix relative paths starting with '-' or containing ':' in the first segment so ffmpeg does not treat them as options or protocols.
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
        proc = subprocess.run(
            [ffprobe_bin, "-v", "error", *extra_args, "-of", "json", safe_path],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            data = json.loads(proc.stdout)
            if isinstance(data, dict):
                return data
    except (OSError, json.JSONDecodeError):
        pass
    return None


def _run_ffmpeg_stderr(safe_path: str) -> str:
    try:
        proc = subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-i", safe_path],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return proc.stderr or ""
    except OSError:
        return ""


def _parse_ffmpeg_channel_token(token: str) -> int | None:
    if token in _FFMPEG_CHANNEL_LAYOUTS:
        return _FFMPEG_CHANNEL_LAYOUTS[token]
    if (
        (count_match := _FFMPEG_CHANNELS_COUNT_RE.fullmatch(token))
        and (channels := int(count_match.group(1))) >= 1
    ):
        return channels
    if immersive_match := _FFMPEG_IMMERSIVE_LAYOUT_RE.fullmatch(token):
        channels = sum(int(group) for group in immersive_match.groups())
        if channels >= 1:
            return channels
    return None


def _parse_ffmpeg_audio_channels(details: str) -> int | None:
    parts = details.split(",")
    fields = parts[1:] if len(parts) > 1 else parts
    for raw_part in fields:
        token = _FFMPEG_TRAILING_PARENS_RE.sub("", raw_part.strip().lower())
        if (channels := _parse_ffmpeg_channel_token(token)) is not None:
            return channels
        if ambisonic_match := _FFMPEG_AMBISONIC_LAYOUT_RE.fullmatch(token):
            order = int(ambisonic_match.group(1))
            base = (order + 1) ** 2
            extra_token = ambisonic_match.group(2)
            if extra_token is None:
                return base
            if (extra := _parse_ffmpeg_channel_token(extra_token.strip())) is not None:
                return base + extra
    return None


def _parse_ffmpeg_probe(stderr: str) -> _FfmpegProbeInfo:
    has_video = False
    audio_bitrate_kbps: float | None = None
    container_bitrate_kbps: float | None = None
    audio_channels: int | None = None
    first_audio_seen = False
    metadata_indent: int | None = None

    for line in _FFMPEG_LINE_SPLIT_RE.split(stderr):
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        # Skip indented Metadata: sections so freeform tags cannot spoof Stream or Duration lines.
        if metadata_indent is not None:
            if not stripped or indent > metadata_indent:
                continue
            metadata_indent = None
        if stripped.rstrip() == "Metadata:":
            metadata_indent = indent
            continue

        if stream_match := _FFMPEG_STREAM_RE.match(line):
            kind, details = stream_match.group(1), stream_match.group(2)
            if kind == "Video":
                has_video = True
            elif not first_audio_seen:
                first_audio_seen = True
                if (
                    (bitrate_match := _FFMPEG_BITRATE_RE.search(details))
                    and (kbps := float(bitrate_match.group(1))) > 0
                ):
                    audio_bitrate_kbps = kbps
                audio_channels = _parse_ffmpeg_audio_channels(details)
        elif (
            container_bitrate_kbps is None
            and (duration_match := _FFMPEG_DURATION_RE.match(line))
            and (kbps := float(duration_match.group(1))) > 0
        ):
            container_bitrate_kbps = kbps

    return _FfmpegProbeInfo(
        has_video=has_video,
        audio_bitrate_kbps=audio_bitrate_kbps,
        container_bitrate_kbps=container_bitrate_kbps,
        audio_channels=audio_channels,
    )


def _parse_ffprobe_result(data: dict[str, Any]) -> AudioProbeResult:
    bitrate_candidates: list[Any] = []
    channels: int | None = None
    has_video = False
    streams = data.get("streams")
    if isinstance(streams, list):
        first_audio_seen = False
        for stream in streams:
            if not isinstance(stream, dict):
                continue
            codec_type = stream.get("codec_type")
            if codec_type == "video":
                has_video = True
            elif not first_audio_seen and codec_type in (None, "audio"):
                first_audio_seen = True
                bitrate_candidates.append(stream.get("bit_rate"))
                raw_channels = stream.get("channels")
                if (
                    isinstance(raw_channels, int)
                    and not isinstance(raw_channels, bool)
                    and raw_channels >= 1
                ):
                    channels = raw_channels

    # Only fall back to container bitrate for audio-only inputs; muxed container rates include video.
    container_format = data.get("format")
    if not has_video and isinstance(container_format, dict):
        bitrate_candidates.append(container_format.get("bit_rate"))

    bitrate_kbps: float | None = None
    for raw_rate in bitrate_candidates:
        if raw_rate is None:
            continue
        try:
            bps = float(raw_rate)
        except (ValueError, TypeError):
            continue
        if math.isfinite(bps) and bps > 0:
            bitrate_kbps = bps / 1000.0
            break

    return AudioProbeResult(bitrate_kbps=bitrate_kbps, channels=channels)


def probe_audio_stream(
    path: str,
    *,
    need_bitrate: bool = True,
    need_channels: bool = True,
) -> AudioProbeResult:
    """Probe audio bitrate (kbps) and/or channel count in a single pass."""
    safe_path = safe_ffmpeg_path(path)
    extra_args = (
        ("-show_entries", "stream=codec_type,bit_rate,channels:format=bit_rate")
        if need_bitrate
        else ("-select_streams", "a:0", "-show_entries", "stream=channels")
    )
    bitrate_kbps: float | None = None
    channels: int | None = None
    data = _run_ffprobe_json(safe_path, extra_args)
    if data:
        parsed = _parse_ffprobe_result(data)
        bitrate_kbps = parsed.bitrate_kbps
        channels = parsed.channels

    missing_bitrate = need_bitrate and bitrate_kbps is None
    missing_channels = need_channels and channels is None
    if missing_bitrate or missing_channels:
        probe = _parse_ffmpeg_probe(_run_ffmpeg_stderr(safe_path))
        if bitrate_kbps is None:
            if probe.audio_bitrate_kbps is not None:
                bitrate_kbps = probe.audio_bitrate_kbps
            elif not probe.has_video:
                bitrate_kbps = probe.container_bitrate_kbps
        if channels is None:
            channels = probe.audio_channels

    return AudioProbeResult(bitrate_kbps=bitrate_kbps, channels=channels)


def probe_audio_bitrate(path: str) -> float | None:
    """Probe actual audio bitrate in kbps from a downloaded file."""
    return probe_audio_stream(path, need_bitrate=True, need_channels=False).bitrate_kbps


def probe_audio_channels(path: str) -> int | None:
    """Probe audio channel count from a downloaded file."""
    return probe_audio_stream(path, need_bitrate=False, need_channels=True).channels
