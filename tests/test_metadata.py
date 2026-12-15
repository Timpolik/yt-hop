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
            ("preserves_internal_newline", "Line1\nLine2", "Line1\nLine2"),
            ("replaces_invalid_chars_before_trimming", " . / . ", "_"),
            ("invalid_char_inside_dots", "..|..", "_"),
            ("strips_embedded_nul_bytes", "Song\x00Name", "SongName"),
            ("nul_bytes_only_fallback", " . \x00 . ", "Fallback"),
        )
        for label, raw, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(metadata.sanitize_path_component(raw, "Fallback"), expected)

    def test_prompt_field_keeps_default_clears_on_dash_and_accepts_input(self) -> None:
        cases = (
            ("Default", "", "Title [Default]: ", "Default"),
            ("Default", "-", "Title [Default]: ", ""),
            ("Default", "Custom", "Title [Default]: ", "Custom"),
            ("Song\x00Name", "", "Title [SongName]: ", "SongName"),
            ("\x00", "", "Title: ", ""),
            ("Default", "Cust\x00om", "Title [Default]: ", "Custom"),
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
        )
        for name, info, sticky, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(
                    metadata.extract_default_metadata(info, sticky[0], sticky[1]),
                    expected,
                )


if __name__ == "__main__":
    unittest.main()
