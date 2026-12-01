from collections.abc import Sequence
import os
import subprocess
import sys

from yt_hop.deps import (
    DOWNLOAD_TOOLS,
    MissingDependenciesError,
    build_yt_dlp_cmd,
    check_dependencies,
)
from yt_hop.downloader import download_track


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = list(sys.argv[1:] if argv is None else argv)
        if not args:
            print(f"Usage: {os.path.basename(sys.argv[0])} <youtube-video-or-playlist-url>")
            return 1

        try:
            deps = check_dependencies(DOWNLOAD_TOOLS)
        except MissingDependenciesError as exc:
            print(exc, file=sys.stderr)
            return 1

        yt_dlp_cmd = build_yt_dlp_cmd(deps.yt_dlp, deps.js_runtime)
        input_url = args[0]
        if "/playlist" in input_url:
            try:
                ids = subprocess.check_output(
                    [
                        *yt_dlp_cmd,
                        "--flat-playlist",
                        "--print", "id",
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
        for idx, url in enumerate(urls, 1):
            if len(urls) > 1:
                print(f"\n--- Track {idx}/{len(urls)} ---")
            sticky_artist, sticky_album = download_track(
                url, sticky_artist, sticky_album, yt_dlp_cmd=yt_dlp_cmd
            )
        return 0
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130


def entrypoint() -> None:
    raise SystemExit(main())
