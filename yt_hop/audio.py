import contextlib
import errno
import math
import os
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
from yt_hop.probe import (
    probe_audio_channels,
    probe_audio_stream,
    safe_ffmpeg_path,
)

_DEFAULT_TRANSCODE_BITRATES: dict[str, str] = {
    "m4a": "128k",
    "mp3": "192k",
    "opus": "160k",
}
# ±8% VBR margin so nominal streams (e.g. ~129 kbps AAC) stream-copy cleanly at 128k without lossy re-encoding.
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


@dataclass(frozen=True)
class EncodingPlan:
    info: dict[str, Any]
    output_format: str
    audio_bitrate: str
    source_kbps: float | None
    audio_channels: int | None
    needs_bitrate_probe: bool
    needs_channel_probe: bool
    decision: EncodingDecision | None = None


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
    resolved_source_kbps = (
        extract_source_bitrate_kbps(info) if source_kbps is _UNSET else source_kbps
    )
    target_kbps = parse_bitrate_kbps(audio_bitrate)
    codec_label = "AAC" if output_format == "m4a" else output_format.upper()

    if stream_matches_format(info, output_format):
        if target_kbps is None:
            return EncodingDecision(True, output_format, "", "copying stream")
        if resolved_source_kbps is None:
            return EncodingDecision(
                True,
                output_format,
                "",
                f"copying native stream; source bitrate unknown, requested {audio_bitrate} not verified",
            )
        if not exceeds_target_bitrate(resolved_source_kbps, target_kbps):
            if resolved_source_kbps < target_kbps * (1.0 - _BITRATE_VBR_TOLERANCE):
                return EncodingDecision(
                    True,
                    output_format,
                    "",
                    f"copying native stream; source (~{round(resolved_source_kbps)} kbps) is below requested {audio_bitrate}, skipping upsample",
                )
            return EncodingDecision(True, output_format, "", "copying stream")
        verb = "re-encoding"
    else:
        if target_kbps is None:
            target_bitrate = _DEFAULT_TRANSCODE_BITRATES[output_format]
            return EncodingDecision(
                False, output_format, target_bitrate, f"transcoding to {codec_label} {target_bitrate}"
            )
        verb = "transcoding"

    target_bitrate, clamped = audio_bitrate, False
    if output_format == "opus":
        channels = (
            extract_audio_channels(info) if audio_channels is _UNSET else audio_channels
        )
        target_bitrate, clamped = _clamp_opus_bitrate(target_bitrate, target_kbps, channels)
    suffix = f" (clamped from {audio_bitrate} for libopus limit)" if clamped else ""
    return EncodingDecision(
        False, output_format, target_bitrate, f"{verb} to {codec_label} {target_bitrate}{suffix}"
    )


def prepare_encoding_plan(
    info: dict[str, Any],
    output_format: str = DEFAULT_OUTPUT_FORMAT,
    audio_bitrate: str = DEFAULT_AUDIO_BITRATE,
) -> EncodingPlan:
    """Decide encoding upfront from stream metadata, or defer probing until download completes."""
    source_kbps = extract_source_bitrate_kbps(info)
    audio_channels = extract_audio_channels(info)
    target_kbps = parse_bitrate_kbps(audio_bitrate)
    matches_format = stream_matches_format(info, output_format)
    needs_bitrate_probe = (
        source_kbps is None
        and matches_format
        and target_kbps is not None
    )
    will_reencode = not matches_format or exceeds_target_bitrate(
        source_kbps, target_kbps
    )
    needs_channel_probe = (
        output_format == "opus"
        and audio_channels is None
        and target_kbps is not None
        and target_kbps > OPUS_MAX_KBPS_PER_CHANNEL
        and (will_reencode or needs_bitrate_probe)
    )
    decision: EncodingDecision | None = None
    if not (needs_bitrate_probe or needs_channel_probe):
        decision = decide_encoding(
            info,
            output_format,
            audio_bitrate,
            source_kbps=source_kbps,
            audio_channels=audio_channels,
        )
    return EncodingPlan(
        info=info,
        output_format=output_format,
        audio_bitrate=audio_bitrate,
        source_kbps=source_kbps,
        audio_channels=audio_channels,
        needs_bitrate_probe=needs_bitrate_probe,
        needs_channel_probe=needs_channel_probe,
        decision=decision,
    )


def resolve_encoding_plan(
    plan: EncodingPlan, audio_path: str
) -> tuple[EncodingDecision, float | None]:
    """Finalize a deferred EncodingPlan by probing the downloaded file when needed."""
    if plan.decision is not None:
        return plan.decision, plan.source_kbps

    source_kbps = plan.source_kbps
    audio_channels = plan.audio_channels
    if plan.needs_bitrate_probe:
        # Single-pass probe captures channels opportunistically without forcing an extra fallback when copying.
        probed = probe_audio_stream(
            audio_path, need_bitrate=True, need_channels=False
        )
        source_kbps = probed.bitrate_kbps
        if audio_channels is None:
            audio_channels = probed.channels

    target_kbps = parse_bitrate_kbps(plan.audio_bitrate)
    matches_format = stream_matches_format(plan.info, plan.output_format)
    if (
        plan.needs_channel_probe
        and audio_channels is None
        and (
            not matches_format
            or exceeds_target_bitrate(source_kbps, target_kbps)
        )
    ):
        audio_channels = probe_audio_channels(audio_path)

    decision = decide_encoding(
        plan.info,
        plan.output_format,
        plan.audio_bitrate,
        source_kbps=source_kbps,
        audio_channels=audio_channels,
    )
    return decision, source_kbps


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
        "-i", safe_ffmpeg_path(src), "-vn",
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
            # Normalize surround layouts to channel layouts supported by libopus.
            cmd += [
                "-af", "aformat=channel_layouts=7.1|6.1|5.1|5.0|quad|3.0|stereo|mono",
                "-c:a", "libopus", "-b:a", effective_bitrate,
            ]
    if output_format == "m4a":
        # Move the MP4 moov atom to the front for immediate playback.
        cmd += ["-movflags", "+faststart"]
    # Strip inherited source container/stream metadata and chapters before applying user tags.
    cmd += ["-map_metadata", "-1", "-map_metadata:s", "-1", "-map_chapters", "-1"]
    for key, val in (("title", title), ("artist", artist), ("album", album)):
        clean_val = val.replace("\x00", "")
        if clean_val:
            cmd += ["-metadata", f"{key}={clean_val}"]
    cmd.append(safe_ffmpeg_path(dest))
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
        dest_stat = os.lstat(dest_path)
    except FileNotFoundError:
        dest_stat = None
    if dest_stat is not None:
        if stat.S_ISDIR(dest_stat.st_mode):
            raise IsADirectoryError(errno.EISDIR, "Is a directory", dest_path)
        if stat.S_ISREG(dest_stat.st_mode):
            existing_mode = stat.S_IMODE(dest_stat.st_mode)

    with tempfile.TemporaryDirectory(dir=dest_dir, prefix=".yt-hop-") as stage_dir:
        staged_dest = os.path.join(stage_dir, f"output{ext}")
        cmd = list(build_cmd(staged_dest))
        subprocess.run(cmd, check=True)
        if existing_mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(staged_dest, existing_mode)
        os.replace(staged_dest, dest_path)


def format_audio_status(
    acodec: str, source_kbps: float | None, decision: EncodingDecision
) -> str:
    bitrate_suffix = f" (~{round(source_kbps)} kbps)" if source_kbps else ""
    return f"Audio: {acodec}{bitrate_suffix} ({decision.reason})"
