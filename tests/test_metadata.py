import unittest
from unittest.mock import patch

from yt_hop import metadata


class MetadataTests(unittest.TestCase):
    def test_sanitize_replaces_invalid_chars_and_uses_fallback(self) -> None:
        self.assertEqual(metadata.sanitize_path_component('  A/B:C*?"<>|  ', "Fallback"), "A_B_C______")
        self.assertEqual(metadata.sanitize_path_component("...", "Fallback"), "Fallback")
        self.assertEqual(metadata.sanitize_path_component("   ", "Fallback"), "Fallback")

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
            ("normalizes_internal_newline_to_space", "Line1\nLine2", "Line1 Line2"),
            ("replaces_invalid_chars_before_trimming", " . / . ", "_"),
            ("invalid_char_inside_dots", "..|..", "_"),
            ("strips_embedded_nul_bytes", "Song\x00Name", "SongName"),
            ("nul_bytes_only_fallback", " . \x00 . ", "Fallback"),
        )
        for label, raw, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(metadata.sanitize_path_component(raw, "Fallback"), expected)

    def test_sanitize_cleans_ascii_control_chars_and_ansi_escapes(self) -> None:
        cases = (
            ("normalizes_crlf_to_single_space", "Line1\r\nLine2", "Line1 Line2"),
            ("collapses_spaces_around_newline", "Line1 \n Line2", "Line1 Line2"),
            ("normalizes_tabs_to_space", "Col1\tCol2", "Col1 Col2"),
            ("preserves_regular_multi_spaces", "A  B", "A  B"),
            ("strips_ansi_csi_sequences", "\x1b[31mRed Title\x1b[0m", "Red Title"),
            ("strips_ansi_csi_and_carriage_return", "\x1b[2K\rSong", "Song"),
            ("strips_ansi_osc_bel_sequence", "\x1b]0;Window Title\x07Song", "Song"),
            ("strips_ansi_osc_st_sequence", "\x1b]0;Window Title\x1b\\Song", "Song"),
            ("strips_bare_esc_without_eating_text", "Song\x1bName", "SongName"),
            ("strips_del_and_non_ws_controls", "A\x07\x08\x1c\x1f\x7fB", "AB"),
            ("ansi_only_uses_fallback", "\x1b[31m\x1b[0m", "Fallback"),
            ("non_ws_controls_only_use_fallback", "\x07\x08\x7f", "Fallback"),
            ("dots_and_control_only_use_fallback", " . \x1b . ", "Fallback"),
            (
                "preserves_printable_unicode_and_zwj_emoji",
                "Ελληνικά / 日本語 👨‍👩‍👧‍👦",
                "Ελληνικά _ 日本語 👨‍👩‍👧‍👦",
            ),
        )
        for label, raw, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(metadata.sanitize_path_component(raw, "Fallback"), expected)

        control_chars = [chr(code) for code in range(0x20)] + ["\x7f"]
        for ch in control_chars:
            with self.subTest(codepoint=f"0x{ord(ch):02x}"):
                wrapped = metadata.sanitize_path_component(f"A{ch}B", "Fallback")
                self.assertTrue(
                    all(ord(c) >= 0x20 and ord(c) != 0x7F for c in wrapped),
                    f"Control char leaked in {wrapped!r}",
                )
                self.assertEqual(metadata.sanitize_path_component(ch, "Fallback"), "Fallback")

    def test_sanitize_caps_utf8_byte_length_and_retrims_boundaries(self) -> None:
        long_artists = ", ".join(f"Artist {idx:02d}" for idx in range(30))
        expected_artists = ", ".join(f"Artist {idx:02d}" for idx in range(23))
        cases = (
            ("exact_255_ascii_untouched", "a" * 255, metadata.MAX_PATH_COMPONENT_BYTES, "a" * 255, False),
            ("overlong_ascii_truncated", "a" * 280, metadata.MAX_PATH_COMPONENT_BYTES, "a" * 255, True),
            ("cjk_3byte_default_cap", "あ" * 90, metadata.MAX_PATH_COMPONENT_BYTES, "あ" * 85, True),
            ("cjk_3byte_non_divisible_cap", "あ" * 90, 250, "あ" * 83, True),
            ("emoji_4byte_default_cap", "🎵" * 65, metadata.MAX_PATH_COMPONENT_BYTES, "🎵" * 63, True),
            ("greek_2byte_non_divisible_cap", "α" * 130, metadata.MAX_PATH_COMPONENT_BYTES, "α" * 127, True),
            (
                "prefers_nearby_word_boundary_and_trims_dangling_comma",
                long_artists,
                metadata.MAX_PATH_COMPONENT_BYTES,
                expected_artists,
                True,
            ),
            (
                "keeps_complete_item_ending_right_before_comma_separator",
                long_artists,
                251,
                expected_artists,
                True,
            ),
            (
                "still_backs_up_on_internal_comma_number",
                f"{'Word ' * 49}1,000,000",
                246,
                f"{'Word ' * 48}Word",
                True,
            ),
            (
                "still_backs_up_before_single_dot_abbreviation",
                f"{'Word ' * 49}feat. Artist",
                249,
                f"{'Word ' * 48}Word",
                True,
            ),
            (
                "falls_back_to_utf8_cut_when_word_boundary_below_threshold",
                f"Intro {'あ' * 90}",
                metadata.MAX_PATH_COMPONENT_BYTES,
                f"Intro {'あ' * 83}",
                True,
            ),
            (
                "strips_dangling_zwj_on_truncation",
                f"{'👨‍👩‍👧‍👦' * 10}👨\u200d👩",
                257,
                f"{'👨‍👩‍👧‍👦' * 10}👨",
                True,
            ),
            (
                "trims_edges_and_ansi_before_capping",
                f"\x1b[31m ... {'a' * 255} ... \x1b[0m",
                metadata.MAX_PATH_COMPONENT_BYTES,
                "a" * 255,
                False,
            ),
            (
                "retrims_newly_exposed_trailing_dots_and_spaces",
                f"{'a' * 245} . . . {'b' * 20}",
                250,
                "a" * 245,
                True,
            ),
            (
                "retrims_dots_and_space_exposed_after_dropped_multibyte_char",
                f"{'a' * 240}. {'🎵' * 5}",
                244,
                "a" * 240,
                True,
            ),
            (
                "retrims_newly_exposed_unicode_whitespace_and_dots",
                f"{'あ' * 80}\u3000.{'い' * 10}",
                244,
                "あ" * 80,
                True,
            ),
            ("falls_back_when_first_multibyte_char_exceeds_cap", "🎵" * 3, 2, "Fallback", True),
            ("falls_back_when_max_bytes_non_positive", "Song", 0, "Fallback", True),
            ("empty_input_uses_fallback_without_truncation_flag", " ... ", 255, "Fallback", False),
        )
        for label, raw, max_bytes, expected, expected_truncated in cases:
            with self.subTest(case=label):
                result, truncated = metadata.resolve_path_component(
                    raw, "Fallback", max_bytes=max_bytes
                )
                self.assertEqual(result, expected)
                self.assertEqual(truncated, expected_truncated)
                self.assertEqual(
                    metadata.sanitize_path_component(raw, "Fallback", max_bytes=max_bytes),
                    expected,
                )
                if expected != "Fallback":
                    self.assertLessEqual(len(result.encode("utf-8")), max_bytes)
                    self.assertEqual(result, result.strip().strip("."))

    def test_prompt_field_keeps_default_clears_on_dash_and_accepts_input(self) -> None:
        cases = (
            ("Default", "", "Title [Default]: ", "Default"),
            ("Default", "-", "Title [Default]: ", ""),
            ("Default", "Custom", "Title [Default]: ", "Custom"),
            ("", "", "Title: ", ""),
            ("", "Custom", "Title: ", "Custom"),
            ("Song\x00Name", "", "Title [SongName]: ", "SongName"),
            ("\x00", "", "Title: ", ""),
            ("Default", "Cust\x00om", "Title [Default]: ", "Custom"),
            ("\x1b[31mSong\nTitle\x1b[0m", "", "Title [Song Title]: ", "Song Title"),
            ("  \t\r\n  ", "", "Title: ", ""),
            ("\x1b[31m   \x1b[0m", "", "Title: ", ""),
            ("Default", "My\tSong\r\n\x1b[32mLive\x1b[0m\x7f", "Title [Default]: ", "My Song Live"),
            ("Default", "  \t\x1b\x7f ", "Title [Default]: ", "Default"),
            ("Default", "\x1b-\t", "Title [Default]: ", ""),
        )
        for default, typed, expected_prompt, expected in cases:
            with (
                self.subTest(default=default, typed=typed),
                patch("builtins.input", return_value=typed) as mock_input,
            ):
                self.assertEqual(metadata.prompt_field("Title", default), expected)
                mock_input.assert_called_once_with(expected_prompt)

    def test_extract_default_metadata_handles_topic_artists_and_sticky_fields(self) -> None:
        cases = (
            (
                "artists_and_album",
                {"track": "Track", "title": "Video", "artists": ["A", "B"], "album": "LP"},
                ("", ""),
                metadata.TrackMetadata("Track", "A, B", "LP"),
            ),
            (
                "uploader_topic_stripped_and_playlist_album",
                {"title": "Song", "uploader": "Band - Topic", "playlist_title": "Mix"},
                ("", ""),
                metadata.TrackMetadata("Song", "Band", "Mix"),
            ),
            (
                "sticky_overrides_detected",
                {"title": "Song", "artist": "Detected", "album": "Detected Album"},
                ("Sticky Artist", "Sticky Album"),
                metadata.TrackMetadata("Song", "Sticky Artist", "Sticky Album"),
            ),
            (
                "strips_embedded_nul_bytes",
                {"track": "Tr\x00ack", "artists": ["A\x001", "\x00", "B\x002"], "album": "L\x00P"},
                ("", ""),
                metadata.TrackMetadata("Track", "A1, B2", "LP"),
            ),
            (
                "nul_only_fields_use_fallbacks",
                {
                    "track": "\x00",
                    "title": "Song\x00Title",
                    "artist": "\x00",
                    "uploader": "Band - Topic\x00",
                    "album": "\x00",
                    "playlist_title": "M\x00ix",
                },
                ("\x00", "\x00"),
                metadata.TrackMetadata("SongTitle", "Band", "Mix"),
            ),
            (
                "whitespace_and_control_only_fields_use_fallbacks",
                {
                    "track": "   \t\n",
                    "title": "  Real\r\nTitle  ",
                    "artists": ["  ", "\t", "\x1b[0m"],
                    "artist": " \n ",
                    "uploader": "  Band - Topic\r\n",
                    "album": "\u00a0\t",
                    "playlist_title": "  Mix\tTape ",
                },
                ("  \t ", "\x1b[31m \x1b[0m"),
                metadata.TrackMetadata("Real Title", "Band", "Mix Tape"),
            ),
            (
                "missing_metadata_defaults_to_empty",
                {},
                ("", ""),
                metadata.TrackMetadata("", "", ""),
            ),
            (
                "all_blank_titles_default_to_empty_and_bare_topic_uploader_clears",
                {
                    "track": "   ",
                    "title": "\x1b[31m\t\x1b[0m",
                    "uploader": " - Topic\n",
                },
                ("", ""),
                metadata.TrackMetadata("", "", ""),
            ),
            (
                "cleans_ansi_controls_and_skips_blank_artist_entries",
                {
                    "track": "\x1b[31mMy\nTrack\x1b[0m\x7f",
                    "artists": ["  A\n1 ", "   ", "\x1b[31m\x1b[0m", "B\t2"],
                    "album": "LP\r\n1",
                },
                ("", ""),
                metadata.TrackMetadata("My Track", "A 1, B 2", "LP 1"),
            ),
        )
        for name, info, sticky, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(
                    metadata.extract_default_metadata(info, sticky[0], sticky[1]),
                    expected,
                )


if __name__ == "__main__":
    unittest.main()
