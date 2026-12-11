import contextlib
import errno
import json
import os
import stat
import subprocess
import tempfile
from typing import Any
import unittest
from unittest.mock import patch

from yt_hop import audio


def _flag_val(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


def _completed(rc: int = 0, *, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, stdout=stdout, stderr=stderr)


@contextlib.contextmanager
def _patch_probe(ffprobe_bin: str | None, run_result: Any, *, is_side_effect: bool = False):
    run_kwargs = {"side_effect": run_result} if is_side_effect else {"return_value": run_result}
    with (
        patch("yt_hop.audio.shutil.which", return_value=ffprobe_bin),
        patch("yt_hop.audio.subprocess.run", **run_kwargs) as mock_run,
    ):
        yield mock_run


class AudioCodecAndEncodingTests(unittest.TestCase):
    def test_is_aac_stream(self) -> None:
        for info, expected in (
            ({"acodec": "mp4a.40.2"}, True),
            ({"acodec": "aac"}, True),
            ({"acodec": "opus"}, False),
            ({}, False),
        ):
            self.assertEqual(audio.is_aac_stream(info), expected)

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


class AudioProbingTests(unittest.TestCase):
    def test_ffmpeg_and_probe_guard_relative_paths_with_leading_dash_or_colon(self) -> None:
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

        probe_out = _completed(0, stdout='{"streams":[{"bit_rate":"128000","channels":2}]}')
        with _patch_probe("/usr/bin/ffprobe", probe_out) as mock_run:
            self.assertEqual(audio.probe_audio_bitrate("in:file"), 128.0)
            self.assertEqual(mock_run.call_args.args[0][-1], os.path.join(".", "in:file"))
            self.assertEqual(audio.probe_audio_channels("-audio"), 2)
            self.assertEqual(mock_run.call_args.args[0][-1], os.path.join(".", "-audio"))

    def test_probe_audio_bitrate_prefers_ffprobe_and_falls_back_to_ffmpeg(self) -> None:
        with _patch_probe("/usr/bin/ffprobe", _completed(0, stdout=json.dumps({"streams": [{"bit_rate": "192000"}], "format": {}}))):
            self.assertEqual(audio.probe_audio_bitrate("/tmp/a"), 192.0)

        ffmpeg_stderr = (
            "Duration: 00:03:00.00, start: 0.000000, bitrate: 131 kb/s\n"
            "  Stream #0:0: Audio: aac (LC), 44100 Hz, stereo, fltp, 128 kb/s\n"
        )
        with _patch_probe(None, _completed(1, stderr=ffmpeg_stderr)):
            self.assertEqual(audio.probe_audio_bitrate("/tmp/a"), 128.0)

        for stream_rate in ("N/A", "0"):
            na_json = json.dumps({"streams": [{"bit_rate": stream_rate}], "format": {"bit_rate": "131000"}})
            with self.subTest(stream_rate=stream_rate), _patch_probe("/usr/bin/ffprobe", _completed(0, stdout=na_json)) as mock_run:
                self.assertEqual(audio.probe_audio_bitrate("/tmp/a"), 131.0)
                mock_run.assert_called_once()

        # Muxed streams never mistake video+audio tbr or container format.bit_rate for audio bitrate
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
            self.assertIsNone(audio.probe_audio_bitrate("/tmp/muxed.mp4"))

        muxed_ok = json.dumps({
            "streams": [{"codec_type": "video", "bit_rate": "350000"}, {"codec_type": "audio", "bit_rate": "96000"}],
            "format": {"bit_rate": "444000"},
        })
        with _patch_probe("/usr/bin/ffprobe", _completed(0, stdout=muxed_ok)):
            self.assertEqual(audio.probe_audio_bitrate("/tmp/muxed.mp4"), 96.0)

    def test_probe_audio_channels_prefers_ffprobe_and_parses_ffmpeg_layouts(self) -> None:
        with _patch_probe("/usr/bin/ffprobe", _completed(0, stdout=json.dumps({"streams": [{"channels": 1}]}))):
            self.assertEqual(audio.probe_audio_channels("/tmp/a"), 1)

        for layout, expected_ch in (("5.1", 6), ("7.1", 8), ("quad", 4)):
            stderr = f"  Stream #0:0: Audio: opus, 48000 Hz, {layout}, fltp\n"
            with self.subTest(layout=layout), _patch_probe(None, _completed(1, stderr=stderr)):
                self.assertEqual(audio.probe_audio_channels("/tmp/a"), expected_ch)

    def test_ffmpeg_fallback_bitrate_ignores_metadata_paths_and_non_stream_lines(self) -> None:
        audio_only_container_fallback = (
            "Input #0, matroska,webm, from '/tmp/Official Video: Audio: 999 kb/s.webm':\n"
            "  Metadata:\n"
            "    title           : Official Video: Official Audio: stereo 512 kb/s\n"
            "    comment         : Stream #0:0: Video: h264, 1920x1080, 2000 kb/s\n"
            "                    : Duration: 00:01:00.00, start: 0.000000, bitrate: 888 kb/s\n"
            "  Duration: 00:03:00.00, start: 0.000000, bitrate: 159 kb/s\n"
            "  Stream #0:0[0x1](und): Audio: opus, 48000 Hz, mono, fltp\n"
            "  Stream #0:1(eng): Subtitle: subrip (Video: commentary 777 kb/s)\n"
            "    Metadata:\n"
            "      DURATION        : 00:03:00.000000000, bitrate: 777 kb/s\n"
        )
        with _patch_probe(None, _completed(1, stderr=audio_only_container_fallback)):
            self.assertEqual(audio.probe_audio_bitrate("/tmp/a.webm"), 159.0)

        audio_only_zero_stream_rate = (
            "  Duration: 00:03:00.00, start: 0.000000, bitrate: 131 kb/s\n"
            "  Stream #0:0[0x1](und): Audio: aac (LC), 44100 Hz, stereo, fltp, 0 kb/s\n"
        )
        with _patch_probe(None, _completed(1, stderr=audio_only_zero_stream_rate)):
            self.assertEqual(audio.probe_audio_bitrate("/tmp/a.m4a"), 131.0)

        audio_only_stream_rate = (
            "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from '/tmp/Official Audio: 512 kb/s.m4a':\n"
            "  Metadata:\n"
            "    title           : Official Video: Official Audio: stereo 512 kb/s\n"
            "  Duration: 00:03:00.00, start: 0.000000, bitrate: 108 kb/s\n"
            "  Stream #0:0[0x1](und): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, mono, fltp, 97 kb/s (default)\n"
        )
        with _patch_probe(None, _completed(1, stderr=audio_only_stream_rate)):
            self.assertEqual(audio.probe_audio_bitrate("/tmp/a.m4a"), 97.0)

        muxed_no_audio_rate = (
            "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from '/tmp/Official Audio: 512 kb/s.mp4':\n"
            "  Metadata:\n"
            "    title           : Official Audio: 512 kb/s\n"
            "  Duration: 00:03:00.00, start: 0.000000, bitrate: 444 kb/s\n"
            "  Stream #0:0[0x1](und): Video: h264, 640x360, 350 kb/s\n"
            "  Stream #0:1[0x2](und): Audio: opus, 48000 Hz, stereo, fltp\n"
            "  Stream #0:2(eng): Subtitle: mov_text (Audio: 192 kb/s)\n"
        )
        with _patch_probe(None, _completed(1, stderr=muxed_no_audio_rate)):
            self.assertIsNone(audio.probe_audio_bitrate("/tmp/muxed.mp4"))

        muxed_with_audio_rate = (
            "  Metadata:\n"
            "    title           : Official Audio: 512 kb/s\n"
            "  Duration: 00:03:00.00, start: 0.000000, bitrate: 444 kb/s\n"
            "  Stream #0:0[0x1](und): Video: h264, 640x360, 350 kb/s\n"
            "  Stream #0:1[0x2](und): Audio: aac (LC), 44100 Hz, mono, fltp, 96 kb/s (default)\n"
        )
        with _patch_probe(None, _completed(1, stderr=muxed_with_audio_rate)):
            self.assertEqual(audio.probe_audio_bitrate("/tmp/muxed.mp4"), 96.0)

        # Unicode line separators inside metadata values and spoofed metadata keys
        # (e.g. Ogg/MP3/MOV freeform tags) must stay ignored inside Metadata blocks.
        unicode_sep_metadata = (
            "Input #0, matroska,webm, from '/tmp/a.webm':\n"
            "  Metadata:\n"
            "    title           : Song\u2028  Stream #0:0: Video: h264, 1920x1080"
            "\u2029  Stream #0:0: Audio: opus, 48000 Hz, stereo, 999 kb/s"
            "\x85  Duration: 00:01:00.00, bitrate: 888 kb/s\n"
            "  Duration: 00:03:00.00, start: 0.000000, bitrate: 159 kb/s\n"
            "  Stream #0:0: Audio: opus, 48000 Hz, mono, fltp\n"
        )
        with _patch_probe(None, _completed(1, stderr=unicode_sep_metadata)):
            self.assertEqual(audio.probe_audio_bitrate("/tmp/a.webm"), 159.0)
            self.assertEqual(audio.probe_audio_channels("/tmp/a.webm"), 1)

        spoofed_metadata_keys = (
            "Input #0, ogg, from '/tmp/a.ogg':\n"
            "  Metadata:\n"
            "    Stream #0:0: Video: h264, 1920x1080\n"
            "    Stream #0:0: Audio: opus, 48000 Hz, stereo, 999 kb/s\n"
            "    Duration: 00:01:00.00, bitrate: 888 kb/s: foo\n"
            "  Duration: 00:03:00.00, start: 0.000000, bitrate: 76 kb/s\n"
            "  Stream #0:0: Audio: opus, 48000 Hz, mono, fltp\n"
            "    Metadata:\n"
            "      Stream #0:0: Video: h264, 1920x1080\n"
        )
        with _patch_probe(None, _completed(1, stderr=spoofed_metadata_keys)):
            self.assertEqual(audio.probe_audio_bitrate("/tmp/a.ogg"), 76.0)
            self.assertEqual(audio.probe_audio_channels("/tmp/a.ogg"), 1)

        muxed_video_after_audio_metadata = (
            "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from '/tmp/muxed.mp4':\n"
            "  Duration: 00:03:00.00, start: 0.000000, bitrate: 444 kb/s\n"
            "  Stream #0:0[0x1](und): Audio: opus, 48000 Hz, mono, fltp\n"
            "    Metadata:\n"
            "      handler_name    : SoundHandler\n"
            "  Stream #0:1[0x2](und): Video: h264, 640x360, 350 kb/s\n"
        )
        with _patch_probe(None, _completed(1, stderr=muxed_video_after_audio_metadata)):
            self.assertIsNone(audio.probe_audio_bitrate("/tmp/muxed.mp4"))

    def test_ffmpeg_fallback_channels_ignores_metadata_and_parses_qualified_streams(self) -> None:
        adversarial_mono = (
            "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from '/tmp/Official Audio: stereo.m4a':\n"
            "  Metadata:\n"
            "    title           : Official Audio: stereo 5.1 7.1\n"
            "    comment         : Stream #0:0: Audio: opus, 48000 Hz, stereo, fltp\n"
            "  Duration: 00:03:00.00, start: 0.000000, bitrate: 108 kb/s\n"
            "  Stream #0:0[0x1](und): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, mono, fltp, 97 kb/s (default)\n"
            "  Stream #0:1[0x2](eng): Audio: aac (LC), 44100 Hz, stereo, fltp, 128 kb/s\n"
        )
        with _patch_probe(None, _completed(1, stderr=adversarial_mono)):
            self.assertEqual(audio.probe_audio_channels("/tmp/a.m4a"), 1)

        layout_cases = (
            ("Stream #0:0(pt-BR): Audio: opus, 48000 Hz, mono (default)", 1),
            ("Stream #0:0[0x1](und): Audio: ac3, 48000 Hz, 5.1(side), fltp, 384 kb/s", 6),
            ("Stream #0:0: Audio: pcm_s16le, 48000 Hz, 3.0(back), s16", 3),
            ("Stream #0:0: Audio: flac, 48000 Hz, 3.1, s16", 4),
            ("Stream #0:0: Audio: flac, 48000 Hz, 4.1, s16", 5),
            ("Stream #0:0: Audio: flac, 48000 Hz, hexagonal, s16", 6),
            ("Stream #0:0: Audio: pcm_s16le, 48000 Hz, 6.1, s16", 7),
            ("Stream #0:0: Audio: flac, 48000 Hz, cube, s16", 8),
            ("Stream #0:0: Audio: pcm_s16le, 48000 Hz, binaural, s16", 2),
            ("Stream #0:0: Audio: pcm_s16le, 48000 Hz, 22.2, s16", 24),
            ("Stream #0:0: Audio: pcm_s16le, 48000 Hz, 1 channels (FL), s16", 1),
            ("Stream #0:0: Audio: pcm_s16le, 48000 Hz, 3 channels, s16", 3),
            ("Stream #0:0: Audio: pcm_s16le, 48000 Hz, 5.1.4, s16", 10),
            ("Stream #0:0: Audio: opus, 48000 Hz, ambisonic 1, fltp", 4),
            ("Stream #0:0: Audio: opus, 48000 Hz, ambisonic 1+stereo, fltp", 6),
            ("Stream #0:0: Audio: opus, 48000 Hz, ambisonic 1+2 channels (DL+DR) (default), fltp", 6),
            ("Stream #0:0: Audio: opus, 48000 Hz, ambisonic 2, fltp", 9),
        )
        for stream_line, expected_ch in layout_cases:
            stderr = (
                "  Metadata:\n"
                "    title           : Official Audio: Song\n"
                f"  {stream_line}\n"
            )
            with self.subTest(stream_line=stream_line), _patch_probe(None, _completed(1, stderr=stderr)):
                self.assertEqual(audio.probe_audio_channels("/tmp/a"), expected_ch)

    def test_probe_subprocess_calls_use_utf8_replace_decoding(self) -> None:
        with _patch_probe("/usr/bin/ffprobe", _completed(0, stdout='{"streams":[{"bit_rate":"128000"}]}')) as mock_ffprobe:
            self.assertEqual(audio.probe_audio_bitrate("/tmp/a"), 128.0)
            self.assertEqual(mock_ffprobe.call_args.kwargs["encoding"], "utf-8")
            self.assertEqual(mock_ffprobe.call_args.kwargs["errors"], "replace")

        ffmpeg_stderr = "  Stream #0:0: Audio: aac (LC), 44100 Hz, stereo, fltp, 128 kb/s\n"
        with _patch_probe(None, _completed(1, stderr=ffmpeg_stderr)) as mock_ffmpeg:
            self.assertEqual(audio.probe_audio_bitrate("/tmp/a"), 128.0)
            self.assertIn("-nostdin", mock_ffmpeg.call_args.args[0])
            self.assertEqual(mock_ffmpeg.call_args.kwargs["encoding"], "utf-8")
            self.assertEqual(mock_ffmpeg.call_args.kwargs["errors"], "replace")


class AtomicFfmpegWriteTests(unittest.TestCase):
    def test_run_ffmpeg_atomic_stages_in_dest_dir_and_replaces_target(self) -> None:
        for filename in ("Song.m4a", "Song.mp3", "Song.opus", "Track.M4A"):
            with self.subTest(filename=filename), tempfile.TemporaryDirectory() as tmpdir:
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

    def test_run_ffmpeg_atomic_cleans_up_and_preserves_existing_on_failure_or_interrupt(self) -> None:
        for exc_factory in (
            lambda: subprocess.CalledProcessError(1, "ffmpeg"),
            lambda: KeyboardInterrupt(),
        ):
            for has_existing in (False, True):
                with (
                    self.subTest(exc=type(exc_factory()).__name__, has_existing=has_existing),
                    tempfile.TemporaryDirectory() as tmpdir,
                ):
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
