import re
import readline  # enables arrow keys and normal editing in prompts
from dataclasses import dataclass
from typing import Any

_ = readline  # mark side-effect import as used

MAX_PATH_COMPONENT_BYTES = 255
# Back up to a whitespace word boundary only when it keeps at least 75% of the byte budget.
_WORD_BOUNDARY_MIN_RATIO = 0.75
_INVALID_FILENAME_RE = re.compile(r'[\\/:*?"<>|]')
# Possessive *+ trims leading dots/whitespace in linear time without backtracking.
_TRIMMED_FILENAME_RE = re.compile(r"\A[\s.]*+(.*[^\s.])", re.DOTALL)
_TRAILING_TRUNCATION_CHARS_RE = re.compile(r"[\s.,\u200d]+\Z")
_TRAILING_COMMA_BOUNDARY_RE = re.compile(r",+(?:\s|\Z)")
# Strip complete ANSI CSI and OSC escape sequences in linear time before control-char cleanup.
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*+[ -/]*+[@-~]|\][^\x07\x1b]*+(?:\x07|\x1b\\))"
)
_NON_WHITESPACE_CONTROL_RE = re.compile(r"[\x00-\x08\x0e-\x1f\x7f]+")
_ASCII_WHITESPACE_RUN_RE = re.compile(r"[ \t\n\v\f\r]+")


@dataclass(frozen=True)
class TrackMetadata:
    title: str
    artist: str
    album: str


def _normalize_whitespace_run(match: re.Match[str]) -> str:
    run = match.group(0)
    return run if run.count(" ") == len(run) else " "


def _clean_control_chars(value: str) -> str:
    cleaned = _ANSI_ESCAPE_RE.sub("", value)
    cleaned = _NON_WHITESPACE_CONTROL_RE.sub("", cleaned)
    return _ASCII_WHITESPACE_RUN_RE.sub(_normalize_whitespace_run, cleaned)


def _normalize_metadata_text(value: str) -> str:
    return _clean_control_chars(value).strip()


def _retrim_truncated(value: str) -> str:
    cleaned = _TRAILING_TRUNCATION_CHARS_RE.sub("", value)
    match = _TRIMMED_FILENAME_RE.match(cleaned)
    return match.group(1) if match else ""


def _truncate_utf8(value: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value
    candidate = encoded[:max_bytes].decode("utf-8", errors="ignore")
    if not candidate:
        return ""
    remaining = value[len(candidate) :]
    if (
        not candidate[-1].isspace()
        and not remaining[0].isspace()
        and not _TRAILING_COMMA_BOUNDARY_RE.match(remaining)
    ):
        min_bytes = int(max_bytes * _WORD_BOUNDARY_MIN_RATIO)
        last_ws = max(
            (idx for idx, ch in enumerate(candidate) if ch.isspace()),
            default=-1,
        )
        if last_ws > 0:
            word_prefix = _retrim_truncated(candidate[:last_ws])
            if len(word_prefix.encode("utf-8")) >= min_bytes:
                return word_prefix
    return _retrim_truncated(candidate)


def resolve_path_component(
    name: str,
    fallback: str,
    *,
    max_bytes: int = MAX_PATH_COMPONENT_BYTES,
) -> tuple[str, bool]:
    cleaned = _INVALID_FILENAME_RE.sub("_", _clean_control_chars(name))
    match = _TRIMMED_FILENAME_RE.match(cleaned)
    if not match:
        return fallback, False
    trimmed = match.group(1)
    if len(trimmed.encode("utf-8")) <= max_bytes:
        return trimmed, False
    truncated = _truncate_utf8(trimmed, max_bytes)
    return (truncated or fallback), True


def sanitize_path_component(
    name: str,
    fallback: str,
    *,
    max_bytes: int = MAX_PATH_COMPONENT_BYTES,
) -> str:
    return resolve_path_component(name, fallback, max_bytes=max_bytes)[0]


def prompt_field(label: str, default: str) -> str:
    clean_default = _normalize_metadata_text(default)
    hint = f" [{clean_default}]" if clean_default else ""
    entered = _normalize_metadata_text(input(f"{label}{hint}: "))
    return "" if entered == "-" else (entered or clean_default)


def extract_default_metadata(
    info: dict[str, Any],
    sticky_artist: str = "",
    sticky_album: str = "",
) -> TrackMetadata:
    default_title = (
        _normalize_metadata_text(info.get("track") or "")
        or _normalize_metadata_text(info.get("title") or "")
    )
    artists = [
        clean
        for artist in (info.get("artists") or ())
        if artist and (clean := _normalize_metadata_text(artist))
    ]
    raw_uploader = _clean_control_chars(info.get("uploader") or "").rstrip()
    uploader = raw_uploader.removesuffix(" - Topic").strip()
    detected_artist = (
        ", ".join(artists)
        if artists
        else (_normalize_metadata_text(info.get("artist") or "") or uploader)
    )
    detected_album = (
        _normalize_metadata_text(info.get("album") or "")
        or _normalize_metadata_text(info.get("playlist_title") or "")
    )
    return TrackMetadata(
        title=default_title,
        artist=_normalize_metadata_text(sticky_artist) or detected_artist,
        album=_normalize_metadata_text(sticky_album) or detected_album,
    )


def prompt_track_metadata(defaults: TrackMetadata) -> TrackMetadata:
    print('\nEnter metadata (Enter keeps [default], "-" clears field):')
    return TrackMetadata(
        title=prompt_field("Song title", defaults.title),
        artist=prompt_field("Artist", defaults.artist),
        album=prompt_field("Album", defaults.album),
    )
