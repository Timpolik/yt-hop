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
    "curl": "curl",
    "ffmpeg": "ffmpeg",
    "ffprobe": "ffprobe",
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
    lines = ["Error: Missing required external tools:"]
    for tool in missing:
        label = _TOOL_LABELS.get(tool, tool)
        lines.append(f"  - {label}")
    lines.append("")
    lines.append(
        "Please install the missing tools using your system package manager and try again."
    )
    return "\n".join(lines)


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
    if exe:
        return [exe]
    return None


def resolve_js_runtime() -> str | None:
    """Detect an available JS runtime for yt-dlp (prefers deno, then node)."""
    for runtime in JS_RUNTIMES:
        if shutil.which(runtime):
            return runtime
    return None


def _has_cli_flag(args: Sequence[str], *flags: str) -> bool:
    for arg in args:
        for flag in flags:
            if arg == flag or arg.startswith(f"{flag}="):
                return True
    return False


def has_js_runtime_override(args: Sequence[str]) -> bool:
    """Return True when yt-dlp args explicitly override JS runtime selection."""
    return _has_cli_flag(args, "--js-runtimes", "--no-js-runtimes")


def build_yt_dlp_cmd(
    yt_dlp_cmd: Sequence[str] | None = None,
    js_runtime: str | None = None,
    *,
    cookies_from_browser: str = "",
    extra_args: Sequence[str] = (),
) -> list[str]:
    base = (
        list(yt_dlp_cmd)
        if yt_dlp_cmd is not None
        else (resolve_yt_dlp() or ["yt-dlp"])
    )
    extra = list(extra_args)
    cmd = [*base]
    if not has_js_runtime_override(extra):
        runtime = js_runtime if js_runtime is not None else resolve_js_runtime()
        if runtime:
            cmd += ["--js-runtimes", runtime]
    if not _has_cli_flag(extra, "--remote-components", "--no-remote-components"):
        cmd += ["--remote-components", "ejs:github"]
    if extra:
        cmd += extra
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
    seen: set[str] = set()

    for tool in required:
        if tool in seen:
            continue
        seen.add(tool)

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
