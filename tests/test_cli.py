import contextlib
import io
import subprocess
import unittest
from unittest.mock import patch

from yt_hop import __version__, cli
from yt_hop.deps import MissingDependenciesError, ResolvedDependencies
from yt_hop.downloader import TrackResult


class CliFlagTests(unittest.TestCase):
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


class CliRuntimeBehaviorTests(unittest.TestCase):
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

    def test_single_track_dispatches_resolved_yt_dlp_cmd(self) -> None:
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
            {"yt_dlp_cmd": expected_cmd},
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


if __name__ == "__main__":
    unittest.main()
