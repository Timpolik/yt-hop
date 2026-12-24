import errno
import os
import stat
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from unittest.mock import patch

from yt_hop import audio
from yt_hop.probe import AudioProbeResult


def _flag_val(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


class AudioCodecAndEncodingTests(unittest.TestCase):
    def test_is_aac_stream(self) -> None:
        for info, expected in (
            ({"acodec": "mp4a.40.2"}, True),
            ({"acodec": "aac"}, True),
            ({"acodec": "opus"}, False),
            ({}, False),
        ):
            self.assertEqual(audio.is_aac_stream(info), expected)

    def test_extract_source_bitrate_ignores_muxed_tbr(self) -> None:
        self.assertIsNone(
            audio.extract_source_bitrate_kbps({"vcodec": "avc1.42001E", "acodec": "mp4a.40.2", "abr": None, "tbr": 444.226})
        )
        self.assertEqual(
            audio.extract_source_bitrate_kbps({"vcodec": "avc1.42001E", "acodec": "mp4a.40.2", "abr": 96.0, "tbr": 444.226}),
            96.0,
        )
        self.assertEqual(
            audio.extract_source_bitrate_kbps({"vcodec": "none", "acodec": "mp4a.40.2", "tbr": 129.0}),
            129.0,
        )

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
            ("opus_mono_clamp", {"acodec": "mp4a.40.2", "abr": 128.0, "audio_channels": 1}, "opus", "320k", False, "256k", "clamped from 320k"),
            ("opus_stereo_ok", {"acodec": "mp4a.40.2", "abr": 128.0, "audio_channels": 2}, "opus", "320k", False, "320k", "transcoding"),
            ("opus_stereo_cap", {"acodec": "mp4a.40.2", "abr": 128.0, "audio_channels": 2}, "opus", "1M", False, "512k", "clamped from 1M"),
            ("opus_max_ch_cap", {"acodec": "mp4a.40.2", "abr": 128.0, "audio_channels": 16}, "opus", "4M", False, "2048k", "clamped from 4M"),
        )
        for name, info, fmt, rate, expect_copy, expect_rate, reason_sub in cases:
            with self.subTest(case=name):
                dec = audio.decide_encoding(info, fmt, rate)
                self.assertEqual(dec.copy_stream, expect_copy)
                self.assertEqual(dec.target_bitrate, expect_rate)
                self.assertIn(reason_sub, dec.reason)
                if name == "unknown_bitrate_copy":
                    self.assertIn("192k", dec.reason)

    def test_build_ffmpeg_cmd_copy_and_transcode_modes(self) -> None:
        copy_cmd = audio.build_ffmpeg_cmd(
            "/tmp/in", "/tmp/out.m4a", copy_stream=True, title="Song", artist="Artist", album="Album"
        )
        self.assertIn("-nostdin", copy_cmd)
        self.assertEqual(_flag_val(copy_cmd, "-c:a"), "copy")
        for token in ("+faststart", "title=Song", "artist=Artist", "album=Album"):
            self.assertIn(token, copy_cmd)

        transcode_cmd = audio.build_ffmpeg_cmd("/tmp/in", "/tmp/out.m4a", copy_stream=False)
        self.assertIn("-nostdin", transcode_cmd)
        self.assertEqual(_flag_val(transcode_cmd, "-c:a"), "aac")
        self.assertIn("128k", transcode_cmd)
        self.assertIn("+faststart", transcode_cmd)
        self.assertNotIn("-metadata", transcode_cmd)

        nul_cmd = audio.build_ffmpeg_cmd(
            "/tmp/in",
            "/tmp/out.m4a",
            copy_stream=True,
            title="Song\x00Name",
            artist="\x00",
            album="LP\x001",
        )
        self.assertIn("title=SongName", nul_cmd)
        self.assertIn("album=LP1", nul_cmd)
        self.assertFalse(any(arg.startswith("artist=") for arg in nul_cmd))

    def test_build_ffmpeg_cmd_for_mp3_and_opus(self) -> None:
        mp3_cmd = audio.build_ffmpeg_cmd(
            "/tmp/in", "/tmp/out.mp3", copy_stream=False, output_format="mp3", bitrate="320k", title="Song"
        )
        self.assertEqual(_flag_val(mp3_cmd, "-c:a"), "libmp3lame")
        self.assertEqual(_flag_val(mp3_cmd, "-b:a"), "320k")
        self.assertIn("-id3v2_version", mp3_cmd)
        self.assertNotIn("+faststart", mp3_cmd)

        opus_copy = audio.build_ffmpeg_cmd("/tmp/in", "/tmp/out.opus", copy_stream=True, output_format="opus")
        self.assertEqual(_flag_val(opus_copy, "-c:a"), "copy")
        self.assertNotIn("-af", opus_copy)
        self.assertNotIn("+faststart", opus_copy)

        opus_enc = audio.build_ffmpeg_cmd(
            "/tmp/in", "/tmp/out.opus", copy_stream=False, output_format="opus", bitrate="160k"
        )
        self.assertEqual(_flag_val(opus_enc, "-af"), "aformat=channel_layouts=7.1|6.1|5.1|5.0|quad|3.0|stereo|mono")
        self.assertEqual(_flag_val(opus_enc, "-c:a"), "libopus")
        self.assertEqual(_flag_val(opus_enc, "-b:a"), "160k")
        self.assertNotIn("+faststart", opus_enc)

    def test_build_ffmpeg_cmd_strips_source_metadata_before_user_tags(self) -> None:
        format_cases = (
            ("m4a_copy", "m4a", True, None),
            ("m4a_transcode", "m4a", False, "128k"),
            ("mp3_transcode", "mp3", False, "192k"),
            ("opus_copy", "opus", True, None),
            ("opus_transcode", "opus", False, "160k"),
        )
        tag_cases = (
            ("all_tags", ("Song", "Artist", "Album"), ["title=Song", "artist=Artist", "album=Album"]),
            ("cleared_artist", ("Song", "", "Album"), ["title=Song", "album=Album"]),
            ("all_cleared", ("", "", ""), []),
            ("nul_only_cleared", ("\x00", "", "\x00"), []),
        )
        for fmt_name, output_format, copy_stream, bitrate in format_cases:
            for tag_name, (title, artist, album), expected_tags in tag_cases:
                with self.subTest(format=fmt_name, tags=tag_name):
                    cmd = audio.build_ffmpeg_cmd(
                        "/tmp/in",
                        f"/tmp/out.{output_format}",
                        copy_stream=copy_stream,
                        title=title,
                        artist=artist,
                        album=album,
                        output_format=output_format,
                        bitrate=bitrate,
                    )
                    input_idx = cmd.index("-i")
                    strip_indices = []
                    for flag in ("-map_metadata", "-map_metadata:s", "-map_chapters"):
                        flag_idx = cmd.index(flag)
                        self.assertEqual(cmd[flag_idx + 1], "-1")
                        self.assertGreater(flag_idx, input_idx)
                        strip_indices.append(flag_idx)
                    last_strip_idx = max(strip_indices)
                    actual_tags = [
                        cmd[idx + 1]
                        for idx, token in enumerate(cmd)
                        if token == "-metadata"
                    ]
                    self.assertEqual(actual_tags, expected_tags)
                    for idx, token in enumerate(cmd):
                        if token == "-metadata":
                            self.assertGreater(idx, last_strip_idx)

    def test_build_ffmpeg_cmd_guards_relative_paths_with_leading_dash_or_colon(self) -> None:
        path_cases = (
            ("-in:raw", "-music/Artist/Song.m4a", os.path.join(".", "-in:raw"), os.path.join(".", "-music/Artist/Song.m4a")),
            ("dir/in", "Music:2026/Artist/Song.m4a", "dir/in", os.path.join(".", "Music:2026/Artist/Song.m4a")),
            ("/tmp/in:file", "/tmp/Music:2026/-Song.m4a", "/tmp/in:file", "/tmp/Music:2026/-Song.m4a"),
        )
        for src, dest, exp_src, exp_dest in path_cases:
            with self.subTest(src=src, dest=dest):
                cmd = audio.build_ffmpeg_cmd(src, dest, copy_stream=True)
                self.assertEqual(_flag_val(cmd, "-i"), exp_src)
                self.assertEqual(cmd[-1], exp_dest)


