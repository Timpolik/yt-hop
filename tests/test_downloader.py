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
    def test_sanitize_replaces_invalid_chars_and_uses_fallback(self) -> None:
        self.assertEqual(downloader.sanitize('  A/B:C*?"<>|  ', "Fallback"), "A_B_C______")
        self.assertEqual(downloader.sanitize("...", "Fallback"), "Fallback")
        self.assertEqual(downloader.sanitize("   ", "Fallback"), "Fallback")

    def test_sanitize_strips_leading_and_trailing_dots_and_whitespace(self) -> None:
        cases = (
            ("dots_and_space_fallback", ". .", "Fallback"),
            ("alternating_dots_and_spaces_fallback", " . . . ", "Fallback"),
            ("tabs_and_newlines_with_dots_fallback", "\t. .\n", "Fallback"),
            ("unicode_whitespace_with_dots_fallback", ".\u00a0.\u3000.", "Fallback"),
            ("dots_enclosing_spaces_around_text", "... Track ...", "Track"),
            ("mixed_tabs_spaces_dots_around_text", "  \t.. Track ..\t  ", "Track"),
            ("unicode_whitespace_and_dots_around_text", ".\u00a0. Track .\u3000.", "Track"),
            ("trailing_dot_and_newline", "Track.\n", "Track"),
            ("surrounding_newlines_and_dots", "\n...Track...\r\n", "Track"),
            ("preserves_internal_dots_and_spaces", "Mr. Blue Sky", "Mr. Blue Sky"),
            ("trims_edges_but_keeps_internal_dots", "... Mr. Blue Sky ...", "Mr. Blue Sky"),
            ("preserves_spaced_internal_dot", "A . B", "A . B"),
            ("preserves_internal_newline", "Line1\nLine2", "Line1\nLine2"),
            ("replaces_invalid_chars_before_trimming", " . / . ", "_"),
            ("invalid_char_inside_dots", "..|..", "_"),
        )
        for label, raw, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(downloader.sanitize(raw, "Fallback"), expected)

    def test_prompt_field_keeps_default_clears_on_dash_and_accepts_input(self) -> None:
        for typed, expected in (("", "Default"), ("-", ""), ("Custom", "Custom")):
            with self.subTest(typed=typed), patch("builtins.input", return_value=typed):
                self.assertEqual(downloader.prompt_field("Title", "Default"), expected)

    def test_extract_default_metadata_handles_topic_artists_and_sticky_fields(self) -> None:
        cases = (
            (
                "artists_and_album",
                {"track": "Track", "title": "Video", "artists": ["A", "B"], "album": "LP"},
                ("", ""),
                downloader.TrackMetadata("Track", "A, B", "LP"),
            ),
            (
                "uploader_topic_stripped_and_playlist_album",
                {"title": "Song", "uploader": "Band - Topic", "playlist_title": "Mix"},
                ("", ""),
                downloader.TrackMetadata("Song", "Band", "Mix"),
            ),
            (
                "sticky_overrides_detected",
                {"title": "Song", "artist": "Detected", "album": "Detected Album"},
                ("Sticky Artist", "Sticky Album"),
                downloader.TrackMetadata("Song", "Sticky Artist", "Sticky Album"),
            ),
        )
        for name, info, sticky, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(
                    downloader.extract_default_metadata(info, sticky[0], sticky[1]),
                    expected,
                )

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

    def test_fetch_playlist_urls_expands_ids_and_preserves_host(self) -> None:
        yt_dlp_cmd = ["/usr/bin/yt-dlp", "--js-runtimes", "node"]
        for playlist_url, expected_host in (
            ("https://music.youtube.com/playlist?list=PL123", "music.youtube.com"),
            ("https://www.youtube.com/playlist?list=PL123", "www.youtube.com"),
        ):
            with (
                self.subTest(playlist_url=playlist_url),
                patch("yt_hop.downloader.subprocess.check_output", return_value="id1\n\n id2 \n") as mock_co,
            ):
                urls = downloader.fetch_playlist_urls(playlist_url, yt_dlp_cmd=yt_dlp_cmd)
            self.assertEqual(
                urls,
                [f"https://{expected_host}/watch?v=id1", f"https://{expected_host}/watch?v=id2"],
            )
            mock_co.assert_called_once_with(
                [*yt_dlp_cmd, "--flat-playlist", "--print", "id", "--", playlist_url],
                text=True,
            )

        with patch(
            "yt_hop.downloader.subprocess.check_output",
            side_effect=subprocess.CalledProcessError(1, "yt-dlp"),
        ):
            self.assertIsNone(
                downloader.fetch_playlist_urls("https://www.youtube.com/playlist?list=BAD", yt_dlp_cmd=yt_dlp_cmd)
            )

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
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmpdir:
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
                extra_patches={"yt_hop.downloader.probe_audio_bitrate": 256.0},
                output_dir=out_dir,
            )
            self.assertEqual(res, downloader.TrackResult("Artist", "Album", True))
            self.assertEqual(mocks["fetch"].call_args.kwargs["output_format"], "m4a")
            self.assertEqual(mocks["download"].call_args.kwargs["chunk_size"], 4 << 20)
            self.assertEqual(mocks["download"].call_args.kwargs["connect_timeout"], 5)
            mocks["yt_hop.downloader.probe_audio_bitrate"].assert_called_once()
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


if __name__ == "__main__":
    unittest.main()
