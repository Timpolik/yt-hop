import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from yt_hop import __version__, cli
from yt_hop.config import CONFIG_KEY_NAMES, Config
from yt_hop.deps import MissingDependenciesError, ResolvedDependencies
from yt_hop.downloader import TrackResult

_VIDEO_URL = "https://www.youtube.com/watch?v=abc123"


def _resolved_deps(
    yt_dlp: tuple[str, ...] = ("/usr/bin/yt-dlp",),
    js_runtime: str | None = "deno",
) -> ResolvedDependencies:
    return ResolvedDependencies(
        yt_dlp=yt_dlp,
        js_runtime=js_runtime,
        executables={"curl": "/usr/bin/curl", "ffmpeg": "/usr/bin/ffmpeg"},
    )


class _IsolatedConfigTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self._env_patch = patch.dict(
            os.environ, {"XDG_CONFIG_HOME": self._tmpdir.name}, clear=False
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.xdg_config_file = Path(self._tmpdir.name) / "yt-hop" / "config.toml"

    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = cli.main(argv)
        return rc, stdout.getvalue(), stderr.getvalue()


class CliFlagTests(_IsolatedConfigTestCase):
    def test_help_exits_zero_without_checking_dependencies(self) -> None:
        expected_tokens = (
            "usage: yt-hop",
            "--output-dir",
            "--format",
            "--bitrate",
            "--cookies-from-browser",
            "--config",
            "yt-hop config",
            "examples:",
            "exit codes:",
            "130",
        )
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag), patch("yt_hop.cli.check_dependencies") as mock_check:
                rc, out, _ = self.run_cli([flag])
            self.assertEqual(rc, 0)
            mock_check.assert_not_called()
            for token in expected_tokens:
                self.assertIn(token, out)

    def test_version_exits_zero_without_checking_dependencies(self) -> None:
        for flag in ("-V", "--version"):
            with self.subTest(flag=flag), patch("yt_hop.cli.check_dependencies") as mock_check:
                rc, out, _ = self.run_cli([flag])
            self.assertEqual(rc, 0)
            mock_check.assert_not_called()
            self.assertEqual(out.strip(), f"yt-hop {__version__}")

    def test_missing_url_returns_exit_code_2(self) -> None:
        with patch("yt_hop.cli.check_dependencies") as mock_check:
            rc, _, err = self.run_cli([])
        self.assertEqual(rc, 2)
        mock_check.assert_not_called()
        self.assertIn("URL", err)


