import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from typing import Any
from unittest.mock import patch

from yt_hop import downloader
from yt_hop.config import Config
from yt_hop.probe import AudioProbeResult

_STREAM_URL = "https://rr1---sn-aaa.googlevideo.com/v"
_WATCH_URL = "https://www.youtube.com/watch?v=ok"


def _flag_val(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


def _track_info(**overrides: Any) -> dict[str, Any]:
    return {"url": _STREAM_URL, "acodec": "mp4a.40.2", "title": "Song", **overrides}


def _fake_ffmpeg_write(cmd: list[str], check: bool = False) -> subprocess.CompletedProcess[bytes]:
    with open(cmd[-1], "wb") as f:
        f.write(b"ENCODED")
    return subprocess.CompletedProcess(cmd, 0)


def _run_download_track(
    info: dict[str, Any] | None,
    *,
    url: str = _WATCH_URL,
    sticky: tuple[str, str] = ("", ""),
    inputs: tuple[str, ...] = ("Song", "Artist", "Album"),
    config_kwargs: dict[str, Any] | None = None,
    ffmpeg_side_effect: Any = None,
    extra_patches: dict[str, Any] | None = None,
    metadata_prompter: Any = None,
    output_dir: str | None = None,
) -> tuple[downloader.TrackResult, str, str, dict[str, Any]]:
    stdout, stderr = io.StringIO(), io.StringIO()
    mocks: dict[str, Any] = {}
    with contextlib.ExitStack() as stack:
        tmpdir = output_dir or stack.enter_context(tempfile.TemporaryDirectory())
        cfg = Config(output_dir=tmpdir, **(config_kwargs or {}))
        mocks["fetch"] = stack.enter_context(
            patch("yt_hop.downloader.fetch_track_info", return_value=info)
        )
        mocks["download"] = stack.enter_context(
            patch("yt_hop.downloader.download_chunked", return_value=True)
        )
        mocks["input"] = stack.enter_context(
            patch("builtins.input", side_effect=list(inputs))
        )
        effect = _fake_ffmpeg_write if ffmpeg_side_effect is None else ffmpeg_side_effect
        mocks["ffmpeg"] = stack.enter_context(
            patch("yt_hop.audio.subprocess.run", side_effect=effect)
        )
        for target, val in (extra_patches or {}).items():
            kw = {"side_effect": val} if isinstance(val, BaseException) else {"return_value": val}
            mocks[target] = stack.enter_context(patch(target, **kw))
        stack.enter_context(contextlib.redirect_stdout(stdout))
        stack.enter_context(contextlib.redirect_stderr(stderr))
        dl_kwargs: dict[str, Any] = {"yt_dlp_cmd": ["/usr/bin/yt-dlp"], "config": cfg}
        if metadata_prompter is not None:
            dl_kwargs["metadata_prompter"] = metadata_prompter
        result = downloader.download_track(url, sticky[0], sticky[1], **dl_kwargs)
    return result, stdout.getvalue(), stderr.getvalue(), mocks


class DownloaderHelperTests(unittest.TestCase):
    def test_build_candidates_derives_fvip_and_same_rr_backups(self) -> None:
        primary = (
            "https://rr3---sn-aaa.googlevideo.com/videoplayback"
            "?expire=123&mn=sn-aaa,sn-bbb&fvip=5"
        )
        candidates = downloader.build_cdn_candidates(primary)
        self.assertEqual(len(candidates), 3)
        self.assertEqual(candidates[0], primary)
        self.assertIn("rr5---sn-bbb.googlevideo.com", candidates[1])
        self.assertIn("fallback_count=1", candidates[1])
        self.assertIn("rr3---sn-bbb.googlevideo.com", candidates[2])
        self.assertIn("fallback_count=1", candidates[2])

    def test_build_cdn_candidates_ignores_non_ascii_digit_fvip(self) -> None:
        for bad_fvip in (r"\1", "5/evil", "²", "abc", "9" * 60):
            with self.subTest(fvip=bad_fvip):
                primary = (
                    "https://rr3---sn-aaa.googlevideo.com/videoplayback"
                    f"?expire=123&mn=sn-aaa,sn-bbb&fvip={bad_fvip}"
                )
                candidates = downloader.build_cdn_candidates(primary)
                self.assertEqual(len(candidates), 2)
                self.assertEqual(candidates[0], primary)
                self.assertIn("rr3---sn-bbb.googlevideo.com", candidates[1])
                self.assertIn("fallback_count=1", candidates[1])

    def test_build_cdn_candidates_validates_mn_nodes_and_googlevideo_scope(self) -> None:
        for primary in (
            "https://rr3---sn-aaa.googlevideo.com/videoplayback?expire=123&mn=sn-aaa,sn-bbb/evil&fvip=5",
            "https://rr3---sn-aaa.googlevideo.com/videoplayback?expire=123&mn=sn-aaa,sn-bbb@evil.example&fvip=5",
            "https://rr3---sn-aaa.googlevideo.com/videoplayback?expire=123&mn=rr3---sn-aaa.googlevideo.com,evil.example/&fvip=5",
            "https://rr3---sn-aaa.googlevideo.com/videoplayback?expire=123&mn=googlevideo,evil&fvip=5",
            "https://rr3---sn-aaa.googlevideo.com/videoplayback?expire=123&mn=rr3,sn-bbb&fvip=5",
            "https://rr3---sn-aaa.googlevideo.com/videoplayback?expire=123&mn=a,sn-bbb&fvip=5",
            "https://---sn-aaa.googlevideo.com/videoplayback?expire=123&mn=sn-aaa,sn-bbb&fvip=5",
            "https://rr3---.googlevideo.com/videoplayback?expire=123&fvip=5",
            f"https://rr3---sn-aaa.googlevideo.com/videoplayback?expire=123&mn=sn-aaa,{'a' * 60}&fvip=5",
            "https://cdn.example.com/audio?mn=cdn,other&fvip=2",
        ):
            with self.subTest(primary=primary):
                self.assertEqual(downloader.build_cdn_candidates(primary), [primary])

        # Skips malformed or overlong mn entries to pick a subsequent valid node, and preserves ISP cache suffixes
        for mn_param in (
            "sn-aaa,bad/node,sn-bbb",
            f"sn-aaa,{'a' * 60},sn-bbb",
        ):
            with self.subTest(mn=mn_param):
                mixed = (
                    "https://rr3---sn-aaa.c.googlevideo.com/videoplayback"
                    f"?expire=123&mn={mn_param}&fvip=5"
                )
                candidates = downloader.build_cdn_candidates(mixed)
                self.assertEqual(len(candidates), 3)
                self.assertIn("rr5---sn-bbb.c.googlevideo.com", candidates[1])
                self.assertIn("rr3---sn-bbb.c.googlevideo.com", candidates[2])

    def test_build_cdn_candidates_matches_exact_host_node_segment(self) -> None:
        # Suffixed ISP cache node fails over cleanly to its shorter base node regardless of mn order
        for mn_param in (
            "sn-4g5ednsd-30al,sn-4g5ednsd",
            "sn-4g5ednsd,sn-4g5ednsd-30al,sn-4g5e6nsd",
        ):
            with self.subTest(mn=mn_param):
                primary = (
                    "https://rr3---sn-4g5ednsd-30al.googlevideo.com/videoplayback"
                    f"?expire=123&mn={mn_param}&fvip=5"
                )
                candidates = downloader.build_cdn_candidates(primary)
                self.assertEqual(len(candidates), 3)
                self.assertEqual(candidates[0], primary)
                self.assertIn("rr5---sn-4g5ednsd.googlevideo.com", candidates[1])
                self.assertIn("rr3---sn-4g5ednsd.googlevideo.com", candidates[2])

        # Bare node hostnames without an rr prefix rewrite cleanly without duplicating candidates
        bare = (
            "https://sn-aaa.googlevideo.com/videoplayback"
            "?expire=123&mn=sn-aaa,sn-bbb&fvip=5"
        )
        bare_candidates = downloader.build_cdn_candidates(bare)
        self.assertEqual(len(bare_candidates), 2)
        self.assertIn("sn-bbb.googlevideo.com", bare_candidates[1])

    def test_parse_content_range_handles_last_header_and_unknown_total(self) -> None:
        cases = (
            ("HTTP/1.1 302 Found\r\n\r\nHTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-99/250\r\n", (0, 99, 250)),
            ("HTTP/1.1 302 Found\r\nContent-Range: bytes 0-99/250\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 50\r\n", None),
            ("content-range: bytes 100-199/*\r\n", (100, 199, None)),
            ("HTTP/1.1 200 OK\r\nContent-Length: 50\r\n", None),
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            hdr = os.path.join(tmpdir, "headers")
            for raw, expected in cases:
                with open(hdr, "w", encoding="latin-1") as f:
                    f.write(raw)
                self.assertEqual(downloader.parse_content_range(hdr), expected)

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
                self.assertIn("-fLg", cmd)
                self.assertEqual(cmd[-2:], ["--", _STREAM_URL])
                self.assertEqual(_flag_val(cmd, "--connect-timeout"), "7")
                self.assertEqual(_flag_val(cmd, "-r"), "0-1023")
                if proxy is None:
                    self.assertNotIn("--proxy", cmd)
                else:
                    self.assertEqual(_flag_val(cmd, "--proxy"), proxy)

    def test_download_chunked_validates_content_range_span(self) -> None:
        cases = (
            (
                "valid_two_chunks",
                [
                    (b"abcd", "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-3/6\r\n"),
                    (b"ef", "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 4-5/6\r\n"),
                ],
                True,
                b"abcdef",
            ),
            (
                "truncated_chunk_fails",
                [
                    (b"ab", "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-3/4\r\n"),
                ],
                False,
                None,
            ),
            (
                "oversized_chunk_fails",
                [
                    (b"ab", "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-0/4\r\n"),
                ],
                False,
                None,
            ),
            (
                "cr_end_before_cr_start_fails",
                [
                    (b"abcd", "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-3/8\r\n"),
                    (b"ef", "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 4-2/8\r\n"),
                ],
                False,
                None,
            ),
            (
                "zero_byte_chunk_after_known_total_fails",
                [
                    (b"abcd", "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-3/8\r\n"),
                    (b"", "HTTP/1.1 204 No Content\r\n"),
                ],
                False,
                None,
            ),
            (
                "zero_byte_chunk_with_unknown_total_succeeds",
                [
                    (b"abcd", "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-3/*\r\n"),
                    (b"", "HTTP/1.1 204 No Content\r\n"),
                ],
                True,
                b"abcd",
            ),
            (
                "cr_end_past_total_fails",
                [
                    (b"abcdef", "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-5/4\r\n"),
                ],
                False,
                None,
            ),
            (
                "total_changes_mid_download_fails",
                [
                    (b"abcd", "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-3/8\r\n"),
                    (b"ef", "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 4-5/6\r\n"),
                ],
                False,
                None,
            ),
            (
                "total_becomes_unknown_mid_download_fails",
                [
                    (b"abcd", "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-3/8\r\n"),
                    (b"ef", "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 4-5/*\r\n"),
                ],
                False,
                None,
            ),
            (
                "http_206_without_content_range_fails",
                [
                    (b"abcd", "HTTP/1.1 206 Partial Content\r\nContent-Length: 4\r\n"),
                ],
                False,
                None,
            ),
            (
                "http_200_full_body_succeeds",
                [
                    (b"abcdef", "HTTP/1.1 200 OK\r\nContent-Length: 6\r\n"),
                ],
                True,
                b"abcdef",
            ),
            (
                "missing_chunk_file_on_304_fails",
                [
                    (None, "HTTP/1.1 304 Not Modified\r\n"),
                ],
                False,
                None,
            ),
            (
                "stale_chunk_removed_and_304_after_unknown_total_fails",
                [
                    (b"abcd", "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-3/*\r\n"),
                    (None, "HTTP/1.1 304 Not Modified\r\n"),
                ],
                False,
                None,
            ),
            (
                "non_206_with_content_range_fails",
                [
                    (b"abcd", "HTTP/1.1 200 OK\r\nContent-Range: bytes 0-3/4\r\n"),
                ],
                False,
                None,
            ),
        )
        for name, responses, expected_ok, expected_body in cases:
            with self.subTest(case=name):
                self._assert_chunked_range_case(responses, expected_ok, expected_body)

    def _assert_chunked_range_case(
        self,
        responses: list[tuple[bytes | None, str]],
        expected_ok: bool,
        expected_body: bytes | None,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = os.path.join(tmpdir, "out")
            chunk_path = os.path.join(tmpdir, "chunk")
            hdr_path = os.path.join(tmpdir, "headers")
            it = iter(responses)

            def fake_curl(cmd: list[str], check: bool = False) -> subprocess.CompletedProcess[bytes]:
                body, hdrs = next(it)
                if body is not None:
                    with open(chunk_path, "wb") as f:
                        f.write(body)
                with open(hdr_path, "w", encoding="latin-1") as f:
                    f.write(hdrs)
                return subprocess.CompletedProcess(cmd, 0)

            with patch("yt_hop.downloader.subprocess.run", side_effect=fake_curl):
                ok = downloader.download_chunked(
                    _STREAM_URL, dest, {}, tmpdir, chunk_size=4
                )
            self.assertEqual(ok, expected_ok)
            if expected_body is None:
                self.assertFalse(os.path.exists(dest))
            else:
                with open(dest, "rb") as f:
                    self.assertEqual(f.read(), expected_body)


class DownloadTrackTests(unittest.TestCase):
    def test_unavailable_track_preserves_sticky_metadata_and_marks_failed(self) -> None:
        result, _, err, _ = _run_download_track(
            None, url="https://www.youtube.com/watch?v=bad", sticky=("Sticky Artist", "Sticky Album")
        )
        self.assertEqual(result, downloader.TrackResult("Sticky Artist", "Sticky Album", False))
        self.assertIn("Skipping unavailable track", err)

    def test_ffmpeg_failure_skips_track_and_preserves_sticky_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as out_dir:
            artist_dir = os.path.join(out_dir, "New Artist")
            os.makedirs(artist_dir)
            existing = os.path.join(artist_dir, "Song.m4a")
            with open(existing, "wb") as f:
                f.write(b"EXISTING_TRACK")

            def failing_ffmpeg(cmd: list[str], check: bool = False) -> None:
                with open(cmd[-1], "wb") as f:
                    f.write(b"PARTIAL")
                raise subprocess.CalledProcessError(1, "ffmpeg")

            result, _, err, _ = _run_download_track(
                _track_info(),
                url="https://www.youtube.com/watch?v=fffail",
                sticky=("Prev Artist", "Prev Album"),
                inputs=("Song", "New Artist", "New Album"),
                ffmpeg_side_effect=failing_ffmpeg,
                output_dir=out_dir,
            )
            self.assertEqual(result, downloader.TrackResult("Prev Artist", "Prev Album", False))
            self.assertIn("ERROR: ffmpeg failed", err)
            self.assertEqual(os.listdir(artist_dir), ["Song.m4a"])
            with open(existing, "rb") as f:
                self.assertEqual(f.read(), b"EXISTING_TRACK")

    def test_ffmpeg_interrupt_cleans_up_staged_output_and_preserves_existing(self) -> None:
        with tempfile.TemporaryDirectory() as out_dir:
            artist_dir = os.path.join(out_dir, "Artist")
            os.makedirs(artist_dir)
            existing = os.path.join(artist_dir, "Song.m4a")
            with open(existing, "wb") as f:
                f.write(b"EXISTING_TRACK")

            def interrupted_ffmpeg(cmd: list[str], check: bool = False) -> None:
                with open(cmd[-1], "wb") as f:
                    f.write(b"PARTIAL")
                raise KeyboardInterrupt()

            with self.assertRaises(KeyboardInterrupt):
                _run_download_track(
                    _track_info(),
                    ffmpeg_side_effect=interrupted_ffmpeg,
                    output_dir=out_dir,
                )
            self.assertEqual(os.listdir(artist_dir), ["Song.m4a"])
            with open(existing, "rb") as f:
                self.assertEqual(f.read(), b"EXISTING_TRACK")

    def test_ffmpeg_replace_oserror_skips_track_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as out_dir:
            artist_dir = os.path.join(out_dir, "Artist")
            os.makedirs(artist_dir)
            result, _, err, _ = _run_download_track(
                _track_info(),
                sticky=("Prev Artist", "Prev Album"),
                extra_patches={"yt_hop.audio.os.replace": PermissionError("denied")},
                output_dir=out_dir,
            )
            self.assertEqual(result, downloader.TrackResult("Prev Artist", "Prev Album", False))
            self.assertIn("Failed to write output file", err)
            self.assertEqual(os.listdir(artist_dir), [])

    def test_ffmpeg_failure_or_interrupt_removes_newly_created_empty_artist_dir(self) -> None:
        cases = (
            ("called_process_error", subprocess.CalledProcessError(1, "ffmpeg"), None, False),
            ("replace_oserror", None, {"yt_hop.audio.os.replace": PermissionError("denied")}, False),
            ("keyboard_interrupt", KeyboardInterrupt(), None, True),
        )
        for name, ff_effect, extra, expect_raise in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as out_dir:
                if expect_raise:
                    with self.assertRaises(KeyboardInterrupt):
                        _run_download_track(
                            _track_info(),
                            ffmpeg_side_effect=ff_effect,
                            output_dir=out_dir,
                        )
                else:
                    result, _, _, _ = _run_download_track(
                        _track_info(),
                        ffmpeg_side_effect=ff_effect,
                        extra_patches=extra,
                        output_dir=out_dir,
                    )
                    self.assertFalse(result.succeeded)
                self.assertEqual(os.listdir(out_dir), [])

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

    def test_custom_metadata_prompter_bypasses_interactive_input(self) -> None:
        result, _, _, mocks = _run_download_track(
            _track_info(uploader="Band - Topic", album="LP"),
            metadata_prompter=lambda defaults: defaults,
        )
        mocks["input"].assert_not_called()
        self.assertEqual(result, downloader.TrackResult("Band", "LP", True))

    def test_opus_channel_probing_clamps_mono_and_keeps_surround(self) -> None:
        track_cases = (
            ("mono_clamp", _track_info(abr=128.0, title="Mono Song"), "320k", 1, "256k", True),
            ("surround_no_clamp", _track_info(acodec="opus", abr=768.0, title="Surround Song"), "600k", 6, "600k", False),
        )
        for name, info, req_rate, probed_ch, exp_rate, expect_clamped in track_cases:
            with self.subTest(case=name):
                res, out, _, mocks = _run_download_track(
                    info,
                    config_kwargs={"output_format": "opus", "audio_bitrate": req_rate},
                    extra_patches={"yt_hop.audio.probe_audio_channels": probed_ch},
                )
                self.assertTrue(res.succeeded)
                mocks["yt_hop.audio.probe_audio_channels"].assert_called_once()
                cmd = mocks["ffmpeg"].call_args.args[0]
                self.assertEqual(_flag_val(cmd, "-c:a"), "libopus")
                self.assertEqual(_flag_val(cmd, "-b:a"), exp_rate)
                if expect_clamped:
                    self.assertIn(f"clamped from {req_rate}", out)
                else:
                    self.assertNotIn("clamped", out)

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

    def test_download_track_uses_config_and_probes_missing_bitrate_after_download(self) -> None:
        with tempfile.TemporaryDirectory() as out_dir:
            res, out, _, mocks = _run_download_track(
                _track_info(),
                config_kwargs={
                    "output_format": "m4a",
                    "audio_bitrate": "96k",
                    "connect_timeout": 5,
                    "chunk_size_mib": 4,
                },
                extra_patches={
                    "yt_hop.audio.probe_audio_stream": AudioProbeResult(bitrate_kbps=256.0)
                },
                output_dir=out_dir,
            )
            self.assertEqual(res, downloader.TrackResult("Artist", "Album", True))
            self.assertEqual(mocks["fetch"].call_args.kwargs["output_format"], "m4a")
            self.assertEqual(mocks["download"].call_args.kwargs["chunk_size"], 4 << 20)
            self.assertEqual(mocks["download"].call_args.kwargs["connect_timeout"], 5)
            mocks["yt_hop.audio.probe_audio_stream"].assert_called_once()
            cmd = mocks["ffmpeg"].call_args.args[0]
            self.assertEqual(_flag_val(cmd, "-c:a"), "aac")
            self.assertEqual(_flag_val(cmd, "-b:a"), "96k")
            artist_dir = os.path.join(out_dir, "Artist")
            final_file = os.path.join(artist_dir, "Song.m4a")
            self.assertEqual(os.path.dirname(os.path.dirname(cmd[-1])), artist_dir)
            self.assertTrue(cmd[-1].endswith(".m4a"))
            self.assertNotEqual(cmd[-1], final_file)
            self.assertEqual(os.listdir(artist_dir), ["Song.m4a"])
            self.assertIn(f"Saved: {final_file}", out)
            self.assertIn("re-encoding to AAC 96k", out)

    def test_download_track_saves_mp3_extension_with_config(self) -> None:
        with tempfile.TemporaryDirectory() as out_dir:
            res, out, _, mocks = _run_download_track(
                _track_info(acodec="opus", abr=150.0),
                config_kwargs={"output_format": "mp3", "audio_bitrate": "320k"},
                output_dir=out_dir,
            )
            self.assertTrue(res.succeeded)
            cmd = mocks["ffmpeg"].call_args.args[0]
            self.assertEqual(_flag_val(cmd, "-c:a"), "libmp3lame")
            self.assertEqual(_flag_val(cmd, "-b:a"), "320k")
            artist_dir = os.path.join(out_dir, "Artist")
            final_file = os.path.join(artist_dir, "Song.mp3")
            self.assertEqual(os.path.dirname(os.path.dirname(cmd[-1])), artist_dir)
            self.assertTrue(cmd[-1].endswith(".mp3"))
            self.assertNotEqual(cmd[-1], final_file)
            self.assertEqual(os.listdir(artist_dir), ["Song.mp3"])
            self.assertIn(f"Saved: {final_file}", out)

    def test_download_track_sanitizes_dot_enclosed_whitespace_paths(self) -> None:
        cases = (
            ("artist_fallback_and_trimmed_title", ". .", "... Track ...", "Unknown Artist", "Track.m4a"),
            ("trimmed_artist_and_title_fallback", " ... Mr. Blue Sky ... ", "\t. .\n", "Mr. Blue Sky", "Unknown Title.m4a"),
            ("nul_bytes_stripped_in_paths", "Art\x00ist", "So\x00ng", "Artist", "Song.m4a"),
            (
                "control_chars_and_ansi_cleaned_in_paths",
                "\x1b[31mArt\tist\x1b[0m",
                "So\nng\x7f",
                "Art ist",
                "So ng.m4a",
            ),
            (
                "control_only_input_keeps_default_title_and_artist_fallback",
                "\x1b[31m\x1b[0m",
                "\x07\x08\x7f",
                "Unknown Artist",
                "Song.m4a",
            ),
            (
                "dots_with_controls_use_path_fallbacks",
                "\x1b[31m . \x1b[0m",
                "\x07.\x08\x7f",
                "Unknown Artist",
                "Unknown Title.m4a",
            ),
        )
        for label, artist, title, expected_dir, expected_file in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as out_dir:
                res, out, _, _ = _run_download_track(
                    _track_info(),
                    inputs=(title, artist, ""),
                    output_dir=out_dir,
                )
                self.assertTrue(res.succeeded)
                self.assertEqual(os.listdir(out_dir), [expected_dir])
                artist_dir = os.path.join(out_dir, expected_dir)
                self.assertEqual(os.listdir(artist_dir), [expected_file])
                self.assertIn(f"Saved: {os.path.join(artist_dir, expected_file)}", out)

    def test_download_track_undetected_title_omits_title_tag_and_uses_filename_fallback(self) -> None:
        cases = (
            (
                "missing_title_accept_empty_default",
                {"url": _STREAM_URL, "acodec": "mp4a.40.2"},
                ("", "", ""),
                "Unknown Artist",
                "Unknown Title.m4a",
                None,
                None,
            ),
            (
                "blank_title_with_detected_artist_keeps_artist_tag_only",
                {
                    "url": _STREAM_URL,
                    "acodec": "mp4a.40.2",
                    "track": "  \t ",
                    "title": "\x1b[31m\x1b[0m",
                    "uploader": "Band - Topic",
                },
                ("", "", ""),
                "Band",
                "Unknown Title.m4a",
                None,
                "Band",
            ),
            (
                "missing_title_with_explicit_user_input",
                {"url": _STREAM_URL, "acodec": "mp4a.40.2"},
                ("Custom Song", "", ""),
                "Unknown Artist",
                "Custom Song.m4a",
                "Custom Song",
                None,
            ),
        )
        for label, info, inputs, expected_dir, expected_file, expected_title_tag, expected_artist_tag in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as out_dir:
                res, out, _, mocks = _run_download_track(
                    info,
                    inputs=inputs,
                    output_dir=out_dir,
                )
                self.assertTrue(res.succeeded)
                self.assertEqual(mocks["input"].call_args_list[0].args, ("Song title: ",))
                cmd = mocks["ffmpeg"].call_args.args[0]
                if expected_title_tag is None:
                    self.assertFalse(any(arg.startswith("title=") for arg in cmd))
                else:
                    self.assertIn(f"title={expected_title_tag}", cmd)
                if expected_artist_tag is None:
                    self.assertFalse(any(arg.startswith("artist=") for arg in cmd))
                else:
                    self.assertIn(f"artist={expected_artist_tag}", cmd)
                self.assertEqual(os.listdir(out_dir), [expected_dir])
                artist_dir = os.path.join(out_dir, expected_dir)
                self.assertEqual(os.listdir(artist_dir), [expected_file])
                self.assertIn(f"Saved: {os.path.join(artist_dir, expected_file)}", out)

    def test_download_track_caps_overlong_non_ascii_paths_and_preserves_full_tags(self) -> None:
        long_artists = ", ".join(f"Artist {idx:02d}" for idx in range(30))
        expected_artists_dir = ", ".join(f"Artist {idx:02d}" for idx in range(23))
        cjk_title = "あ" * 90
        emoji_artist = "🎵" * 65
        emoji_dotted_title = f"{'🎵' * 61} ... {'🎵' * 10}"
        ascii_255_artist = "a" * 255
        ascii_255_title = "b" * 255
        cases = (
            (
                "overlong_multi_artist_and_cjk_title_m4a",
                "m4a",
                long_artists,
                cjk_title,
                expected_artists_dir,
                f"{'あ' * 83}.m4a",
                "Note: Truncated artist folder name and filename to fit the 255-byte filesystem limit (embedded tags keep full values).",
            ),
            (
                "emoji_artist_and_dotted_boundary_title_opus",
                "opus",
                emoji_artist,
                emoji_dotted_title,
                "🎵" * 63,
                f"{'🎵' * 61}.opus",
                "Note: Truncated artist folder name and filename to fit the 255-byte filesystem limit (embedded tags keep full values).",
            ),
            (
                "exact_255_ascii_reserves_extension_bytes_mp3",
                "mp3",
                ascii_255_artist,
                ascii_255_title,
                ascii_255_artist,
                f"{'b' * 251}.mp3",
                "Note: Truncated filename to fit the 255-byte filesystem limit (embedded tags keep full value).",
            ),
            (
                "only_artist_truncated_notifies_artist_only",
                "m4a",
                long_artists,
                "Short Song",
                expected_artists_dir,
                "Short Song.m4a",
                "Note: Truncated artist folder name to fit the 255-byte filesystem limit (embedded tags keep full value).",
            ),
        )
        for label, output_format, artist, title, expected_dir, expected_file, expected_notice in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as out_dir:
                res, out, _, mocks = _run_download_track(
                    _track_info(),
                    inputs=(title, artist, "Full Album"),
                    config_kwargs={"output_format": output_format},
                    output_dir=out_dir,
                )
                self.assertTrue(res.succeeded)
                self.assertEqual(res.artist, artist)
                self.assertEqual(os.listdir(out_dir), [expected_dir])
                self.assertLessEqual(len(expected_dir.encode("utf-8")), 255)
                artist_dir = os.path.join(out_dir, expected_dir)
                self.assertEqual(os.listdir(artist_dir), [expected_file])
                self.assertLessEqual(len(expected_file.encode("utf-8")), 255)
                cmd = mocks["ffmpeg"].call_args.args[0]
                self.assertIn(f"title={title}", cmd)
                self.assertIn(f"artist={artist}", cmd)
                self.assertIn(expected_notice, out)
                self.assertIn(f"Saved: {os.path.join(artist_dir, expected_file)}", out)


if __name__ == "__main__":
    unittest.main()
