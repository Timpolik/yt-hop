import argparse
from collections.abc import Sequence
import subprocess
import sys

from yt_hop import __version__
from yt_hop.deps import (
    DOWNLOAD_TOOLS,
    MissingDependenciesError,
    build_yt_dlp_cmd,
    check_dependencies,
)
from yt_hop.downloader import download_track

_EPILOG = """\
examples:
  yt-hop "https://www.youtube.com/watch?v=VIDEO_ID"
  yt-hop "https://music.youtube.com/playlist?list=PLAYLIST_ID"

interactive metadata prompts:
  Press Enter to keep the [default] value, or enter "-" to clear a field.
  Artist and Album carry over across playlist tracks.

exit codes:
  0    Success (or --help / --version)
  1    Missing required external tools or fatal runtime error
  2    Invalid CLI arguments
  130  Cancelled by user (Ctrl+C)"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="yt-hop",
        description=(
            "Download audio from YouTube and YouTube Music with automatic CDN "
            "failover, full-speed chunked downloads, native M4A stream copy, "
            "and interactive metadata tagging."
        ),
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "url",
        metavar="URL",
        help="YouTube or YouTube Music video or playlist URL to download",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    try:
        try:
            args = build_parser().parse_args(argv)
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else 0

        try:
            deps = check_dependencies(DOWNLOAD_TOOLS)
        except MissingDependenciesError as exc:
            print(exc, file=sys.stderr)
            return 1

        yt_dlp_cmd = build_yt_dlp_cmd(deps.yt_dlp, deps.js_runtime)
        input_url = args.url
        if "/playlist" in input_url:
            try:
                ids = subprocess.check_output(
                    [
                        *yt_dlp_cmd,
                        "--flat-playlist",
                        "--print", "id",
                        "--",
                        input_url,
                    ],
                    text=True,
                ).splitlines()
            except subprocess.CalledProcessError:
                print(
                    f"ERROR: Failed to fetch playlist: {input_url}",
                    file=sys.stderr,
                )
                return 1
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
        succeeded = 0
        for idx, url in enumerate(urls, 1):
            if len(urls) > 1:
                print(f"\n--- Track {idx}/{len(urls)} ---")
            result = download_track(
                url, sticky_artist, sticky_album, yt_dlp_cmd=yt_dlp_cmd
            )
            sticky_artist = result.artist
            sticky_album = result.album
            if result.succeeded:
                succeeded += 1
        if urls and succeeded == 0:
            return 1
        return 0
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled.", file=sys.stderr)
        return 130


def entrypoint() -> None:
    raise SystemExit(main())
