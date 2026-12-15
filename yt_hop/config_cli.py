import argparse
import sys
from collections.abc import Sequence
from typing import Any

from yt_hop.config import (
    CONFIG_KEY_NAMES,
    CONFIG_SPECS,
    CONFIG_SPECS_BY_NAME,
    ConfigError,
    LoadedConfig,
    load_config,
    parse_config_cli_value,
    save_config_value,
    unset_config_value,
)


def format_config_value(key: str, value: Any) -> str:
    """Format a setting's value for `yt-hop config get`."""
    return CONFIG_SPECS_BY_NAME[key].format_cli(value)


def format_config_keys_help() -> str:
    """Build a human-readable list of supported config keys for --help text."""
    width = max(len(spec.name) for spec in CONFIG_SPECS)
    lines = ["configuration keys:"]
    for spec in CONFIG_SPECS:
        default_display = spec.format_list(spec.default)
        lines.append(
            f"  {spec.name:<{width}}  {spec.description} (default: {default_display})"
        )
    return "\n".join(lines)


def format_config_list(loaded: LoadedConfig) -> str:
    """Format all configuration keys with active values, sources, and descriptions."""
    status = "exists" if loaded.exists else "not created yet"
    lines = [f"Config file: {loaded.path} ({status})", ""]
    key_width = max(len(spec.name) for spec in CONFIG_SPECS)
    rendered_values = {
        spec.name: spec.format_list(loaded.config.get_value(spec.name))
        for spec in CONFIG_SPECS
    }
    value_width = max(len(value) for value in rendered_values.values())
    for spec in CONFIG_SPECS:
        formatted_value = rendered_values[spec.name]
        source = loaded.source_for(spec.name)
        lines.append(
            f"{spec.name:<{key_width}}  = {formatted_value:<{value_width}}  [{source}]"
        )
        lines.append(f"  {spec.description}")
    return "\n".join(lines)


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
        # SUPPRESS keeps subparser --config from overwriting a leading 'yt-hop --config PATH config ...' value.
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


def split_config_invocation(argv: Sequence[str]) -> tuple[bool, list[str]]:
    """Route `yt-hop [--config PATH] config ...` to the config CLI parser."""
    tokens = list(argv)
    leading_config: list[str] = []
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        if token == "--":
            return False, tokens
        if token == "--config":
            if idx + 1 >= len(tokens):
                return False, tokens
            leading_config.extend(tokens[idx : idx + 2])
            idx += 2
            continue
        if token.startswith("--config="):
            leading_config.append(token)
            idx += 1
            continue
        if token.startswith("-"):
            return False, tokens
        if token == "config":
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
        token = config_argv[idx]
        if token == "--config":
            idx += 2
            continue
        if token.startswith("--config="):
            idx += 1
            continue
        if token == "--":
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
        token = tokens[idx]
        if token == "--":
            kept.extend(tokens[idx + 1 :])
            break
        if token == "--config":
            if idx + 1 >= len(tokens) or tokens[idx + 1].startswith("-"):
                # Defer missing-argument errors until after scanning so a trailing -h/--help still displays help.
                config_error = True
                idx += 1
            else:
                config_path = tokens[idx + 1]
                idx += 2
            continue
        if token.startswith("--config="):
            config_path = token.split("=", 1)[1]
            idx += 1
            continue
        if token in ("-h", "--help"):
            return True, [], config_path
        kept.append(token)
        idx += 1
    if config_error:
        raise ConfigError("argument --config: expected one argument")
    return False, kept, config_path


def _run_config_set(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    config_argv: Sequence[str],
) -> int:
    config_path = args.config_path
    after_sep = _set_value_after_separator(config_argv, len(args.value))
    spec = CONFIG_SPECS_BY_NAME[args.key]
    try:
        if after_sep:
            value_tokens = list(args.value)
        else:
            show_help, value_tokens, config_path = _parse_set_value_tokens(
                args.value, config_path
            )
            if show_help:
                _, help_exit_code = _parse_args(parser, ["set", "--help"])
                return help_exit_code
        parsed_value = parse_config_cli_value(args.key, value_tokens)
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    path, saved_value = save_config_value(
        args.key, parsed_value, config_path=config_path
    )
    print(f"Set {args.key} = {spec.format_list(saved_value)} in {path}")
    return 0


def run_config_command(config_argv: Sequence[str]) -> int:
    parser = build_config_parser()
    args, exit_code = _parse_args(parser, config_argv)
    if args is None:
        return exit_code

    config_path = args.config_path
    action = args.config_action

    try:
        if action == "list":
            print(format_config_list(load_config(config_path)))
            return 0
        if action == "get":
            value = load_config(config_path).config.get_value(args.key)
            print(format_config_value(args.key, value))
            return 0
        if action == "set":
            return _run_config_set(parser, args, config_argv)
        spec = CONFIG_SPECS_BY_NAME[args.key]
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