class EncodingPlanTests(unittest.TestCase):
    def test_prepare_encoding_plan_decides_upfront_when_metadata_is_sufficient(self) -> None:
        plan = audio.prepare_encoding_plan(
            {"acodec": "mp4a.40.2", "abr": 128.0}, "m4a", "auto"
        )
        self.assertIsNotNone(plan.decision)
        self.assertFalse(plan.needs_bitrate_probe)
        self.assertFalse(plan.needs_channel_probe)
        with (
            patch("yt_hop.audio.probe_audio_stream") as mock_stream,
            patch("yt_hop.audio.probe_audio_channels") as mock_ch,
        ):
            decision, source_kbps = audio.resolve_encoding_plan(plan, "/tmp/audio")
        self.assertEqual(decision, plan.decision)
        self.assertEqual(source_kbps, 128.0)
        mock_stream.assert_not_called()
        mock_ch.assert_not_called()

    def test_resolve_encoding_plan_reuses_single_pass_probe_for_bitrate_and_channels(self) -> None:
        plan = audio.prepare_encoding_plan({"acodec": "opus"}, "opus", "320k")
        self.assertIsNone(plan.decision)
        self.assertTrue(plan.needs_bitrate_probe)
        self.assertTrue(plan.needs_channel_probe)

        # Single-pass probe returns both bitrate and mono channels -> clamps without a second probe
        with (
            patch(
                "yt_hop.audio.probe_audio_stream",
                return_value=AudioProbeResult(bitrate_kbps=512.0, channels=1),
            ) as mock_stream,
            patch("yt_hop.audio.probe_audio_channels") as mock_ch,
        ):
            decision, source_kbps = audio.resolve_encoding_plan(plan, "/tmp/audio")
        self.assertEqual(source_kbps, 512.0)
        self.assertFalse(decision.copy_stream)
        self.assertEqual(decision.target_bitrate, "256k")
        self.assertIn("clamped from 320k", decision.reason)
        mock_stream.assert_called_once_with("/tmp/audio", need_bitrate=True, need_channels=False)
        mock_ch.assert_not_called()

        # When probed bitrate is below target, stream copies without probing channels
        with (
            patch(
                "yt_hop.audio.probe_audio_stream",
                return_value=AudioProbeResult(bitrate_kbps=160.0, channels=None),
            ),
            patch("yt_hop.audio.probe_audio_channels") as mock_ch,
        ):
            decision, source_kbps = audio.resolve_encoding_plan(plan, "/tmp/audio")
        self.assertEqual(source_kbps, 160.0)
        self.assertTrue(decision.copy_stream)
        mock_ch.assert_not_called()

        # When probed bitrate exceeds target and channels were absent, falls back to probe_audio_channels
        with (
            patch(
                "yt_hop.audio.probe_audio_stream",
                return_value=AudioProbeResult(bitrate_kbps=512.0, channels=None),
            ),
            patch("yt_hop.audio.probe_audio_channels", return_value=1) as mock_ch,
        ):
            decision, _ = audio.resolve_encoding_plan(plan, "/tmp/audio")
        self.assertEqual(decision.target_bitrate, "256k")
        mock_ch.assert_called_once_with("/tmp/audio")


