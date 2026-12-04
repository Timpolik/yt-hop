from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import re
import shlex
import stat
import tempfile
import tomllib
from types import MappingProxyType
from typing import Any

DEFAULT_OUTPUT_DIR = "~/Music/Yt-Hop"
DEFAULT_OUTPUT_FORMAT = "m4a"
SUPPORTED_OUTPUT_FORMATS: tuple[str, ...] = ("m4a", "mp3", "opus")
DEFAULT_AUDIO_BITRATE = "auto"
DEFAULT_COOKIES_FROM_BROWSER = ""
DEFAULT_CONNECT_TIMEOUT = 2
DEFAULT_CHUNK_SIZE_MIB = 10
DEFAULT_YT_DLP_ARGS: tuple[str, ...] = ()

_BITRATE_RE = re.compile(r"^([1-9][0-9]*)([kKmM])$")


class ConfigError(ValueError):
    """Raised when configuration loading, validation, or persistence fails."""


def _reject_invalid_utf8(key: str, value: str) -> None:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ConfigError(
            f"Invalid value for '{key}': contains invalid UTF-8 characters."
        ) from exc


def _validate_output_dir(value: Any) -> str:
    if not isinstance(value, str):
        raise ConfigError(
            "Invalid value for 'output_dir': expected a non-empty directory path string."
        )
    cleaned = value.strip()
    if not cleaned or any(ch in cleaned for ch in ("\x00", "\n", "\r")):
        raise ConfigError(
            "Invalid value for 'output_dir': expected a non-empty directory path string."
        )
    _reject_invalid_utf8("output_dir", cleaned)
    return cleaned


def _validate_output_format(value: Any) -> str:
    if not isinstance(value, str):
        choices = ", ".join(SUPPORTED_OUTPUT_FORMATS)
        raise ConfigError(
            f"Invalid value for 'output_format': expected one of {choices}."
        )
    cleaned = value.strip().lower()
    if cleaned not in SUPPORTED_OUTPUT_FORMATS:
        choices = ", ".join(SUPPORTED_OUTPUT_FORMATS)
        raise ConfigError(
            f"Invalid value for 'output_format' ({value!r}): expected one of {choices}."
        )
    return cleaned


def _validate_audio_bitrate(value: Any) -> str:
    if not isinstance(value, str):
        raise ConfigError(
            "Invalid value for 'audio_bitrate': expected 'auto' or a bitrate "
            "such as '96k', '128k', '192k', '256k', or '320k'."
        )
    cleaned = value.strip()
    if cleaned.lower() == "auto":
        return "auto"
    match = _BITRATE_RE.match(cleaned)
    if not match:
        raise ConfigError(
            f"Invalid value for 'audio_bitrate' ({value!r}): expected 'auto' or a "
            "bitrate such as '96k', '128k', '192k', '256k', or '320k'."
        )
    digits, unit = match.groups()
    normalized_unit = "k" if unit.lower() == "k" else "M"
    return f"{digits}{normalized_unit}"


def normalize_audio_bitrate(value: Any) -> str:
    """Validate and return canonical audio_bitrate ('auto', '128k', '1M', ...)."""
    return _validate_audio_bitrate(value)


def parse_bitrate_kbps(bitrate: str) -> float | None:
    """Return target bitrate in kbps, or None for 'auto'."""
    normalized = normalize_audio_bitrate(bitrate)
    if normalized == "auto":
        return None
    if normalized.endswith("k"):
        return float(int(normalized[:-1]))
    return float(int(normalized[:-1]) * 1000)


def _validate_cookies_from_browser(value: Any) -> str:
    if not isinstance(value, str):
        raise ConfigError(
            "Invalid value for 'cookies_from_browser': expected a browser name "
            "string (or empty string to disable)."
        )
    cleaned = value.strip()
    if any(ch in cleaned for ch in ("\x00", "\n", "\r")):
        raise ConfigError(
            "Invalid value for 'cookies_from_browser': contains invalid control characters."
        )
    if cleaned.startswith("-"):
        raise ConfigError(
            "Invalid value for 'cookies_from_browser': browser specification cannot start with '-'."
        )
    _reject_invalid_utf8("cookies_from_browser", cleaned)
    return cleaned


