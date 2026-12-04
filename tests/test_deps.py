import importlib
import os
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from yt_hop.deps import (
    DOWNLOAD_TOOLS,
    MissingDependenciesError,
    _find_safe_spec,
    build_yt_dlp_cmd,
    check_dependencies,
    has_js_runtime_override,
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
    def test_prefers_active_python_module_when_installed(self) -> None:
        spec = SimpleNamespace(origin="/venv/site-packages/yt_dlp/__init__.py")
        with (
            patch("yt_hop.deps._find_safe_spec", return_value=spec),
            patch("yt_hop.deps.shutil.which", return_value="/usr/bin/yt-dlp"),
        ):
            self.assertEqual(resolve_yt_dlp(), [sys.executable, "-P", "-m", "yt_dlp"])

    def test_falls_back_to_path_when_module_absent(self) -> None:
        with (
            patch("yt_hop.deps._find_safe_spec", return_value=None),
            patch("yt_hop.deps.shutil.which", return_value="/usr/bin/yt-dlp"),
        ):
            self.assertEqual(resolve_yt_dlp(), ["/usr/bin/yt-dlp"])

    def test_ignores_namespace_package_without_origin(self) -> None:
        namespace_spec = SimpleNamespace(origin=None)
        with (
            patch("yt_hop.deps._find_safe_spec", return_value=namespace_spec),
            patch("yt_hop.deps.shutil.which", return_value="/usr/bin/yt-dlp"),
        ):
            self.assertEqual(resolve_yt_dlp(), ["/usr/bin/yt-dlp"])

    def test_returns_none_when_neither_module_nor_path_exists(self) -> None:
        with (
            patch("yt_hop.deps._find_safe_spec", return_value=None),
            patch("yt_hop.deps.shutil.which", return_value=None),
        ):
            self.assertIsNone(resolve_yt_dlp())

    def test_ignores_cwd_module_and_package_when_not_in_safe_path(self) -> None:
        for layout in ("file", "package"):
            with self.subTest(layout=layout), tempfile.TemporaryDirectory() as tmpdir:
                if layout == "file":
                    with open(os.path.join(tmpdir, "yt_dlp.py"), "w", encoding="utf-8") as f:
                        f.write("# stray cwd file\n")
                else:
                    pkg_dir = os.path.join(tmpdir, "yt_dlp")
                    os.makedirs(pkg_dir)
                    with open(os.path.join(pkg_dir, "__init__.py"), "w", encoding="utf-8") as f:
                        f.write("# stray cwd package\n")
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
            cwd_dir = os.path.join(tmpdir, "cwd")
            site_dir = os.path.join(tmpdir, "site")
            os.makedirs(cwd_dir)
            os.makedirs(os.path.join(site_dir, "yt_dlp"))
            with open(os.path.join(cwd_dir, "yt_dlp.py"), "w", encoding="utf-8") as f:
                f.write("# stray cwd file\n")
            site_init = os.path.join(site_dir, "yt_dlp", "__init__.py")
            with open(site_init, "w", encoding="utf-8") as f:
                f.write("# real site package\n")
            importlib.invalidate_caches()
            with (
                patch.object(sys, "path", [cwd_dir, site_dir]),
                patch.object(sys, "flags", _flags_with_safe_path(False)),
                patch("yt_hop.deps.shutil.which", return_value="/usr/bin/yt-dlp"),
            ):
                spec = _find_safe_spec("yt_dlp")
                self.assertIsNotNone(spec)
                self.assertEqual(spec.origin, site_init)
                self.assertEqual(
                    resolve_yt_dlp(), [sys.executable, "-P", "-m", "yt_dlp"]
                )


class ResolveJsRuntimeTests(unittest.TestCase):
    def test_prefers_deno_over_node(self) -> None:
        available = {"deno": "/usr/bin/deno", "node": "/usr/bin/node"}
        with patch("yt_hop.deps.shutil.which", side_effect=available.get):
            self.assertEqual(resolve_js_runtime(), "deno")

    def test_falls_back_to_node_when_deno_absent(self) -> None:
        available = {"node": "/usr/bin/node"}
        with patch("yt_hop.deps.shutil.which", side_effect=available.get):
            self.assertEqual(resolve_js_runtime(), "node")

    def test_returns_none_when_no_js_runtime_installed(self) -> None:
        with patch("yt_hop.deps.shutil.which", return_value=None):
            self.assertIsNone(resolve_js_runtime())


class BuildYtDlpCmdTests(unittest.TestCase):
    def test_builds_command_with_explicit_prefix_and_runtime(self) -> None:
        cmd = build_yt_dlp_cmd(["/venv/bin/python", "-P", "-m", "yt_dlp"], "deno")
        self.assertEqual(
            cmd,
            [
                "/venv/bin/python",
                "-P",
                "-m",
                "yt_dlp",
                "--js-runtimes",
                "deno",
                "--remote-components",
                "ejs:github",
            ],
        )

    def test_builds_command_with_node_runtime(self) -> None:
        cmd = build_yt_dlp_cmd(["/usr/bin/yt-dlp"], "node")
        self.assertEqual(
            cmd,
            [
                "/usr/bin/yt-dlp",
                "--js-runtimes",
                "node",
                "--remote-components",
                "ejs:github",
            ],
        )

    def test_appends_extra_args_and_cookies_without_breaking_auto_runtime(self) -> None:
        cmd = build_yt_dlp_cmd(
            ["/usr/bin/yt-dlp"],
            "deno",
            cookies_from_browser="firefox",
            extra_args=("--proxy", "socks5://127.0.0.1:1080"),
        )
        self.assertEqual(
            cmd,
            [
                "/usr/bin/yt-dlp",
                "--js-runtimes",
                "deno",
                "--remote-components",
                "ejs:github",
                "--proxy",
                "socks5://127.0.0.1:1080",
                "--cookies-from-browser",
                "firefox",
            ],
        )

    def test_respects_user_js_runtime_and_remote_component_overrides(self) -> None:
        cmd = build_yt_dlp_cmd(
            ["/usr/bin/yt-dlp"],
            "deno",
            extra_args=("--js-runtimes", "node", "--remote-components=ejs:npm"),
        )
        self.assertEqual(
            cmd,
            [
                "/usr/bin/yt-dlp",
                "--js-runtimes",
                "node",
                "--remote-components=ejs:npm",
            ],
        )

        no_flags_cmd = build_yt_dlp_cmd(
            ["/usr/bin/yt-dlp"],
            "deno",
            extra_args=("--no-js-runtimes", "--no-remote-components"),
        )
        self.assertEqual(
            no_flags_cmd,
            ["/usr/bin/yt-dlp", "--no-js-runtimes", "--no-remote-components"],
        )

        self.assertTrue(has_js_runtime_override(("--js-runtimes", "bun")))
        self.assertTrue(has_js_runtime_override(("--js-runtimes=quickjs",)))
        self.assertTrue(has_js_runtime_override(("--no-js-runtimes",)))
        self.assertFalse(has_js_runtime_override(("--proxy", "socks5://127.0.0.1:1080")))

        with patch("yt_hop.deps.resolve_js_runtime") as mock_resolve:
            custom_cmd = build_yt_dlp_cmd(
                ["/usr/bin/yt-dlp"],
                None,
                extra_args=("--js-runtimes", "bun"),
            )
        mock_resolve.assert_not_called()
        self.assertEqual(
            custom_cmd,
            ["/usr/bin/yt-dlp", "--remote-components", "ejs:github", "--js-runtimes", "bun"],
        )


class CheckDependenciesTests(unittest.TestCase):
    def test_succeeds_when_all_download_tools_present(self) -> None:
        available = {
            "curl": "/usr/bin/curl",
            "ffmpeg": "/usr/bin/ffmpeg",
            "node": "/usr/bin/node",
        }
        spec = SimpleNamespace(origin="/venv/site-packages/yt_dlp/__init__.py")
        with (
            patch("yt_hop.deps._find_safe_spec", return_value=spec),
            patch("yt_hop.deps.shutil.which", side_effect=available.get),
        ):
            deps = check_dependencies(DOWNLOAD_TOOLS)

        self.assertEqual(deps.yt_dlp, (sys.executable, "-P", "-m", "yt_dlp"))
        self.assertEqual(deps.js_runtime, "node")
        self.assertEqual(
            deps.executables,
            {"curl": "/usr/bin/curl", "ffmpeg": "/usr/bin/ffmpeg"},
        )

    def test_reports_all_missing_tools_in_one_error(self) -> None:
        with (
            patch("yt_hop.deps._find_safe_spec", return_value=None),
            patch("yt_hop.deps.shutil.which", return_value=None),
        ):
            with self.assertRaises(MissingDependenciesError) as ctx:
                check_dependencies(DOWNLOAD_TOOLS)

        self.assertEqual(ctx.exception.missing, DOWNLOAD_TOOLS)
        msg = str(ctx.exception)
        self.assertIn("yt-dlp", msg)
        self.assertIn("curl", msg)
        self.assertIn("ffmpeg", msg)
        self.assertIn("deno or node", msg)

    def test_scoped_check_ignores_unrelated_tools(self) -> None:
        available = {"ffmpeg": "/usr/bin/ffmpeg"}
        with (
            patch("yt_hop.deps._find_safe_spec", return_value=None),
            patch("yt_hop.deps.shutil.which", side_effect=available.get),
        ):
            deps = check_dependencies(("ffmpeg",))

        self.assertIsNone(deps.yt_dlp)
        self.assertIsNone(deps.js_runtime)
        self.assertEqual(deps.executables, {"ffmpeg": "/usr/bin/ffmpeg"})


if __name__ == "__main__":
    unittest.main()