class CliRuntimeBehaviorTests(_IsolatedConfigTestCase):
    def test_missing_dependencies_exits_1_before_network_calls(self) -> None:
        with (
            patch(
                "yt_hop.cli.check_dependencies",
                side_effect=MissingDependenciesError(("ffmpeg", "js-runtime")),
            ),
            patch("yt_hop.cli.download_track") as mock_download,
            patch("yt_hop.cli.fetch_playlist_urls") as mock_playlist,
        ):
            rc, _, err = self.run_cli([_VIDEO_URL])

        self.assertEqual(rc, 1)
        mock_download.assert_not_called()
        mock_playlist.assert_not_called()
        self.assertIn("ffmpeg", err)
        self.assertIn("deno or node", err)

    def test_interrupt_and_eof_return_130_without_traceback(self) -> None:
        for exc in (KeyboardInterrupt, EOFError):
            with (
                self.subTest(exc=exc),
                patch("yt_hop.cli.check_dependencies", return_value=_resolved_deps()),
                patch("yt_hop.cli.download_track", side_effect=exc),
            ):
                rc, _, err = self.run_cli([_VIDEO_URL])
            self.assertEqual(rc, 130)
            self.assertIn("Cancelled.", err)

    def test_single_track_dispatches_resolved_yt_dlp_cmd_and_default_config(self) -> None:
        resolved = _resolved_deps(yt_dlp=("/venv/bin/python", "-P", "-m", "yt_dlp"))
        with (
            patch("yt_hop.cli.check_dependencies", return_value=resolved),
            patch(
                "yt_hop.cli.download_track",
                return_value=TrackResult("Artist", "Album", True),
            ) as mock_download,
        ):
            rc, _, _ = self.run_cli([_VIDEO_URL])

        self.assertEqual(rc, 0)
        mock_download.assert_called_once_with(
            _VIDEO_URL,
            "",
            "",
            yt_dlp_cmd=[
                "/venv/bin/python", "-P", "-m", "yt_dlp",
                "--js-runtimes", "deno",
                "--remote-components", "ejs:github",
            ],
            config=Config(),
        )

    def test_single_track_failure_returns_1(self) -> None:
        with (
            patch("yt_hop.cli.check_dependencies", return_value=_resolved_deps(js_runtime="node")),
            patch("yt_hop.cli.download_track", return_value=TrackResult("", "", False)),
        ):
            rc, _, _ = self.run_cli(["https://www.youtube.com/watch?v=BAD"])
        self.assertEqual(rc, 1)

    def test_playlist_dispatches_tracks_and_carries_sticky_metadata(self) -> None:
        expected_cmd = [
            "/usr/bin/yt-dlp", "--js-runtimes", "node", "--remote-components", "ejs:github",
        ]
        playlist_urls = [
            "https://music.youtube.com/watch?v=id1",
            "https://music.youtube.com/watch?v=id2",
        ]
        with (
            patch("yt_hop.cli.check_dependencies", return_value=_resolved_deps(js_runtime="node")),
            patch("yt_hop.cli.fetch_playlist_urls", return_value=playlist_urls) as mock_fetch,
            patch(
                "yt_hop.cli.download_track",
                side_effect=[
                    TrackResult("Artist A", "Album A", True),
                    TrackResult("Artist A", "Album A", True),
                ],
            ) as mock_download,
        ):
            rc, _, _ = self.run_cli(["https://music.youtube.com/playlist?list=PL123"])

        self.assertEqual(rc, 0)
        mock_fetch.assert_called_once_with(
            "https://music.youtube.com/playlist?list=PL123",
            yt_dlp_cmd=expected_cmd,
        )
        self.assertEqual(mock_download.call_count, 2)
        self.assertEqual(mock_download.call_args_list[0].args, ("https://music.youtube.com/watch?v=id1", "", ""))
        self.assertEqual(mock_download.call_args_list[1].args, ("https://music.youtube.com/watch?v=id2", "Artist A", "Album A"))
        self.assertEqual(mock_download.call_args_list[0].kwargs, {"yt_dlp_cmd": expected_cmd, "config": Config()})

    def test_playlist_partial_failure_returns_0_and_all_failed_returns_1(self) -> None:
        playlist_urls = [
            "https://www.youtube.com/watch?v=id1",
            "https://www.youtube.com/watch?v=id2",
        ]
        cases = (
            ("partial_failure", [TrackResult("", "", False), TrackResult("Artist B", "Album B", True)], 0),
            ("all_failed", [TrackResult("", "", False), TrackResult("", "", False)], 1),
        )
        for name, results, expected_rc in cases:
            with (
                self.subTest(case=name),
                patch("yt_hop.cli.check_dependencies", return_value=_resolved_deps(js_runtime="node")),
                patch("yt_hop.cli.fetch_playlist_urls", return_value=playlist_urls),
                patch("yt_hop.cli.download_track", side_effect=results),
            ):
                rc, _, _ = self.run_cli(["https://www.youtube.com/playlist?list=PL123"])
            self.assertEqual(rc, expected_rc)

    def test_playlist_fetch_failure_returns_1(self) -> None:
        with (
            patch("yt_hop.cli.check_dependencies", return_value=_resolved_deps(js_runtime="node")),
            patch("yt_hop.cli.fetch_playlist_urls", return_value=None),
        ):
            rc, _, err = self.run_cli(["https://www.youtube.com/playlist?list=BAD"])
        self.assertEqual(rc, 1)
        self.assertIn("Failed to fetch playlist", err)


