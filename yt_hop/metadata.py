import re
import readline  # enables arrow keys and normal editing in prompts
from dataclasses import dataclass
from typing import Any

_ = readline  # mark side-effect import as used

_INVALID_FILENAME_RE = re.compile(r'[\\/:*?"<>|]')
# Possessive *+ trims leading dots/whitespace in linear time without backtracking.
_TRIMMED_FILENAME_RE = re.compile(r"\A[\s.]*+(.*[^\s.])", re.DOTALL)


@dataclass(frozen=True)
class TrackMetadata:
    title: str
    artist: str
    album: str


def sanitize_path_component(name: str, fallback: str) -> str:
    cleaned = _INVALID_FILENAME_RE.sub("_", name.replace("\x00", ""))
    match = _TRIMMED_FILENAME_RE.match(cleaned)
    return match.group(1) if match else fallback


def prompt_field(label: str, default: str) -> str:
    hint = f" [{default}]" if default else ""
    entered = input(f"{label}{hint}: ").strip()
    return "" if entered == "-" else (entered or default)


def extract_default_metadata(
    info: dict[str, Any],
    sticky_artist: str = "",
    sticky_album: str = "",
) -> TrackMetadata:
    default_title = info.get("track") or info.get("title") or "Unknown"
    artists = info.get("artists")
    uploader = (info.get("uploader") or "").removesuffix(" - Topic")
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
