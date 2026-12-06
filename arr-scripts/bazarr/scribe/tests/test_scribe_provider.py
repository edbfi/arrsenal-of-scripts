import hashlib
import io
import json
import os
import stat
import tempfile
import unittest
from collections.abc import Callable
from functools import cached_property
from pathlib import Path
from typing import ClassVar, cast, override
from unittest.mock import patch

import httpx

import scribe_provider as provider
from profiles import DEFAULT_LEGACY_PROFILE, Profile


def word(text: str, start: float, end: float) -> dict[str, str | float]:
    return {"type": "word", "text": text, "start": start, "end": end}


def audio_event(text: str, start: float, end: float) -> dict[str, str | float]:
    return {"type": "audio_event", "text": text, "start": start, "end": end}


class RenderTests(unittest.TestCase):
    def test_turkish_spacing_and_punctuation(self) -> None:
        transcript = {
            "words": [
                word("İyi", 0.1, 0.3),
                {"type": "spacing", "text": " "},
                word("akşamlar", 0.3, 0.6),
                word("!", 0.6, 0.6),
                {"type": "audio_event", "text": "(music)", "start": 0.6, "end": 0.7},
                word("Hoş", 2.0, 2.3),
                word("geldiniz.", 2.3, 2.7),
            ]
        }
        self.assertEqual(
            provider.render_srt(transcript, 5),
            "1\n00:00:00,100 --> 00:00:00,600\nİyi akşamlar!\n\n"
            + "2\n00:00:02,000 --> 00:00:02,700\nHoş geldiniz.\n\n",
        )

    def test_short_overlaps_and_tiny_reversals_preserve_words(self) -> None:
        transcript = {
            "words": [
                word("Bir", 0.2, 0.4),
                word("iki", 0.19, 0.18),
                word("üç", 0.3, 0.5),
            ]
        }
        self.assertIn("Bir iki üç", provider.render_srt(transcript, 1))

    def test_fits_cue_within_media_duration(self) -> None:
        transcript = {"words": [word("Son.", 0.9, 1.15)]}
        self.assertIn("00:00:00,900 --> 00:00:01,000", provider.render_srt(transcript, 1))

    def test_boundary_word_attaches_nearby_but_does_not_span_silence(self) -> None:
        for start in (9.9996, 10.05):
            final = word("son.", start, start)
            close = {"words": [word("En", 9.5, 9.8), final]}
            self.assertIn("En son.", provider.render_srt(close, 10))
            distant = {"words": [word("Başlangıç.", 0.3, 0.6), final]}
            with self.assertRaisesRegex(provider.ScribeError, "need review"):
                _ = provider.render_srt(distant, 10)

    def test_impossible_cluster_requires_review(self) -> None:
        words = [word("Başlangıç.", 0.3, 0.6)]
        words.extend(word(f"sözcük{index}", 45, 45) for index in range(182))
        words.append(word("Bitiş.", 46, 46.5))
        with self.assertRaisesRegex(provider.ScribeError, "timing cluster needs review"):
            _ = provider.render_srt({"words": words}, 60)

    def test_nearby_repeated_words_are_preserved(self) -> None:
        transcript = {
            "words": [word("Hayır", 10 + index * 0.12, 10.1 + index * 0.12) for index in range(30)]
        }
        self.assertEqual(provider.render_srt(transcript, 20).count("Hayır"), 30)

    def test_explicit_language_matches_profile(self) -> None:
        profile = Profile("ar", "ara")
        words = [word("مرحبا", 0.1, 0.4), word("بكم", 0.4, 0.8), word("؟", 0.8, 0.8)]
        for field in ("language", "language_code"):
            for matched in ("ar", "ara"):
                with self.subTest(field=field, matched=matched):
                    self.assertIn(
                        "مرحبا بكم؟",
                        provider.render_srt({"words": words, field: matched}, 1, profile),
                    )
            for mismatched in ("en", None, ["ara"]):
                with self.subTest(field=field, mismatched=mismatched):
                    with self.assertRaisesRegex(
                        provider.ScribeError, "unexpected transcript language"
                    ):
                        _ = provider.render_srt({"words": words, field: mismatched}, 1, profile)

    def test_unspaced_scripts_preserve_words_and_punctuation(self) -> None:
        for profile, first, second, punctuation in (
            (Profile("ja", "jpn"), "おはよう", "ございます", "。"),
            (Profile("zh", "zho"), "今天", "晴天", "。"),
            (Profile("th", "tha"), "สวัสดี", "ครับ", "!"),
            (Profile("km", "khm"), "សួស្តី", "លោក", "។"),
        ):
            with self.subTest(language=profile.language):
                transcript = {
                    "words": [
                        word(first, 0, 0.3),
                        word(second, 0.3, 0.7),
                        word(punctuation, 0.7, 0.7),
                    ]
                }
                self.assertIn(
                    first + second + punctuation, provider.render_srt(transcript, 1, profile)
                )

    def test_unspaced_lines_wrap_at_word_boundaries(self) -> None:
        profile = Profile("ja", "jpn")
        text = "おはようございます"
        words = [word(text, index / 4, (index + 1) / 4) for index in range(10)]
        words.append(word("。", 2.5, 2.5))
        subtitle = provider.render_srt({"words": words}, 3, profile)
        provider.validate_srt(subtitle, 3)
        lines = [line for line in subtitle.splitlines() if line.startswith(text)]
        self.assertEqual("".join(lines), text * 10 + "。")
        self.assertTrue(all(len(line) <= 42 for line in lines))
        self.assertGreater(len(lines), 1)

    def test_khmer_sentence_terminator_stays_with_preceding_word(self) -> None:
        transcript = {"words": [word("សួស្តី", 0.1, 0.4), word("។", 1.4, 1.4)]}
        srt = provider.render_srt(transcript, 2, Profile("km", "khm"))
        self.assertIn("សួស្តី។", srt)
        self.assertEqual(srt.count("-->"), 1)

    def test_caption_events_are_optional_and_can_stand_alone(self) -> None:
        words = [word("Bonjour", 0, 0.7), audio_event("(rires)", 0.3, 0.6)]
        transcript = {"language_code": "fra", "words": words}
        self.assertNotIn("(rires)", provider.render_srt(transcript, 1, Profile("fr", "fra")))
        captions = Profile("fr", "fra", captions=True)
        self.assertEqual(
            provider.render_srt(transcript, 1, captions),
            "1\n00:00:00,000 --> 00:00:00,300\nBonjour\n\n"
            + "2\n00:00:00,300 --> 00:00:00,600\nBonjour\n(rires)\n\n"
            + "3\n00:00:00,600 --> 00:00:00,700\nBonjour\n\n",
        )
        self.assertIn("(rires)", provider.render_srt({"words": words[1:]}, 1, captions))

    def test_separated_sound_uses_its_own_start_and_end(self) -> None:
        transcript = {"words": [word("Hello", 0.1, 0.2), audio_event("(footsteps)", 0.8, 0.9)]}
        srt = provider.render_srt(transcript, 2, Profile("en", "eng", captions=True))
        self.assertEqual(
            srt,
            "1\n00:00:00,100 --> 00:00:00,600\nHello\n\n"
            + "2\n00:00:00,800 --> 00:00:00,900\n(footsteps)\n\n",
        )
        provider.validate_srt(srt, 2)

    def test_sound_listed_after_dialogue_keeps_earlier_timing(self) -> None:
        knock = audio_event("(knock)", 0.15, 0.19)
        speech = word("Hello", 0.2, 0.5)
        for tokens in ([speech, knock], [knock, speech]):
            srt = provider.render_srt({"words": tokens}, 1, Profile("en", "eng", captions=True))
            self.assertEqual(
                srt,
                "1\n00:00:00,150 --> 00:00:00,190\n(knock)\n\n"
                + "2\n00:00:00,200 --> 00:00:00,700\nHello\n\n",
            )
            provider.validate_srt(srt, 1)

    def test_caption_at_audio_end_is_dropped_without_rejecting_dialogue(self) -> None:
        transcript = {
            "words": [
                word("Hello", 0.0, 1.0),
                audio_event("(applause)", 10.0, 10.5),
                audio_event("(applause)", 11.0, 12.0),
            ]
        }
        srt = provider.render_srt(transcript, 10, Profile("en", "eng", captions=True))
        self.assertIn("Hello", srt)
        self.assertNotIn("applause", srt)
        provider.validate_srt(srt, 10)

    def test_event_ending_at_clip_start_is_not_displayed(self) -> None:
        transcript = {
            "words": [
                audio_event("(before)", -0.5, 0.0),
                audio_event("(crossing)", -0.2, 0.1),
                audio_event("(at onset)", 0.0, 0.0),
                word("Hello", 0.5, 0.8),
            ]
        }
        srt = provider.render_srt(transcript, 1, Profile("en", "eng", captions=True))
        self.assertNotIn("(before)", srt)
        self.assertIn("00:00:00,000 --> 00:00:00,100\n(crossing)\n(at onset)", srt)
        self.assertIn("00:00:00,100 --> 00:00:00,500\n(at onset)", srt)
        provider.validate_srt(srt, 1)

    def test_zero_length_caption_has_a_readable_duration(self) -> None:
        transcript = {
            "words": [
                word("Hello", 0.0, 2.0),
                audio_event("(cough)", 1.5, 1.5),
            ]
        }
        srt = provider.render_srt(transcript, 3, Profile("en", "eng", captions=True))
        self.assertIn("00:00:01,500 --> 00:00:02,000\nHello\n(cough)\n", srt)
        provider.validate_srt(srt, 3)

    def test_invalid_transcripts_fail_with_safe_reasons(self) -> None:
        invalid: tuple[object, ...] = (
            {},
            {"words": []},
            {"words": [word("gizli", float("nan"), 1)]},
            {"words": [word("gizli", 0, 100)]},
            {"words": [word("gizli", 2, 2.5), word("gizli", 1, 1.5)]},
            {"words": [word("gizli\ud800", 0, 1)]},
        )
        for transcript in invalid:
            with self.subTest(transcript=transcript):
                with self.assertRaises(provider.ScribeError) as failure:
                    _ = provider.render_srt(transcript, 10)
                self.assertNotIn("gizli", str(failure.exception))