def _validate_positive_int(key: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConfigError(
            f"Invalid value for '{key}' ({value!r}): expected a positive integer (>= 1)."
        )
    return value


def _validate_connect_timeout(value: Any) -> int:
    return _validate_positive_int("connect_timeout", value)


def _validate_chunk_size_mib(value: Any) -> int:
    return _validate_positive_int("chunk_size_mib", value)


def _validate_yt_dlp_args(value: Any) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise ConfigError(
            "Invalid value for 'yt_dlp_args': expected a list of strings, "
            'e.g. ["--proxy", "socks5://127.0.0.1:1080"].'
        )
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str) or "\x00" in item:
            raise ConfigError(
                "Invalid value for 'yt_dlp_args': every element must be a valid string."
            )
        if item == "--":
            raise ConfigError(
                "Invalid value for 'yt_dlp_args': '--' cannot be included because "
                "yt-hop appends extraction flags and '--' before the URL."
            )
        _reject_invalid_utf8("yt_dlp_args", item)
        cleaned.append(item)
    return tuple(cleaned)


def _strip_leading_separator(raw_values: Sequence[str]) -> list[str]:
    values = list(raw_values)
    if values and values[0] == "--":
        values = values[1:]
    return values


def _extract_single_cli_value(key: str, raw_values: Sequence[str]) -> str:
    values = list(raw_values)
    if not values:
        raise ConfigError(f"Missing value for '{key}'.")
    if len(values) > 1:
        raise ConfigError(
            f"Expected a single value for '{key}', got {len(values)} arguments."
        )
    return values[0]


def _parse_cli_str(
    key: str, validator: Callable[[Any], str]
) -> Callable[[Sequence[str]], str]:
    def _parse(raw_values: Sequence[str]) -> str:
        return validator(_extract_single_cli_value(key, raw_values))

    return _parse


def _parse_cli_positive_int(
    key: str, validator: Callable[[Any], int]
) -> Callable[[Sequence[str]], int]:
    def _parse(raw_values: Sequence[str]) -> int:
        raw = _extract_single_cli_value(key, raw_values).strip()
        try:
            parsed = int(raw)
        except ValueError as exc:
            raise ConfigError(
                f"Invalid value for '{key}' ({raw!r}): expected a positive integer (>= 1)."
            ) from exc
        return validator(parsed)

    return _parse


def _parse_cli_yt_dlp_args(raw_values: Sequence[str]) -> tuple[str, ...]:
    values = list(raw_values)
    if not values:
        raise ConfigError(
            "Missing value for 'yt_dlp_args'. Pass a quoted argument string, "
            'multiple arguments, or "" to set an empty list.'
        )
    if len(values) == 1:
        try:
            tokens = shlex.split(values[0])
        except ValueError as exc:
            raise ConfigError(
                f"Invalid shell syntax for 'yt_dlp_args': {exc}"
            ) from exc
        return _validate_yt_dlp_args(tokens)
    return _validate_yt_dlp_args(values)


def _format_scalar(value: Any) -> str:
    return str(value)


def _format_optional_str_for_list(value: Any) -> str:
    return value if value else "(disabled)"


def _format_yt_dlp_args_cli(value: Any) -> str:
    return shlex.join(value)


def _format_yt_dlp_args_list(value: Any) -> str:
    return shlex.join(value) if value else "[]"


@dataclass(frozen=True)
class ConfigKeySpec:
    name: str
    default: Any
    description: str
    comment_lines: tuple[str, ...]
    value_hint: str
    validate: Callable[[Any], Any]
    parse_cli: Callable[[Sequence[str]], Any]
    format_cli: Callable[[Any], str]
    format_list: Callable[[Any], str]