class ConfigSubcommandTests(_IsolatedConfigTestCase):
    def test_config_help_exposes_all_keys_without_checking_dependencies(self) -> None:
        for argv in (
            ["config", "--help"],
            ["config", "list", "--help"],
            ["config", "get", "--help"],
            ["config", "set", "--help"],
            ["config", "unset", "--help"],
        ):
            with self.subTest(argv=argv), patch("yt_hop.cli.check_dependencies") as mock_check:
                rc, out, _ = self.run_cli(argv)
            self.assertEqual(rc, 0)
            mock_check.assert_not_called()
            for key in CONFIG_KEY_NAMES:
                self.assertIn(key, out)

    def test_config_set_help_after_key_shows_help_without_writing_config(self) -> None:
        for argv in (
            ["config", "set", "output_dir", "--help"],
            ["config", "set", "output_dir", "-h"],
            ["config", "set", "yt_dlp_args", "--help"],
            ["config", "set", "connect_timeout", "5", "--help"],
            ["config", "set", "output_dir", "~/Music", "--config", "--help"],
            ["config", "set", "output_dir", "--config", "-h"],
        ):
            with self.subTest(argv=argv), patch("yt_hop.cli.check_dependencies") as mock_check:
                rc, out, _ = self.run_cli(argv)
            self.assertEqual(rc, 0)
            mock_check.assert_not_called()
            self.assertFalse(self.xdg_config_file.exists())
            self.assertIn("usage: yt-hop config set", out)

        # Literal values after `--` and mid-list `--` separator handling
        literal_cases = (
            (["config", "set", "output_dir", "--", "--help"], 'output_dir = "--help"'),
            (
                ["config", "set", "yt_dlp_args", "--", "--config", "/etc/yt-dlp.conf"],
                'yt_dlp_args = ["--config", "/etc/yt-dlp.conf"]',
            ),
            (["config", "set", "output_dir", "--", "--"], 'output_dir = "--"'),
            (
                ["config", "set", "yt_dlp_args", "--proxy", "http://127.0.0.1:8080", "--", "--config", "/etc/yt-dlp.conf"],
                'yt_dlp_args = ["--proxy", "http://127.0.0.1:8080", "--config", "/etc/yt-dlp.conf"]',
            ),
        )
        for argv, expected_line in literal_cases:
            with self.subTest(argv=argv), patch("yt_hop.cli.check_dependencies"):
                rc, _, _ = self.run_cli(argv)
            self.assertEqual(rc, 0)
            self.assertIn(expected_line, self.xdg_config_file.read_text(encoding="utf-8"))

        for bad_argv in (
            ["config", "set", "yt_dlp_args", "--", "--"],
            ["config", "set", "yt_dlp_args", "-- --proxy http://127.0.0.1:8080"],
        ):
            with self.subTest(bad_argv=bad_argv), patch("yt_hop.cli.check_dependencies"):
                rc_bad, _, err = self.run_cli(bad_argv)
            self.assertEqual(rc_bad, 2)
            self.assertIn("'--'", err)

    def test_config_subcommands_run_without_download_dependencies(self) -> None:
        with patch("yt_hop.cli.check_dependencies") as mock_check:
            rc, out, _ = self.run_cli(["config", "list"])
            self.assertEqual(rc, 0)
            self.assertIn("[default]", out)
            self.assertIn("not created yet", out)

            rc, out, _ = self.run_cli(["config", "set", "output_dir", "~/Μουσική/Yt-Hop"])
            self.assertEqual(rc, 0)
            self.assertIn("Set output_dir", out)

            rc, _, _ = self.run_cli(["config", "set", "yt_dlp_args", "--proxy socks5://127.0.0.1:1080"])
            self.assertEqual(rc, 0)

            rc, out, _ = self.run_cli(["config", "get", "output_dir"])
            self.assertEqual((rc, out.strip()), (0, "~/Μουσική/Yt-Hop"))

            rc, out, _ = self.run_cli(["config", "get", "yt_dlp_args"])
            self.assertEqual((rc, out.strip()), (0, "--proxy socks5://127.0.0.1:1080"))

            rc, list_out, _ = self.run_cli(["config", "list"])
            self.assertEqual(rc, 0)
            for token in ("[config]", "[default]", "exists"):
                self.assertIn(token, list_out)

            toml_text = self.xdg_config_file.read_text(encoding="utf-8")
            self.assertIn('output_dir = "~/Μουσική/Yt-Hop"', toml_text)
            self.assertIn('# output_format = "m4a"', toml_text)

            rc, out, _ = self.run_cli(["config", "unset", "output_dir"])
            self.assertEqual(rc, 0)
            self.assertIn("Unset output_dir", out)
            self.assertIn('# output_dir = "~/Music/Yt-Hop"', self.xdg_config_file.read_text(encoding="utf-8"))
            mock_check.assert_not_called()

    def test_config_flag_accepted_before_or_after_config_subcommand(self) -> None:
        custom = Path(self._tmpdir.name) / "alt.toml"
        with patch("yt_hop.cli.check_dependencies") as mock_check:
            self.assertEqual(
                self.run_cli(["--config", str(custom), "config", "set", "output_format", "opus"])[0], 0
            )
            rc, out, _ = self.run_cli(["config", "get", "output_format", "--config", str(custom)])
            self.assertEqual((rc, out.strip()), (0, "opus"))

            rc, out, _ = self.run_cli(["config", f"--config={custom}", "list"])
            self.assertEqual(rc, 0)
            self.assertIn(str(custom), out)

            # Trailing --config on `config set` writes to custom file without mutating default
            self.assertEqual(
                self.run_cli(["config", "set", "output_dir", "~/Custom", "--config", str(custom)])[0], 0
            )
            self.assertEqual(
                self.run_cli(["config", "set", "yt_dlp_args", "--proxy socks5://127.0.0.1:1080", f"--config={custom}"])[0], 0
            )
            self.assertFalse(self.xdg_config_file.exists())
            rc, out, _ = self.run_cli(["config", "get", "yt_dlp_args", "--config", str(custom)])
            self.assertEqual((rc, out.strip()), (0, "--proxy socks5://127.0.0.1:1080"))

            # `--config-locations` (yt-dlp flag) remains intact
            self.assertEqual(
                self.run_cli(["--config", str(custom), "config", "set", "yt_dlp_args", "--config-locations", "/etc/yt-dlp.conf"])[0], 0
            )
            rc, out, _ = self.run_cli(["config", "get", "yt_dlp_args", "--config", str(custom)])
            self.assertEqual((rc, out.strip()), (0, "--config-locations /etc/yt-dlp.conf"))

            for bad_cfg_argv in (
                ["config", "set", "output_dir", "~/Custom", "--config"],
                ["config", "set", "yt_dlp_args", "--config", "--proxy", "socks5://127.0.0.1:1080"],
            ):
                with self.subTest(bad_cfg_argv=bad_cfg_argv):
                    rc_bad, _, err = self.run_cli(bad_cfg_argv)
                self.assertEqual(rc_bad, 2)
                self.assertIn("--config", err)
            self.assertFalse(Path("--proxy").exists())
            self.assertFalse(Path("--help").exists())
            mock_check.assert_not_called()

    def test_invalid_config_key_and_value_fail_cleanly(self) -> None:
        for argv, expected_err in (
            (["config", "get", "not_a_key"], "output_dir"),
            (["config", "set", "audio_bitrate", "128"], "audio_bitrate"),
        ):
            with self.subTest(argv=argv), patch("yt_hop.cli.check_dependencies") as mock_check:
                rc, _, err = self.run_cli(argv)
            self.assertEqual(rc, 2)
            self.assertIn(expected_err, err)
            mock_check.assert_not_called()