class ValidateSrtTests(unittest.TestCase):
    cue: ClassVar[str] = "1\n00:00:00,000 --> 00:00:01,000\nİyi akşamlar."

    def test_accepts_utf8_and_adjacent_cues(self) -> None:
        second = "2\n00:00:01,000 --> 00:00:02,000\nHoş geldiniz."
        srt = (self.cue + "\n\n" + second + "\n").replace("\n", "\r\n")
        provider.validate_srt(srt.encode("utf-8-sig"), 2)

    def test_invalid_srt(self) -> None:
        for srt in (
            b"\xff",
            self.cue + "\n\n1\n00:00:01,000 --> 00:00:02,000\nTekrar.",
            self.cue + "\n\n2\n00:00:00,999 --> 00:00:02,000\nÖrtüşme.",
            self.cue + "\n\n2\n00:00:01,000 --> 00:00:02,001\nTaşma.",
            self.cue.replace("00:00:01,000", "00:00:00,000"),
            self.cue.replace("İyi akşamlar.", ""),
        ):
            with self.subTest(srt=srt), self.assertRaises(provider.ScribeError):
                provider.validate_srt(srt, 2)

    def test_explicit_transcript_language_must_be_turkish(self) -> None:
        words = [word("Merhaba.", 0, 0.8)]
        for code in ("tur", "tr"):
            self.assertIn(
                "Merhaba.", provider.render_srt({"words": words, "language_code": code}, 1)
            )
        with self.assertRaisesRegex(provider.ScribeError, "unexpected transcript language"):
            _ = provider.render_srt({"words": words, "language_code": "en"}, 1)


