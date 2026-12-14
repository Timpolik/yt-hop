import argparse
import errno
import os
import stat
import sys
from collections.abc import Sequence
from pathlib import Path

from yt_hop import __version__
from yt_hop.config import (
    SUPPORTED_OUTPUT_FORMATS,
    Config,
    ConfigError,
    load_config,
    validate_overrides,
)
from yt_hop.config_cli import run_config_command, split_config_invocation
from yt_hop.deps import (
    DOWNLOAD_TOOLS,
    MissingDependenciesError,
    build_yt_dlp_cmd,
    check_dependencies,
    has_js_runtime_override,
)
from yt_hop.downloader import download_track
from yt_hop.extract import fetch_playlist_urls

_EPILOG = """\
configuration subcommands:
  yt-hop config list                     Show all keys, active values, sources, and descriptions
  yt-hop config get <key>                Print the active value for a config key
  yt-hop config set <key> <value>        Validate and persist a setting to config.toml
  yt-hop config unset <key>              Remove a persisted override and revert to its default
  Run `yt-hop config --help` to see all supported configuration keys.

examples:
  yt-hop "https://www.youtube.com/watch?v=VIDEO_ID"
  yt-hop -o ~/Music/Other -f mp3 -b 320k "https://www.youtube.com/watch?v=VIDEO_ID"
  yt-hop --cookies-from-browser firefox "https://music.youtube.com/playlist?list=PLAYLIST_ID"

interactive metadata prompts:
  Press Enter to keep the [default] value, or enter "-" to clear a field.
  Artist and Album carry over across playlist tracks.

exit codes:
  0    Success (or --help / --version)
  1    Missing required external tools, invalid configuration, or fatal runtime error
  2    Invalid CLI arguments
  130  Cancelled by user (Ctrl+C)"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="yt-hop",
        description=(
            "Download audio from YouTube and YouTube Music with automatic CDN "
            "failover, full-speed chunked downloads, native stream copy, "
            "configurable output formats, and interactive metadata tagging."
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
        "-o",
        "--output-dir",
        metavar="DIR",
        default=None,
        help="Override the output root directory for this run without modifying config.toml",
    )
    parser.add_argument(
        "-f",
        "--format",
        dest="output_format",
        type=lambda value: value.strip().lower(),
        choices=SUPPORTED_OUTPUT_FORMATS,
        default=None,
        help="Override output audio format for this run (m4a, mp3, or opus)",
    )
    parser.add_argument(
        "-b",
        "--bitrate",
        dest="audio_bitrate",
        metavar="RATE",
        default=None,
        help=(
            "Override target audio bitrate for this run ('auto' or e.g. 96k, 128k, "
            "192k, 256k, 320k); matching native streams are copied when target >= source "
            "and re-encoded only when lower"
        ),
    )
    parser.add_argument(
        "--cookies-from-browser",
        metavar="BROWSER",
        default=None,
        help=(
            "Override browser (or browser:profile) to read YouTube cookies from for "
            'this run (pass "" to disable configured browser cookies)'
        ),
    )
    parser.add_argument(
        "--config",
        dest="config_path",
        metavar="PATH",
        default=None,
        help="Use an alternate TOML config file instead of the default XDG path",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def _validate_output_dir_path(path: Path) -> None:
    """Validate that output_dir (or its nearest existing ancestor) is an accessible directory."""
    # Walk up to the nearest existing ancestor so invalid paths or broken symlinks fail before dependency checks.
    for candidate in (path, *path.parents):
        try:
            path_stat = os.stat(candidate)
        except FileNotFoundError:
            try:
                link_stat = os.lstat(candidate)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(link_stat.st_mode):
                raise OSError(
                    errno.ENOENT, "Broken symbolic link", os.fspath(candidate)
                )
            continue
        if not stat.S_ISDIR(path_stat.st_mode):
            raise NotADirectoryError(
                errno.ENOTDIR, "Not a directory", os.fspath(candidate)
            )
        return


def _load_validated_config(args: argparse.Namespace) -> tuple[Config | None, int]:
    raw_overrides = {
        "output_dir": args.output_dir,
        "output_format": args.output_format,
        "audio_bitrate": args.audio_bitrate,
        "cookies_from_browser": args.cookies_from_browser,
    }
    try:
        cli_overrides = validate_overrides(raw_overrides)
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return None, 2

    try:
        config = load_config(args.config_path, overrides=cli_overrides).config
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return None, 1

    output_dir_path = config.output_dir_path
    try:
        _validate_output_dir_path(output_dir_path)
    except NotADirectoryError:
        print(
            f"Error: Output directory path is not a directory: {output_dir_path}",
            file=sys.stderr,
        )
        return None, 1
    except OSError as exc:
        print(
            f"Error: Cannot access output directory {output_dir_path}: {exc}",
            file=sys.stderr,
        )
        return None, 1

    return config, 0


def _run_downloads(
    urls: Sequence[str],
    yt_dlp_cmd: Sequence[str],
    config: Config,
) -> int:
    sticky_artist = ""
    sticky_album = ""
    succeeded = 0
    for idx, url in enumerate(urls, 1):
        if len(urls) > 1:
            print(f"\n--- Track {idx}/{len(urls)} ---")
        result = download_track(
            url,
            sticky_artist,
            sticky_album,
            yt_dlp_cmd=yt_dlp_cmd,
            config=config,
        )
        sticky_artist = result.artist
        sticky_album = result.album
        if result.succeeded:
            succeeded += 1
    return 1 if urls and succeeded == 0 else 0


def main(argv: Sequence[str] | None = None) -> int:
    try:
        raw_argv = list(sys.argv[1:]) if argv is None else list(argv)
        is_config_cmd, routed_argv = split_config_invocation(raw_argv)
        if is_config_cmd:
            return run_config_command(routed_argv)

        try:
            args = build_parser().parse_args(routed_argv)
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else 0

        config, config_exit_code = _load_validated_config(args)
        if config is None:
            return config_exit_code

        required_tools = (
            tuple(tool for tool in DOWNLOAD_TOOLS if tool != "js-runtime")
            if has_js_runtime_override(config.yt_dlp_args)
            else DOWNLOAD_TOOLS
        )
        try:
            deps = check_dependencies(required_tools)
        except MissingDependenciesError as exc:
            print(exc, file=sys.stderr)
            return 1

        yt_dlp_cmd = build_yt_dlp_cmd(
            deps.yt_dlp,
            deps.js_runtime,
            cookies_from_browser=config.cookies_from_browser,
            extra_args=config.yt_dlp_args,
        )
        input_url = args.url
        if "/playlist" in input_url:
            urls = fetch_playlist_urls(input_url, yt_dlp_cmd=yt_dlp_cmd)
            if urls is None:
                print(
                    f"ERROR: Failed to fetch playlist: {input_url}",
                    file=sys.stderr,
                )
                return 1
            print(f"Found {len(urls)} tracks in playlist.")
        else:
            urls = [input_url]

        return _run_downloads(urls, yt_dlp_cmd, config)
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled.", file=sys.stderr)
        return 130


def entrypoint() -> None:
    raise SystemExit(main())
