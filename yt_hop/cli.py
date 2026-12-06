import argparse
import errno
import os
import stat
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from yt_hop import __version__
from yt_hop.config import (
    CONFIG_KEY_NAMES,
    SUPPORTED_OUTPUT_FORMATS,
    ConfigError,
    format_config_keys_help,
    format_config_list,
    format_config_value,
    get_key_spec,
    load_config,
    parse_config_cli_value,
    set_config_value,
    unset_config_value,
    validate_overrides,
)
from yt_hop.deps import (
    DOWNLOAD_TOOLS,
    MissingDependenciesError,
    build_yt_dlp_cmd,
    check_dependencies,
    has_js_runtime_override,
)
from yt_hop.downloader import download_track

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


def build_config_parser() -> argparse.ArgumentParser:
    keys_help = format_config_keys_help()
    key_list = ", ".join(CONFIG_KEY_NAMES)

    def add_config_arg(target: argparse.ArgumentParser, *, default: object) -> None:
        target.add_argument(
            "--config",
            dest="config_path",
            metavar="PATH",
            default=default,
            help="Operate on an alternate TOML config file instead of the default XDG path",
        )

    parser = argparse.ArgumentParser(
        prog="yt-hop config",
        description=(
            "View and manage persistent yt-hop configuration stored in config.toml "
            "(runs without requiring download tools)."
        ),
        epilog=keys_help,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add_config_arg(parser, default=None)

    subparsers = parser.add_subparsers(
        dest="config_action",
        metavar="ACTION",
        required=True,
    )

    def add_subparser(
        name: str,
        help_text: str,
        description: str,
        *,
        key_verb: str | None = None,
    ) -> argparse.ArgumentParser:
        sub = subparsers.add_parser(
            name,
            help=help_text,
            description=description,
            epilog=keys_help,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        add_config_arg(sub, default=argparse.SUPPRESS)
        if key_verb:
            sub.add_argument(
                "key",
                choices=CONFIG_KEY_NAMES,
                metavar="KEY",
                help=f"Configuration key to {key_verb} ({key_list})",
            )
        return sub

    add_subparser(
        "list",
        "Show all configuration keys with active values, sources, and descriptions",
        "Display all supported configuration keys with their active values and sources.",
    )
    add_subparser(
        "get",
        "Print the active value for a configuration key",
        "Print the active value for a single configuration key.",
        key_verb="read",
    )
    set_parser = add_subparser(
        "set",
        "Validate and persist a setting to config.toml",
        (
            "Validate and persist a setting to config.toml, creating parent "
            "directories and the file if needed."
        ),
        key_verb="set",
    )
    set_parser.add_argument(
        "value",
        nargs=argparse.REMAINDER,
        metavar="VALUE",
        help=(
            "New value to persist (for yt_dlp_args, pass a quoted string or "
            'multiple arguments; pass "" for an empty list)'
        ),
    )
    add_subparser(
        "unset",
        "Remove a persisted override so the key reverts to its default",
        "Remove a persisted override from config.toml so the key reverts to its default.",
        key_verb="unset",
    )
    return parser


def _split_config_invocation(argv: Sequence[str]) -> tuple[bool, list[str]]:
    """Route `yt-hop [--config PATH] config ...` to the config CLI parser."""
    tokens = list(argv)
    leading_config: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            return False, tokens
        if tok == "--config":
            if idx + 1 >= len(tokens):
                return False, tokens
            leading_config.extend(tokens[idx : idx + 2])
            idx += 2
            continue
        if tok.startswith("--config="):
            leading_config.append(tok)
            idx += 1
            continue
        if tok.startswith("-"):
            return False, tokens
        if tok == "config":
            return True, [*leading_config, *tokens[idx + 1 :]]
        return False, tokens
    return False, tokens


def _set_value_after_separator(
    config_argv: Sequence[str],
    value_count: int,
) -> bool:
    """Return True when argparse consumed a `--` separator before `config set` values."""
    prefix_end = len(config_argv) - value_count
    idx = 0
    while idx < prefix_end:
        tok = config_argv[idx]
        if tok == "--config":
            idx += 2
            continue
        if tok.startswith("--config="):
            idx += 1
            continue
        if tok == "--":
            return True
        idx += 1
    return False


def _parse_args(
    parser: argparse.ArgumentParser, argv: Sequence[str]
) -> tuple[argparse.Namespace | None, int]:
    try:
        return parser.parse_args(argv), 0
    except SystemExit as exc:
        return None, exc.code if isinstance(exc.code, int) else 0


def _parse_set_value_tokens(
    raw_values: Sequence[str],
    current_config_path: str | None,
) -> tuple[bool, list[str], str | None]:
    """Scan `config set` values before `--` for -h/--help and --config flags."""
    tokens = list(raw_values)
    kept: list[str] = []
    config_path = current_config_path
    config_error = False
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            kept.extend(tokens[idx + 1 :])
            break
        if tok == "--config":
            if idx + 1 >= len(tokens) or tokens[idx + 1].startswith("-"):
                config_error = True
                idx += 1
            else:
                config_path = tokens[idx + 1]
                idx += 2
            continue
        if tok.startswith("--config="):
            config_path = tok.split("=", 1)[1]
            idx += 1
            continue
        if tok in ("-h", "--help"):
            return True, [], config_path
        kept.append(tok)
        idx += 1
    if config_error:
        raise ConfigError("argument --config: expected one argument")
    return False, kept, config_path


def _run_config_command(config_argv: Sequence[str]) -> int:
    args, rc = _parse_args(build_config_parser(), config_argv)
    if args is None:
        return rc

    config_path = getattr(args, "config_path", None)
    action = args.config_action

    try:
        if action == "list":
            print(format_config_list(load_config(config_path)))
            return 0
        if action == "get":
            val = load_config(config_path).config.get_value(args.key)
            print(format_config_value(args.key, val))
            return 0
        if action == "set":
            after_sep = _set_value_after_separator(config_argv, len(args.value))
            spec = get_key_spec(args.key)
            try:
                if after_sep:
                    value_tokens = list(args.value)
                else:
                    show_help, value_tokens, config_path = _parse_set_value_tokens(
                        args.value, config_path
                    )
                    if show_help:
                        _, help_rc = _parse_args(build_config_parser(), ["set", "--help"])
                        return help_rc
                parse_config_cli_value(
                    args.key, value_tokens, strip_separator=False
                )
            except ConfigError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 2
            path, saved_val = set_config_value(
                args.key,
                value_tokens,
                config_path=config_path,
                strip_separator=False,
            )
            print(f"Set {args.key} = {spec.format_list(saved_val)} in {path}")
            return 0
        if action == "unset":
            spec = get_key_spec(args.key)
            path, removed = unset_config_value(args.key, config_path=config_path)
            default_display = spec.format_list(spec.default)
            if removed:
                print(
                    f"Unset {args.key} in {path} (reverted to default: {default_display})"
                )
            else:
                print(
                    f"{args.key} is already using its default value ({default_display})."
                )
            return 0
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 1


def _validate_output_dir_path(path: Path) -> None:
    """Validate that output_dir (or its nearest existing ancestor) is an accessible directory."""
    for candidate in (path, *path.parents):
        try:
            st = os.stat(candidate)
        except FileNotFoundError:
            try:
                lst = os.lstat(candidate)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(lst.st_mode):
                raise OSError(
                    errno.ENOENT, "Broken symbolic link", os.fspath(candidate)
                )
            continue
        if not stat.S_ISDIR(st.st_mode):
            raise NotADirectoryError(
                errno.ENOTDIR, "Not a directory", os.fspath(candidate)
            )
        return


def main(argv: Sequence[str] | None = None) -> int:
    try:
        raw_argv = list(sys.argv[1:]) if argv is None else list(argv)
        is_config_cmd, routed_argv = _split_config_invocation(raw_argv)
        if is_config_cmd:
            return _run_config_command(routed_argv)

        args, rc = _parse_args(build_parser(), routed_argv)
        if args is None:
            return rc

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
            return 2

        try:
            loaded_config = load_config(
                args.config_path, overrides=cli_overrides
            )
        except ConfigError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

        config = loaded_config.config
        output_dir_path = config.output_dir_path
        try:
            _validate_output_dir_path(output_dir_path)
        except NotADirectoryError:
            print(
                f"Error: Output directory path is not a directory: {output_dir_path}",
                file=sys.stderr,
            )
            return 1
        except OSError as exc:
            print(
                f"Error: Cannot access output directory {output_dir_path}: {exc}",
                file=sys.stderr,
            )
            return 1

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
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled.", file=sys.stderr)
        return 130


def entrypoint() -> None:
    raise SystemExit(main())
