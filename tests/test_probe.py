import contextlib
import json
import os
import subprocess
import unittest
from typing import Any
from unittest.mock import patch

from yt_hop import probe


def _completed(
    rc: int = 0, *, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, stdout=stdout, stderr=stderr)


@contextlib.contextmanager
def _patch_probe(
    ffprobe_bin: str | None, run_result: Any, *, is_side_effect: bool = False
):
    run_kwargs = (
        {"side_effect": run_result}
        if is_side_effect
        else {"return_value": run_result}
    )
    with (
        patch("yt_hop.probe.shutil.which", return_value=ffprobe_bin),
        patch("yt_hop.probe.subprocess.run", **run_kwargs) as mock_run,
    ):
        yield mock_run


class AudioProbingTests(unittest.TestCase):
    def test_probe_guards_relative_paths_with_leading_dash_or_colon(self) -> None:
        probe_out = _completed(0, stdout='{"streams":[{"bit_rate":"128000","channels":2}]}')
        with _patch_probe("/usr/bin/ffprobe", probe_out) as mock_run:
            self.assertEqual(probe.probe_audio_bitrate("in:file"), 128.0)
            self.assertEqual(mock_run.call_args.args[0][-1], os.path.join(".", "in:file"))
            self.assertEqual(probe.probe_audio_channels("-audio"), 2)
            self.assertEqual(mock_run.call_args.args[0][-1], os.path.join(".", "-audio"))

    def test_probe_audio_stream_fetches_bitrate_and_channels_in_single_pass(self) -> None:
        payload = json.dumps(
            {"streams": [{"codec_type": "audio", "bit_rate": "160000", "channels": 2}]}
        )
        with _patch_probe("/usr/bin/ffprobe", _completed(0, stdout=payload)) as mock_run:
            result = probe.probe_audio_stream("/tmp/a", need_bitrate=True, need_channels=True)
        self.assertEqual(result, probe.AudioProbeResult(bitrate_kbps=160.0, channels=2))
        mock_run.assert_called_once()

        # When only bitrate is required and ffprobe returns bitrate without channels, no ffmpeg fallback runs
        no_ch_payload = json.dumps({"streams": [{"codec_type": "audio", "bit_rate": "128000"}]})
        with _patch_probe("/usr/bin/ffprobe", _completed(0, stdout=no_ch_payload)) as mock_run:
            result = probe.probe_audio_stream("/tmp/a", need_bitrate=True, need_channels=False)
        self.assertEqual(result, probe.AudioProbeResult(bitrate_kbps=128.0, channels=None))
        mock_run.assert_called_once()

        # Without ffprobe, a single ffmpeg -i call yields both bitrate and channels
        ffmpeg_stderr = "  Stream #0:0: Audio: opus, 48000 Hz, 5.1, fltp, 384 kb/s\n"
        with _patch_probe(None, _completed(1, stderr=ffmpeg_stderr)) as mock_run:
            result = probe.probe_audio_stream("/tmp/a", need_bitrate=True, need_channels=True)
        self.assertEqual(result, probe.AudioProbeResult(bitrate_kbps=384.0, channels=6))
        mock_run.assert_called_once()

    def test_probe_audio_bitrate_prefers_ffprobe_and_falls_back_to_ffmpeg(self) -> None:
        with _patch_probe("/usr/bin/ffprobe", _completed(0, stdout=json.dumps({"streams": [{"bit_rate": "192000"}], "format": {}}))):
            self.assertEqual(probe.probe_audio_bitrate("/tmp/a"), 192.0)

        ffmpeg_stderr = (
            "Duration: 00:03:00.00, start: 0.000000, bitrate: 131 kb/s\n"
            "  Stream #0:0: Audio: aac (LC), 44100 Hz, stereo, fltp, 128 kb/s\n"
        )
        with _patch_probe(None, _completed(1, stderr=ffmpeg_stderr)):
            self.assertEqual(probe.probe_audio_bitrate("/tmp/a"), 128.0)

        for stream_rate in ("N/A", "0"):
            na_json = json.dumps({"streams": [{"bit_rate": stream_rate}], "format": {"bit_rate": "131000"}})
            with self.subTest(stream_rate=stream_rate), _patch_probe("/usr/bin/ffprobe", _completed(0, stdout=na_json)) as mock_run:
                self.assertEqual(probe.probe_audio_bitrate("/tmp/a"), 131.0)
                mock_run.assert_called_once()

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
            self.assertIsNone(probe.probe_audio_bitrate("/tmp/muxed.mp4"))

        muxed_ok = json.dumps({
            "streams": [{"codec_type": "video", "bit_rate": "350000"}, {"codec_type": "audio", "bit_rate": "96000"}],
            "format": {"bit_rate": "444000"},
        })
        with _patch_probe("/usr/bin/ffprobe", _completed(0, stdout=muxed_ok)):
            self.assertEqual(probe.probe_audio_bitrate("/tmp/muxed.mp4"), 96.0)

    def test_probe_audio_channels_prefers_ffprobe_and_parses_ffmpeg_layouts(self) -> None:
        with _patch_probe("/usr/bin/ffprobe", _completed(0, stdout=json.dumps({"streams": [{"channels": 1}]}))):
            self.assertEqual(probe.probe_audio_channels("/tmp/a"), 1)

        for layout, expected_ch in (("5.1", 6), ("7.1", 8), ("quad", 4)):
            stderr = f"  Stream #0:0: Audio: opus, 48000 Hz, {layout}, fltp\n"
            with self.subTest(layout=layout), _patch_probe(None, _completed(1, stderr=stderr)):
                self.assertEqual(probe.probe_audio_channels("/tmp/a"), expected_ch)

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
            self.assertEqual(probe.probe_audio_bitrate("/tmp/a.webm"), 159.0)

        audio_only_zero_stream_rate = (
            "  Duration: 00:03:00.00, start: 0.000000, bitrate: 131 kb/s\n"
            "  Stream #0:0[0x1](und): Audio: aac (LC), 44100 Hz, stereo, fltp, 0 kb/s\n"
        )
        with _patch_probe(None, _completed(1, stderr=audio_only_zero_stream_rate)):
            self.assertEqual(probe.probe_audio_bitrate("/tmp/a.m4a"), 131.0)

        audio_only_stream_rate = (
            "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from '/tmp/Official Audio: 512 kb/s.m4a':\n"
            "  Metadata:\n"
            "    title           : Official Video: Official Audio: stereo 512 kb/s\n"
            "  Duration: 00:03:00.00, start: 0.000000, bitrate: 108 kb/s\n"
            "  Stream #0:0[0x1](und): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, mono, fltp, 97 kb/s (default)\n"
        )
        with _patch_probe(None, _completed(1, stderr=audio_only_stream_rate)):
            self.assertEqual(probe.probe_audio_bitrate("/tmp/a.m4a"), 97.0)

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
            self.assertIsNone(probe.probe_audio_bitrate("/tmp/muxed.mp4"))

        muxed_with_audio_rate = (
            "  Metadata:\n"
            "    title           : Official Audio: 512 kb/s\n"
            "  Duration: 00:03:00.00, start: 0.000000, bitrate: 444 kb/s\n"
            "  Stream #0:0[0x1](und): Video: h264, 640x360, 350 kb/s\n"
            "  Stream #0:1[0x2](und): Audio: aac (LC), 44100 Hz, mono, fltp, 96 kb/s (default)\n"
        )
        with _patch_probe(None, _completed(1, stderr=muxed_with_audio_rate)):
            self.assertEqual(probe.probe_audio_bitrate("/tmp/muxed.mp4"), 96.0)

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
            self.assertEqual(probe.probe_audio_bitrate("/tmp/a.webm"), 159.0)
            self.assertEqual(probe.probe_audio_channels("/tmp/a.webm"), 1)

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
            self.assertEqual(probe.probe_audio_bitrate("/tmp/a.ogg"), 76.0)
            self.assertEqual(probe.probe_audio_channels("/tmp/a.ogg"), 1)

        muxed_video_after_audio_metadata = (
            "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from '/tmp/muxed.mp4':\n"
            "  Duration: 00:03:00.00, start: 0.000000, bitrate: 444 kb/s\n"
            "  Stream #0:0[0x1](und): Audio: opus, 48000 Hz, mono, fltp\n"
            "    Metadata:\n"
            "      handler_name    : SoundHandler\n"
            "  Stream #0:1[0x2](und): Video: h264, 640x360, 350 kb/s\n"
        )
        with _patch_probe(None, _completed(1, stderr=muxed_video_after_audio_metadata)):
            self.assertIsNone(probe.probe_audio_bitrate("/tmp/muxed.mp4"))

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
            self.assertEqual(probe.probe_audio_channels("/tmp/a.m4a"), 1)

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
                self.assertEqual(probe.probe_audio_channels("/tmp/a"), expected_ch)

    def test_probe_subprocess_calls_use_utf8_replace_decoding(self) -> None:
        with _patch_probe("/usr/bin/ffprobe", _completed(0, stdout='{"streams":[{"bit_rate":"128000"}]}')) as mock_ffprobe:
            self.assertEqual(probe.probe_audio_bitrate("/tmp/a"), 128.0)
            self.assertEqual(mock_ffprobe.call_args.kwargs["encoding"], "utf-8")
            self.assertEqual(mock_ffprobe.call_args.kwargs["errors"], "replace")

        ffmpeg_stderr = "  Stream #0:0: Audio: aac (LC), 44100 Hz, stereo, fltp, 128 kb/s\n"
        with _patch_probe(None, _completed(1, stderr=ffmpeg_stderr)) as mock_ffmpeg:
            self.assertEqual(probe.probe_audio_bitrate("/tmp/a"), 128.0)
            self.assertIn("-nostdin", mock_ffmpeg.call_args.args[0])
            self.assertEqual(mock_ffmpeg.call_args.kwargs["encoding"], "utf-8")
            self.assertEqual(mock_ffmpeg.call_args.kwargs["errors"], "replace")


if __name__ == "__main__":
    unittest.main()