class AtomicFfmpegWriteTests(unittest.TestCase):
    def _assert_atomic_stage_and_replace(self, filename: str) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = os.path.join(tmpdir, filename)
            expected_ext = os.path.splitext(filename)[1]
            observed_staged: list[str] = []

            def fake_ffmpeg(cmd: list[str], check: bool = False) -> subprocess.CompletedProcess[bytes]:
                self.assertTrue(check)
                staged = cmd[-1]
                observed_staged.append(staged)
                self.assertNotEqual(staged, dest)
                self.assertEqual(os.path.dirname(os.path.dirname(staged)), tmpdir)
                self.assertTrue(os.path.basename(os.path.dirname(staged)).startswith(".yt-hop-"))
                self.assertEqual(os.path.basename(staged), f"output{expected_ext}")
                self.assertFalse(os.path.exists(dest))
                with open(staged, "wb") as f:
                    f.write(b"VALID_AUDIO")
                return subprocess.CompletedProcess(cmd, 0)

            with patch("yt_hop.audio.subprocess.run", side_effect=fake_ffmpeg):
                audio.run_ffmpeg_atomic(
                    dest,
                    lambda staged_dest: audio.build_ffmpeg_cmd(
                        "/tmp/in", staged_dest, copy_stream=True
                    ),
                )

            self.assertEqual(len(observed_staged), 1)
            self.assertEqual(os.listdir(tmpdir), [filename])
            with open(dest, "rb") as f:
                self.assertEqual(f.read(), b"VALID_AUDIO")

    def test_run_ffmpeg_atomic_stages_in_dest_dir_and_replaces_target(self) -> None:
        for filename in ("Song.m4a", "Song.mp3", "Song.opus", "Track.M4A"):
            with self.subTest(filename=filename):
                self._assert_atomic_stage_and_replace(filename)

    def test_run_ffmpeg_atomic_preserves_existing_file_mode_on_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = os.path.join(tmpdir, "Song.m4a")
            with open(dest, "wb") as f:
                f.write(b"ORIGINAL")
            os.chmod(dest, 0o640)

            def fake_ffmpeg(cmd: list[str], check: bool = False) -> subprocess.CompletedProcess[bytes]:
                staged = cmd[-1]
                with open(staged, "wb") as f:
                    f.write(b"UPDATED")
                os.chmod(staged, 0o600)
                return subprocess.CompletedProcess(cmd, 0)

            with patch("yt_hop.audio.subprocess.run", side_effect=fake_ffmpeg):
                audio.run_ffmpeg_atomic(dest, lambda staged: ["ffmpeg", staged])

            with open(dest, "rb") as f:
                self.assertEqual(f.read(), b"UPDATED")
            self.assertEqual(stat.S_IMODE(os.stat(dest).st_mode), 0o640)
            self.assertEqual(os.listdir(tmpdir), ["Song.m4a"])

    def _assert_atomic_cleanup_on_error(
        self,
        exc_factory: Callable[[], BaseException],
        has_existing: bool,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = os.path.join(tmpdir, "Song.m4a")
            if has_existing:
                with open(dest, "wb") as f:
                    f.write(b"EXISTING_GOOD_TRACK")

            def fake_ffmpeg(cmd: list[str], check: bool = False) -> None:
                with open(cmd[-1], "wb") as f:
                    f.write(b"CORRUPT_PARTIAL")
                raise exc_factory()

            with (
                patch("yt_hop.audio.subprocess.run", side_effect=fake_ffmpeg),
                self.assertRaises(type(exc_factory())),
            ):
                audio.run_ffmpeg_atomic(dest, lambda staged: ["ffmpeg", staged])

            if has_existing:
                self.assertEqual(os.listdir(tmpdir), ["Song.m4a"])
                with open(dest, "rb") as f:
                    self.assertEqual(f.read(), b"EXISTING_GOOD_TRACK")
            else:
                self.assertEqual(os.listdir(tmpdir), [])

    def test_run_ffmpeg_atomic_cleans_up_and_preserves_existing_on_failure_or_interrupt(self) -> None:
        for exc_factory in (
            lambda: subprocess.CalledProcessError(1, "ffmpeg"),
            lambda: KeyboardInterrupt(),
        ):
            for has_existing in (False, True):
                with self.subTest(exc=type(exc_factory()).__name__, has_existing=has_existing):
                    self._assert_atomic_cleanup_on_error(exc_factory, has_existing)

    def test_run_ffmpeg_atomic_cleans_up_on_missing_output_or_replace_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = os.path.join(tmpdir, "Song.m4a")
            with open(dest, "wb") as f:
                f.write(b"ORIGINAL")

            # ffmpeg exits 0 without writing the staged output file
            with (
                patch(
                    "yt_hop.audio.subprocess.run",
                    return_value=subprocess.CompletedProcess(["ffmpeg"], 0),
                ),
                self.assertRaises(FileNotFoundError),
            ):
                audio.run_ffmpeg_atomic(dest, lambda staged: ["ffmpeg", staged])

            self.assertEqual(os.listdir(tmpdir), ["Song.m4a"])
            with open(dest, "rb") as f:
                self.assertEqual(f.read(), b"ORIGINAL")

        with tempfile.TemporaryDirectory() as tmpdir:
            dest = os.path.join(tmpdir, "Song.m4a")
            with open(dest, "wb") as f:
                f.write(b"ORIGINAL")

            def fake_ffmpeg(cmd: list[str], check: bool = False) -> subprocess.CompletedProcess[bytes]:
                with open(cmd[-1], "wb") as f:
                    f.write(b"AUDIO")
                return subprocess.CompletedProcess(cmd, 0)

            with (
                patch("yt_hop.audio.subprocess.run", side_effect=fake_ffmpeg),
                patch("yt_hop.audio.os.replace", side_effect=PermissionError("denied")),
                self.assertRaises(PermissionError),
            ):
                audio.run_ffmpeg_atomic(dest, lambda staged: ["ffmpeg", staged])

            self.assertEqual(os.listdir(tmpdir), ["Song.m4a"])
            with open(dest, "rb") as f:
                self.assertEqual(f.read(), b"ORIGINAL")

    def test_run_ffmpeg_atomic_fails_fast_on_directory_or_unusable_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest_dir_collision = os.path.join(tmpdir, "Song.m4a")
            os.mkdir(dest_dir_collision)
            with (
                patch("yt_hop.audio.subprocess.run") as mock_run,
                self.assertRaises(IsADirectoryError),
            ):
                audio.run_ffmpeg_atomic(dest_dir_collision, lambda staged: ["ffmpeg", staged])
            mock_run.assert_not_called()
            self.assertEqual(os.listdir(tmpdir), ["Song.m4a"])
            self.assertTrue(os.path.isdir(dest_dir_collision))

            long_dest = os.path.join(tmpdir, "a" * 300 + ".m4a")
            with (
                patch("yt_hop.audio.subprocess.run") as mock_run,
                self.assertRaises(OSError) as ctx,
            ):
                audio.run_ffmpeg_atomic(long_dest, lambda staged: ["ffmpeg", staged])
            self.assertEqual(ctx.exception.errno, errno.ENAMETOOLONG)
            mock_run.assert_not_called()
            self.assertEqual(os.listdir(tmpdir), ["Song.m4a"])


if __name__ == "__main__":
    unittest.main()
