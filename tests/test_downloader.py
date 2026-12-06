import contextlib
import io
import json
import os
import subprocess
import tempfile
from typing import Any
import unittest
from unittest.mock import patch

from yt_hop import downloader
from yt_hop.config import Config

_STREAM_URL = "https://rr1---sn-aaa.googlevideo.com/v"
_WATCH_URL = "https://www.youtube.com/watch?v=ok"


def _flag_val(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


def _track_info(**overrides: Any) -> dict[str, Any]:
    return {"url": _STREAM_URL, "acodec": "mp4a.40.2", "title": "Song", **overrides}


def _completed(rc: int = 0, *, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, stdout=stdout, stderr=stderr)


@contextlib.contextmanager
def _patch_probe(ffprobe_bin: str | None, run_result: Any, *, is_side_effect: bool = False):
    run_kwargs = {"side_effect": run_result} if is_side_effect else {"return_value": run_result}
    with (
        patch("yt_hop.downloader.shutil.which", return_value=ffprobe_bin),
        patch("yt_hop.downloader.subprocess.run", **run_kwargs) as mock_run,
    ):
        yield mock_run


def _run_download_track(
    info: dict[str, Any] | None,
    *,
    url: str = _WATCH_URL,
    sticky: tuple[str, str] = ("", ""),
    inputs: tuple[str, ...] = ("Song", "Artist", "Album"),
    config_kwargs: dict[str, Any] | None = None,
    ffmpeg_side_effect: Any = None,
    extra_patches: dict[str, Any] | None = None,
) -> tuple[downloader.TrackResult, str, str, dict[str, Any]]:
    stdout, stderr = io.StringIO(), io.StringIO()
    mocks: dict[str, Any] = {}
    with contextlib.ExitStack() as stack:
        tmpdir = stack.enter_context(tempfile.TemporaryDirectory())
        cfg = Config(output_dir=tmpdir, **config_kwargs) if config_kwargs is not None else None
        if cfg is None:
            stack.enter_context(patch("yt_hop.downloader.BASE_DIR", tmpdir))
        mocks["fetch"] = stack.enter_context(
            patch("yt_hop.downloader.fetch_track_info", return_value=info)
        )
        mocks["download"] = stack.enter_context(
            patch("yt_hop.downloader.download_chunked", return_value=True)
        )
        stack.enter_context(patch("builtins.input", side_effect=list(inputs)))
        run_kwargs = {"side_effect": ffmpeg_side_effect} if ffmpeg_side_effect else {}
        mocks["ffmpeg"] = stack.enter_context(
            patch("yt_hop.downloader.subprocess.run", **run_kwargs)
        )
        for target, val in (extra_patches or {}).items():
            kw = {"side_effect": val} if isinstance(val, BaseException) else {"return_value": val}
            mocks[target] = stack.enter_context(patch(target, **kw))
        stack.enter_context(contextlib.redirect_stdout(stdout))
        stack.enter_context(contextlib.redirect_stderr(stderr))
        result = downloader.download_track(url, sticky[0], sticky[1], config=cfg)
    return result, stdout.getvalue(), stderr.getvalue(), mocks


class DownloaderHelperTests(unittest.TestCase):
    def test_sanitize_replaces_invalid_chars_and_uses_fallback(self) -> None:
        self.assertEqual(downloader.sanitize('  A/B:C*?"<>|  ', "Fallback"), "A_B_C______")
        self.assertEqual(downloader.sanitize("...", "Fallback"), "Fallback")
        self.assertEqual(downloader.sanitize("   ", "Fallback"), "Fallback")

    def test_prompt_field_keeps_default_clears_on_dash_and_accepts_input(self) -> None:
        for typed, expected in (("", "Default"), ("-", ""), ("Custom", "Custom")):
            with self.subTest(typed=typed), patch("builtins.input", return_value=typed):
                self.assertEqual(downloader.prompt_field("Title", "Default"), expected)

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
        cases = (
            ("HTTP/1.1 302 Found\r\n\r\nHTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-99/250\r\n", (0, 99, 250)),
            ("content-range: bytes 100-199/*\r\n", (100, 199, None)),
            ("HTTP/1.1 200 OK\r\nContent-Length: 50\r\n", None),
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            hdr = os.path.join(tmpdir, "headers")
            for raw, expected in cases:
                with open(hdr, "w", encoding="latin-1") as f:
                    f.write(raw)
                self.assertEqual(downloader.parse_content_range(hdr), expected)

    def test_is_aac_stream(self) -> None:
        for info, expected in (
            ({"acodec": "mp4a.40.2"}, True),
            ({"acodec": "aac"}, True),
            ({"acodec": "opus"}, False),
            ({}, False),
        ):
            self.assertEqual(downloader.is_aac_stream(info), expected)

    def test_build_ffmpeg_cmd_copy_and_transcode_modes(self) -> None:
        copy_cmd = downloader.build_ffmpeg_cmd(
            "/tmp/in", "/tmp/out.m4a", copy_stream=True, title="Song", artist="Artist", album="Album"
        )
        self.assertEqual(_flag_val(copy_cmd, "-c:a"), "copy")
        for token in ("+faststart", "title=Song", "artist=Artist", "album=Album"):
            self.assertIn(token, copy_cmd)

        transcode_cmd = downloader.build_ffmpeg_cmd("/tmp/in", "/tmp/out.m4a", copy_stream=False)
        self.assertEqual(_flag_val(transcode_cmd, "-c:a"), "aac")
        self.assertIn("128k", transcode_cmd)
        self.assertIn("+faststart", transcode_cmd)
        self.assertNotIn("-metadata", transcode_cmd)

    def test_fetch_track_info_tries_visionos_then_falls_back(self) -> None:
        yt_dlp_cmd = ["/usr/bin/yt-dlp", "--js-runtimes", "deno", "--remote-components", "ejs:github"]
        payload = json.dumps({"url": _STREAM_URL, "acodec": "mp4a.40.2"})
        stderr = io.StringIO()
        with (
            patch(
                "yt_hop.downloader.subprocess.check_output",
                side_effect=[subprocess.CalledProcessError(1, "yt-dlp"), payload],
            ) as mock_co,
            contextlib.redirect_stderr(stderr),
        ):
            info = downloader.fetch_track_info("https://www.youtube.com/watch?v=abc", yt_dlp_cmd=yt_dlp_cmd)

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
            patch("yt_hop.downloader.subprocess.check_output", side_effect=["", payload]) as mock_co,
            contextlib.redirect_stderr(stderr),
        ):
            info = downloader.fetch_track_info("https://www.youtube.com/watch?v=abc", yt_dlp_cmd=["/usr/bin/yt-dlp"])
        self.assertEqual(info["url"], _STREAM_URL)
        self.assertEqual(mock_co.call_count, 2)
        self.assertIn("visionos client failed", stderr.getvalue())

        multiline = '{"url": "https://a"}\n{"url": "https://b"}\n'
        with (
            patch("yt_hop.downloader.subprocess.check_output", side_effect=[multiline, multiline]),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertIsNone(
                downloader.fetch_track_info("https://music.youtube.com/browse/MPREb_123", yt_dlp_cmd=["/usr/bin/yt-dlp"])
            )


class DownloadTrackResultTests(unittest.TestCase):
    def test_unavailable_track_preserves_sticky_metadata_and_marks_failed(self) -> None:
        result, _, err, _ = _run_download_track(
            None, url="https://www.youtube.com/watch?v=bad", sticky=("Sticky Artist", "Sticky Album")
        )
        self.assertEqual(result, downloader.TrackResult("Sticky Artist", "Sticky Album", False))
        self.assertIn("Skipping unavailable track", err)

    def test_ffmpeg_failure_skips_track_and_preserves_sticky_metadata(self) -> None:
        result, _, err, _ = _run_download_track(
            _track_info(),
            url="https://www.youtube.com/watch?v=fffail",
            sticky=("Prev Artist", "Prev Album"),
            inputs=("Song", "New Artist", "New Album"),
            ffmpeg_side_effect=subprocess.CalledProcessError(1, "ffmpeg"),
        )
        self.assertEqual(result, downloader.TrackResult("Prev Artist", "Prev Album", False))
        self.assertIn("ERROR: ffmpeg failed", err)

    def test_output_dir_makedirs_error_skips_track_cleanly(self) -> None:
        result, _, err, _ = _run_download_track(
            _track_info(),
            url="https://www.youtube.com/watch?v=permfail",
            sticky=("Prev Artist", "Prev Album"),
            extra_patches={"yt_hop.downloader.os.makedirs": PermissionError("denied")},
        )
        self.assertEqual(result, downloader.TrackResult("Prev Artist", "Prev Album", False))
        self.assertIn("Failed to create output directory", err)

    def test_successful_track_returns_updated_metadata_and_succeeded_true(self) -> None:
        result, _, _, mocks = _run_download_track(
            _track_info(), inputs=("Song", "New Artist", "New Album")
        )
        mocks["ffmpeg"].assert_called_once()
        self.assertEqual(result, downloader.TrackResult("New Artist", "New Album", True))


class FormatAndBitrateBehaviorTests(unittest.TestCase):
    def test_decide_encoding_copy_vs_reencode_rules(self) -> None:
        aac_129 = {"acodec": "mp4a.40.2", "abr": 129.5}
        aac_256 = {"acodec": "mp4a.40.2", "abr": 256.2}
        opus_155 = {"acodec": "opus", "abr": 155.0}
        cases = (
            ("auto_copy", aac_129, "m4a", "auto", True, "", "copying stream"),
            ("vbr_tolerance_copy", aac_129, "m4a", "128k", True, "", "copying stream"),
            ("higher_target_skips_upsample", aac_129, "m4a", "256k", True, "", "below requested 256k"),
            ("lower_96k_reencode", aac_129, "m4a", "96k", False, "96k", "re-encoding"),
            ("lower_128k_reencode", aac_256, "m4a", "128k", False, "128k", "re-encoding"),
            ("unknown_bitrate_copy", {"acodec": "mp4a.40.2"}, "m4a", "192k", True, "", "source bitrate unknown"),
            ("mp3_auto_default", opus_155, "mp3", "auto", False, "192k", "transcoding"),
            ("mp3_320k", opus_155, "mp3", "320k", False, "320k", "transcoding"),
            ("opus_native_copy", opus_155, "opus", "auto", True, "", "copying stream"),
            ("opus_fallback_default", aac_129, "opus", "auto", False, "160k", "transcoding"),
            ("norm_uppercase_k", aac_256, "m4a", "128K", False, "128k", "re-encoding"),
            ("norm_lowercase_m", opus_155, "mp3", "1m", False, "1M", "transcoding"),
            ("opus_mono_clamp", {"acodec": "mp4a.40.2", "abr": 128.0, "audio_channels": 1}, "opus", "320k", False, "256k", "clamped from 320k"),
            ("opus_stereo_ok", {"acodec": "mp4a.40.2", "abr": 128.0, "audio_channels": 2}, "opus", "320k", False, "320k", "transcoding"),
            ("opus_stereo_cap", {"acodec": "mp4a.40.2", "abr": 128.0, "audio_channels": 2}, "opus", "1m", False, "512k", "clamped from 1M"),
            ("opus_max_ch_cap", {"acodec": "mp4a.40.2", "abr": 128.0, "audio_channels": 16}, "opus", "4m", False, "2048k", "clamped from 4M"),
        )
        for name, info, fmt, rate, expect_copy, expect_rate, reason_sub in cases:
            with self.subTest(case=name):
                dec = downloader.decide_encoding(info, fmt, rate)
                self.assertEqual(dec.copy_stream, expect_copy)
                self.assertEqual(dec.target_bitrate, expect_rate)
                self.assertIn(reason_sub, dec.reason)
                if name == "unknown_bitrate_copy":
                    self.assertIn("192k", dec.reason)

    def test_build_ffmpeg_cmd_for_mp3_and_opus(self) -> None:
        mp3_cmd = downloader.build_ffmpeg_cmd(
            "/tmp/in", "/tmp/out.mp3", copy_stream=False, output_format="mp3", bitrate="320k", title="Song"
        )
        self.assertEqual(_flag_val(mp3_cmd, "-c:a"), "libmp3lame")
        self.assertEqual(_flag_val(mp3_cmd, "-b:a"), "320k")
        self.assertIn("-id3v2_version", mp3_cmd)
        self.assertNotIn("+faststart", mp3_cmd)

        opus_copy = downloader.build_ffmpeg_cmd("/tmp/in", "/tmp/out.opus", copy_stream=True, output_format="opus")
        self.assertEqual(_flag_val(opus_copy, "-c:a"), "copy")
        self.assertNotIn("-af", opus_copy)
        self.assertNotIn("+faststart", opus_copy)

        opus_enc = downloader.build_ffmpeg_cmd(
            "/tmp/in", "/tmp/out.opus", copy_stream=False, output_format="opus", bitrate="160k"
        )
        self.assertEqual(_flag_val(opus_enc, "-af"), "aformat=channel_layouts=7.1|6.1|5.1|5.0|quad|3.0|stereo|mono")
        self.assertEqual(_flag_val(opus_enc, "-c:a"), "libopus")
        self.assertEqual(_flag_val(opus_enc, "-b:a"), "160k")
        self.assertNotIn("+faststart", opus_enc)

    def test_ffmpeg_and_probe_guard_relative_paths_with_leading_dash_or_colon(self) -> None:
        path_cases = (
            ("-in:raw", "-music/Artist/Song.m4a", os.path.join(".", "-in:raw"), os.path.join(".", "-music/Artist/Song.m4a")),
            ("dir/in", "Music:2026/Artist/Song.m4a", "dir/in", os.path.join(".", "Music:2026/Artist/Song.m4a")),
            ("/tmp/in:file", "/tmp/Music:2026/-Song.m4a", "/tmp/in:file", "/tmp/Music:2026/-Song.m4a"),
        )
        for src, dest, exp_src, exp_dest in path_cases:
            with self.subTest(src=src, dest=dest):
                cmd = downloader.build_ffmpeg_cmd(src, dest, copy_stream=True)
                self.assertEqual(_flag_val(cmd, "-i"), exp_src)
                self.assertEqual(cmd[-1], exp_dest)

        probe_out = _completed(0, stdout='{"streams":[{"bit_rate":"128000","channels":2}]}')
        with _patch_probe("/usr/bin/ffprobe", probe_out) as mock_run:
            self.assertEqual(downloader.probe_audio_bitrate("in:file"), 128.0)
            self.assertEqual(mock_run.call_args.args[0][-1], os.path.join(".", "in:file"))
            self.assertEqual(downloader.probe_audio_channels("-audio"), 2)
            self.assertEqual(mock_run.call_args.args[0][-1], os.path.join(".", "-audio"))

    def test_fetch_track_info_selects_format_and_respects_player_client_override(self) -> None:
        payload = json.dumps({"url": _STREAM_URL, "acodec": "opus"})
        with patch("yt_hop.downloader.subprocess.check_output", return_value=payload) as mock_co:
            info = downloader.fetch_track_info(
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
                patch("yt_hop.downloader.subprocess.check_output", side_effect=subprocess.CalledProcessError(1, "yt-dlp")) as mock_co_ov,
            ):
                self.assertIsNone(
                    downloader.fetch_track_info("https://www.youtube.com/watch?v=abc", yt_dlp_cmd=["/usr/bin/yt-dlp", *extra])
                )
            self.assertEqual(mock_co_ov.call_count, 1)
            self.assertNotIn("youtube:player_client=visionos", mock_co_ov.call_args.args[0])

        # Non-youtube extractor args still try visionos first
        with patch("yt_hop.downloader.subprocess.check_output", return_value=payload) as mock_co_other:
            info_other = downloader.fetch_track_info(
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
                patch("yt_hop.downloader.subprocess.check_output", return_value=payload) as mock_co,
            ):
                info = downloader.fetch_track_info(
                    "https://music.youtube.com/watch?v=abc", yt_dlp_cmd=["/usr/bin/yt-dlp", *extra]
                )
            self.assertIsNotNone(info)
            self.assertEqual(mock_co.call_count, 1)
            cmd = mock_co.call_args.args[0]
            if expect_visionos:
                self.assertIn("youtube:player_client=visionos", cmd)
            else:
                self.assertNotIn("youtube:player_client=visionos", cmd)

    def test_probe_audio_bitrate_prefers_ffprobe_and_falls_back_to_ffmpeg(self) -> None:
        with _patch_probe("/usr/bin/ffprobe", _completed(0, stdout=json.dumps({"streams": [{"bit_rate": "192000"}], "format": {}}))):
            self.assertEqual(downloader.probe_audio_bitrate("/tmp/a"), 192.0)

        ffmpeg_stderr = (
            "Duration: 00:03:00.00, start: 0.000000, bitrate: 131 kb/s\n"
            "  Stream #0:0: Audio: aac (LC), 44100 Hz, stereo, fltp, 128 kb/s\n"
        )
        with _patch_probe(None, _completed(1, stderr=ffmpeg_stderr)):
            self.assertEqual(downloader.probe_audio_bitrate("/tmp/a"), 128.0)

        # Non-numeric or zero stream bit_rate falls back to format.bit_rate
        for stream_rate in ("N/A", "0"):
            na_json = json.dumps({"streams": [{"bit_rate": stream_rate}], "format": {"bit_rate": "131000"}})
            with self.subTest(stream_rate=stream_rate), _patch_probe("/usr/bin/ffprobe", _completed(0, stdout=na_json)) as mock_run:
                self.assertEqual(downloader.probe_audio_bitrate("/tmp/a"), 131.0)
                mock_run.assert_called_once()

        # Muxed streams never mistake video+audio tbr or container format.bit_rate for audio bitrate
        self.assertIsNone(
            downloader.extract_source_bitrate_kbps({"vcodec": "avc1.42001E", "acodec": "mp4a.40.2", "abr": None, "tbr": 444.226})
        )
        self.assertEqual(
            downloader.extract_source_bitrate_kbps({"vcodec": "avc1.42001E", "acodec": "mp4a.40.2", "abr": 96.0, "tbr": 444.226}),
            96.0,
        )
        self.assertEqual(
            downloader.extract_source_bitrate_kbps({"vcodec": "none", "acodec": "mp4a.40.2", "tbr": 129.0}),
            129.0,
        )

        muxed_na = json.dumps({
            "streams": [{"codec_type": "video", "bit_rate": "350000"}, {"codec_type": "audio", "bit_rate": "N/A"}],
            "format": {"bit_rate": "444000"},
        })
        muxed_stderr = (
            "Duration: 00:03:00.00, start: 0.000000, bitrate: 444 kb/s\n"
            "  Stream #0:0: Video: h264, 640x360, 350 kb/s\n"
            "  Stream #0:1: Audio: aac (LC), 44100 Hz, stereo, fltp\n"
        )
        with _patch_probe("/usr/bin/ffprobe", [_completed(0, stdout=muxed_na), _completed(1, stderr=muxed_stderr)], is_side_effect=True):
            self.assertIsNone(downloader.probe_audio_bitrate("/tmp/muxed.mp4"))

        muxed_ok = json.dumps({
            "streams": [{"codec_type": "video", "bit_rate": "350000"}, {"codec_type": "audio", "bit_rate": "96000"}],
            "format": {"bit_rate": "444000"},
        })
        with _patch_probe("/usr/bin/ffprobe", _completed(0, stdout=muxed_ok)):
            self.assertEqual(downloader.probe_audio_bitrate("/tmp/muxed.mp4"), 96.0)

    def test_probe_audio_channels_and_opus_mono_clamp_in_download_track(self) -> None:
        with _patch_probe("/usr/bin/ffprobe", _completed(0, stdout=json.dumps({"streams": [{"channels": 1}]}))):
            self.assertEqual(downloader.probe_audio_channels("/tmp/a"), 1)

        for layout, expected_ch in (("5.1", 6), ("7.1", 8), ("quad", 4)):
            stderr = f"  Stream #0:0: Audio: opus, 48000 Hz, {layout}, fltp\n"
            with self.subTest(layout=layout), _patch_probe(None, _completed(1, stderr=stderr)):
                self.assertEqual(downloader.probe_audio_channels("/tmp/a"), expected_ch)

        # Mono transcode clamps 320k -> 256k; native 5.1 surround Opus 768k -> 600k does not clamp
        track_cases = (
            ("mono_clamp", _track_info(abr=128.0, title="Mono Song"), "320k", 1, "256k", True),
            ("surround_no_clamp", _track_info(acodec="opus", abr=768.0, title="Surround Song"), "600k", 6, "600k", False),
        )
        for name, info, req_rate, probed_ch, exp_rate, expect_clamped in track_cases:
            with self.subTest(case=name):
                res, out, _, mocks = _run_download_track(
                    info,
                    config_kwargs={"output_format": "opus", "audio_bitrate": req_rate},
                    extra_patches={"yt_hop.downloader.probe_audio_channels": probed_ch},
                )
                self.assertTrue(res.succeeded)
                mocks["yt_hop.downloader.probe_audio_channels"].assert_called_once()
                cmd = mocks["ffmpeg"].call_args.args[0]
                self.assertEqual(_flag_val(cmd, "-c:a"), "libopus")
                self.assertEqual(_flag_val(cmd, "-b:a"), exp_rate)
                if expect_clamped:
                    self.assertIn(f"clamped from {req_rate}", out)
                else:
                    self.assertNotIn("clamped", out)

    def test_download_chunked_applies_custom_chunk_size_and_connect_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest, chunk_path = os.path.join(tmpdir, "out"), os.path.join(tmpdir, "chunk")

            def fake_curl(cmd: list[str], check: bool = False) -> subprocess.CompletedProcess[bytes]:
                with open(chunk_path, "wb") as f:
                    f.write(b"1234")
                return subprocess.CompletedProcess(cmd, 0)

            for proxy in (None, "socks5://127.0.0.1:1080"):
                with self.subTest(proxy=proxy), patch("yt_hop.downloader.subprocess.run", side_effect=fake_curl) as mock_run:
                    ok = downloader.download_chunked(
                        _STREAM_URL, dest, {}, tmpdir, chunk_size=1024, connect_timeout=7, proxy=proxy
                    )
                self.assertTrue(ok)
                cmd = mock_run.call_args.args[0]
                self.assertEqual(_flag_val(cmd, "--connect-timeout"), "7")
                self.assertEqual(_flag_val(cmd, "-r"), "0-1023")
                if proxy is None:
                    self.assertNotIn("--proxy", cmd)
                else:
                    self.assertEqual(_flag_val(cmd, "--proxy"), proxy)

    def test_download_track_forwards_yt_dlp_proxy_to_download_chunked(self) -> None:
        for yt_args, expected_proxy in (
            (("--proxy", "socks5://127.0.0.1:1080"), "socks5://127.0.0.1:1080"),
            (("--proxy=http://127.0.0.1:8080",), "http://127.0.0.1:8080"),
            (("--proxy", "http://a:1", "--proxy", ""), ""),
            (("--geo-verification-proxy", "http://geo:8080"), None),
        ):
            with self.subTest(yt_args=yt_args):
                res, _, _, mocks = _run_download_track(
                    _track_info(abr=128.0), config_kwargs={"yt_dlp_args": yt_args}
                )
                self.assertTrue(res.succeeded)
                self.assertEqual(mocks["download"].call_args.kwargs["proxy"], expected_proxy)

    def test_download_track_builds_yt_dlp_cmd_from_config_when_omitted(self) -> None:
        res, _, _, mocks = _run_download_track(
            _track_info(abr=128.0),
            config_kwargs={
                "cookies_from_browser": "firefox",
                "yt_dlp_args": ("--proxy", "socks5://127.0.0.1:1080"),
            },
            extra_patches={
                "yt_hop.deps.resolve_yt_dlp": ["/usr/bin/yt-dlp"],
                "yt_hop.deps.resolve_js_runtime": "deno",
            },
        )
        self.assertTrue(res.succeeded)
        self.assertEqual(
            mocks["fetch"].call_args.kwargs["yt_dlp_cmd"],
            [
                "/usr/bin/yt-dlp", "--js-runtimes", "deno",
                "--remote-components", "ejs:github",
                "--proxy", "socks5://127.0.0.1:1080",
                "--cookies-from-browser", "firefox",
            ],
        )
        self.assertEqual(mocks["download"].call_args.kwargs["proxy"], "socks5://127.0.0.1:1080")

    def test_download_track_uses_config_and_probes_missing_bitrate_after_download(self) -> None:
        res, out, _, mocks = _run_download_track(
            _track_info(),
            config_kwargs={
                "output_format": "m4a",
                "audio_bitrate": "96k",
                "connect_timeout": 5,
                "chunk_size_mib": 4,
            },
            extra_patches={"yt_hop.downloader.probe_audio_bitrate": 256.0},
        )
        self.assertEqual(res, downloader.TrackResult("Artist", "Album", True))
        self.assertEqual(mocks["fetch"].call_args.kwargs["output_format"], "m4a")
        self.assertEqual(mocks["download"].call_args.kwargs["chunk_size"], 4 << 20)
        self.assertEqual(mocks["download"].call_args.kwargs["connect_timeout"], 5)
        mocks["yt_hop.downloader.probe_audio_bitrate"].assert_called_once()
        cmd = mocks["ffmpeg"].call_args.args[0]
        self.assertEqual(_flag_val(cmd, "-c:a"), "aac")
        self.assertEqual(_flag_val(cmd, "-b:a"), "96k")
        self.assertTrue(cmd[-1].endswith(os.path.join("Artist", "Song.m4a")))
        self.assertIn("re-encoding to AAC 96k", out)

    def test_download_track_saves_mp3_extension_with_config(self) -> None:
        res, _, _, mocks = _run_download_track(
            _track_info(acodec="opus", abr=150.0),
            config_kwargs={"output_format": "mp3", "audio_bitrate": "320k"},
        )
        self.assertTrue(res.succeeded)
        cmd = mocks["ffmpeg"].call_args.args[0]
        self.assertEqual(_flag_val(cmd, "-c:a"), "libmp3lame")
        self.assertEqual(_flag_val(cmd, "-b:a"), "320k")
        self.assertTrue(cmd[-1].endswith(os.path.join("Artist", "Song.mp3")))


if __name__ == "__main__":
    unittest.main()
