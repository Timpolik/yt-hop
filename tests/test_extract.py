import contextlib
import io
import json
import subprocess
import unittest
from unittest.mock import patch

from yt_hop import extract

_STREAM_URL = "https://rr1---sn-aaa.googlevideo.com/v"


def _flag_val(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


class ExtractTests(unittest.TestCase):
    def test_fetch_track_info_tries_visionos_then_falls_back(self) -> None:
        yt_dlp_cmd = ["/usr/bin/yt-dlp", "--js-runtimes", "deno", "--remote-components", "ejs:github"]
        payload = json.dumps({"url": _STREAM_URL, "acodec": "mp4a.40.2"})
        stderr = io.StringIO()
        with (
            patch(
                "yt_hop.extract.subprocess.check_output",
                side_effect=[subprocess.CalledProcessError(1, "yt-dlp"), payload],
            ) as mock_co,
            contextlib.redirect_stderr(stderr),
        ):
            info = extract.fetch_track_info("https://www.youtube.com/watch?v=abc", yt_dlp_cmd=yt_dlp_cmd)

        self.assertEqual(info["url"], _STREAM_URL)
        self.assertEqual(mock_co.call_count, 2)
        first_cmd, second_cmd = mock_co.call_args_list[0].args[0], mock_co.call_args_list[1].args[0]
        self.assertIn("youtube:player_client=visionos", first_cmd)
        self.assertNotIn("youtube:player_client=visionos", second_cmd)
        self.assertIn("deno", second_cmd)
        self.assertEqual(first_cmd[-2:], ["--", "https://www.youtube.com/watch?v=abc"])
        self.assertEqual(second_cmd[-2:], ["--", "https://www.youtube.com/watch?v=abc"])
        self.assertIn("visionos client failed", stderr.getvalue())

    def test_fetch_track_info_handles_invalid_and_multiline_json(self) -> None:
        payload = json.dumps({"url": _STREAM_URL, "acodec": "mp4a.40.2"})
        stderr = io.StringIO()
        with (
            patch("yt_hop.extract.subprocess.check_output", side_effect=["", payload]) as mock_co,
            contextlib.redirect_stderr(stderr),
        ):
            info = extract.fetch_track_info("https://www.youtube.com/watch?v=abc", yt_dlp_cmd=["/usr/bin/yt-dlp"])
        self.assertEqual(info["url"], _STREAM_URL)
        self.assertEqual(mock_co.call_count, 2)
        self.assertIn("visionos client failed", stderr.getvalue())

        multiline = '{"url": "https://a"}\n{"url": "https://b"}\n'
        with (
            patch("yt_hop.extract.subprocess.check_output", side_effect=[multiline, multiline]),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertIsNone(
                extract.fetch_track_info("https://music.youtube.com/browse/MPREb_123", yt_dlp_cmd=["/usr/bin/yt-dlp"])
            )

    def test_fetch_track_info_selects_format_and_respects_player_client_override(self) -> None:
        payload = json.dumps({"url": _STREAM_URL, "acodec": "opus"})
        with patch("yt_hop.extract.subprocess.check_output", return_value=payload) as mock_co:
            info = extract.fetch_track_info(
                "https://www.youtube.com/watch?v=abc", yt_dlp_cmd=["/usr/bin/yt-dlp"], output_format="opus"
            )
        self.assertIsNotNone(info)
        self.assertEqual(
            _flag_val(mock_co.call_args.args[0], "-f"),
            "ba[acodec=opus][protocol=https]/ba[protocol=https]",
        )

        # Explicit youtube: extractor args skip visionos so yt-dlp does not overwrite them
        for extra in (
            ["--extractor-args", "youtube:player_client=web"],
            ["--extractor-args", "youtube:player-client=web"],
            ["--extractor-args=YouTube:PLAYER-CLIENT=mweb"],
            ["--extractor-args", "youtube:lang=el"],
            ["--extractor-args=youtube:po_token=web+abc"],
        ):
            with (
                self.subTest(extra=extra),
                patch("yt_hop.extract.subprocess.check_output", side_effect=subprocess.CalledProcessError(1, "yt-dlp")) as mock_co_ov,
            ):
                self.assertIsNone(
                    extract.fetch_track_info("https://www.youtube.com/watch?v=abc", yt_dlp_cmd=["/usr/bin/yt-dlp", *extra])
                )
            self.assertEqual(mock_co_ov.call_count, 1)
            self.assertNotIn("youtube:player_client=visionos", mock_co_ov.call_args.args[0])

        # Non-youtube extractor args still try visionos first
        with patch("yt_hop.extract.subprocess.check_output", return_value=payload) as mock_co_other:
            info_other = extract.fetch_track_info(
                "https://www.youtube.com/watch?v=abc",
                yt_dlp_cmd=["/usr/bin/yt-dlp", "--extractor-args", "youtubetab:skip=authcheck"],
            )
        self.assertIsNotNone(info_other)
        self.assertIn("youtube:player_client=visionos", mock_co_other.call_args.args[0])

    def test_fetch_track_info_skips_visionos_when_cookies_enabled(self) -> None:
        payload = json.dumps({"url": _STREAM_URL, "acodec": "mp4a.40.2"})
        cases = (
            (["--cookies-from-browser", "firefox"], False),
            (["--cookies-from-browser=firefox"], False),
            (["--cookies", "/tmp/cookies.txt"], False),
            (["--cookies=/tmp/cookies.txt"], False),
            (["--cookies-from-browser", "firefox", "--no-cookies-from-browser"], True),
            (["--cookies", "/tmp/cookies.txt", "--no-cookies"], True),
        )
        for extra, expect_visionos in cases:
            with (
                self.subTest(extra=extra),
                patch("yt_hop.extract.subprocess.check_output", return_value=payload) as mock_co,
            ):
                info = extract.fetch_track_info(
                    "https://music.youtube.com/watch?v=abc", yt_dlp_cmd=["/usr/bin/yt-dlp", *extra]
                )
            self.assertIsNotNone(info)
            self.assertEqual(mock_co.call_count, 1)
            cmd = mock_co.call_args.args[0]
            if expect_visionos:
                self.assertIn("youtube:player_client=visionos", cmd)
            else:
                self.assertNotIn("youtube:player_client=visionos", cmd)

    def test_fetch_playlist_urls_expands_ids_and_preserves_host(self) -> None:
        yt_dlp_cmd = ["/usr/bin/yt-dlp", "--js-runtimes", "node"]
        for playlist_url, expected_host in (
            ("https://music.youtube.com/playlist?list=PL123", "music.youtube.com"),
            ("https://www.youtube.com/playlist?list=PL123", "www.youtube.com"),
        ):
            with (
                self.subTest(playlist_url=playlist_url),
                patch("yt_hop.extract.subprocess.check_output", return_value="id1\n\n id2 \n") as mock_co,
            ):
                urls = extract.fetch_playlist_urls(playlist_url, yt_dlp_cmd=yt_dlp_cmd)
            self.assertEqual(
                urls,
                [f"https://{expected_host}/watch?v=id1", f"https://{expected_host}/watch?v=id2"],
            )
            mock_co.assert_called_once_with(
                [*yt_dlp_cmd, "--flat-playlist", "--print", "id", "--", playlist_url],
                text=True,
            )

        with patch(
            "yt_hop.extract.subprocess.check_output",
            side_effect=subprocess.CalledProcessError(1, "yt-dlp"),
        ):
            self.assertIsNone(
                extract.fetch_playlist_urls("https://www.youtube.com/playlist?list=BAD", yt_dlp_cmd=yt_dlp_cmd)
            )


if __name__ == "__main__":
    unittest.main()
