import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from yt_hop import downloader


class DownloaderHelperTests(unittest.TestCase):
    def test_sanitize_replaces_invalid_chars_and_uses_fallback(self) -> None:
        self.assertEqual(downloader.sanitize('  A/B:C*?"<>|  ', "Fallback"), "A_B_C______")
        self.assertEqual(downloader.sanitize("...", "Fallback"), "Fallback")
        self.assertEqual(downloader.sanitize("   ", "Fallback"), "Fallback")

    def test_prompt_field_keeps_default_clears_on_dash_and_accepts_input(self) -> None:
        with patch("builtins.input", return_value=""):
            self.assertEqual(downloader.prompt_field("Title", "Default"), "Default")
        with patch("builtins.input", return_value="-"):
            self.assertEqual(downloader.prompt_field("Title", "Default"), "")
        with patch("builtins.input", return_value="Custom"):
            self.assertEqual(downloader.prompt_field("Title", "Default"), "Custom")

    def test_build_candidates_derives_fvip_and_same_rr_backups(self) -> None:
        primary = (
            "https://rr3---sn-aaa.googlevideo.com/videoplayback"
            "?expire=123&mn=sn-aaa,sn-bbb&fvip=5"
        )
        candidates = downloader.build_candidates(primary)
        self.assertEqual(len(candidates), 3)
        self.assertEqual(candidates[0], primary)
        self.assertIn("rr5---sn-bbb.googlevideo.com", candidates[1])
        self.assertIn("fallback_count=1", candidates[1])
        self.assertIn("rr3---sn-bbb.googlevideo.com", candidates[2])
        self.assertIn("fallback_count=1", candidates[2])

    def test_parse_content_range_handles_last_header_and_unknown_total(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hdr = os.path.join(tmpdir, "headers")
            with open(hdr, "w", encoding="latin-1") as f:
                f.write("HTTP/1.1 302 Found\r\n\r\n")
                f.write("HTTP/1.1 206 Partial Content\r\n")
                f.write("Content-Range: bytes 0-99/250\r\n")
            self.assertEqual(downloader.parse_content_range(hdr), (0, 99, 250))

            with open(hdr, "w", encoding="latin-1") as f:
                f.write("content-range: bytes 100-199/*\r\n")
            self.assertEqual(downloader.parse_content_range(hdr), (100, 199, None))

            with open(hdr, "w", encoding="latin-1") as f:
                f.write("HTTP/1.1 200 OK\r\nContent-Length: 50\r\n")
            self.assertIsNone(downloader.parse_content_range(hdr))

    def test_is_aac_stream(self) -> None:
        self.assertTrue(downloader.is_aac_stream({"acodec": "mp4a.40.2"}))
        self.assertTrue(downloader.is_aac_stream({"acodec": "aac"}))
        self.assertFalse(downloader.is_aac_stream({"acodec": "opus"}))
        self.assertFalse(downloader.is_aac_stream({}))

    def test_build_ffmpeg_cmd_copy_and_transcode_modes(self) -> None:
        copy_cmd = downloader.build_ffmpeg_cmd(
            "/tmp/in",
            "/tmp/out.m4a",
            copy_stream=True,
            title="Song",
            artist="Artist",
            album="Album",
        )
        self.assertIn("-c:a", copy_cmd)
        self.assertEqual(copy_cmd[copy_cmd.index("-c:a") + 1], "copy")
        self.assertIn("+faststart", copy_cmd)
        self.assertIn("title=Song", copy_cmd)
        self.assertIn("artist=Artist", copy_cmd)
        self.assertIn("album=Album", copy_cmd)

        transcode_cmd = downloader.build_ffmpeg_cmd(
            "/tmp/in",
            "/tmp/out.m4a",
            copy_stream=False,
        )
        self.assertEqual(transcode_cmd[transcode_cmd.index("-c:a") + 1], "aac")
        self.assertIn("128k", transcode_cmd)
        self.assertIn("+faststart", transcode_cmd)
        self.assertNotIn("-metadata", transcode_cmd)

    def test_fetch_track_info_tries_visionos_then_falls_back(self) -> None:
        yt_dlp_cmd = ["/usr/bin/yt-dlp", "--js-runtimes", "deno", "--remote-components", "ejs:github"]
        payload = json.dumps({"url": "https://rr1---sn-aaa.googlevideo.com/v", "acodec": "mp4a.40.2"})
        stderr = io.StringIO()
        with (
            patch(
                "yt_hop.downloader.subprocess.check_output",
                side_effect=[subprocess.CalledProcessError(1, "yt-dlp"), payload],
            ) as mock_co,
            contextlib.redirect_stderr(stderr),
        ):
            info = downloader.fetch_track_info(
                "https://www.youtube.com/watch?v=abc",
                yt_dlp_cmd=yt_dlp_cmd,
            )

        self.assertIsNotNone(info)
        self.assertEqual(info["url"], "https://rr1---sn-aaa.googlevideo.com/v")
        self.assertEqual(mock_co.call_count, 2)
        first_cmd = mock_co.call_args_list[0].args[0]
        second_cmd = mock_co.call_args_list[1].args[0]
        self.assertIn("youtube:player_client=visionos", first_cmd)
        self.assertNotIn("youtube:player_client=visionos", second_cmd)
        self.assertIn("deno", second_cmd)
        self.assertEqual(first_cmd[-2:], ["--", "https://www.youtube.com/watch?v=abc"])
        self.assertEqual(second_cmd[-2:], ["--", "https://www.youtube.com/watch?v=abc"])
        self.assertIn("visionos client failed", stderr.getvalue())

    def test_fetch_track_info_handles_invalid_and_multiline_json(self) -> None:
        yt_dlp_cmd = ["/usr/bin/yt-dlp"]
        payload = json.dumps({"url": "https://rr1---sn-aaa.googlevideo.com/v", "acodec": "mp4a.40.2"})
        stderr = io.StringIO()
        with (
            patch(
                "yt_hop.downloader.subprocess.check_output",
                side_effect=["", payload],
            ) as mock_co,
            contextlib.redirect_stderr(stderr),
        ):
            info = downloader.fetch_track_info(
                "https://www.youtube.com/watch?v=abc",
                yt_dlp_cmd=yt_dlp_cmd,
            )

        self.assertIsNotNone(info)
        self.assertEqual(info["url"], "https://rr1---sn-aaa.googlevideo.com/v")
        self.assertEqual(mock_co.call_count, 2)
        self.assertIn("visionos client failed", stderr.getvalue())

        stderr = io.StringIO()
        multiline = '{"url": "https://a"}\n{"url": "https://b"}\n'
        with (
            patch(
                "yt_hop.downloader.subprocess.check_output",
                side_effect=[multiline, multiline],
            ),
            contextlib.redirect_stderr(stderr),
        ):
            self.assertIsNone(
                downloader.fetch_track_info(
                    "https://music.youtube.com/browse/MPREb_123",
                    yt_dlp_cmd=yt_dlp_cmd,
                )
            )


class DownloadTrackResultTests(unittest.TestCase):
    def test_unavailable_track_preserves_sticky_metadata_and_marks_failed(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch("yt_hop.downloader.fetch_track_info", return_value=None),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            result = downloader.download_track(
                "https://www.youtube.com/watch?v=bad",
                sticky_artist="Sticky Artist",
                sticky_album="Sticky Album",
            )

        self.assertEqual(
            result, downloader.TrackResult("Sticky Artist", "Sticky Album", False)
        )
        self.assertIn("Skipping unavailable track", stderr.getvalue())

    def test_ffmpeg_failure_skips_track_and_preserves_sticky_metadata(self) -> None:
        info = {
            "url": "https://rr1---sn-aaa.googlevideo.com/v",
            "acodec": "mp4a.40.2",
            "title": "Song",
        }
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch("yt_hop.downloader.BASE_DIR", tmpdir),
            patch("yt_hop.downloader.fetch_track_info", return_value=info),
            patch("yt_hop.downloader.download_chunked", return_value=True),
            patch("builtins.input", side_effect=["Song", "New Artist", "New Album"]),
            patch(
                "yt_hop.downloader.subprocess.run",
                side_effect=subprocess.CalledProcessError(1, "ffmpeg"),
            ),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            result = downloader.download_track(
                "https://www.youtube.com/watch?v=fffail",
                sticky_artist="Prev Artist",
                sticky_album="Prev Album",
            )

        self.assertEqual(
            result, downloader.TrackResult("Prev Artist", "Prev Album", False)
        )
        self.assertIn("ERROR: ffmpeg failed", stderr.getvalue())

    def test_successful_track_returns_updated_metadata_and_succeeded_true(self) -> None:
        info = {
            "url": "https://rr1---sn-aaa.googlevideo.com/v",
            "acodec": "mp4a.40.2",
            "title": "Song",
        }
        stdout = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch("yt_hop.downloader.BASE_DIR", tmpdir),
            patch("yt_hop.downloader.fetch_track_info", return_value=info),
            patch("yt_hop.downloader.download_chunked", return_value=True),
            patch("builtins.input", side_effect=["Song", "New Artist", "New Album"]),
            patch("yt_hop.downloader.subprocess.run") as mock_run,
            contextlib.redirect_stdout(stdout),
        ):
            result = downloader.download_track("https://www.youtube.com/watch?v=ok")

        mock_run.assert_called_once()
        self.assertEqual(
            result, downloader.TrackResult("New Artist", "New Album", True)
        )


if __name__ == "__main__":
    unittest.main()
