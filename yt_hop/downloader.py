import contextlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from yt_hop.audio import (
    EncodingDecision,
    build_ffmpeg_cmd,
    format_audio_status,
    prepare_encoding_plan,
    resolve_encoding_plan,
    run_ffmpeg_atomic,
)
from yt_hop.config import (
    DEFAULT_CHUNK_SIZE_MIB,
    DEFAULT_CONNECT_TIMEOUT,
    Config,
)
from yt_hop.deps import iter_cli_flag_values
from yt_hop.extract import fetch_track_info
from yt_hop.metadata import (
    MAX_PATH_COMPONENT_BYTES,
    TrackMetadata,
    extract_default_metadata,
    prompt_track_metadata,
    resolve_path_component,
)

_CDN_RR_PREFIX_RE = re.compile(r"^rr\d+---")
_CDN_NODE_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$", re.ASCII)
_MAX_DNS_LABEL_LEN = 63
_HEADER_BLOCK_SPLIT_RE = re.compile(r"\r?\n\r?\n")
_HTTP_STATUS_RE = re.compile(r"^HTTP/\S+\s+(\d{3})\b", re.IGNORECASE)
_CONTENT_RANGE_RE = re.compile(
    r"^content-range:\s*bytes\s+(\d+)-(\d+)/(\d+|\*)\s*$",
    re.IGNORECASE | re.MULTILINE,
)


@dataclass(frozen=True)
class TrackResult:
    artist: str
    album: str
    succeeded: bool


def build_cdn_candidates(primary_url: str) -> list[str]:
    # Derive alternate googlevideo.com CDN nodes from mn and fvip query parameters with fallback_count=1 for connection failover.
    parsed_url = urllib.parse.urlsplit(primary_url)
    query_params = urllib.parse.parse_qs(parsed_url.query)
    cdn_nodes = [node.lower() for node in query_params.get("mn", [""])[0].split(",")]
    fvip = query_params.get("fvip", [""])[0]

    candidates = [primary_url]
    hostname = parsed_url.hostname
    if not hostname or not hostname.endswith(".googlevideo.com"):
        return candidates

    first_label, _, host_suffix = hostname.partition(".")
    if "---" in first_label:
        rr_prefix, separator, host_node = first_label.partition("---")
    else:
        rr_prefix, separator, host_node = "", "", first_label

    if not host_node or host_node not in cdn_nodes:
        return candidates

    replaced_label = next(
        (
            candidate
            for node in cdn_nodes
            if node != host_node
            and _CDN_NODE_RE.fullmatch(node)
            and len(candidate := f"{rr_prefix}{separator}{node}") <= _MAX_DNS_LABEL_LEN
            and _CDN_NODE_RE.fullmatch(candidate)
        ),
        None,
    )
    if not replaced_label:
        return candidates

    alt_query = f"{parsed_url.query}&fallback_count=1"
    if fvip.isascii() and fvip.isdigit():
        alt_label = _CDN_RR_PREFIX_RE.sub(f"rr{fvip}---", replaced_label)
        if len(alt_label) <= _MAX_DNS_LABEL_LEN:
            candidates.append(
                urllib.parse.urlunsplit(
                    (
                        parsed_url.scheme,
                        f"{alt_label}.{host_suffix}",
                        parsed_url.path,
                        alt_query,
                        parsed_url.fragment,
                    )
                )
            )
    same_rr_url = urllib.parse.urlunsplit(
        (
            parsed_url.scheme,
            f"{replaced_label}.{host_suffix}",
            parsed_url.path,
            alt_query,
            parsed_url.fragment,
        )
    )
    if same_rr_url not in candidates:
        candidates.append(same_rr_url)
    return candidates


def _parse_response_headers(
    headers_path: str,
) -> tuple[int | None, tuple[int, int, int | None] | None]:
    if not os.path.exists(headers_path):
        return None, None
    with open(headers_path, encoding="latin-1") as headers_file:
        text = headers_file.read()
    # Only inspect the final HTTP response block so prior redirect headers (e.g. 302) are ignored.
    header_blocks = [
        block for block in _HEADER_BLOCK_SPLIT_RE.split(text.strip()) if block.strip()
    ]
    final_block = header_blocks[-1] if header_blocks else ""
    status_match = _HTTP_STATUS_RE.match(final_block)
    status = int(status_match.group(1)) if status_match else None
    matches = _CONTENT_RANGE_RE.findall(final_block)
    if not matches:
        return status, None
    range_start_str, range_end_str, total_str = matches[-1]
    total = None if total_str == "*" else int(total_str)
    return status, (int(range_start_str), int(range_end_str), total)