CONFIG_SPECS: tuple[ConfigKeySpec, ...] = (
    ConfigKeySpec(
        name="output_dir",
        default=DEFAULT_OUTPUT_DIR,
        description="Root directory for saved <Artist>/<Title>.<ext> files (~ expanded)",
        comment_lines=(
            "Root directory for saved <Artist>/<Title>.<ext> files (~ is expanded)",
        ),
        value_hint="PATH",
        validate=_validate_output_dir,
        parse_cli=_parse_cli_str("output_dir", _validate_output_dir),
        format_cli=_format_scalar,
        format_list=_format_scalar,
    ),
    ConfigKeySpec(
        name="output_format",
        default=DEFAULT_OUTPUT_FORMAT,
        description="Output audio format: m4a, mp3, or opus",
        comment_lines=(
            'Output audio format: "m4a", "mp3", or "opus"',
        ),
        value_hint="m4a|mp3|opus",
        validate=_validate_output_format,
        parse_cli=_parse_cli_str("output_format", _validate_output_format),
        format_cli=_format_scalar,
        format_list=_format_scalar,
    ),
    ConfigKeySpec(
        name="audio_bitrate",
        default=DEFAULT_AUDIO_BITRATE,
        description=(
            "Target bitrate ('auto' or e.g. 96k, 128k, 192k, 256k, 320k); "
            "native streams copy when target >= source"
        ),
        comment_lines=(
            'Target audio bitrate: "auto" (copy native stream; fallback 128k m4a, 192k mp3, 160k opus)',
            'or an explicit rate such as "96k", "128k", "192k", "256k", "320k".',
            "Matching native streams are copied when target >= source and re-encoded only when lower.",
        ),
        value_hint="auto|RATE",
        validate=_validate_audio_bitrate,
        parse_cli=_parse_cli_str("audio_bitrate", _validate_audio_bitrate),
        format_cli=_format_scalar,
        format_list=_format_scalar,
    ),
    ConfigKeySpec(
        name="cookies_from_browser",
        default=DEFAULT_COOKIES_FROM_BROWSER,
        description="Browser (or browser:profile) to read YouTube cookies from (empty to disable)",
        comment_lines=(
            'Browser (or browser:profile) to read YouTube cookies from, e.g. "firefox" or "chrome"',
            'Leave empty ("") to disable browser cookies.',
        ),
        value_hint="BROWSER",
        validate=_validate_cookies_from_browser,
        parse_cli=_parse_cli_str(
            "cookies_from_browser", _validate_cookies_from_browser
        ),
        format_cli=_format_scalar,
        format_list=_format_optional_str_for_list,
    ),
    ConfigKeySpec(
        name="connect_timeout",
        default=DEFAULT_CONNECT_TIMEOUT,
        description="Per-host curl connection timeout in seconds (positive integer)",
        comment_lines=(
            "Per-host curl connection timeout in seconds (positive integer)",
        ),
        value_hint="SECONDS",
        validate=_validate_connect_timeout,
        parse_cli=_parse_cli_positive_int(
            "connect_timeout", _validate_connect_timeout
        ),
        format_cli=_format_scalar,
        format_list=_format_scalar,
    ),
    ConfigKeySpec(
        name="chunk_size_mib",
        default=DEFAULT_CHUNK_SIZE_MIB,
        description="HTTP Range download chunk size in MiB (positive integer)",
        comment_lines=(
            "HTTP Range download chunk size in MiB (positive integer)",
        ),
        value_hint="MIB",
        validate=_validate_chunk_size_mib,
        parse_cli=_parse_cli_positive_int(
            "chunk_size_mib", _validate_chunk_size_mib
        ),
        format_cli=_format_scalar,
        format_list=_format_scalar,
    ),
    ConfigKeySpec(
        name="yt_dlp_args",
        default=DEFAULT_YT_DLP_ARGS,
        description="Extra advanced CLI arguments passed to yt-dlp",
        comment_lines=(
            'Extra advanced CLI arguments passed to yt-dlp, e.g. ["--proxy", "socks5://127.0.0.1:1080"]',
        ),
        value_hint="ARGS...",
        validate=_validate_yt_dlp_args,
        parse_cli=_parse_cli_yt_dlp_args,
        format_cli=_format_yt_dlp_args_cli,
        format_list=_format_yt_dlp_args_list,
    ),
)

CONFIG_SPECS_BY_NAME: Mapping[str, ConfigKeySpec] = MappingProxyType(
    {spec.name: spec for spec in CONFIG_SPECS}
)
CONFIG_KEY_NAMES: tuple[str, ...] = tuple(spec.name for spec in CONFIG_SPECS)


