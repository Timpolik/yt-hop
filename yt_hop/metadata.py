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


def _strip_nul(value: str) -> str:
    return value.replace("\x00", "")


def sanitize_path_component(name: str, fallback: str) -> str:
    cleaned = _INVALID_FILENAME_RE.sub("_", _strip_nul(name))
    match = _TRIMMED_FILENAME_RE.match(cleaned)
    return match.group(1) if match else fallback


def prompt_field(label: str, default: str) -> str:
    clean_default = _strip_nul(default)
    hint = f" [{clean_default}]" if clean_default else ""
    entered = _strip_nul(input(f"{label}{hint}: ")).strip()
    return "" if entered == "-" else (entered or clean_default)


def extract_default_metadata(
    info: dict[str, Any],
    sticky_artist: str = "",
    sticky_album: str = "",
) -> TrackMetadata:
    default_title = (
        _strip_nul(info.get("track") or "")
        or _strip_nul(info.get("title") or "")
        or "Unknown"
    )
    artists = [
        clean
        for artist in (info.get("artists") or ())
        if artist and (clean := _strip_nul(artist))
    ]
    uploader = _strip_nul(info.get("uploader") or "").removesuffix(" - Topic")
    detected_artist = (
        ", ".join(artists)
        if artists
        else (_strip_nul(info.get("artist") or "") or uploader)
    )
    detected_album = (
        _strip_nul(info.get("album") or "")
        or _strip_nul(info.get("playlist_title") or "")
    )
    return TrackMetadata(
        title=default_title,
        artist=_strip_nul(sticky_artist) or detected_artist,
        album=_strip_nul(sticky_album) or detected_album,
    )


def prompt_track_metadata(defaults: TrackMetadata) -> TrackMetadata:
    print('\nEnter metadata (Enter keeps [default], "-" clears field):')
    return TrackMetadata(
        title=prompt_field("Song title", defaults.title),
        artist=prompt_field("Artist", defaults.artist),
        album=prompt_field("Album", defaults.album),
    )
