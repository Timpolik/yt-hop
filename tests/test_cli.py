import contextlib
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from yt_hop import __version__, cli
from yt_hop.config import CONFIG_KEY_NAMES, Config
from yt_hop.deps import MissingDependenciesError, ResolvedDependencies
from yt_hop.downloader import TrackResult


class _IsolatedConfigTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self._env_patch = patch.dict(
            os.environ, {"XDG_CONFIG_HOME": self._tmpdir.name}, clear=False
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.xdg_config_file = (
            Path(self._tmpdir.name) / "yt-hop" / "config.toml"
        )


class CliFlagTests(_IsolatedConfigTestCase):
    def test_help_exits_zero_without_checking_dependencies(self) -> None:
        for flag in ("-h", "--help"):
            stdout = io.StringIO()
            with (
                self.subTest(flag=flag),
                patch("yt_hop.cli.check_dependencies") as mock_check,
                contextlib.redirect_stdout(stdout),
            ):
                rc = cli.main([flag])

            self.assertEqual(rc, 0)
            mock_check.assert_not_called()
            text = stdout.getvalue()
            self.assertIn("usage: yt-hop", text)
            self.assertIn("--output-dir", text)
            self.assertIn("--format", text)
            self.assertIn("--bitrate", text)
            self.assertIn("--cookies-from-browser", text)
            self.assertIn("--config", text)
            self.assertIn("yt-hop config", text)
            self.assertIn("examples:", text)
            self.assertIn("exit codes:", text)
            self.assertIn("130", text)

    def test_version_exits_zero_without_checking_dependencies(self) -> None:
        for flag in ("-V", "--version"):
            stdout = io.StringIO()
            with (
                self.subTest(flag=flag),
                patch("yt_hop.cli.check_dependencies") as mock_check,
                contextlib.redirect_stdout(stdout),
            ):
                rc = cli.main([flag])

            self.assertEqual(rc, 0)
            mock_check.assert_not_called()
            self.assertEqual(stdout.getvalue().strip(), f"yt-hop {__version__}")

    def test_missing_url_returns_exit_code_2(self) -> None:
        stderr = io.StringIO()
        with (
            patch("yt_hop.cli.check_dependencies") as mock_check,
            contextlib.redirect_stderr(stderr),
        ):
            rc = cli.main([])

        self.assertEqual(rc, 2)
        mock_check.assert_not_called()
        self.assertIn("URL", stderr.getvalue())


class CliRuntimeBehaviorTests(_IsolatedConfigTestCase):
    def test_missing_dependencies_exits_1_before_network_calls(self) -> None:
        stderr = io.StringIO()
        with (
            patch(
                "yt_hop.cli.check_dependencies",
                side_effect=MissingDependenciesError(("ffmpeg", "js-runtime")),
            ),
            patch("yt_hop.cli.download_track") as mock_download,
            patch("yt_hop.cli.subprocess.check_output") as mock_subproc,
            contextlib.redirect_stderr(stderr),
        ):
            rc = cli.main(["https://www.youtube.com/watch?v=abc123"])

        self.assertEqual(rc, 1)
        mock_download.assert_not_called()
        mock_subproc.assert_not_called()
        err = stderr.getvalue()
        self.assertIn("ffmpeg", err)
        self.assertIn("deno or node", err)

    def test_keyboard_interrupt_returns_130_without_traceback(self) -> None:
        stderr = io.StringIO()
        resolved = ResolvedDependencies(
            yt_dlp=("/usr/bin/yt-dlp",),
            js_runtime="deno",
            executables={"curl": "/usr/bin/curl", "ffmpeg": "/usr/bin/ffmpeg"},
        )
        with (
            patch("yt_hop.cli.check_dependencies", return_value=resolved),
            patch("yt_hop.cli.download_track", side_effect=KeyboardInterrupt),
            contextlib.redirect_stderr(stderr),
        ):
            rc = cli.main(["https://www.youtube.com/watch?v=abc123"])

        self.assertEqual(rc, 130)
        self.assertIn("Cancelled.", stderr.getvalue())

    def test_eof_error_returns_130_without_traceback(self) -> None:
        stderr = io.StringIO()
        resolved = ResolvedDependencies(
            yt_dlp=("/usr/bin/yt-dlp",),
            js_runtime="deno",
            executables={"curl": "/usr/bin/curl", "ffmpeg": "/usr/bin/ffmpeg"},
        )
        with (
            patch("yt_hop.cli.check_dependencies", return_value=resolved),
            patch("yt_hop.cli.download_track", side_effect=EOFError),
            contextlib.redirect_stderr(stderr),
        ):
            rc = cli.main(["https://www.youtube.com/watch?v=abc123"])

        self.assertEqual(rc, 130)
        self.assertIn("Cancelled.", stderr.getvalue())

    def test_single_track_dispatches_resolved_yt_dlp_cmd_and_default_config(self) -> None:
        resolved = ResolvedDependencies(
            yt_dlp=("/venv/bin/python", "-P", "-m", "yt_dlp"),
            js_runtime="deno",
            executables={"curl": "/usr/bin/curl", "ffmpeg": "/usr/bin/ffmpeg"},
        )
        with (
            patch("yt_hop.cli.check_dependencies", return_value=resolved),
            patch(
                "yt_hop.cli.download_track",
                return_value=TrackResult("Artist", "Album", True),
            ) as mock_download,
        ):
            rc = cli.main(["https://www.youtube.com/watch?v=abc123"])

        self.assertEqual(rc, 0)
        mock_download.assert_called_once_with(
            "https://www.youtube.com/watch?v=abc123",
            "",
            "",
            yt_dlp_cmd=[
                "/venv/bin/python",
                "-P",
                "-m",
                "yt_dlp",
                "--js-runtimes",
                "deno",
                "--remote-components",
                "ejs:github",
            ],
            config=Config(),
        )

    def test_single_track_failure_returns_1(self) -> None:
        resolved = ResolvedDependencies(
            yt_dlp=("/usr/bin/yt-dlp",),
            js_runtime="node",
            executables={"curl": "/usr/bin/curl", "ffmpeg": "/usr/bin/ffmpeg"},
        )
        with (
            patch("yt_hop.cli.check_dependencies", return_value=resolved),
            patch(
                "yt_hop.cli.download_track",
                return_value=TrackResult("", "", False),
            ),
        ):
            rc = cli.main(["https://www.youtube.com/watch?v=BAD"])

        self.assertEqual(rc, 1)

    def test_playlist_dispatches_tracks_and_carries_sticky_metadata(self) -> None:
        resolved = ResolvedDependencies(
            yt_dlp=("/usr/bin/yt-dlp",),
            js_runtime="node",
            executables={"curl": "/usr/bin/curl", "ffmpeg": "/usr/bin/ffmpeg"},
        )
        expected_cmd = [
            "/usr/bin/yt-dlp",
            "--js-runtimes",
            "node",
            "--remote-components",
            "ejs:github",
        ]
        stdout = io.StringIO()
        with (
            patch("yt_hop.cli.check_dependencies", return_value=resolved),
            patch("yt_hop.cli.subprocess.check_output", return_value="id1\nid2\n") as mock_co,
            patch(
                "yt_hop.cli.download_track",
                side_effect=[
                    TrackResult("Artist A", "Album A", True),
                    TrackResult("Artist A", "Album A", True),
                ],
            ) as mock_download,
            contextlib.redirect_stdout(stdout),
        ):
            rc = cli.main(["https://music.youtube.com/playlist?list=PL123"])

        self.assertEqual(rc, 0)
        mock_co.assert_called_once_with(
            [
                *expected_cmd,
                "--flat-playlist",
                "--print",
                "id",
                "--",
                "https://music.youtube.com/playlist?list=PL123",
            ],
            text=True,
        )
        self.assertEqual(mock_download.call_count, 2)
        self.assertEqual(
            mock_download.call_args_list[0].args,
            ("https://music.youtube.com/watch?v=id1", "", ""),
        )
        self.assertEqual(
            mock_download.call_args_list[1].args,
            ("https://music.youtube.com/watch?v=id2", "Artist A", "Album A"),
        )
        self.assertEqual(
            mock_download.call_args_list[0].kwargs,
            {"yt_dlp_cmd": expected_cmd, "config": Config()},
        )

    def test_playlist_partial_failure_returns_0_and_all_failed_returns_1(self) -> None:
        resolved = ResolvedDependencies(
            yt_dlp=("/usr/bin/yt-dlp",),
            js_runtime="node",
            executables={"curl": "/usr/bin/curl", "ffmpeg": "/usr/bin/ffmpeg"},
        )
        stdout = io.StringIO()
        with (
            patch("yt_hop.cli.check_dependencies", return_value=resolved),
            patch("yt_hop.cli.subprocess.check_output", return_value="id1\nid2\n"),
            patch(
                "yt_hop.cli.download_track",
                side_effect=[
                    TrackResult("", "", False),
                    TrackResult("Artist B", "Album B", True),
                ],
            ),
            contextlib.redirect_stdout(stdout),
        ):
            rc_partial = cli.main(["https://www.youtube.com/playlist?list=PL123"])
        self.assertEqual(rc_partial, 0)

        stdout = io.StringIO()
        with (
            patch("yt_hop.cli.check_dependencies", return_value=resolved),
            patch("yt_hop.cli.subprocess.check_output", return_value="id1\nid2\n"),
            patch(
                "yt_hop.cli.download_track",
                side_effect=[
                    TrackResult("", "", False),
                    TrackResult("", "", False),
                ],
            ),
            contextlib.redirect_stdout(stdout),
        ):
            rc_all_failed = cli.main(["https://www.youtube.com/playlist?list=PL123"])
        self.assertEqual(rc_all_failed, 1)

    def test_playlist_fetch_failure_returns_1(self) -> None:
        resolved = ResolvedDependencies(
            yt_dlp=("/usr/bin/yt-dlp",),
            js_runtime="node",
            executables={"curl": "/usr/bin/curl", "ffmpeg": "/usr/bin/ffmpeg"},
        )
        stderr = io.StringIO()
        with (
            patch("yt_hop.cli.check_dependencies", return_value=resolved),
            patch(
                "yt_hop.cli.subprocess.check_output",
                side_effect=subprocess.CalledProcessError(1, "yt-dlp"),
            ),
            contextlib.redirect_stderr(stderr),
        ):
            rc = cli.main(["https://www.youtube.com/playlist?list=BAD"])

        self.assertEqual(rc, 1)
        self.assertIn("Failed to fetch playlist", stderr.getvalue())


class ConfigCliTests(_IsolatedConfigTestCase):
    def test_config_help_exposes_all_keys_without_checking_dependencies(self) -> None:
        for argv in (
            ["config", "--help"],
            ["config", "list", "--help"],
            ["config", "get", "--help"],
            ["config", "set", "--help"],
            ["config", "unset", "--help"],
        ):
            stdout = io.StringIO()
            with (
                self.subTest(argv=argv),
                patch("yt_hop.cli.check_dependencies") as mock_check,
                contextlib.redirect_stdout(stdout),
            ):
                rc = cli.main(argv)

            self.assertEqual(rc, 0)
            mock_check.assert_not_called()
            text = stdout.getvalue()
            for key in CONFIG_KEY_NAMES:
                self.assertIn(key, text)

    def test_config_set_help_after_key_shows_help_without_writing_config(self) -> None:
        for argv in (
            ["config", "set", "output_dir", "--help"],
            ["config", "set", "output_dir", "-h"],
            ["config", "set", "yt_dlp_args", "--help"],
            ["config", "set", "connect_timeout", "5", "--help"],
            ["config", "set", "output_dir", "~/Music", "--config", "--help"],
            ["config", "set", "output_dir", "--config", "-h"],
        ):
            stdout = io.StringIO()
            with (
                self.subTest(argv=argv),
                patch("yt_hop.cli.check_dependencies") as mock_check,
                contextlib.redirect_stdout(stdout),
            ):
                rc = cli.main(argv)

            self.assertEqual(rc, 0)
            mock_check.assert_not_called()
            self.assertFalse(self.xdg_config_file.exists())
            self.assertIn("usage: yt-hop config set", stdout.getvalue())

        # Literal --help and --config after `--` are preserved as values
        stdout = io.StringIO()
        with (
            patch("yt_hop.cli.check_dependencies"),
            contextlib.redirect_stdout(stdout),
        ):
            rc = cli.main(["config", "set", "output_dir", "--", "--help"])
        self.assertEqual(rc, 0)
        self.assertTrue(self.xdg_config_file.exists())
        self.assertIn('output_dir = "--help"', self.xdg_config_file.read_text(encoding="utf-8"))

        stdout = io.StringIO()
        with (
            patch("yt_hop.cli.check_dependencies"),
            contextlib.redirect_stdout(stdout),
        ):
            rc = cli.main(["config", "set", "yt_dlp_args", "--", "--config", "/etc/yt-dlp.conf"])
        self.assertEqual(rc, 0)
        self.assertIn(
            'yt_dlp_args = ["--config", "/etc/yt-dlp.conf"]',
            self.xdg_config_file.read_text(encoding="utf-8"),
        )

        # Literal `--` after `--` is not double-stripped for scalar keys
        stdout = io.StringIO()
        with (
            patch("yt_hop.cli.check_dependencies"),
            contextlib.redirect_stdout(stdout),
        ):
            rc = cli.main(["config", "set", "output_dir", "--", "--"])
        self.assertEqual(rc, 0)
        self.assertIn(
            'output_dir = "--"',
            self.xdg_config_file.read_text(encoding="utf-8"),
        )

        # Mid-list `--` separator is consumed instead of leaking into yt_dlp_args
        stdout = io.StringIO()
        with (
            patch("yt_hop.cli.check_dependencies"),
            contextlib.redirect_stdout(stdout),
        ):
            rc = cli.main(
                [
                    "config",
                    "set",
                    "yt_dlp_args",
                    "--proxy",
                    "http://127.0.0.1:8080",
                    "--",
                    "--config",
                    "/etc/yt-dlp.conf",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIn(
            'yt_dlp_args = ["--proxy", "http://127.0.0.1:8080", "--config", "/etc/yt-dlp.conf"]',
            self.xdg_config_file.read_text(encoding="utf-8"),
        )

        # Literal `--` cannot be persisted inside yt_dlp_args
        for bad_argv in (
            ["config", "set", "yt_dlp_args", "--", "--"],
            ["config", "set", "yt_dlp_args", "-- --proxy http://127.0.0.1:8080"],
        ):
            stderr = io.StringIO()
            with (
                self.subTest(bad_argv=bad_argv),
                patch("yt_hop.cli.check_dependencies"),
                contextlib.redirect_stderr(stderr),
            ):
                rc_bad = cli.main(bad_argv)
            self.assertEqual(rc_bad, 2)
            self.assertIn("'--'", stderr.getvalue())

    def test_config_subcommands_run_without_download_dependencies(self) -> None:
        with patch("yt_hop.cli.check_dependencies") as mock_check:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["config", "list"]), 0)
            self.assertIn("[default]", out.getvalue())
            self.assertIn("not created yet", out.getvalue())

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(
                    cli.main(["config", "set", "output_dir", "~/Μουσική/Yt-Hop"]), 0
                )
            self.assertIn("Set output_dir", out.getvalue())

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(
                    cli.main(
                        [
                            "config",
                            "set",
                            "yt_dlp_args",
                            "--proxy socks5://127.0.0.1:1080",
                        ]
                    ),
                    0,
                )

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["config", "get", "output_dir"]), 0)
            self.assertEqual(out.getvalue().strip(), "~/Μουσική/Yt-Hop")

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["config", "get", "yt_dlp_args"]), 0)
            self.assertEqual(
                out.getvalue().strip(), "--proxy socks5://127.0.0.1:1080"
            )

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["config", "list"]), 0)
            list_out = out.getvalue()
            self.assertIn("[config]", list_out)
            self.assertIn("[default]", list_out)
            self.assertIn("exists", list_out)

            # sshd_config style: overridden keys uncommented, default keys commented
            toml_text = self.xdg_config_file.read_text(encoding="utf-8")
            self.assertIn('output_dir = "~/Μουσική/Yt-Hop"', toml_text)
            self.assertIn('# output_format = "m4a"', toml_text)

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["config", "unset", "output_dir"]), 0)
            self.assertIn("Unset output_dir", out.getvalue())
            self.assertIn(
                '# output_dir = "~/Music/Yt-Hop"',
                self.xdg_config_file.read_text(encoding="utf-8"),
            )

            mock_check.assert_not_called()

    def test_config_flag_accepted_before_or_after_config_subcommand(self) -> None:
        custom = Path(self._tmpdir.name) / "alt.toml"
        with patch("yt_hop.cli.check_dependencies") as mock_check:
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(
                    cli.main(
                        ["--config", str(custom), "config", "set", "output_format", "opus"]
                    ),
                    0,
                )
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(
                    cli.main(["config", "get", "output_format", "--config", str(custom)]),
                    0,
                )
            self.assertEqual(stdout.getvalue().strip(), "opus")
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(
                    cli.main(["config", f"--config={custom}", "list"]), 0
                )
            self.assertIn(str(custom), stdout.getvalue())

            # Trailing --config on `config set` writes to custom file without mutating default
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(
                    cli.main(
                        ["config", "set", "output_dir", "~/Custom", "--config", str(custom)]
                    ),
                    0,
                )
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(
                    cli.main(
                        [
                            "config",
                            "set",
                            "yt_dlp_args",
                            "--proxy socks5://127.0.0.1:1080",
                            f"--config={custom}",
                        ]
                    ),
                    0,
                )
            self.assertFalse(self.xdg_config_file.exists())
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(
                    cli.main(["config", "get", "yt_dlp_args", "--config", str(custom)]),
                    0,
                )
            self.assertEqual(
                stdout.getvalue().strip(), "--proxy socks5://127.0.0.1:1080"
            )

            # `--config-locations` (yt-dlp flag) and args after `--` remain intact
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(
                    cli.main(
                        [
                            "--config",
                            str(custom),
                            "config",
                            "set",
                            "yt_dlp_args",
                            "--config-locations",
                            "/etc/yt-dlp.conf",
                        ]
                    ),
                    0,
                )
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(
                    cli.main(["config", "get", "yt_dlp_args", "--config", str(custom)]),
                    0,
                )
            self.assertEqual(
                stdout.getvalue().strip(), "--config-locations /etc/yt-dlp.conf"
            )

            for bad_cfg_argv in (
                ["config", "set", "output_dir", "~/Custom", "--config"],
                [
                    "config",
                    "set",
                    "yt_dlp_args",
                    "--config",
                    "--proxy",
                    "socks5://127.0.0.1:1080",
                ],
            ):
                stderr = io.StringIO()
                with (
                    self.subTest(bad_cfg_argv=bad_cfg_argv),
                    contextlib.redirect_stderr(stderr),
                ):
                    rc_missing_path = cli.main(bad_cfg_argv)
                self.assertEqual(rc_missing_path, 2)
                self.assertIn("--config", stderr.getvalue())
            self.assertFalse(Path("--proxy").exists())
            self.assertFalse(Path("--help").exists())
            mock_check.assert_not_called()

    def test_invalid_config_key_and_value_fail_cleanly(self) -> None:
        stderr = io.StringIO()
        with (
            patch("yt_hop.cli.check_dependencies") as mock_check,
            contextlib.redirect_stderr(stderr),
        ):
            rc_bad_key = cli.main(["config", "get", "not_a_key"])
        self.assertEqual(rc_bad_key, 2)
        self.assertIn("output_dir", stderr.getvalue())
        mock_check.assert_not_called()

        stderr = io.StringIO()
        with (
            patch("yt_hop.cli.check_dependencies") as mock_check,
            contextlib.redirect_stderr(stderr),
        ):
            rc_bad_val = cli.main(["config", "set", "audio_bitrate", "128"])
        self.assertEqual(rc_bad_val, 2)
        self.assertIn("audio_bitrate", stderr.getvalue())
        mock_check.assert_not_called()

    def test_one_time_cli_overrides_take_precedence_without_mutating_config(self) -> None:
        self.xdg_config_file.parent.mkdir(parents=True, exist_ok=True)
        original_toml = (
            'output_dir = "~/FromConfig"\n'
            'output_format = "opus"\n'
            'audio_bitrate = "160k"\n'
            'cookies_from_browser = "chrome"\n'
            "connect_timeout = 6\n"
            "chunk_size_mib = 8\n"
            'yt_dlp_args = ["--proxy", "socks5://127.0.0.1:1080"]\n'
        )
        self.xdg_config_file.write_text(original_toml, encoding="utf-8")

        resolved = ResolvedDependencies(
            yt_dlp=("/usr/bin/yt-dlp",),
            js_runtime="deno",
            executables={"curl": "/usr/bin/curl", "ffmpeg": "/usr/bin/ffmpeg"},
        )
        with (
            patch("yt_hop.cli.check_dependencies", return_value=resolved),
            patch(
                "yt_hop.cli.download_track",
                return_value=TrackResult("Artist", "Album", True),
            ) as mock_download,
        ):
            rc = cli.main(
                [
                    "-o", "~/OneTime",
                    "-f", "MP3",
                    "-b", "320k",
                    "--cookies-from-browser", "firefox",
                    "https://www.youtube.com/watch?v=abc123",
                ]
            )

        self.assertEqual(rc, 0)
        self.assertEqual(
            self.xdg_config_file.read_text(encoding="utf-8"), original_toml
        )
        expected_cfg = Config(
            output_dir="~/OneTime",
            output_format="mp3",
            audio_bitrate="320k",
            cookies_from_browser="firefox",
            connect_timeout=6,
            chunk_size_mib=8,
            yt_dlp_args=("--proxy", "socks5://127.0.0.1:1080"),
        )
        mock_download.assert_called_once_with(
            "https://www.youtube.com/watch?v=abc123",
            "",
            "",
            yt_dlp_cmd=[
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
            config=expected_cfg,
        )

    def test_yt_dlp_js_runtime_override_skips_js_runtime_dep_check(self) -> None:
        self.xdg_config_file.parent.mkdir(parents=True, exist_ok=True)
        for args_toml in (
            'yt_dlp_args = ["--js-runtimes", "bun"]\n',
            'yt_dlp_args = ["--no-js-runtimes"]\n',
        ):
            with self.subTest(args_toml=args_toml):
                self.xdg_config_file.write_text(args_toml, encoding="utf-8")
                resolved = ResolvedDependencies(
                    yt_dlp=("/usr/bin/yt-dlp",),
                    js_runtime=None,
                    executables={"curl": "/usr/bin/curl", "ffmpeg": "/usr/bin/ffmpeg"},
                )
                with (
                    patch("yt_hop.cli.check_dependencies", return_value=resolved) as mock_check,
                    patch(
                        "yt_hop.cli.download_track",
                        return_value=TrackResult("Artist", "Album", True),
                    ) as mock_download,
                ):
                    rc = cli.main(["https://www.youtube.com/watch?v=abc123"])

                self.assertEqual(rc, 0)
                mock_check.assert_called_once_with(("yt-dlp", "curl", "ffmpeg"))
                dispatched_cmd = mock_download.call_args.kwargs["yt_dlp_cmd"]
                self.assertNotIn("deno", dispatched_cmd)
                self.assertNotIn("node", dispatched_cmd)

    def test_malformed_config_and_invalid_cli_override_fail_before_deps(self) -> None:
        self.xdg_config_file.parent.mkdir(parents=True, exist_ok=True)
        self.xdg_config_file.write_text("bad = [\n", encoding="utf-8")

        stderr = io.StringIO()
        with (
            patch("yt_hop.cli.check_dependencies") as mock_check,
            contextlib.redirect_stderr(stderr),
        ):
            rc_toml = cli.main(["https://www.youtube.com/watch?v=abc123"])
        self.assertEqual(rc_toml, 1)
        self.assertIn("Invalid TOML syntax", stderr.getvalue())
        mock_check.assert_not_called()

        stderr = io.StringIO()
        with (
            patch("yt_hop.cli.check_dependencies") as mock_check,
            contextlib.redirect_stderr(stderr),
        ):
            rc_override = cli.main(
                ["-b", "invalid", "https://www.youtube.com/watch?v=abc123"]
            )
        self.assertEqual(rc_override, 2)
        self.assertIn("audio_bitrate", stderr.getvalue())
        mock_check.assert_not_called()

    def test_non_directory_output_dir_fails_before_deps(self) -> None:
        not_a_dir = Path(self._tmpdir.name) / "existing_file"
        not_a_dir.write_text("x", encoding="utf-8")
        broken_link = Path(self._tmpdir.name) / "broken_output_link"
        broken_link.symlink_to(Path(self._tmpdir.name) / "missing_target")

        for bad_path, expected_msg in (
            (not_a_dir, "not a directory"),
            (not_a_dir / "nested", "not a directory"),
            (broken_link, "Broken symbolic link"),
            (broken_link / "nested", "Broken symbolic link"),
        ):
            stderr = io.StringIO()
            with (
                self.subTest(bad_path=bad_path),
                patch("yt_hop.cli.check_dependencies") as mock_check,
                contextlib.redirect_stderr(stderr),
            ):
                rc = cli.main(
                    ["-o", str(bad_path), "https://www.youtube.com/watch?v=abc123"]
                )
            self.assertEqual(rc, 1)
            self.assertIn(expected_msg, stderr.getvalue())
            mock_check.assert_not_called()

        if hasattr(os, "geteuid") and os.geteuid() != 0:
            locked = Path(self._tmpdir.name) / "locked_out"
            locked.mkdir()
            os.chmod(locked, 0o000)
            try:
                stderr = io.StringIO()
                with (
                    patch("yt_hop.cli.check_dependencies") as mock_check,
                    contextlib.redirect_stderr(stderr),
                ):
                    rc = cli.main(
                        [
                            "-o",
                            str(locked / "sub"),
                            "https://www.youtube.com/watch?v=abc123",
                        ]
                    )
                self.assertEqual(rc, 1)
                self.assertIn("Cannot access output directory", stderr.getvalue())
                mock_check.assert_not_called()
            finally:
                os.chmod(locked, 0o700)


if __name__ == "__main__":
    unittest.main()