def get_key_spec(key: str) -> ConfigKeySpec:
    spec = CONFIG_SPECS_BY_NAME.get(key)
    if spec is None:
        valid = ", ".join(CONFIG_KEY_NAMES)
        raise ConfigError(
            f"Unknown configuration key: {key!r}. Valid keys: {valid}"
        )
    return spec


@dataclass(frozen=True)
class Config:
    output_dir: str = DEFAULT_OUTPUT_DIR
    output_format: str = DEFAULT_OUTPUT_FORMAT
    audio_bitrate: str = DEFAULT_AUDIO_BITRATE
    cookies_from_browser: str = DEFAULT_COOKIES_FROM_BROWSER
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT
    chunk_size_mib: int = DEFAULT_CHUNK_SIZE_MIB
    yt_dlp_args: tuple[str, ...] = DEFAULT_YT_DLP_ARGS

    @property
    def output_dir_path(self) -> Path:
        return Path(self.output_dir).expanduser()

    @property
    def chunk_size_bytes(self) -> int:
        return self.chunk_size_mib << 20

    def get_value(self, key: str) -> Any:
        get_key_spec(key)
        return getattr(self, key)


@dataclass(frozen=True)
class LoadedConfig:
    config: Config
    path: Path
    exists: bool
    file_overrides: Mapping[str, Any]
    cli_overrides: Mapping[str, Any]

    def source_for(self, key: str) -> str:
        get_key_spec(key)
        if key in self.cli_overrides:
            return "cli"
        if key in self.file_overrides:
            return "config"
        return "default"


def get_config_path(config_path: str | os.PathLike[str] | None = None) -> Path:
    """Resolve the active config.toml path (explicit path or XDG config home)."""
    if config_path is not None:
        raw = os.fspath(config_path)
        if not raw.strip() or "\x00" in raw:
            raise ConfigError("Config file path cannot be empty.")
        return Path(raw).expanduser()

    xdg_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg_home:
        xdg_path = Path(xdg_home).expanduser()
        if xdg_path.is_absolute():
            return xdg_path / "yt-hop" / "config.toml"

    return Path.home() / ".config" / "yt-hop" / "config.toml"


def _read_config_file(path: Path) -> dict[str, Any]:
    if path.is_dir():
        raise ConfigError(f"Config path is a directory, not a file: {path}")
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Failed to read config file {path}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ConfigError(
            f"Config file {path} is not valid UTF-8: {exc}"
        ) from exc

    try:
        raw_data = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML syntax in {path}: {exc}") from exc

    unknown_keys = [key for key in raw_data if key not in CONFIG_SPECS_BY_NAME]
    if unknown_keys:
        valid = ", ".join(CONFIG_KEY_NAMES)
        unknown_list = ", ".join(unknown_keys)
        raise ConfigError(
            f"Unknown configuration key(s) in {path}: {unknown_list}. "
            f"Valid keys: {valid}"
        )

    validated: dict[str, Any] = {}
    for key, value in raw_data.items():
        spec = CONFIG_SPECS_BY_NAME[key]
        try:
            validated[key] = spec.validate(value)
        except ConfigError as exc:
            raise ConfigError(f"In {path}: {exc}") from exc
    return validated


