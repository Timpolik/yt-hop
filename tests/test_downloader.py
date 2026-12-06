import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from yt_hop import downloader
from yt_hop.config import Config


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

    def test_output_dir_makedirs_error_skips_track_cleanly(self) -> None:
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
            patch("builtins.input", side_effect=["Song", "Artist", "Album"]),
            patch("yt_hop.downloader.os.makedirs", side_effect=PermissionError("denied")),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            result = downloader.download_track(
                "https://www.youtube.com/watch?v=permfail",
                sticky_artist="Prev Artist",
                sticky_album="Prev Album",
            )

        self.assertEqual(
            result, downloader.TrackResult("Prev Artist", "Prev Album", False)
        )
        self.assertIn("Failed to create output directory", stderr.getvalue())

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


class FormatAndBitrateBehaviorTests(unittest.TestCase):
    def test_decide_encoding_copy_vs_reencode_rules(self) -> None:
        aac_129 = {"acodec": "mp4a.40.2", "abr": 129.5}
        aac_256 = {"acodec": "mp4a.40.2", "abr": 256.2}
        opus_155 = {"acodec": "opus", "abr": 155.0}

        # Auto preserves matching native stream
        d_auto = downloader.decide_encoding(aac_129, "m4a", "auto")
        self.assertTrue(d_auto.copy_stream)
        self.assertEqual(d_auto.reason, "copying stream")

        # Matching target within ±8% VBR tolerance copies cleanly
        d_match = downloader.decide_encoding(aac_129, "m4a", "128k")
        self.assertTrue(d_match.copy_stream)
        self.assertEqual(d_match.reason, "copying stream")

        # Higher target than source copies and tells the user
        d_higher = downloader.decide_encoding(aac_129, "m4a", "256k")
        self.assertTrue(d_higher.copy_stream)
        self.assertIn("below requested 256k", d_higher.reason)

        # Lower target than source re-encodes down
        d_lower_96 = downloader.decide_encoding(aac_129, "m4a", "96k")
        self.assertFalse(d_lower_96.copy_stream)
        self.assertEqual(d_lower_96.target_bitrate, "96k")

        d_lower_128 = downloader.decide_encoding(aac_256, "m4a", "128k")
        self.assertFalse(d_lower_128.copy_stream)
        self.assertEqual(d_lower_128.target_bitrate, "128k")

        # Unknown bitrate on matching stream copies with notice
        d_unknown = downloader.decide_encoding({"acodec": "mp4a.40.2"}, "m4a", "192k")
        self.assertTrue(d_unknown.copy_stream)
        self.assertIn("source bitrate unknown", d_unknown.reason)
        self.assertIn("192k", d_unknown.reason)

        # Different formats transcode with format defaults (or explicit bitrate)
        d_mp3_auto = downloader.decide_encoding(opus_155, "mp3", "auto")
        self.assertFalse(d_mp3_auto.copy_stream)
        self.assertEqual(d_mp3_auto.target_bitrate, "192k")

        d_mp3_320 = downloader.decide_encoding(opus_155, "mp3", "320k")
        self.assertFalse(d_mp3_320.copy_stream)
        self.assertEqual(d_mp3_320.target_bitrate, "320k")

        d_opus_copy = downloader.decide_encoding(opus_155, "opus", "auto")
        self.assertTrue(d_opus_copy.copy_stream)

        d_opus_fallback = downloader.decide_encoding(aac_129, "opus", "auto")
        self.assertFalse(d_opus_fallback.copy_stream)
        self.assertEqual(d_opus_fallback.target_bitrate, "160k")

        # Direct callers get normalized bitrates (e.g. 128K -> 128k, 1m -> 1M)
        d_norm_aac = downloader.decide_encoding(aac_256, "m4a", "128K")
        self.assertFalse(d_norm_aac.copy_stream)
        self.assertEqual(d_norm_aac.target_bitrate, "128k")

        d_norm_mp3 = downloader.decide_encoding(opus_155, "mp3", "1m")
        self.assertFalse(d_norm_mp3.copy_stream)
        self.assertEqual(d_norm_mp3.target_bitrate, "1M")

        # libopus bitrate ceiling is clamped to 256k/channel (256k mono, 512k stereo)
        d_opus_mono = downloader.decide_encoding(
            {"acodec": "mp4a.40.2", "abr": 128.0, "audio_channels": 1},
            "opus",
            "320k",
        )
        self.assertFalse(d_opus_mono.copy_stream)
        self.assertEqual(d_opus_mono.target_bitrate, "256k")
        self.assertIn("clamped from 320k", d_opus_mono.reason)

        d_opus_stereo_ok = downloader.decide_encoding(
            {"acodec": "mp4a.40.2", "abr": 128.0, "audio_channels": 2},
            "opus",
            "320k",
        )
        self.assertFalse(d_opus_stereo_ok.copy_stream)
        self.assertEqual(d_opus_stereo_ok.target_bitrate, "320k")

        d_opus_stereo_cap = downloader.decide_encoding(
            {"acodec": "mp4a.40.2", "abr": 128.0, "audio_channels": 2},
            "opus",
            "1m",
        )
        self.assertFalse(d_opus_stereo_cap.copy_stream)
        self.assertEqual(d_opus_stereo_cap.target_bitrate, "512k")
        self.assertIn("clamped from 1M", d_opus_stereo_cap.reason)

        d_opus_max_ch_cap = downloader.decide_encoding(
            {"acodec": "mp4a.40.2", "abr": 128.0, "audio_channels": 16},
            "opus",
            "4m",
        )
        self.assertFalse(d_opus_max_ch_cap.copy_stream)
        self.assertEqual(d_opus_max_ch_cap.target_bitrate, "2048k")
        self.assertIn("clamped from 4M", d_opus_max_ch_cap.reason)

    def test_build_ffmpeg_cmd_for_mp3_and_opus(self) -> None:
        mp3_cmd = downloader.build_ffmpeg_cmd(
            "/tmp/in",
            "/tmp/out.mp3",
            copy_stream=False,
            output_format="mp3",
            bitrate="320k",
            title="Song",
        )
        self.assertEqual(mp3_cmd[mp3_cmd.index("-c:a") + 1], "libmp3lame")
        self.assertEqual(mp3_cmd[mp3_cmd.index("-b:a") + 1], "320k")
        self.assertIn("-id3v2_version", mp3_cmd)
        self.assertNotIn("+faststart", mp3_cmd)

        opus_copy_cmd = downloader.build_ffmpeg_cmd(
            "/tmp/in",
            "/tmp/out.opus",
            copy_stream=True,
            output_format="opus",
        )
        self.assertEqual(opus_copy_cmd[opus_copy_cmd.index("-c:a") + 1], "copy")
        self.assertNotIn("-af", opus_copy_cmd)
        self.assertNotIn("+faststart", opus_copy_cmd)

        opus_transcode_cmd = downloader.build_ffmpeg_cmd(
            "/tmp/in",
            "/tmp/out.opus",
            copy_stream=False,
            output_format="opus",
            bitrate="160k",
        )
        self.assertEqual(
            opus_transcode_cmd[opus_transcode_cmd.index("-af") + 1],
            "aformat=channel_layouts=7.1|6.1|5.1|5.0|quad|3.0|stereo|mono",
        )
        self.assertEqual(opus_transcode_cmd[opus_transcode_cmd.index("-c:a") + 1], "libopus")
        self.assertEqual(opus_transcode_cmd[opus_transcode_cmd.index("-b:a") + 1], "160k")
        self.assertNotIn("+faststart", opus_transcode_cmd)

    def test_ffmpeg_and_probe_guard_relative_paths_with_leading_dash_or_colon(self) -> None:
        dash_cmd = downloader.build_ffmpeg_cmd(
            "-in:raw",
            "-music/Artist/Song.m4a",
            copy_stream=True,
        )
        self.assertEqual(dash_cmd[dash_cmd.index("-i") + 1], os.path.join(".", "-in:raw"))
        self.assertEqual(dash_cmd[-1], os.path.join(".", "-music/Artist/Song.m4a"))

        colon_cmd = downloader.build_ffmpeg_cmd(
            "dir/in",
            "Music:2026/Artist/Song.m4a",
            copy_stream=True,
        )
        self.assertEqual(colon_cmd[colon_cmd.index("-i") + 1], "dir/in")
        self.assertEqual(colon_cmd[-1], os.path.join(".", "Music:2026/Artist/Song.m4a"))

        abs_cmd = downloader.build_ffmpeg_cmd(
            "/tmp/in:file",
            "/tmp/Music:2026/-Song.m4a",
            copy_stream=True,
        )
        self.assertEqual(abs_cmd[abs_cmd.index("-i") + 1], "/tmp/in:file")
        self.assertEqual(abs_cmd[-1], "/tmp/Music:2026/-Song.m4a")

        with (
            patch("yt_hop.downloader.shutil.which", return_value="/usr/bin/ffprobe"),
            patch(
                "yt_hop.downloader.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, stdout='{"streams":[{"bit_rate":"128000","channels":2}]}', stderr=""),
            ) as mock_run,
        ):
            self.assertEqual(downloader.probe_audio_bitrate("in:file"), 128.0)
            self.assertEqual(mock_run.call_args.args[0][-1], os.path.join(".", "in:file"))
            self.assertEqual(downloader.probe_audio_channels("-audio"), 2)
            self.assertEqual(mock_run.call_args.args[0][-1], os.path.join(".", "-audio"))

    def test_fetch_track_info_selects_format_and_respects_player_client_override(self) -> None:
        payload = json.dumps({"url": "https://rr1---sn-aaa.googlevideo.com/v", "acodec": "opus"})
        with patch("yt_hop.downloader.subprocess.check_output", return_value=payload) as mock_co:
            info = downloader.fetch_track_info(
                "https://www.youtube.com/watch?v=abc",
                yt_dlp_cmd=["/usr/bin/yt-dlp"],
                output_format="opus",
            )
        self.assertIsNotNone(info)
        cmd = mock_co.call_args.args[0]
        self.assertEqual(
            cmd[cmd.index("-f") + 1],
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
                patch(
                    "yt_hop.downloader.subprocess.check_output",
                    side_effect=subprocess.CalledProcessError(1, "yt-dlp"),
                ) as mock_co_override,
            ):
                info_none = downloader.fetch_track_info(
                    "https://www.youtube.com/watch?v=abc",
                    yt_dlp_cmd=["/usr/bin/yt-dlp", *extra],
                )
            self.assertIsNone(info_none)
            self.assertEqual(mock_co_override.call_count, 1)
            self.assertNotIn(
                "youtube:player_client=visionos",
                mock_co_override.call_args.args[0],
            )

        # Non-youtube extractor args still try visionos first
        with patch(
            "yt_hop.downloader.subprocess.check_output", return_value=payload
        ) as mock_co_other:
            info_other = downloader.fetch_track_info(
                "https://www.youtube.com/watch?v=abc",
                yt_dlp_cmd=["/usr/bin/yt-dlp", "--extractor-args", "youtubetab:skip=authcheck"],
            )
        self.assertIsNotNone(info_other)
        self.assertIn("youtube:player_client=visionos", mock_co_other.call_args.args[0])

    def test_fetch_track_info_skips_visionos_when_cookies_enabled(self) -> None:
        payload = json.dumps({"url": "https://rr1---sn-aaa.googlevideo.com/v", "acodec": "mp4a.40.2"})
        for extra in (
            ["--cookies-from-browser", "firefox"],
            ["--cookies-from-browser=firefox"],
            ["--cookies", "/tmp/cookies.txt"],
            ["--cookies=/tmp/cookies.txt"],
        ):
            with (
                self.subTest(extra=extra),
                patch("yt_hop.downloader.subprocess.check_output", return_value=payload) as mock_co,
            ):
                info = downloader.fetch_track_info(
                    "https://music.youtube.com/watch?v=abc",
                    yt_dlp_cmd=["/usr/bin/yt-dlp", *extra],
                )
            self.assertIsNotNone(info)
            self.assertEqual(mock_co.call_count, 1)
            self.assertNotIn("youtube:player_client=visionos", mock_co.call_args.args[0])

        # Negated cookie flags still try visionos first
        for negated in (
            ["--cookies-from-browser", "firefox", "--no-cookies-from-browser"],
            ["--cookies", "/tmp/cookies.txt", "--no-cookies"],
        ):
            with (
                self.subTest(negated=negated),
                patch("yt_hop.downloader.subprocess.check_output", return_value=payload) as mock_co,
            ):
                info = downloader.fetch_track_info(
                    "https://www.youtube.com/watch?v=abc",
                    yt_dlp_cmd=["/usr/bin/yt-dlp", *negated],
                )
            self.assertIsNotNone(info)
            self.assertEqual(mock_co.call_count, 1)
            self.assertIn("youtube:player_client=visionos", mock_co.call_args.args[0])

    def test_probe_audio_bitrate_prefers_ffprobe_and_falls_back_to_ffmpeg(self) -> None:
        ffprobe_json = json.dumps({"streams": [{"bit_rate": "192000"}], "format": {}})
        with (
            patch("yt_hop.downloader.shutil.which", return_value="/usr/bin/ffprobe"),
            patch(
                "yt_hop.downloader.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, stdout=ffprobe_json, stderr=""),
            ),
        ):
            self.assertEqual(downloader.probe_audio_bitrate("/tmp/a"), 192.0)

        ffmpeg_stderr = (
            "Duration: 00:03:00.00, start: 0.000000, bitrate: 131 kb/s\n"
            "  Stream #0:0: Audio: aac (LC), 44100 Hz, stereo, fltp, 128 kb/s\n"
        )
        with (
            patch("yt_hop.downloader.shutil.which", return_value=None),
            patch(
                "yt_hop.downloader.subprocess.run",
                return_value=subprocess.CompletedProcess([], 1, stdout="", stderr=ffmpeg_stderr),
            ),
        ):
            self.assertEqual(downloader.probe_audio_bitrate("/tmp/a"), 128.0)

        # Non-numeric or zero stream bit_rate (e.g. "N/A", "0") falls back to format.bit_rate
        for stream_rate in ("N/A", "0"):
            na_json = json.dumps(
                {"streams": [{"bit_rate": stream_rate}], "format": {"bit_rate": "131000"}}
            )
            with (
                self.subTest(stream_rate=stream_rate),
                patch("yt_hop.downloader.shutil.which", return_value="/usr/bin/ffprobe"),
                patch(
                    "yt_hop.downloader.subprocess.run",
                    return_value=subprocess.CompletedProcess([], 0, stdout=na_json, stderr=""),
                ) as mock_run,
            ):
                self.assertEqual(downloader.probe_audio_bitrate("/tmp/a"), 131.0)
                mock_run.assert_called_once()

        # Muxed streams never mistake video+audio tbr or container format.bit_rate for audio bitrate
        self.assertIsNone(
            downloader.extract_source_bitrate_kbps(
                {"vcodec": "avc1.42001E", "acodec": "mp4a.40.2", "abr": None, "tbr": 444.226}
            )
        )
        self.assertEqual(
            downloader.extract_source_bitrate_kbps(
                {"vcodec": "avc1.42001E", "acodec": "mp4a.40.2", "abr": 96.0, "tbr": 444.226}
            ),
            96.0,
        )
        self.assertEqual(
            downloader.extract_source_bitrate_kbps(
                {"vcodec": "none", "acodec": "mp4a.40.2", "tbr": 129.0}
            ),
            129.0,
        )
        muxed_ffprobe_na = json.dumps(
            {
                "streams": [
                    {"codec_type": "video", "bit_rate": "350000"},
                    {"codec_type": "audio", "bit_rate": "N/A"},
                ],
                "format": {"bit_rate": "444000"},
            }
        )
        muxed_ffmpeg_stderr = (
            "Duration: 00:03:00.00, start: 0.000000, bitrate: 444 kb/s\n"
            "  Stream #0:0: Video: h264, 640x360, 350 kb/s\n"
            "  Stream #0:1: Audio: aac (LC), 44100 Hz, stereo, fltp\n"
        )
        with (
            patch("yt_hop.downloader.shutil.which", return_value="/usr/bin/ffprobe"),
            patch(
                "yt_hop.downloader.subprocess.run",
                side_effect=[
                    subprocess.CompletedProcess([], 0, stdout=muxed_ffprobe_na, stderr=""),
                    subprocess.CompletedProcess([], 1, stdout="", stderr=muxed_ffmpeg_stderr),
                ],
            ),
        ):
            self.assertIsNone(downloader.probe_audio_bitrate("/tmp/muxed.mp4"))

        muxed_ffprobe_ok = json.dumps(
            {
                "streams": [
                    {"codec_type": "video", "bit_rate": "350000"},
                    {"codec_type": "audio", "bit_rate": "96000"},
                ],
                "format": {"bit_rate": "444000"},
            }
        )
        with (
            patch("yt_hop.downloader.shutil.which", return_value="/usr/bin/ffprobe"),
            patch(
                "yt_hop.downloader.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, stdout=muxed_ffprobe_ok, stderr=""),
            ),
        ):
            self.assertEqual(downloader.probe_audio_bitrate("/tmp/muxed.mp4"), 96.0)

    def test_probe_audio_channels_and_opus_mono_clamp_in_download_track(self) -> None:
        ch_json = json.dumps({"streams": [{"channels": 1}]})
        with (
            patch("yt_hop.downloader.shutil.which", return_value="/usr/bin/ffprobe"),
            patch(
                "yt_hop.downloader.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, stdout=ch_json, stderr=""),
            ),
        ):
            self.assertEqual(downloader.probe_audio_channels("/tmp/a"), 1)

        for layout, expected_ch in (("5.1", 6), ("7.1", 8), ("quad", 4)):
            with (
                self.subTest(layout=layout),
                patch("yt_hop.downloader.shutil.which", return_value=None),
                patch(
                    "yt_hop.downloader.subprocess.run",
                    return_value=subprocess.CompletedProcess(
                        [],
                        1,
                        stdout="",
                        stderr=f"  Stream #0:0: Audio: opus, 48000 Hz, {layout}, fltp\n",
                    ),
                ),
            ):
                self.assertEqual(downloader.probe_audio_channels("/tmp/a"), expected_ch)

        info = {
            "url": "https://rr1---sn-aaa.googlevideo.com/v",
            "acodec": "mp4a.40.2",
            "abr": 128.0,
            "title": "Mono Song",
        }
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = Config(output_dir=tmpdir, output_format="opus", audio_bitrate="320k")
            with (
                patch("yt_hop.downloader.fetch_track_info", return_value=info),
                patch("yt_hop.downloader.download_chunked", return_value=True),
                patch("yt_hop.downloader.probe_audio_channels", return_value=1) as mock_ch,
                patch("builtins.input", side_effect=["Mono Song", "Artist", "Album"]),
                patch("yt_hop.downloader.subprocess.run") as mock_ffmpeg,
                contextlib.redirect_stdout(stdout),
            ):
                result = downloader.download_track(
                    "https://www.youtube.com/watch?v=mono", config=cfg
                )

        self.assertTrue(result.succeeded)
        mock_ch.assert_called_once()
        ffmpeg_cmd = mock_ffmpeg.call_args.args[0]
        self.assertEqual(ffmpeg_cmd[ffmpeg_cmd.index("-c:a") + 1], "libopus")
        self.assertEqual(ffmpeg_cmd[ffmpeg_cmd.index("-b:a") + 1], "256k")
        self.assertIn("clamped from 320k", stdout.getvalue())

        # Native multi-channel Opus down-encoding probes channels instead of misclamping to 512k
        surround_info = {
            "url": "https://rr1---sn-aaa.googlevideo.com/v",
            "acodec": "opus",
            "abr": 768.0,
            "title": "Surround Song",
        }
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = Config(output_dir=tmpdir, output_format="opus", audio_bitrate="600k")
            with (
                patch("yt_hop.downloader.fetch_track_info", return_value=surround_info),
                patch("yt_hop.downloader.download_chunked", return_value=True),
                patch("yt_hop.downloader.probe_audio_channels", return_value=6) as mock_ch_51,
                patch("builtins.input", side_effect=["Surround Song", "Artist", "Album"]),
                patch("yt_hop.downloader.subprocess.run") as mock_ffmpeg_51,
                contextlib.redirect_stdout(stdout),
            ):
                result_51 = downloader.download_track(
                    "https://www.youtube.com/watch?v=surround", config=cfg
                )

        self.assertTrue(result_51.succeeded)
        mock_ch_51.assert_called_once()
        ffmpeg_cmd_51 = mock_ffmpeg_51.call_args.args[0]
        self.assertEqual(ffmpeg_cmd_51[ffmpeg_cmd_51.index("-c:a") + 1], "libopus")
        self.assertEqual(ffmpeg_cmd_51[ffmpeg_cmd_51.index("-b:a") + 1], "600k")
        self.assertNotIn("clamped", stdout.getvalue())

    def test_download_chunked_applies_custom_chunk_size_and_connect_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = os.path.join(tmpdir, "out")
            chunk_path = os.path.join(tmpdir, "chunk")

            def fake_curl(cmd: list[str], check: bool = False) -> subprocess.CompletedProcess[bytes]:
                with open(chunk_path, "wb") as f:
                    f.write(b"1234")
                return subprocess.CompletedProcess(cmd, 0)

            with patch("yt_hop.downloader.subprocess.run", side_effect=fake_curl) as mock_run:
                ok = downloader.download_chunked(
                    "https://rr1---sn-aaa.googlevideo.com/v",
                    dest,
                    {},
                    tmpdir,
                    chunk_size=1024,
                    connect_timeout=7,
                )

            self.assertTrue(ok)
            cmd = mock_run.call_args.args[0]
            self.assertEqual(cmd[cmd.index("--connect-timeout") + 1], "7")
            self.assertEqual(cmd[cmd.index("-r") + 1], "0-1023")
            self.assertNotIn("--proxy", cmd)

            with patch("yt_hop.downloader.subprocess.run", side_effect=fake_curl) as mock_proxy_run:
                ok_proxy = downloader.download_chunked(
                    "https://rr1---sn-aaa.googlevideo.com/v",
                    dest,
                    {},
                    tmpdir,
                    chunk_size=1024,
                    connect_timeout=7,
                    proxy="socks5://127.0.0.1:1080",
                )
            self.assertTrue(ok_proxy)
            proxy_cmd = mock_proxy_run.call_args.args[0]
            self.assertEqual(
                proxy_cmd[proxy_cmd.index("--proxy") + 1], "socks5://127.0.0.1:1080"
            )

    def test_download_track_forwards_yt_dlp_proxy_to_download_chunked(self) -> None:
        info = {
            "url": "https://rr1---sn-aaa.googlevideo.com/v",
            "acodec": "mp4a.40.2",
            "abr": 128.0,
            "title": "Song",
        }
        for yt_args, expected_proxy in (
            (("--proxy", "socks5://127.0.0.1:1080"), "socks5://127.0.0.1:1080"),
            (("--proxy=http://127.0.0.1:8080",), "http://127.0.0.1:8080"),
            (("--proxy", "http://a:1", "--proxy", ""), ""),
            (("--geo-verification-proxy", "http://geo:8080"), None),
        ):
            stdout = io.StringIO()
            with self.subTest(yt_args=yt_args), tempfile.TemporaryDirectory() as tmpdir:
                cfg = Config(output_dir=tmpdir, yt_dlp_args=yt_args)
                with (
                    patch("yt_hop.downloader.fetch_track_info", return_value=info),
                    patch("yt_hop.downloader.download_chunked", return_value=True) as mock_dl,
                    patch("builtins.input", side_effect=["Song", "Artist", "Album"]),
                    patch("yt_hop.downloader.subprocess.run"),
                    contextlib.redirect_stdout(stdout),
                ):
                    result = downloader.download_track(
                        "https://www.youtube.com/watch?v=ok", config=cfg
                    )
                self.assertTrue(result.succeeded)
                self.assertEqual(mock_dl.call_args.kwargs["proxy"], expected_proxy)

    def test_download_track_builds_yt_dlp_cmd_from_config_when_omitted(self) -> None:
        info = {
            "url": "https://rr1---sn-aaa.googlevideo.com/v",
            "acodec": "mp4a.40.2",
            "abr": 128.0,
            "title": "Song",
        }
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = Config(
                output_dir=tmpdir,
                cookies_from_browser="firefox",
                yt_dlp_args=("--proxy", "socks5://127.0.0.1:1080"),
            )
            with (
                patch("yt_hop.deps.resolve_yt_dlp", return_value=["/usr/bin/yt-dlp"]),
                patch("yt_hop.deps.resolve_js_runtime", return_value="deno"),
                patch(
                    "yt_hop.downloader.fetch_track_info", return_value=info
                ) as mock_fetch,
                patch("yt_hop.downloader.download_chunked", return_value=True) as mock_dl,
                patch("builtins.input", side_effect=["Song", "Artist", "Album"]),
                patch("yt_hop.downloader.subprocess.run"),
                contextlib.redirect_stdout(stdout),
            ):
                result = downloader.download_track(
                    "https://www.youtube.com/watch?v=ok", config=cfg
                )

        self.assertTrue(result.succeeded)
        self.assertEqual(
            mock_fetch.call_args.kwargs["yt_dlp_cmd"],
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
        self.assertEqual(
            mock_dl.call_args.kwargs["proxy"], "socks5://127.0.0.1:1080"
        )

    def test_download_track_uses_config_and_probes_missing_bitrate_after_download(self) -> None:
        info = {
            "url": "https://rr1---sn-aaa.googlevideo.com/v",
            "acodec": "mp4a.40.2",
            "title": "Song",
        }
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = Config(
                output_dir=tmpdir,
                output_format="m4a",
                audio_bitrate="96k",
                connect_timeout=5,
                chunk_size_mib=4,
            )
            with (
                patch("yt_hop.downloader.fetch_track_info", return_value=info) as mock_fetch,
                patch("yt_hop.downloader.download_chunked", return_value=True) as mock_dl,
                patch("yt_hop.downloader.probe_audio_bitrate", return_value=256.0) as mock_probe,
                patch("builtins.input", side_effect=["Song", "Artist", "Album"]),
                patch("yt_hop.downloader.subprocess.run") as mock_ffmpeg,
                contextlib.redirect_stdout(stdout),
            ):
                result = downloader.download_track(
                    "https://www.youtube.com/watch?v=ok", config=cfg
                )

        self.assertEqual(result, downloader.TrackResult("Artist", "Album", True))
        self.assertEqual(mock_fetch.call_args.kwargs["output_format"], "m4a")
        self.assertEqual(mock_dl.call_args.kwargs["chunk_size"], 4 << 20)
        self.assertEqual(mock_dl.call_args.kwargs["connect_timeout"], 5)
        mock_probe.assert_called_once()
        ffmpeg_cmd = mock_ffmpeg.call_args.args[0]
        self.assertEqual(ffmpeg_cmd[ffmpeg_cmd.index("-c:a") + 1], "aac")
        self.assertEqual(ffmpeg_cmd[ffmpeg_cmd.index("-b:a") + 1], "96k")
        self.assertTrue(ffmpeg_cmd[-1].endswith(os.path.join("Artist", "Song.m4a")))
        self.assertIn("re-encoding to AAC 96k", stdout.getvalue())

    def test_download_track_saves_mp3_extension_with_config(self) -> None:
        info = {
            "url": "https://rr1---sn-aaa.googlevideo.com/v",
            "acodec": "opus",
            "abr": 150.0,
            "title": "Song",
        }
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = Config(output_dir=tmpdir, output_format="mp3", audio_bitrate="320k")
            with (
                patch("yt_hop.downloader.fetch_track_info", return_value=info),
                patch("yt_hop.downloader.download_chunked", return_value=True),
                patch("builtins.input", side_effect=["Song", "Artist", "Album"]),
                patch("yt_hop.downloader.subprocess.run") as mock_ffmpeg,
                contextlib.redirect_stdout(stdout),
            ):
                result = downloader.download_track(
                    "https://www.youtube.com/watch?v=ok", config=cfg
                )

        self.assertTrue(result.succeeded)
        ffmpeg_cmd = mock_ffmpeg.call_args.args[0]
        self.assertEqual(ffmpeg_cmd[ffmpeg_cmd.index("-c:a") + 1], "libmp3lame")
        self.assertEqual(ffmpeg_cmd[ffmpeg_cmd.index("-b:a") + 1], "320k")
        self.assertTrue(ffmpeg_cmd[-1].endswith(os.path.join("Artist", "Song.mp3")))


if __name__ == "__main__":
    unittest.main()