class CliConfigIntegrationTests(_IsolatedConfigTestCase):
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

        with (
            patch("yt_hop.cli.check_dependencies", return_value=_resolved_deps()),
            patch(
                "yt_hop.cli.download_track",
                return_value=TrackResult("Artist", "Album", True),
            ) as mock_download,
        ):
            rc, _, _ = self.run_cli(
                ["-o", "~/OneTime", "-f", "MP3", "-b", "320k", "--cookies-from-browser", "firefox", _VIDEO_URL]
            )

        self.assertEqual(rc, 0)
        self.assertEqual(self.xdg_config_file.read_text(encoding="utf-8"), original_toml)
        mock_download.assert_called_once_with(
            _VIDEO_URL,
            "",
            "",
            yt_dlp_cmd=[
                "/usr/bin/yt-dlp", "--js-runtimes", "deno",
                "--remote-components", "ejs:github",
                "--proxy", "socks5://127.0.0.1:1080",
                "--cookies-from-browser", "firefox",
            ],
            config=Config(
                output_dir="~/OneTime",
                output_format="mp3",
                audio_bitrate="320k",
                cookies_from_browser="firefox",
                connect_timeout=6,
                chunk_size_mib=8,
                yt_dlp_args=("--proxy", "socks5://127.0.0.1:1080"),
            ),
        )

    def test_yt_dlp_js_runtime_override_skips_js_runtime_dep_check(self) -> None:
        self.xdg_config_file.parent.mkdir(parents=True, exist_ok=True)
        for args_toml in (
            'yt_dlp_args = ["--js-runtimes", "bun"]\n',
            'yt_dlp_args = ["--no-js-runtimes"]\n',
        ):
            with self.subTest(args_toml=args_toml):
                self.xdg_config_file.write_text(args_toml, encoding="utf-8")
                with (
                    patch("yt_hop.cli.check_dependencies", return_value=_resolved_deps(js_runtime=None)) as mock_check,
                    patch("yt_hop.cli.download_track", return_value=TrackResult("Artist", "Album", True)) as mock_download,
                ):
                    rc, _, _ = self.run_cli([_VIDEO_URL])

                self.assertEqual(rc, 0)
                mock_check.assert_called_once_with(("yt-dlp", "curl", "ffmpeg"))
                dispatched_cmd = mock_download.call_args.kwargs["yt_dlp_cmd"]
                self.assertNotIn("deno", dispatched_cmd)
                self.assertNotIn("node", dispatched_cmd)

    def test_malformed_config_and_invalid_cli_override_fail_before_deps(self) -> None:
        self.xdg_config_file.parent.mkdir(parents=True, exist_ok=True)
        self.xdg_config_file.write_text("bad = [\n", encoding="utf-8")

        for argv, expected_rc, expected_err in (
            ([_VIDEO_URL], 1, "Invalid TOML syntax"),
            (["-b", "invalid", _VIDEO_URL], 2, "audio_bitrate"),
        ):
            with self.subTest(argv=argv), patch("yt_hop.cli.check_dependencies") as mock_check:
                rc, _, err = self.run_cli(argv)
            self.assertEqual(rc, expected_rc)
            self.assertIn(expected_err, err)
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
            with self.subTest(bad_path=bad_path), patch("yt_hop.cli.check_dependencies") as mock_check:
                rc, _, err = self.run_cli(["-o", str(bad_path), _VIDEO_URL])
            self.assertEqual(rc, 1)
            self.assertIn(expected_msg, err)
            mock_check.assert_not_called()

        if hasattr(os, "geteuid") and os.geteuid() != 0:
            locked = Path(self._tmpdir.name) / "locked_out"
            locked.mkdir()
            os.chmod(locked, 0o000)
            try:
                with patch("yt_hop.cli.check_dependencies") as mock_check:
                    rc, _, err = self.run_cli(["-o", str(locked / "sub"), _VIDEO_URL])
                self.assertEqual(rc, 1)
                self.assertIn("Cannot access output directory", err)
                mock_check.assert_not_called()
            finally:
                os.chmod(locked, 0o700)


if __name__ == "__main__":
    unittest.main()