def validate_overrides(overrides: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate a mapping of runtime/CLI overrides, ignoring None values."""
    validated: dict[str, Any] = {}
    if not overrides:
        return validated
    for key, value in overrides.items():
        spec = get_key_spec(key)
        if value is None:
            continue
        validated[key] = spec.validate(value)
    return validated


def _probe_config_file(path: Path) -> bool:
    """Return True if path exists, False if absent; raise ConfigError on broken symlinks or OS access errors."""
    try:
        lstat = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ConfigError(f"Cannot access config file {path}: {exc}") from exc

    if stat.S_ISLNK(lstat.st_mode):
        try:
            os.stat(path)
        except FileNotFoundError as exc:
            raise ConfigError(f"Config file is a broken symlink: {path}") from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ConfigError(f"Config file is a broken symlink: {path}") from exc
            raise ConfigError(f"Cannot access config file {path}: {exc}") from exc
    return True


def load_config(
    config_path: str | os.PathLike[str] | None = None,
    *,
    overrides: Mapping[str, Any] | None = None,
) -> LoadedConfig:
    """Load config from TOML file (if present) and apply optional runtime overrides."""
    explicit = config_path is not None
    path = get_config_path(config_path)

    if _probe_config_file(path):
        exists = True
        file_overrides = _read_config_file(path)
    else:
        if explicit:
            raise ConfigError(f"Config file not found: {path}")
        exists = False
        file_overrides = {}

    cli_overrides = validate_overrides(overrides)
    merged: dict[str, Any] = {spec.name: spec.default for spec in CONFIG_SPECS}
    merged.update(file_overrides)
    merged.update(cli_overrides)

    return LoadedConfig(
        config=Config(**merged),
        path=path,
        exists=exists,
        file_overrides=MappingProxyType(file_overrides),
        cli_overrides=MappingProxyType(cli_overrides),
    )


def _format_toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _format_toml_value(value: Any) -> str:
    if isinstance(value, str):
        return _format_toml_string(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (list, tuple)):
        items = ", ".join(_format_toml_string(item) for item in value)
        return f"[{items}]"
    raise TypeError(f"Unsupported TOML value type: {type(value).__name__}")


def format_config_toml(overrides: Mapping[str, Any] | None = None) -> str:
    """Render config.toml in sshd_config style (commented defaults + active overrides)."""
    active = overrides or {}
    lines = [
        "# yt-hop configuration",
        "# Uncomment and edit a setting to override its built-in default,",
        "# or manage values with `yt-hop config set/get/unset/list`.",
    ]
    for spec in CONFIG_SPECS:
        lines.append("")
        for comment in spec.comment_lines:
            lines.append(f"# {comment}")
        if spec.name in active:
            lines.append(f"{spec.name} = {_format_toml_value(active[spec.name])}")
        else:
            lines.append(f"# {spec.name} = {_format_toml_value(spec.default)}")
    return "\n".join(lines) + "\n"


def _write_atomic_text(path: Path, content: str) -> None:
    target = path.resolve() if path.is_symlink() else path
    tmp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(content)
            tmp_file.flush()
        os.replace(tmp_path, target)
    except BaseException as exc:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        if isinstance(exc, OSError):
            raise ConfigError(f"Failed to write config file {path}: {exc}") from exc
        raise


def parse_config_cli_value(
    key: str,
    raw_values: Sequence[str],
    *,
    strip_separator: bool = True,
) -> Any:
    """Parse and validate CLI value token(s) for a configuration key."""
    spec = get_key_spec(key)
    tokens = (
        _strip_leading_separator(raw_values)
        if strip_separator
        else list(raw_values)
    )
    return spec.parse_cli(tokens)


def set_config_value(
    key: str,
    raw_values: Sequence[str],
    *,
    config_path: str | os.PathLike[str] | None = None,
    strip_separator: bool = True,
) -> tuple[Path, Any]:
    """Validate and persist a configuration key to config.toml."""
    parsed_value = parse_config_cli_value(
        key, raw_values, strip_separator=strip_separator
    )
    path = get_config_path(config_path)
    existing = _read_config_file(path) if _probe_config_file(path) else {}
    existing[key] = parsed_value
    _write_atomic_text(path, format_config_toml(existing))
    return path, parsed_value


def unset_config_value(
    key: str,
    *,
    config_path: str | os.PathLike[str] | None = None,
) -> tuple[Path, bool]:
    """Remove a persisted key override so it reverts to its built-in default."""
    get_key_spec(key)
    loaded = load_config(config_path)
    if key not in loaded.file_overrides:
        return loaded.path, False
    updated = dict(loaded.file_overrides)
    del updated[key]
    _write_atomic_text(loaded.path, format_config_toml(updated))
    return loaded.path, True


def format_config_value(key: str, value: Any) -> str:
    """Format a setting's value for `yt-hop config get`."""
    return get_key_spec(key).format_cli(value)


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
    val_width = max(len(val) for val in rendered_values.values())
    for spec in CONFIG_SPECS:
        val_str = rendered_values[spec.name]
        source = loaded.source_for(spec.name)
        lines.append(
            f"{spec.name:<{key_width}}  = {val_str:<{val_width}}  [{source}]"
        )
        lines.append(f"  {spec.description}")
    return "\n".join(lines)
