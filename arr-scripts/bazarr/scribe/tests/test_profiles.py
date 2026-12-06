import os
import unittest
from unittest.mock import patch

from profiles import (
    configured_languages,
    default_captions,
    format_subtitle,
    profile_for,
)


class ProfileConfigurationTests(unittest.TestCase):
    def test_operator_can_choose_languages_outside_the_defaults(self) -> None:
        with patch.dict(
            os.environ, {"SCRIBE_LANGUAGES": "fr:fra, ja:jpn", "SCRIBE_CAPTIONS": "true"}
        ):
            self.assertEqual(configured_languages(), ("fr", "ja"))
            profile = profile_for("JA", default_captions())
            self.assertEqual((profile.provider_code, profile.captions), ("jpn", True))
            self.assertTrue(profile.accepts_language("jpn"))
            with self.assertRaises(ValueError):
                _ = profile_for("tr")

    def test_invalid_configuration_is_rejected(self) -> None:
        for value in ("", "ja", "en:eng, EN:eng", "en:../../", "ja:jpn,"):
            with (
                self.subTest(value=value),
                patch.dict(os.environ, {"SCRIBE_LANGUAGES": value}),
                self.assertRaises(ValueError),
            ):
                _ = configured_languages()
        with patch.dict(os.environ, {"SCRIBE_CAPTIONS": "flase"}), self.assertRaises(ValueError):
            _ = default_captions()

    def test_webvtt_changes_timing_delimiters_and_preserves_literal_dialogue(self) -> None:
        srt = "1\r\n00:00:00,000 --> 00:00:01,100\r\nA, B & <C>\r\n"
        self.assertEqual(format_subtitle(srt, "srt"), srt)
        self.assertEqual(
            format_subtitle(srt, "vtt"),
            "WEBVTT\n\n1\n00:00:00.000 --> 00:00:01.100\nA, B &amp; &lt;C&gt;\n\n",
        )
        spaced = " 1 \n 00:00:00,000 --> 00:00:01,100 \nA\n"
        self.assertEqual(
            format_subtitle(spaced, "vtt"),
            "WEBVTT\n\n1\n00:00:00.000 --> 00:00:01.100\nA\n\n",
        )
        with self.assertRaises(ValueError):
            _ = format_subtitle(srt, "unknown")
