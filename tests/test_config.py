import os
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from yt_hop.config import (
    CONFIG_KEY_NAMES,
    DEFAULT_AUDIO_BITRATE,
    DEFAULT_CHUNK_SIZE_MIB,
    DEFAULT_CONNECT_TIMEOUT,
    DEFAULT_COOKIES_FROM_BROWSER,
    DEFAULT_OUTPUT_DIR,
    DEFAULT_OUTPUT_FORMAT,
    DEFAULT_YT_DLP_ARGS,
    Config,
    ConfigError,
    format_config_toml,
    get_config_path,
    load_config,
    parse_bitrate_kbps,
    set_config_value,
    unset_config_value,
)
from yt_hop.config_cli import (
    format_config_keys_help,
    format_config_list,
    format_config_value,
)


class _TempConfigTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmpdir = Path(self._tmp.name)

    def write_cfg(self, body: str, name: str = "config.toml") -> Path:
        path = self.tmpdir / name
        path.write_text(body, encoding="utf-8")
        return path


class ConfigPathTests(unittest.TestCase):
    def test_xdg_config_home_resolution_and_fallbacks(self) -> None:
        default_path = Path.home() / ".config" / "yt-hop" / "config.toml"
        cases = (
            ({}, default_path),
            ({"XDG_CONFIG_HOME": "   "}, default_path),
            ({"XDG_CONFIG_HOME": "relative/path"}, default_path),
            ({"XDG_CONFIG_HOME": "/tmp/custom-xdg"}, Path("/tmp/custom-xdg/yt-hop/config.toml")),
        )
        for env, expected in cases:
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                self.assertEqual(get_config_path(), expected)

    def test_explicit_config_path_expands_tilde_and_rejects_blank(self) -> None:
        self.assertEqual(get_config_path("~/my-yt-hop.toml"), Path.home() / "my-yt-hop.toml")
        with self.assertRaises(ConfigError):
            get_config_path("   ")


class ConfigLoadAndPrecedenceTests(_TempConfigTestCase):
    def test_missing_default_file_falls_back_to_builtin_defaults(self) -> None:
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.tmpdir)}, clear=True):
            loaded = load_config()

        self.assertFalse(loaded.exists)
        self.assertEqual(
            loaded.config,
            Config(
                output_dir=DEFAULT_OUTPUT_DIR,
                output_format=DEFAULT_OUTPUT_FORMAT,
                audio_bitrate=DEFAULT_AUDIO_BITRATE,
                cookies_from_browser=DEFAULT_COOKIES_FROM_BROWSER,
                connect_timeout=DEFAULT_CONNECT_TIMEOUT,
                chunk_size_mib=DEFAULT_CHUNK_SIZE_MIB,
                yt_dlp_args=DEFAULT_YT_DLP_ARGS,
            ),
        )
        self.assertEqual(loaded.config.output_dir_path, Path.home() / "Music" / "Yt-Hop")
        self.assertEqual(loaded.config.chunk_size_bytes, 10 << 20)
        for key in CONFIG_KEY_NAMES:
            self.assertEqual(loaded.source_for(key), "default")

    def test_missing_explicit_config_file_raises_config_error(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.tmpdir / "missing.toml")
        self.assertIn("not found", str(ctx.exception))

    def test_partial_toml_inherits_defaults_and_applies_cli_override_precedence(self) -> None:
        cfg_file = self.write_cfg(
            'output_dir = "~/Μουσική/Library"\n'
            'output_format = "MP3"\n'
            'audio_bitrate = "256K"\n'
            'cookies_from_browser = "firefox"\n'
            "connect_timeout = 5\n"
            'yt_dlp_args = ["--proxy", "socks5://127.0.0.1:1080"]\n'
        )
        loaded = load_config(
            cfg_file,
            overrides={"output_dir": "~/OneTime", "output_format": None, "audio_bitrate": "192k"},
        )

        self.assertTrue(loaded.exists)
        self.assertEqual(
            loaded.config,
            Config(
                output_dir="~/OneTime",
                output_format="mp3",
                audio_bitrate="192k",
                cookies_from_browser="firefox",
                connect_timeout=5,
                chunk_size_mib=10,
                yt_dlp_args=("--proxy", "socks5://127.0.0.1:1080"),
            ),
        )
        self.assertEqual(loaded.config.output_dir_path, Path.home() / "OneTime")
        for key, expected_src in (
            ("output_dir", "cli"),
            ("output_format", "config"),
            ("audio_bitrate", "cli"),
            ("chunk_size_mib", "default"),
        ):
            self.assertEqual(loaded.source_for(key), expected_src)


