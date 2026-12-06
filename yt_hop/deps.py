import importlib.machinery
import importlib.util
import shutil
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field

DOWNLOAD_TOOLS: tuple[str, ...] = ("yt-dlp", "curl", "ffmpeg", "js-runtime")
JS_RUNTIMES: tuple[str, ...] = ("deno", "node")

_TOOL_LABELS: dict[str, str] = {
    "yt-dlp": "yt-dlp (not found in the active Python environment or on PATH)",
    "js-runtime": "deno or node (JavaScript runtime required by yt-dlp)",
}


@dataclass(frozen=True)
class ResolvedDependencies:
    yt_dlp: tuple[str, ...] | None = None
    js_runtime: str | None = None
    executables: dict[str, str] = field(default_factory=dict)


class MissingDependenciesError(RuntimeError):
    def __init__(self, missing: Sequence[str]) -> None:
        self.missing: tuple[str, ...] = tuple(missing)
        super().__init__(format_missing_dependencies(self.missing))


def format_missing_dependencies(missing: Sequence[str]) -> str:
    return "\n".join(
        [
            "Error: Missing required external tools:",
            *(f"  - {_TOOL_LABELS.get(tool, tool)}" for tool in missing),
            "",
            "Please install the missing tools using your system package manager and try again.",
        ]
    )


def _find_safe_spec(name: str) -> importlib.machinery.ModuleSpec | None:
    """Find a module spec using the same safe-path rules as `python -P`."""
    if sys.flags.safe_path or not sys.path:
        return importlib.util.find_spec(name)
    safe_path = sys.path[1:]
    for finder in list(sys.meta_path):
        if finder is importlib.machinery.PathFinder:
            spec = finder.find_spec(name, safe_path)
        else:
            find_spec = getattr(finder, "find_spec", None)
            spec = find_spec(name, None) if find_spec is not None else None
        if spec is not None:
            return spec
    return None


def resolve_yt_dlp() -> list[str] | None:
    """Prefer yt-dlp from the active Python environment, falling back to PATH."""
    spec = _find_safe_spec("yt_dlp")
    if spec is not None and spec.origin is not None:
        return [sys.executable, "-P", "-m", "yt_dlp"]
    exe = shutil.which("yt-dlp")
    return [exe] if exe else None


def resolve_js_runtime() -> str | None:
    """Detect an available JS runtime for yt-dlp (prefers deno, then node)."""
    return next((r for r in JS_RUNTIMES if shutil.which(r)), None)


def _args_before_separator(args: Sequence[str]) -> list[str]:
    tokens = list(args)
    try:
        return tokens[: tokens.index("--")]
    except ValueError:
        return tokens


def iter_cli_flag_values(args: Sequence[str], flag: str) -> list[str]:
    """Return values passed to `--flag VALUE` or `--flag=VALUE` before `--`."""
    tokens = _args_before_separator(args)
    prefix = f"{flag}="
    values: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == flag and idx + 1 < len(tokens):
            values.append(tokens[idx + 1])
            idx += 2
            continue
        if tok.startswith(prefix):
            values.append(tok[len(prefix) :])
        idx += 1
    return values


def has_cli_flag(args: Sequence[str], *flags: str) -> bool:
    """Return True when any of the given CLI flags appear before `--`."""
    prefixes = tuple(f"{flag}=" for flag in flags)
    return any(
        arg in flags or arg.startswith(prefixes)
        for arg in _args_before_separator(args)
    )


def has_active_cli_flag(
    args: Sequence[str], enable_flag: str, disable_flag: str
) -> bool:
    """Return True when enable_flag is active (not overridden by disable_flag) before `--`."""
    active = False
    prefix = f"{enable_flag}="
    for arg in _args_before_separator(args):
        if arg == enable_flag or arg.startswith(prefix):
            active = True
        elif arg == disable_flag:
            active = False
    return active


def has_js_runtime_override(args: Sequence[str]) -> bool:
    """Return True when yt-dlp args explicitly override JS runtime selection."""
    return has_cli_flag(args, "--js-runtimes", "--no-js-runtimes")


def build_yt_dlp_cmd(
    yt_dlp_cmd: Sequence[str] | None = None,
    js_runtime: str | None = None,
    *,
    cookies_from_browser: str = "",
    extra_args: Sequence[str] = (),
) -> list[str]:
    cmd = (
        list(yt_dlp_cmd)
        if yt_dlp_cmd is not None
        else (resolve_yt_dlp() or ["yt-dlp"])
    )
    if not has_js_runtime_override(extra_args):
        runtime = js_runtime if js_runtime is not None else resolve_js_runtime()
        if runtime:
            cmd += ["--js-runtimes", runtime]
    if not has_cli_flag(extra_args, "--remote-components", "--no-remote-components"):
        cmd += ["--remote-components", "ejs:github"]
    cmd.extend(extra_args)
    if cookies_from_browser:
        cmd += ["--cookies-from-browser", cookies_from_browser]
    return cmd


def check_dependencies(
    required: Sequence[str] = DOWNLOAD_TOOLS,
) -> ResolvedDependencies:
    """Read-only probe for the specified tools; raises MissingDependenciesError if any are missing."""
    yt_dlp: tuple[str, ...] | None = None
    js_runtime: str | None = None
    executables: dict[str, str] = {}
    missing: list[str] = []

    for tool in dict.fromkeys(required):
        if tool == "yt-dlp":
            resolved = resolve_yt_dlp()
            if resolved is None:
                missing.append(tool)
            else:
                yt_dlp = tuple(resolved)
        elif tool == "js-runtime":
            runtime = resolve_js_runtime()
            if runtime is None:
                missing.append(tool)
            else:
                js_runtime = runtime
        else:
            path = shutil.which(tool)
            if path is None:
                missing.append(tool)
            else:
                executables[tool] = path

    if missing:
        raise MissingDependenciesError(missing)

    return ResolvedDependencies(
        yt_dlp=yt_dlp,
        js_runtime=js_runtime,
        executables=executables,
    )