def parse_content_range(headers_path: str) -> tuple[int, int, int | None] | None:
    return _parse_response_headers(headers_path)[1]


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

    # Strip range/accept-encoding so curl controls byte ranges and receives unencoded byte spans.
    header_args: list[str] = []
    for header_name, header_value in headers.items():
        if header_name.lower() not in {"range", "accept-encoding"}:
            header_args += ["-H", f"{header_name}: {header_value}"]

    chunk_path = os.path.join(tmpdir, "chunk")
    headers_path = os.path.join(tmpdir, "headers")
    curl_prefix = [
        "curl", "-4", "-fLg",
        "--connect-timeout", str(connect_timeout),
        *proxy_args,
    ]
    curl_suffix = [
        *header_args,
        "-D", headers_path,
        "-o", chunk_path,
        "--",
        url,
    ]
    with contextlib.suppress(FileNotFoundError):
        os.remove(dest)

    start = 0
    expected_total: int | None = None
    with open(dest, "wb") as output_file:
        while True:
            for tmp_path in (headers_path, chunk_path):
                with contextlib.suppress(FileNotFoundError):
                    os.remove(tmp_path)
            end = start + chunk_size - 1
            curl_result = subprocess.run(
                [*curl_prefix, "-r", f"{start}-{end}", *curl_suffix],
                check=False,
            )
            if curl_result.returncode != 0:
                break

            status, content_range = _parse_response_headers(headers_path)
            chunk_len = os.path.getsize(chunk_path) if os.path.exists(chunk_path) else 0
            if chunk_len == 0:
                if start > 0 and expected_total is None and status in (None, 200, 204):
                    return True
                break

            with open(chunk_path, "rb") as chunk_file:
                shutil.copyfileobj(chunk_file, output_file)

            if content_range is None:
                # Server ignored Range and returned the full body (HTTP 200)
                if start == 0 and (status is None or status == 200):
                    return True
                break

            range_start, range_end, total = content_range
            if (
                (status is not None and status != 206)
                or range_start != start
                or range_end < range_start
                or chunk_len != range_end - range_start + 1
                or (total is not None and range_end >= total)
                or (expected_total is not None and total != expected_total)
            ):
                break
            if total is not None:
                expected_total = total
                if range_end + 1 == total:
                    return True
                start = range_end + 1
            else:
                if chunk_len < chunk_size:
                    return True
                start += chunk_len

    with contextlib.suppress(FileNotFoundError):
        os.remove(dest)
    return False


def _package_track_audio(
    tmp_audio: str,
    base_dir: str,
    video_url: str,
    metadata: TrackMetadata,
    decision: EncodingDecision,
    output_format: str,
) -> str | None:
    ext = f".{output_format}"
    folder_artist, artist_truncated = resolve_path_component(
        metadata.artist, "Unknown Artist"
    )
    file_title, title_truncated = resolve_path_component(
        metadata.title,
        "Unknown Title",
        max_bytes=MAX_PATH_COMPONENT_BYTES - len(ext.encode("utf-8")),
    )
    target_dir = os.path.join(base_dir, folder_artist)
    target_existed = os.path.lexists(target_dir)
    try:
        os.makedirs(target_dir, exist_ok=True)
    except OSError as exc:
        print(
            f"ERROR: Failed to create output directory {target_dir}: {exc}",
            file=sys.stderr,
        )
        return None
    out_file = os.path.join(target_dir, f"{file_title}{ext}")

    try:
        try:
            run_ffmpeg_atomic(
                out_file,
                lambda staged_dest: build_ffmpeg_cmd(
                    tmp_audio,
                    staged_dest,
                    copy_stream=decision.copy_stream,
                    title=metadata.title,
                    artist=metadata.artist,
                    album=metadata.album,
                    output_format=output_format,
                    bitrate=decision.target_bitrate or None,
                ),
            )
        except BaseException:
            # Remove a newly created artist folder if packaging fails or is interrupted before replacing the output.
            if not target_existed:
                with contextlib.suppress(OSError):
                    os.rmdir(target_dir)
            raise
    except subprocess.CalledProcessError:
        print(f"ERROR: ffmpeg failed for {video_url}", file=sys.stderr)
        return None
    except OSError as exc:
        print(
            f"ERROR: Failed to write output file {out_file}: {exc}",
            file=sys.stderr,
        )
        return None

    truncated_parts = [
        label
        for label, was_truncated in (
            ("artist folder name", artist_truncated),
            ("filename", title_truncated),
        )
        if was_truncated
    ]
    if truncated_parts:
        noun = "values" if len(truncated_parts) > 1 else "value"
        print(
            f"Note: Truncated {' and '.join(truncated_parts)} to fit the "
            f"{MAX_PATH_COMPONENT_BYTES}-byte filesystem limit "
            f"(embedded tags keep full {noun})."
        )
    return out_file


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
    plan = prepare_encoding_plan(info, config.output_format, config.audio_bitrate)
    if plan.decision is not None:
        print(format_audio_status(acodec, plan.source_kbps, plan.decision))

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_audio = os.path.join(tmpdir, "audio")
        for url in build_cdn_candidates(info["url"]):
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

        if plan.decision is None:
            decision, source_kbps = resolve_encoding_plan(plan, tmp_audio)
            print(format_audio_status(acodec, source_kbps, decision))
        else:
            decision = plan.decision

        defaults = extract_default_metadata(info, sticky_artist, sticky_album)
        metadata = metadata_prompter(defaults)
        out_file = _package_track_audio(
            tmp_audio,
            base_dir,
            video_url,
            metadata,
            decision,
            config.output_format,
        )
        if out_file is None:
            return TrackResult(sticky_artist, sticky_album, False)
        print(f"Saved: {out_file}")
        return TrackResult(metadata.artist, metadata.album, True)