class ConfigValidationTests(_TempConfigTestCase):
    def test_malformed_toml_raises_clear_error(self) -> None:
        cfg_file = self.write_cfg("output_dir = [unterminated\n", "bad.toml")
        with self.assertRaises(ConfigError) as ctx:
            load_config(cfg_file)
        self.assertIn("Invalid TOML syntax", str(ctx.exception))

    def test_unknown_keys_and_tables_fail_upfront(self) -> None:
        for body in ('unknown_key = "x"\n', '[section]\noutput_dir = "~/M"\n'):
            with self.subTest(body=body):
                with self.assertRaises(ConfigError) as ctx:
                    load_config(self.write_cfg(body))
                self.assertIn("Unknown configuration key", str(ctx.exception))
                self.assertIn("output_dir", str(ctx.exception))

    def test_invalid_values_in_toml_are_rejected(self) -> None:
        bad_snippets = (
            'output_dir = "   "\n',
            'output_format = "flac"\n',
            'audio_bitrate = "128"\n',
            'audio_bitrate = "0k"\n',
            'audio_bitrate = "1２８k"\n',
            'audio_bitrate = "fast"\n',
            'cookies_from_browser = "--exec rm"\n',
            "connect_timeout = 0\n",
            "connect_timeout = true\n",
            "chunk_size_mib = -4\n",
            "chunk_size_mib = false\n",
            'yt_dlp_args = "--proxy http://localhost:8080"\n',
            "yt_dlp_args = [123]\n",
            'yt_dlp_args = ["--proxy", "http://localhost:8080", "--"]\n',
        )
        for snippet in bad_snippets:
            with self.subTest(snippet=snippet), self.assertRaises(ConfigError):
                load_config(self.write_cfg(snippet))

    def test_parse_bitrate_kbps(self) -> None:
        for raw, expected in (("auto", None), ("AUTO", None), ("128k", 128.0), ("256K", 256.0), ("1M", 1000.0)):
            self.assertEqual(parse_bitrate_kbps(raw), expected)
        with self.assertRaises(ConfigError):
            parse_bitrate_kbps("128")


