import contextlib
import json
import os
import shutil
import stat
import struct
import subprocess
import tempfile
import unittest
from typing import Any
from unittest.mock import patch

from yt_hop import audio, probe

_REQUIRE_ENV_VAR = "YT_HOP_REQUIRE_FFMPEG_TESTS"
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes"})
_SOURCE_ONLY_TAGS = ("comment", "genre")
_SAMPLE_FFMETADATA = (
    ";FFMETADATA1\n"
    "title=Source Title\nartist=Source Artist\nalbum=Source Album\n"
    "comment=Source Comment\ngenre=Source Genre\n"
    "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=500\ntitle=Intro\n"
    "[CHAPTER]\nTIMEBASE=1/1000\nSTART=500\nEND=1000\ntitle=Outro\n"
)


def _require_or_skip_ffmpeg() -> None:
    missing = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]
    if not missing:
        return
    msg = f"Missing required binaries for FFmpeg integration tests: {', '.join(missing)}"
    if os.environ.get(_REQUIRE_ENV_VAR, "").strip().lower() in _TRUTHY_ENV_VALUES:
        raise AssertionError(msg)
    raise unittest.SkipTest(msg)


def _ffprobe_inspect(path: str) -> dict[str, Any]:
    cmd = [
        "ffprobe", "-v", "error", "-show_format", "-show_streams", "-show_chapters",
        "-of", "json", os.path.abspath(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", check=True)
    data = json.loads(proc.stdout)
    if not isinstance(data, dict):
        raise AssertionError(f"Unexpected ffprobe JSON payload for {path}")
    return data


def _lower_tags(container: dict[str, Any]) -> dict[str, str]:
    raw = container.get("tags")
    return {str(k).lower(): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def _all_tag_keys(info: dict[str, Any]) -> set[str]:
    keys = set(_lower_tags(info.get("format", {})))
    for stream in info.get("streams", []):
        if isinstance(stream, dict):
            keys.update(_lower_tags(stream))
    return keys


def _expected_audio_kbps(info: dict[str, Any]) -> float:
    audio_stream = next(s for s in info["streams"] if s.get("codec_type") == "audio")
    for raw in (audio_stream.get("bit_rate"), info.get("format", {}).get("bit_rate")):
        if raw is None:
            continue
        try:
            bps = float(raw)
        except (ValueError, TypeError):
            continue
        if bps > 0:
            return bps / 1000.0
    raise AssertionError("No positive bitrate found in ffprobe ground truth")


def _mp4_top_level_atoms(path: str) -> list[str]:
    atoms: list[str] = []
    file_size = os.path.getsize(path)
    with open(path, "rb") as handle:
        pos = 0
        while pos + 8 <= file_size:
            handle.seek(pos)
            size, box_type = struct.unpack(">I4s", handle.read(8))
            if size == 1:
                if pos + 16 > file_size:
                    break
                size = struct.unpack(">Q", handle.read(8))[0]
            elif size == 0:
                size = file_size - pos
            atoms.append(box_type.decode("latin1"))
            if size < 8:
                break
            pos += size
    return atoms


def _run_synth_ffmpeg(args: list[str]) -> None:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", *args],
        capture_output=True, encoding="utf-8", errors="replace", check=True,
    )


class FfmpegIntegrationGateTests(unittest.TestCase):
    def test_missing_binaries_skip_by_default_and_fail_when_required(self) -> None:
        with patch.object(shutil, "which", return_value=None), patch.dict(os.environ, {}, clear=False):
            os.environ.pop(_REQUIRE_ENV_VAR, None)
            with self.assertRaises(unittest.SkipTest) as ctx:
                _require_or_skip_ffmpeg()
            self.assertIn("ffmpeg", str(ctx.exception))
            self.assertIn("ffprobe", str(ctx.exception))

            os.environ[_REQUIRE_ENV_VAR] = "0"
            with self.assertRaises(unittest.SkipTest):
                _require_or_skip_ffmpeg()

        for env_val in ("1", "true", "YES"):
            with (
                self.subTest(env_val=env_val),
                patch.object(shutil, "which", side_effect=lambda name: None if name == "ffprobe" else "/usr/bin/ffmpeg"),
                patch.dict(os.environ, {_REQUIRE_ENV_VAR: env_val}, clear=False),
            ):
                try:
                    with self.assertRaises(AssertionError) as ctx:
                        _require_or_skip_ffmpeg()
                except unittest.SkipTest as exc:
                    self.fail(f"Expected AssertionError, got SkipTest: {exc}")
                self.assertIn("ffprobe", str(ctx.exception))


class RealFfmpegIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        _require_or_skip_ffmpeg()

        tmpdir = tempfile.TemporaryDirectory(prefix="yt-hop-ffmpeg-int-")
        cls.addClassCleanup(tmpdir.cleanup)
        cls._fixture_dir = tmpdir.name
        meta_path = os.path.join(cls._fixture_dir, "ffmetadata.txt")
        with open(meta_path, "w", encoding="utf-8") as handle:
            handle.write(_SAMPLE_FFMETADATA)

        def synth(name: str, args: list[str]) -> str:
            path = os.path.join(cls._fixture_dir, name)
            _run_synth_ffmpeg([*args, path])
            return path

        cls._src_aac = synth("src_aac.m4a", [
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=1",
            "-i", meta_path, "-map_metadata", "1", "-map_chapters", "1",
            "-ac", "2", "-c:a", "aac", "-b:a", "128k",
        ])
        cls._src_opus = synth("src_opus.webm", [
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1",
            "-i", meta_path, "-map_metadata", "1", "-map_chapters", "1",
            "-ac", "2", "-c:a", "libopus", "-b:a", "160k",
            "-metadata:s:a:0", "comment=Stream Leak",
        ])
        cls._src_mono = synth("src_mono.m4a", [
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=1",
            "-ac", "1", "-c:a", "aac", "-b:a", "96k",
            "-metadata", "title=Official Video: Audio: stereo 999 kb/s",
        ])
        cls._src_51side = synth("src_51side.mp4", [
            "-f", "lavfi", "-i", "anullsrc=channel_layout=5.1(side):sample_rate=48000",
            "-t", "0.5", "-c:a", "ac3", "-b:a", "256k",
        ])
        cls._src_mux_mp4 = synth("src_mux.mp4", [
            "-f", "lavfi", "-i", "testsrc=size=128x128:rate=15:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=1",
            "-c:v", "mpeg4", "-b:v", "400k", "-ac", "2", "-c:a", "aac", "-b:a", "96k",
        ])
        cls._src_mux_mkv = synth("src_mux.mkv", [
            "-f", "lavfi", "-i", "testsrc=size=128x128:rate=15:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1",
            "-c:v", "mpeg4", "-b:v", "400k", "-ac", "2", "-c:a", "libopus", "-b:a", "96k",
        ])

    def _package(
        self, src: str, dest: str, *, copy_stream: bool, output_format: str,
        bitrate: str | None = None, title: str = "", artist: str = "", album: str = "",
    ) -> dict[str, Any]:
        def build_cmd(staged: str) -> list[str]:
            return audio.build_ffmpeg_cmd(
                src, staged, copy_stream=copy_stream, title=title, artist=artist,
                album=album, output_format=output_format, bitrate=bitrate,
            )

        audio.run_ffmpeg_atomic(dest, build_cmd)
        return _ffprobe_inspect(dest)

    def _assert_packaged_audio(
        self, info: dict[str, Any], codec: str, *,
        expected_tags: dict[str, str] | None = None,
        forbidden_tags: tuple[str, ...] = (),
        stream_tags: bool = False,
    ) -> None:
        self.assertEqual([s["codec_type"] for s in info["streams"]], ["audio"])
        self.assertEqual(info["streams"][0]["codec_name"], codec)
        self.assertEqual(info.get("chapters", []), [])
        actual_tags = _lower_tags(info["streams"][0] if stream_tags else info["format"])
        for key, value in (expected_tags or {}).items():
            self.assertEqual(actual_tags.get(key), value)
        all_keys = _all_tag_keys(info)
        for key in forbidden_tags:
            self.assertNotIn(key, all_keys)

    def _probe_both(
        self, path: str, *, allow_fallback: bool = False
    ) -> tuple[probe.AudioProbeResult, probe.AudioProbeResult]:
        with patch("yt_hop.probe._run_ffmpeg_stderr", wraps=probe._run_ffmpeg_stderr) as fallback_spy:
            ffprobe_res = probe.probe_audio_stream(path, need_bitrate=True, need_channels=True)
        if not allow_fallback:
            fallback_spy.assert_not_called()
        with patch("yt_hop.probe.shutil.which", return_value=None):
            ffmpeg_res = probe.probe_audio_stream(path, need_bitrate=True, need_channels=True)
        return ffprobe_res, ffmpeg_res

    def test_m4a_copy_and_transcode_tags_chapters_and_faststart(self) -> None:
        self.assertGreaterEqual(len(_ffprobe_inspect(self._src_aac).get("chapters", [])), 2)
        src_atoms = _mp4_top_level_atoms(self._src_aac)
        self.assertLess(src_atoms.index("mdat"), src_atoms.index("moov"))

        cases = (
            ("copy", self._src_aac, True, None),
            ("reencode_aac", self._src_aac, False, "96k"),
            ("transcode_from_opus", self._src_opus, False, "128k"),
        )
        with tempfile.TemporaryDirectory() as out_dir:
            for name, src, copy_stream, bitrate in cases:
                with self.subTest(case=name):
                    dest = os.path.join(out_dir, f"{name}.m4a")
                    info = self._package(
                        src, dest, copy_stream=copy_stream, output_format="m4a",
                        bitrate=bitrate, title="Café\x00 Song", artist="", album="音楽 LP",
                    )
                    self._assert_packaged_audio(
                        info, "aac",
                        expected_tags={"title": "Café Song", "album": "音楽 LP"},
                        forbidden_tags=("artist", *_SOURCE_ONLY_TAGS),
                    )
                    atoms = _mp4_top_level_atoms(dest)
                    self.assertIn("moov", atoms)
                    self.assertIn("mdat", atoms)
                    self.assertLess(atoms.index("moov"), atoms.index("mdat"))

    def test_mp3_transcode_writes_id3v23_and_strips_source_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as out_dir:
            dest = os.path.join(out_dir, "track.mp3")
            info = self._package(
                self._src_aac, dest, copy_stream=False, output_format="mp3",
                bitrate="192k", title="Café Track", artist="The Band", album="",
            )
            self._assert_packaged_audio(
                info, "mp3",
                expected_tags={"title": "Café Track", "artist": "The Band"},
                forbidden_tags=("album", *_SOURCE_ONLY_TAGS),
            )
            with open(dest, "rb") as handle:
                self.assertEqual(handle.read(5), b"ID3\x03\x00")

    def test_opus_copy_transcode_and_cleared_tags_strip_all_source_metadata(self) -> None:
        src_info = _ffprobe_inspect(self._src_opus)
        self.assertGreaterEqual(len(src_info.get("chapters", [])), 2)
        self.assertIn("comment", _lower_tags(src_info["streams"][0]))

        with tempfile.TemporaryDirectory() as out_dir:
            for name, src, copy_stream, bitrate in (
                ("copy", self._src_opus, True, None),
                ("transcode", self._src_aac, False, "160k"),
            ):
                with self.subTest(case=name):
                    dest = os.path.join(out_dir, f"{name}.opus")
                    info = self._package(
                        src, dest, copy_stream=copy_stream, output_format="opus",
                        bitrate=bitrate, title="Opus Café", artist="Synth Artist", album="",
                    )
                    self.assertEqual(info["format"]["format_name"], "ogg")
                    self._assert_packaged_audio(
                        info, "opus",
                        expected_tags={"title": "Opus Café", "artist": "Synth Artist"},
                        forbidden_tags=("album", *_SOURCE_ONLY_TAGS),
                        stream_tags=True,
                    )

            cleared_info = self._package(
                self._src_opus, os.path.join(out_dir, "cleared.opus"),
                copy_stream=True, output_format="opus",
            )
            self._assert_packaged_audio(
                cleared_info, "opus",
                forbidden_tags=("title", "artist", "album", *_SOURCE_ONLY_TAGS),
                stream_tags=True,
            )

    def test_opus_surround_normalization_and_muxed_video_stripping(self) -> None:
        self.assertEqual(_ffprobe_inspect(self._src_51side)["streams"][0]["channel_layout"], "5.1(side)")
        with tempfile.TemporaryDirectory() as out_dir:
            opus_info = self._package(
                self._src_51side, os.path.join(out_dir, "surround.opus"),
                copy_stream=False, output_format="opus", bitrate="256k", title="Surround",
            )
            self._assert_packaged_audio(opus_info, "opus", expected_tags={"title": "Surround"}, stream_tags=True)
            self.assertEqual(opus_info["streams"][0]["channels"], 6)

            m4a_info = self._package(
                self._src_mux_mp4, os.path.join(out_dir, "audio_only.m4a"),
                copy_stream=True, output_format="m4a", title="Audio Only",
            )
            self._assert_packaged_audio(m4a_info, "aac", expected_tags={"title": "Audio Only"})

    def test_relative_dash_colon_paths_and_atomic_error_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as work_dir:
            rel_src, rel_dir = "in:track.m4a", "-out"
            rel_dest = os.path.join(rel_dir, "track.m4a")
            shutil.copyfile(self._src_mono, os.path.join(work_dir, rel_src))
            os.mkdir(os.path.join(work_dir, rel_dir))
            with contextlib.chdir(work_dir):
                info = self._package(
                    rel_src, rel_dest, copy_stream=True, output_format="m4a", title="Relative Safe",
                )
                self._assert_packaged_audio(info, "aac", expected_tags={"title": "Relative Safe"})
                for rel_path in (rel_src, rel_dest):
                    for res in self._probe_both(rel_path):
                        self.assertEqual(res.channels, 1)
                        self.assertIsNotNone(res.bitrate_kbps)

            dest = os.path.join(work_dir, rel_dest)
            os.chmod(dest, 0o640)
            with open(dest, "rb") as handle:
                original_bytes = handle.read()
            corrupt = os.path.join(work_dir, "corrupt.m4a")
            with open(corrupt, "wb") as handle:
                handle.write(b"not-a-valid-media-file")

            with self.assertRaises(subprocess.CalledProcessError):
                audio.run_ffmpeg_atomic(
                    dest,
                    lambda staged: [
                        "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "quiet",
                        "-i", corrupt, "-c:a", "copy", staged,
                    ],
                )
            self.assertEqual(os.listdir(os.path.join(work_dir, rel_dir)), ["track.m4a"])
            with open(dest, "rb") as handle:
                self.assertEqual(handle.read(), original_bytes)
            self.assertEqual(stat.S_IMODE(os.stat(dest).st_mode), 0o640)

    def test_probe_matches_between_ffprobe_and_ffmpeg_fallback(self) -> None:
        for name, path, expected_ch, min_kbps, max_kbps in (
            ("mono_adversarial_m4a", self._src_mono, 1, 40.0, 200.0),
            ("stereo_aac_m4a", self._src_aac, 2, 80.0, 200.0),
            ("audio_only_opus_webm", self._src_opus, 2, 80.0, 300.0),
        ):
            expected_kbps = _expected_audio_kbps(_ffprobe_inspect(path))
            self.assertGreater(expected_kbps, min_kbps)
            self.assertLess(expected_kbps, max_kbps)
            ffprobe_res, ffmpeg_res = self._probe_both(path)
            with self.subTest(case=name):
                self.assertEqual(ffprobe_res.channels, expected_ch)
                self.assertEqual(ffmpeg_res.channels, expected_ch)
                self.assertIsNotNone(ffprobe_res.bitrate_kbps)
                self.assertIsNotNone(ffmpeg_res.bitrate_kbps)
                assert ffprobe_res.bitrate_kbps is not None and ffmpeg_res.bitrate_kbps is not None
                self.assertAlmostEqual(ffprobe_res.bitrate_kbps, expected_kbps, places=2)
                self.assertLessEqual(abs(ffmpeg_res.bitrate_kbps - expected_kbps), 2.0)

        for result in self._probe_both(self._src_51side):
            self.assertEqual(result.channels, 6)

    def test_probe_muxed_inputs_ignore_video_inflated_container_bitrate(self) -> None:
        mux_info = _ffprobe_inspect(self._src_mux_mp4)
        container_kbps = float(mux_info["format"]["bit_rate"]) / 1000.0
        expected_audio_kbps = _expected_audio_kbps(mux_info)
        self.assertLess(expected_audio_kbps, container_kbps * 0.75)

        ffprobe_res, ffmpeg_res = self._probe_both(self._src_mux_mp4)
        self.assertEqual(ffprobe_res.channels, 2)
        self.assertEqual(ffmpeg_res.channels, 2)
        self.assertIsNotNone(ffprobe_res.bitrate_kbps)
        self.assertIsNotNone(ffmpeg_res.bitrate_kbps)
        assert ffprobe_res.bitrate_kbps is not None and ffmpeg_res.bitrate_kbps is not None
        self.assertAlmostEqual(ffprobe_res.bitrate_kbps, expected_audio_kbps, places=2)
        self.assertLessEqual(abs(ffmpeg_res.bitrate_kbps - expected_audio_kbps), 2.0)

        for backend, result in zip(
            ("ffprobe", "ffmpeg"), self._probe_both(self._src_mux_mkv, allow_fallback=True), strict=True
        ):
            with self.subTest(case="mux_mkv_no_audio_bitrate", backend=backend):
                self.assertEqual(result.channels, 2)
                self.assertIsNone(result.bitrate_kbps)

    def test_resolve_encoding_plan_uses_real_probe_decisions(self) -> None:
        mono_plan = audio.prepare_encoding_plan({"acodec": "mp4a.40.2"}, "opus", "320k")
        self.assertIsNone(mono_plan.decision)
        mono_dec, _ = audio.resolve_encoding_plan(mono_plan, self._src_mono)
        self.assertFalse(mono_dec.copy_stream)
        self.assertEqual(mono_dec.target_bitrate, "256k")
        self.assertIn("clamped from 320k", mono_dec.reason)

        down_dec, down_kbps = audio.resolve_encoding_plan(
            audio.prepare_encoding_plan({"acodec": "mp4a.40.2"}, "m4a", "96k"), self._src_aac
        )
        self.assertIsNotNone(down_kbps)
        self.assertFalse(down_dec.copy_stream)
        self.assertEqual(down_dec.target_bitrate, "96k")

        up_dec, up_kbps = audio.resolve_encoding_plan(
            audio.prepare_encoding_plan({"acodec": "mp4a.40.2"}, "m4a", "192k"), self._src_aac
        )
        self.assertIsNotNone(up_kbps)
        self.assertTrue(up_dec.copy_stream)
        self.assertIn("skipping upsample", up_dec.reason)


if __name__ == "__main__":
    unittest.main()