class UploadTests(unittest.TestCase):
    @override
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.audio: io.BytesIO = io.BytesIO(b"\x00\x01" * 16000)
        self.requests: int = 0

    @cached_property
    def directory(self) -> Path:
        return Path(self.enterContext(tempfile.TemporaryDirectory()))

    @property
    def review_dir(self) -> Path:
        return self.directory / "review"

    @property
    def key_path(self) -> Path:
        return self.directory / "key"

    @override
    def setUp(self) -> None:
        if not hasattr(os, "posix_fallocate"):
            # The mocked transport still writes to real disk. Use ftruncate as a
            # fixture on platforms that lack the Linux reservation syscall.
            _ = self.enterContext(
                patch.object(os, "posix_fallocate", create=True, new=self.reserve)
            )
        _ = self.key_path.write_text("fake-api-key\n", encoding="utf-8")
        _ = self.enterContext(patch.object(provider, "KEY_PATH", self.key_path))
        _ = self.enterContext(patch.object(provider, "REVIEW_DIR", self.review_dir))

    @staticmethod
    def reserve(descriptor: int, offset: int, length: int) -> None:
        os.ftruncate(descriptor, offset + length)

    def request(
        self,
        handler: Callable[[httpx.Request], httpx.Response],
        profile: Profile = DEFAULT_LEGACY_PROFILE,
    ) -> str:
        def counted(request: httpx.Request) -> httpx.Response:
            self.requests += 1
            return handler(request)

        client = httpx.Client(transport=httpx.MockTransport(counted), trust_env=False)
        try:
            with patch.object(httpx, "Client", return_value=client):
                return provider.transcribe(self.audio, 1, profile)
        finally:
            client.close()

    def test_posts_pcm_and_explicit_scribe_configuration(self) -> None:
        _ = self.audio.seek(500)

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), provider.API_URL)
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.headers["xi-api-key"], "fake-api-key")
            self.assertIn("multipart/form-data", request.headers["content-type"])
            body = request.read()
            for field, value in {
                "tag_audio_events": "false",
                "diarize": "false",
                "model_id": "scribe_v3",
                "language_code": "tur",
                "timestamps_granularity": "word",
                "file_format": "pcm_s16le_16",
            }.items():
                self.assertIn(f'name="{field}"\r\n\r\n{value}'.encode(), body)
            self.assertIn(self.audio.getvalue(), body)
            return httpx.Response(200, json={"words": [word("Merhaba.", 0, 0.8)]})

        self.assertIn("Merhaba.", self.request(handler))
        self.assertEqual(self.requests, 1)

    def test_profiles_submit_explicit_settings_and_store_distinct_evidence(self) -> None:
        for profile, text in (
            (DEFAULT_LEGACY_PROFILE, "Merhaba."),
            (Profile("fr", "fra"), "Bonjour."),
            (Profile("fr", "fra", captions=True), "Salut."),
        ):
            with self.subTest(profile=profile):
                transcript = {
                    "language_code": profile.language,
                    "words": [word(text, 0, 0.5), audio_event("(rires)", 0.5, 0.9)],
                }

                def handler(request: httpx.Request) -> httpx.Response:
                    body = request.read()
                    self.assertIn(
                        f'name="language_code"\r\n\r\n{profile.provider_code}'.encode(), body
                    )
                    captions = str(profile.captions).lower()
                    self.assertIn(f'name="tag_audio_events"\r\n\r\n{captions}'.encode(), body)
                    return httpx.Response(200, json=transcript)

                subtitle = self.request(handler, profile)
                self.assertIn(text, subtitle)
                self.assertEqual("(rires)" in subtitle, profile.captions)
                digest = hashlib.sha256(self.audio.getvalue()).hexdigest()
                saved = profile.evidence_dir(self.review_dir) / f"{digest}.json"
                self.assertEqual(cast("object", json.loads(saved.read_bytes())), transcript)
                with self.assertRaisesRegex(provider.ScribeError, "pending operator review"):
                    _ = self.request(lambda request: self.fail("Duplicate charge"), profile)
        self.assertEqual(self.requests, 3)

    def test_success_is_recoverable_before_caller_commits(self) -> None:
        transcript = {"language_code": "tur", "words": [word("Merhaba.", 0, 0.8)]}
        _ = self.request(lambda request: httpx.Response(200, json=transcript))
        digest = hashlib.sha256(self.audio.getvalue()).hexdigest()
        saved = self.review_dir / f"{digest}.json"
        self.assertEqual(cast("object", json.loads(saved.read_bytes())), transcript)
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)

    def test_missing_local_key_never_submits(self) -> None:
        self.key_path.unlink()
        with self.assertRaises(provider.NotSubmitted):
            _ = self.request(lambda request: self.fail("unexpected paid request"))
        self.assertEqual(self.requests, 0)

    def test_review_staging_failure_happens_before_upload(self) -> None:
        with patch.object(os, "open", side_effect=PermissionError("read-only")):
            with self.assertRaises(provider.NotSubmitted):
                _ = self.request(lambda request: self.fail("unexpected paid request"))
        self.assertEqual(self.requests, 0)

    def test_insufficient_reserved_space_never_submits(self) -> None:
        with patch.object(os, "posix_fallocate", side_effect=OSError("no space")):
            with self.assertRaises(provider.NotSubmitted):
                _ = self.request(lambda request: self.fail("unexpected paid request"))
        self.assertEqual(self.requests, 0)
        self.assertEqual(list(self.review_dir.iterdir()), [])

    def test_publish_failure_preserves_pending_paid_response(self) -> None:
        with patch.object(os, "replace", side_effect=OSError("rename failed")):
            with self.assertRaisesRegex(OSError, "rename failed"):
                _ = self.request(
                    lambda request: httpx.Response(200, json={"words": [word("Merhaba.", 0, 0.8)]})
                )
        digest = hashlib.sha256(self.audio.getvalue()).hexdigest()
        pending = self.review_dir / f".{digest}.json.pending"
        self.assertEqual(
            cast("object", json.loads(pending.read_bytes())), {"words": [word("Merhaba.", 0, 0.8)]}
        )
        self.assertEqual(stat.S_IMODE(pending.stat().st_mode), 0o600)
        with self.assertRaisesRegex(provider.ScribeError, "pending operator review"):
            _ = self.request(lambda request: self.fail("Duplicate charge"))

    def test_transport_failure_classification(self) -> None:
        for kind, was_unsent in (
            (httpx.ConnectError, True),
            (httpx.ConnectTimeout, True),
            (httpx.PoolTimeout, True),
            (httpx.UnsupportedProtocol, True),
            (httpx.WriteTimeout, False),
            (httpx.ReadTimeout, False),
            (httpx.RemoteProtocolError, False),
        ):

            def fail(request: httpx.Request) -> httpx.Response:
                raise kind("mock transport failure", request=request)

            with self.subTest(kind=kind):
                with self.assertRaises(provider.ScribeError) as failure:
                    _ = self.request(fail)
                self.assertEqual(isinstance(failure.exception, provider.NotSubmitted), was_unsent)

    def test_http_failure_preserves_no_response_body_and_does_not_retry(self) -> None:
        with self.assertRaisesRegex(provider.ScribeError, "^ElevenLabs returned HTTP 429$"):
            _ = self.request(lambda request: httpx.Response(429, text="private response"))
        self.assertEqual(self.requests, 1)

    def test_response_cap(self) -> None:
        with patch.object(provider, "RESPONSE_LIMIT", 4):
            with self.assertRaisesRegex(provider.ScribeError, "response limit"):
                _ = self.request(lambda request: httpx.Response(200, content=b"12345"))
        self.assertEqual(self.requests, 1)

    def test_invalid_json_is_reported_safely(self) -> None:
        with self.assertRaisesRegex(provider.ScribeError, "invalid transcript JSON"):
            _ = self.request(lambda request: httpx.Response(200, content=b"private response"))
        digest = hashlib.sha256(self.audio.getvalue()).hexdigest()
        saved = self.review_dir / f"{digest}.json"
        self.assertEqual(saved.read_bytes(), b"private response")
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        with self.assertRaisesRegex(provider.ScribeError, "pending operator review"):
            _ = self.request(lambda request: self.fail("Duplicate charge"))
        self.assertEqual(self.requests, 1)

    def test_paid_quality_failure_is_preserved_and_prevents_rebilling(self) -> None:
        transcript = {
            "language_code": "tur",
            "words": [word(f"sözcük{index}", 0, 0) for index in range(182)],
        }
        with self.assertRaisesRegex(provider.ScribeError, "timing cluster needs review"):
            _ = self.request(lambda request: httpx.Response(200, json=transcript))
        digest = hashlib.sha256(self.audio.getvalue()).hexdigest()
        review_file = self.review_dir / f"{digest}.json"
        self.assertEqual(cast("object", json.loads(review_file.read_bytes())), transcript)
        self.assertEqual(stat.S_IMODE(review_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.review_dir.stat().st_mode), 0o700)
        self.assertEqual(list(self.review_dir.iterdir()), [review_file])
        with self.assertRaisesRegex(provider.ScribeError, "pending operator review"):
            _ = self.request(lambda request: self.fail("Duplicate charge"))
        self.assertEqual(self.requests, 1)