class ConfigPersistenceAndFormattingTests(_TempConfigTestCase):
    def test_sshd_style_toml_comments_defaults_and_uncomments_overrides(self) -> None:
        default_text = format_config_toml({})
        self.assertEqual(tomllib.loads(default_text), {})
        for key in CONFIG_KEY_NAMES:
            self.assertIn(f"# {key} = ", default_text)

        rendered = format_config_toml(
            {
                "output_dir": "~/Μουσική/Yt-Hop",
                "output_format": "opus",
                "yt_dlp_args": ("--proxy", "socks5://127.0.0.1:1080"),
            }
        )
        for expected in (
            'output_dir = "~/Μουσική/Yt-Hop"',
            'output_format = "opus"',
            "# connect_timeout = 2",
            '# audio_bitrate = "auto"',
        ):
            self.assertIn(expected, rendered)
        self.assertEqual(
            tomllib.loads(rendered),
            {
                "output_dir": "~/Μουσική/Yt-Hop",
                "output_format": "opus",
                "yt_dlp_args": ["--proxy", "socks5://127.0.0.1:1080"],
            },
        )

    def test_set_and_unset_round_trip_and_preserve_utf8_and_flag_args(self) -> None:
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.tmpdir)}, clear=True):
            path, val = set_config_value("output_dir", ["~/Μουσική/Yt-Hop"])
            self.assertEqual(val, "~/Μουσική/Yt-Hop")
            self.assertTrue(path.exists())
            self.assertEqual(set_config_value("output_format", ["OPUS"])[1], "opus")
            self.assertEqual(set_config_value("audio_bitrate", ["192K"])[1], "192k")
            self.assertEqual(
                set_config_value("yt_dlp_args", ['--proxy "socks5://127.0.0.1:1080"'])[1],
                ("--proxy", "socks5://127.0.0.1:1080"),
            )

            loaded = load_config()
            self.assertEqual(loaded.config.output_dir, "~/Μουσική/Yt-Hop")
            self.assertEqual(loaded.config.output_format, "opus")
            self.assertEqual(loaded.config.audio_bitrate, "192k")
            self.assertEqual(loaded.config.yt_dlp_args, ("--proxy", "socks5://127.0.0.1:1080"))
            self.assertEqual(loaded.source_for("output_dir"), "config")
            self.assertEqual(loaded.source_for("connect_timeout"), "default")

            self.assertTrue(unset_config_value("output_format")[1])
            self.assertIn('# output_format = "m4a"', path.read_text(encoding="utf-8"))
            self.assertEqual(load_config().source_for("output_format"), "default")
            self.assertFalse(unset_config_value("output_format")[1])
            self.assertEqual([p for p in path.parent.iterdir() if p.suffix == ".tmp"], [])

    def test_set_yt_dlp_args_accepts_multiple_tokens_and_empty_string(self) -> None:
        cfg = self.tmpdir / "config.toml"
        _, val = set_config_value(
            "yt_dlp_args", ["--", "--cookies", "/tmp/my cookies.txt"], config_path=cfg
        )
        self.assertEqual(val, ("--cookies", "/tmp/my cookies.txt"))

        _, empty_val = set_config_value("yt_dlp_args", [""], config_path=cfg)
        self.assertEqual(empty_val, ())
        self.assertEqual(format_config_value("yt_dlp_args", empty_val), "")

        with self.assertRaises(ConfigError) as sep_ctx:
            set_config_value("yt_dlp_args", ["-- --proxy http://127.0.0.1:8080"], config_path=cfg)
        self.assertIn("'--'", str(sep_ctx.exception))

    def test_set_rejects_broken_existing_file_without_clobbering(self) -> None:
        original = "broken = [\n"
        cfg = self.write_cfg(original)
        with self.assertRaises(ConfigError):
            set_config_value("connect_timeout", ["5"], config_path=cfg)
        self.assertEqual(cfg.read_text(encoding="utf-8"), original)

    def test_toml_serialization_escapes_del_control_char(self) -> None:
        cfg = self.tmpdir / "config.toml"
        set_config_value("output_dir", ["~/Music/A\x7fB"], config_path=cfg)
        set_config_value("yt_dlp_args", ["--", "--note", "x\x7fy"], config_path=cfg)
        loaded = load_config(cfg)
        self.assertEqual(loaded.config.output_dir, "~/Music/A\x7fB")
        self.assertEqual(loaded.config.yt_dlp_args, ("--note", "x\x7fy"))

    def test_rejects_surrogates_and_cleans_up_temp_file_on_interrupt(self) -> None:
        cfg = self.tmpdir / "config.toml"
        for key, raw_vals in (
            ("output_dir", ["/tmp/bad\udcffdir"]),
            ("cookies_from_browser", ["firefox\udcff"]),
            ("yt_dlp_args", ["--", "--note", "bad\udcff"]),
        ):
            with self.subTest(key=key), self.assertRaises(ConfigError):
                set_config_value(key, raw_vals, config_path=cfg)
        self.assertEqual(list(self.tmpdir.iterdir()), [])

        with (
            patch("yt_hop.config.os.replace", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            set_config_value("connect_timeout", ["5"], config_path=cfg)
        self.assertEqual(list(self.tmpdir.iterdir()), [])

    def test_symlink_is_preserved_on_write_and_broken_symlink_raises(self) -> None:
        dotfiles_dir = self.tmpdir / "dotfiles"
        xdg_dir = self.tmpdir / "xdg" / "yt-hop"
        dotfiles_dir.mkdir(parents=True)
        xdg_dir.mkdir(parents=True)
        real_cfg = dotfiles_dir / "config.toml"
        real_cfg.write_text("connect_timeout = 2\n", encoding="utf-8")
        link_cfg = xdg_dir / "config.toml"
        link_cfg.symlink_to(real_cfg)

        set_config_value("connect_timeout", ["7"], config_path=link_cfg)
        self.assertTrue(link_cfg.is_symlink())
        self.assertEqual(link_cfg.resolve(), real_cfg.resolve())
        self.assertEqual(load_config(link_cfg).config.connect_timeout, 7)

        unset_config_value("connect_timeout", config_path=link_cfg)
        self.assertTrue(link_cfg.is_symlink())
        self.assertEqual(load_config(link_cfg).source_for("connect_timeout"), "default")

        broken_link = self.tmpdir / "broken.toml"
        broken_link.symlink_to(self.tmpdir / "does-not-exist.toml")
        for fn in (lambda: load_config(broken_link), lambda: set_config_value("connect_timeout", ["4"], config_path=broken_link)):
            with self.assertRaises(ConfigError) as ctx:
                fn()
            self.assertIn("broken symlink", str(ctx.exception))
        self.assertTrue(broken_link.is_symlink())

    def test_inaccessible_or_non_directory_config_parent_raises_config_error(self) -> None:
        file_parent = self.write_cfg("x", "not-a-dir")
        with self.assertRaises(ConfigError) as enotdir_ctx:
            load_config(file_parent / "config.toml")
        self.assertIn("Cannot access config file", str(enotdir_ctx.exception))

        if hasattr(os, "geteuid") and os.geteuid() != 0:
            locked_dir = self.tmpdir / "locked"
            (locked_dir / "yt-hop").mkdir(parents=True)
            (locked_dir / "yt-hop" / "config.toml").write_text("connect_timeout = 9\n", encoding="utf-8")
            os.chmod(locked_dir, 0o000)
            try:
                with (
                    patch.dict(os.environ, {"XDG_CONFIG_HOME": str(locked_dir)}, clear=True),
                    self.assertRaises(ConfigError) as perm_ctx,
                ):
                    load_config()
                self.assertIn("Cannot access config file", str(perm_ctx.exception))
            finally:
                os.chmod(locked_dir, 0o700)

    def test_help_and_list_formatting_include_all_keys(self) -> None:
        help_text = format_config_keys_help()
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.tmpdir)}, clear=True):
            list_text = format_config_list(load_config())

        for key in CONFIG_KEY_NAMES:
            self.assertIn(key, help_text)
            self.assertIn(key, list_text)
        self.assertIn("[default]", list_text)
        self.assertIn("not created yet", list_text)

    def test_config_example_toml_matches_generated_defaults(self) -> None:
        example_path = Path(__file__).resolve().parent.parent / "config.example.toml"
        if example_path.is_file():
            self.assertEqual(
                format_config_toml({}), example_path.read_text(encoding="utf-8")
            )


if __name__ == "__main__":
    unittest.main()
