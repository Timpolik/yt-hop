import importlib
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from yt_hop.deps import (
    DOWNLOAD_TOOLS,
    MissingDependenciesError,
    _find_safe_spec,
    build_yt_dlp_cmd,
    check_dependencies,
    has_active_cli_flag,
    has_cli_flag,
    has_js_runtime_override,
    iter_cli_flag_values,
    resolve_js_runtime,
    resolve_yt_dlp,
)


def _flags_with_safe_path(safe_path: bool) -> SimpleNamespace:
    attrs = {
        name: getattr(sys.flags, name)
        for name in dir(sys.flags)
        if not name.startswith("_") and not callable(getattr(sys.flags, name))
    }
    attrs["safe_path"] = safe_path
    return SimpleNamespace(**attrs)


class ResolveYtDlpTests(unittest.TestCase):
    def test_resolves_module_or_path_fallback(self) -> None:
        cases = (
            (
                "prefers_active_module",
                SimpleNamespace(origin="/venv/site-packages/yt_dlp/__init__.py"),
                "/usr/bin/yt-dlp",
                [sys.executable, "-P", "-m", "yt_dlp"],
            ),
            ("falls_back_to_path", None, "/usr/bin/yt-dlp", ["/usr/bin/yt-dlp"]),
            (
                "ignores_namespace_pkg",
                SimpleNamespace(origin=None),
                "/usr/bin/yt-dlp",
                ["/usr/bin/yt-dlp"],
            ),
            ("returns_none_when_absent", None, None, None),
        )
        for name, spec, which_val, expected in cases:
            with (
                self.subTest(case=name),
                patch("yt_hop.deps._find_safe_spec", return_value=spec),
                patch("yt_hop.deps.shutil.which", return_value=which_val),
            ):
                self.assertEqual(resolve_yt_dlp(), expected)

    def test_ignores_cwd_module_and_package_when_not_in_safe_path(self) -> None:
        for layout in ("file", "package"):
            with self.subTest(layout=layout), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                if layout == "file":
                    (root / "yt_dlp.py").write_text("# stray cwd file\n", encoding="utf-8")
                else:
                    (root / "yt_dlp").mkdir()
                    (root / "yt_dlp" / "__init__.py").write_text(
                        "# stray cwd package\n", encoding="utf-8"
                    )
                importlib.invalidate_caches()
                with (
                    patch.object(sys, "path", [tmpdir]),
                    patch.object(sys, "flags", _flags_with_safe_path(False)),
                    patch("yt_hop.deps.shutil.which", return_value="/usr/bin/yt-dlp"),
                ):
                    self.assertIsNone(_find_safe_spec("yt_dlp"))
                    self.assertEqual(resolve_yt_dlp(), ["/usr/bin/yt-dlp"])

    def test_finds_safe_path_package_behind_cwd_shadow(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cwd_dir, site_dir = root / "cwd", root / "site"
            cwd_dir.mkdir()
            (site_dir / "yt_dlp").mkdir(parents=True)
            (cwd_dir / "yt_dlp.py").write_text("# stray cwd file\n", encoding="utf-8")
            site_init = site_dir / "yt_dlp" / "__init__.py"
            site_init.write_text("# real site package\n", encoding="utf-8")
            importlib.invalidate_caches()
            with (
                patch.object(sys, "path", [str(cwd_dir), str(site_dir)]),
                patch.object(sys, "flags", _flags_with_safe_path(False)),
                patch("yt_hop.deps.shutil.which", return_value="/usr/bin/yt-dlp"),
            ):
                spec = _find_safe_spec("yt_dlp")
                self.assertIsNotNone(spec)
                self.assertEqual(spec.origin, str(site_init))
                self.assertEqual(resolve_yt_dlp(), [sys.executable, "-P", "-m", "yt_dlp"])


class ResolveJsRuntimeTests(unittest.TestCase):
    def test_resolves_js_runtime_priority(self) -> None:
        cases = (
            ("prefers_deno", {"deno": "/usr/bin/deno", "node": "/usr/bin/node"}, "deno"),
            ("falls_back_to_node", {"node": "/usr/bin/node"}, "node"),
            ("none_installed", {}, None),
        )
        for name, available, expected in cases:
            with (
                self.subTest(case=name),
                patch("yt_hop.deps.shutil.which", side_effect=available.get),
            ):
                self.assertEqual(resolve_js_runtime(), expected)


class BuildYtDlpCmdTests(unittest.TestCase):
    def test_builds_command_variants(self) -> None:
        cases = (
            (
                "module_and_deno",
                (["/venv/bin/python", "-P", "-m", "yt_dlp"], "deno"),
                {},
                ["/venv/bin/python", "-P", "-m", "yt_dlp", "--js-runtimes", "deno", "--remote-components", "ejs:github"],
            ),
            (
                "path_and_node",
                (["/usr/bin/yt-dlp"], "node"),
                {},
                ["/usr/bin/yt-dlp", "--js-runtimes", "node", "--remote-components", "ejs:github"],
            ),
            (
                "extra_args_and_cookies",
                (["/usr/bin/yt-dlp"], "deno"),
                {"cookies_from_browser": "firefox", "extra_args": ("--proxy", "socks5://127.0.0.1:1080")},
                ["/usr/bin/yt-dlp", "--js-runtimes", "deno", "--remote-components", "ejs:github", "--proxy", "socks5://127.0.0.1:1080", "--cookies-from-browser", "firefox"],
            ),
            (
                "user_runtime_and_remote_override",
                (["/usr/bin/yt-dlp"], "deno"),
                {"extra_args": ("--js-runtimes", "node", "--remote-components=ejs:npm")},
                ["/usr/bin/yt-dlp", "--js-runtimes", "node", "--remote-components=ejs:npm"],
            ),
            (
                "no_runtime_and_no_remote_flags",
                (["/usr/bin/yt-dlp"], "deno"),
                {"extra_args": ("--no-js-runtimes", "--no-remote-components")},
                ["/usr/bin/yt-dlp", "--no-js-runtimes", "--no-remote-components"],
            ),
        )
        for name, args, kwargs, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(build_yt_dlp_cmd(*args, **kwargs), expected)

    def test_js_runtime_override_detection(self) -> None:
        for args, expected in (
            (("--js-runtimes", "bun"), True),
            (("--js-runtimes=quickjs",), True),
            (("--no-js-runtimes",), True),
            (("--proxy", "socks5://127.0.0.1:1080"), False),
        ):
            self.assertEqual(has_js_runtime_override(args), expected)

        custom_cmd = build_yt_dlp_cmd(
            ["/usr/bin/yt-dlp"], "deno", extra_args=("--js-runtimes", "bun")
        )
        self.assertEqual(
            custom_cmd,
            ["/usr/bin/yt-dlp", "--remote-components", "ejs:github", "--js-runtimes", "bun"],
        )

    def test_cli_flag_helpers_stop_at_double_dash_separator(self) -> None:
        args = ["--proxy", "http://a", "--cookies", "c.txt", "--", "--proxy", "http://b", "--no-cookies", "--js-runtimes", "bun"]
        self.assertEqual(iter_cli_flag_values(args, "--proxy"), ["http://a"])
        self.assertTrue(has_active_cli_flag(args, "--cookies", "--no-cookies"))
        self.assertFalse(has_cli_flag(args, "--js-runtimes"))


class CheckDependenciesTests(unittest.TestCase):
    def test_succeeds_when_all_download_tools_present(self) -> None:
        available = {"curl": "/usr/bin/curl", "ffmpeg": "/usr/bin/ffmpeg", "node": "/usr/bin/node"}
        spec = SimpleNamespace(origin="/venv/site-packages/yt_dlp/__init__.py")
        with (
            patch("yt_hop.deps._find_safe_spec", return_value=spec),
            patch("yt_hop.deps.shutil.which", side_effect=available.get),
        ):
            deps = check_dependencies(DOWNLOAD_TOOLS)

        self.assertEqual(deps.yt_dlp, (sys.executable, "-P", "-m", "yt_dlp"))
        self.assertEqual(deps.js_runtime, "node")
        self.assertEqual(deps.executables, {"curl": "/usr/bin/curl", "ffmpeg": "/usr/bin/ffmpeg"})

    def test_reports_all_missing_tools_in_one_error(self) -> None:
        with (
            patch("yt_hop.deps._find_safe_spec", return_value=None),
            patch("yt_hop.deps.shutil.which", return_value=None),
            self.assertRaises(MissingDependenciesError) as ctx,
        ):
            check_dependencies(DOWNLOAD_TOOLS)

        self.assertEqual(ctx.exception.missing, DOWNLOAD_TOOLS)
        msg = str(ctx.exception)
        for expected in ("yt-dlp", "curl", "ffmpeg", "deno or node"):
            self.assertIn(expected, msg)

    def test_scoped_check_ignores_unrelated_tools(self) -> None:
        with (
            patch("yt_hop.deps._find_safe_spec", return_value=None),
            patch("yt_hop.deps.shutil.which", side_effect={"ffmpeg": "/usr/bin/ffmpeg"}.get),
        ):
            deps = check_dependencies(("ffmpeg",))

        self.assertIsNone(deps.yt_dlp)
        self.assertIsNone(deps.js_runtime)
        self.assertEqual(deps.executables, {"ffmpeg": "/usr/bin/ffmpeg"})


class PackagingDependencyTests(unittest.TestCase):
    def test_pyproject_declares_pep440_yt_dlp_floor(self) -> None:
        pyproject_path = Path(__file__).resolve().parent.parent / "pyproject.toml"
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        dependencies = data["project"]["dependencies"]
        yt_dlp_deps = [dep for dep in dependencies if dep.startswith("yt-dlp")]
        self.assertEqual(len(yt_dlp_deps), 1, dependencies)
        self.assertRegex(
            yt_dlp_deps[0],
            r"^yt-dlp\[default\]>=(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))+$",
        )


if __name__ == "__main__":
    unittest.main()
