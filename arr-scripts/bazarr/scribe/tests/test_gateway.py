import asyncio
import hashlib
import io
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import AsyncIterator, Callable
from contextlib import closing, redirect_stderr
from pathlib import Path
from typing import BinaryIO, cast, final, override
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient, Client, Response
from starlette.testclient import TestClient

import app
from profiles import Profile
from scribe_provider import NotSubmitted, ScribeError

VIDEO = "/tv/Türkçe/episode.mkv"
PCM = bytes(16_000) + b"\x05\x00" * 24_000
SRT = "1\n00:00:00,500 --> 00:00:01,500\nMerhaba\n"
ENGLISH_SRT = "1\n00:00:00,500 --> 00:00:01,500\nHello\n"
TURKISH = Profile("tr", "tur")
ENGLISH = Profile("en", "eng")


@final
class Provider:
    def __init__(self, respond: Callable[[BinaryIO, float, Profile], str]) -> None:
        self.respond = respond
        self.calls: list[Profile] = []

    def __call__(self, audio: BinaryIO, duration: float, profile: Profile) -> str:
        self.calls.append(profile)
        return self.respond(audio, duration, profile)


@final
class GatewayTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.provider = Provider(self.transcribe)
        self.client: Client = TestClient(app.app)
        self.state_dir = Path()
        self.review_dir = Path()

    @override
    def setUp(self) -> None:
        self.addCleanup(self.client.close)
        state = self.enterContext(tempfile.TemporaryDirectory())
        env = os.environ | {
            "SCRIBE_LANGUAGES": "tr:tur,en:eng,da:dan,ur:urd",
            "SCRIBE_CAPTIONS": "false",
        }
        _ = self.enterContext(patch.object(os, "environ", env))
        self.state_dir = Path(state)
        self.review_dir = self.state_dir / "review"
        _ = self.enterContext(patch.object(app, "STATE_DIR", self.state_dir))
        key_path = self.state_dir / "key"
        _ = key_path.write_text("test-key", encoding="utf-8")
        _ = self.enterContext(patch.object(app, "KEY_PATH", key_path))
        _ = self.enterContext(patch.object(app, "REVIEW_DIR", self.review_dir))
        _ = self.enterContext(patch.object(app, "transcribe", self.provider))

    def asr(self, pcm: bytes = PCM, /, **overrides: str) -> Response:
        params = dict(
            video_file=VIDEO, task="transcribe", language="tr", encode="false", output="srt"
        )
        params.update(overrides)
        return self.client.post("/asr", params=params, files={"audio_file": pcm})

    def transcribe(self, audio: BinaryIO, duration: float, profile: Profile) -> str:
        self.assertEqual(audio.read(), PCM)
        self.assertEqual(duration, 2.0)
        return ENGLISH_SRT if profile.language == ENGLISH.language else SRT

    def reject_submission(self, error: Exception) -> None:
        def reject(_audio: BinaryIO, _duration: float, _profile: Profile) -> str:
            raise error

        self.provider.respond = reject

    def test_exact_path_duration_and_cache(self) -> None:
        app.arm(VIDEO, 1.99)
        self.assertEqual(self.asr().status_code, 403)
        app.arm(VIDEO, 2)
        self.assertEqual(self.asr(video_file=VIDEO + "x").status_code, 403)
        response = self.asr()
        self.assertEqual((response.status_code, response.text), (200, SRT))
        # A cache hit for identical PCM does not consume any permit.
        self.assertEqual(self.asr(video_file=VIDEO + "x").text, SRT)
        self.assertEqual(self.asr(bytes(3200)).status_code, 403)
        self.assertEqual(len(self.provider.calls), 1)
        with self.assertRaises(ValueError):
            app.arm(VIDEO, 3)

    def test_failure_is_empty_and_never_resubmitted(self) -> None:
        app.arm(VIDEO, 2)
        self.reject_submission(ScribeError("sensitive message"))
        response = self.asr()
        self.assertEqual((response.status_code, response.content), (502, b""))
        self.assertEqual(self.asr().status_code, 409)
        self.assertEqual(self.provider.calls, [TURKISH])

    def test_failure_logs_only_verified_evidence_as_recoverable(self) -> None:
        self.review_dir.mkdir()
        self.reject_submission(ScribeError("provider detail"))
        fingerprint = hashlib.sha256(PCM).hexdigest()
        for profile, mode, reason in [
            (TURKISH, 0o200, "no verified complete response"),
            (ENGLISH, 0o600, "saved provider response available for review"),
        ]:
            target = profile.evidence_dir(self.review_dir)
            target.mkdir(parents=True, exist_ok=True)
            pending = target / f".{fingerprint}.json.pending"
            pending.touch(mode=mode)
            app.arm(VIDEO, 2, profile)
            with self.assertLogs("app", level="WARNING") as logs:
                self.assertEqual(self.asr(language=profile.language).status_code, 502)
            self.assertIn(reason, logs.output[0])
            self.assertNotIn("provider detail", logs.output[0])

    def test_unsupported_requests_are_empty(self) -> None:
        for key, value in (
            ("task", "translate"),
            ("language", "fr"),
            ("encode", "true"),
            ("video_file", ""),
        ):
            response = self.asr(**{key: value})
            self.assertEqual((response.status_code, response.content), (400, b""))
        response = self.client.post("/detect-language")
        self.assertEqual((response.status_code, response.content), (422, b""))
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        status = cast(object, self.client.get("/status").json())
        self.assertIsInstance(status, dict)
        self.assertIn("version", cast(dict[object, object], status))
        self.assertEqual(self.provider.calls, [])

    def test_duplicate_parameters_and_incomplete_form_leave_permit_available(self) -> None:
        params = dict(
            video_file=VIDEO, task="transcribe", language="tr", encode="false", output="srt"
        )
        app.arm(VIDEO, 2)
        for key in params:
            with self.subTest(key=key):
                response = self.client.post(
                    "/asr", params=[*params.items(), (key, params[key])], files={"audio_file": PCM}
                )
                self.assertEqual((response.status_code, response.content), (400, b""))
        request = self.client.build_request(
            "POST", "/asr", params=params, files={"audio_file": PCM}
        )
        body = request.read()
        end = body.rindex(b"--\r\n")
        response = self.client.post(
            "/asr",
            params=params,
            headers={"content-type": request.headers["content-type"]},
            content=body[:end] + b"\r\n",
        )
        self.assertEqual((response.status_code, response.content), (400, b""))
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.asr().text, SRT)
        self.assertEqual(self.provider.calls, [TURKISH])

    def test_short_audio_preserves_permit(self) -> None:
        app.arm(VIDEO, 2)
        response = self.asr(bytes(3198))
        self.assertEqual((response.status_code, response.content), (400, b""))
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.asr().text, SRT)

    def test_cli_selects_profile_and_requires_confirmation_for_release(self) -> None:
        with (
            patch.dict(os.environ, clear=True),
            patch.object(sys, "argv", ["scribe", "--arm", VIDEO, "2"]),
        ):
            app.main()
            self.assertEqual(self.asr().status_code, 200)
            with self.assertRaisesRegex(ValueError, "already used"):
                app.arm(VIDEO, 2, TURKISH)
        with (
            patch.object(sys, "argv", ["scribe", "--arm", VIDEO, "2"]),
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            app.main()
        with patch.dict(os.environ, {"SCRIBE_LANGUAGES": "fr:fra", "SCRIBE_CAPTIONS": "true"}):
            with patch.object(sys, "argv", ["scribe", "--no-captions", "--arm", VIDEO, "2"]):
                app.main()
            profile = Profile("fr", "fra")
            with closing(app.connect()) as conn:
                self.assertEqual(
                    app.claim(conn, hashlib.sha256(PCM).hexdigest(), VIDEO, 2, profile), (202, None)
                )
            with (
                patch.object(sys, "argv", ["scribe", "--no-captions", "--release", VIDEO]),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                app.main()
            with patch.object(
                sys, "argv", ["scribe", "--no-captions", "--release", VIDEO, "--confirm-no-charge"]
            ):
                app.main()
            with closing(app.connect()) as conn:
                self.assertEqual(
                    app.claim(conn, hashlib.sha256(PCM).hexdigest(), VIDEO, 2, profile), (403, None)
                )

    def test_release_requires_idle_failed_job_without_evidence_then_fresh_permit(self) -> None:
        app.arm(VIDEO, 2)
        self.reject_submission(ScribeError("rejected"))
        self.assertEqual(self.asr().status_code, 502)
        with app.exclusive_job(), self.assertRaisesRegex(ValueError, "active"):
            app.release(VIDEO)
        self.review_dir.mkdir()
        evidence = self.review_dir / f".{hashlib.sha256(PCM).hexdigest()}.json.pending"
        evidence.touch(mode=0o600)
        with self.assertRaisesRegex(ValueError, "response exists"):
            app.release(VIDEO)
        evidence.unlink()
        self.assertEqual(self.asr().status_code, 409)
        app.release(VIDEO)
        self.assertEqual(self.asr().status_code, 403)
        self.assertEqual(self.provider.calls, [TURKISH])
        app.arm(VIDEO, 2)
        self.provider.respond = self.transcribe
        self.assertEqual(self.asr().text, SRT)
        with self.assertRaisesRegex(ValueError, "failed or claimed job"):
            app.release(VIDEO)

    def test_size_cap_and_partial_sample(self) -> None:
        with patch.object(app, "MAX_PCM_BYTES", 8):
            self.assertEqual(self.asr(bytes(10)).status_code, 413)
            self.assertEqual(self.asr(bytes(3)).status_code, 400)
            self.assertEqual(self.asr(bytes(32_000)).status_code, 413)
        self.assertEqual(self.provider.calls, [])

    def test_streamed_size_cap_without_content_length(self) -> None:
        params = dict(
            video_file=VIDEO, task="transcribe", language="tr", encode="false", output="srt"
        )
        request = self.client.build_request(
            "POST", "/asr", params=params, files={"audio_file": bytes(32_000)}
        )
        body = request.read()
        chunked = self.client.build_request(
            "POST",
            "/asr",
            params=params,
            headers={"content-type": request.headers["content-type"]},
            content=iter((body[:500], body[500:])),
        )
        self.assertNotIn("content-length", chunked.headers)
        with patch.object(app, "MAX_PCM_BYTES", 8):
            response = self.client.send(chunked)
        self.assertEqual((response.status_code, response.content), (413, b""))
        self.assertEqual(self.provider.calls, [])

    def test_stalled_upload_closes_partial_file_and_preserves_permit(self) -> None:
        app.arm(VIDEO, 2)
        params = dict(
            video_file=VIDEO, task="transcribe", language="tr", encode="false", output="srt"
        )
        prepared = self.client.build_request(
            "POST", "/asr", params=params, files={"audio_file": PCM}
        )
        partial = prepared.read()[:512]

        async def stalled() -> AsyncIterator[bytes]:
            yield partial
            _ = await asyncio.Event().wait()

        async def upload() -> Response:
            async with AsyncClient(transport=ASGITransport(app=app.app)) as client:
                return await client.post(
                    prepared.url,
                    content=stalled(),
                    headers={
                        "content-type": prepared.headers["content-type"],
                    },
                )

        with tempfile.SpooledTemporaryFile(mode="w+b") as spool:
            with (
                patch("starlette.formparsers.SpooledTemporaryFile", return_value=spool),
                patch.object(app, "UPLOAD_TIMEOUT_SECONDS", 0.05),
            ):
                response = asyncio.run(upload())
            self.assertTrue(spool.closed)
        self.assertEqual((response.status_code, response.content), (408, b""))
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.asr().text, SRT)

    def test_single_job_across_requests(self) -> None:
        started = threading.Event()
        finish = threading.Event()
        responses: list[Response] = []

        def wait_for_finish(audio: BinaryIO, duration: float, profile: Profile) -> str:
            started.set()
            self.assertTrue(finish.wait(5))
            return self.transcribe(audio, duration, profile)

        self.provider.respond = wait_for_finish
        app.arm(VIDEO, 2)
        thread = threading.Thread(target=lambda: responses.append(self.asr()))
        thread.start()
        try:
            self.assertTrue(started.wait(5))
            self.assertEqual(self.asr().status_code, 503)
        finally:
            finish.set()
            thread.join(5)
        self.assertEqual(responses[0].status_code, 200)
        self.assertEqual(self.provider.calls, [TURKISH])

    def test_unarmed_requests_never_reach_provider(self) -> None:
        self.assertEqual(self.asr().status_code, 403)
        self.assertEqual(self.provider.calls, [])

    def test_import_interrupted_job_requires_matching_evidence_and_idle_worker(self) -> None:
        fingerprint = hashlib.sha256(PCM).hexdigest()
        app.arm(VIDEO, 2)
        with closing(app.connect()) as conn:
            self.assertEqual(app.claim(conn, fingerprint, VIDEO, 2), (202, None))
        subtitle = self.state_dir / "verified.srt"
        _ = subtitle.write_text(SRT, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "no saved response"):
            app.import_srt(VIDEO, subtitle)
        self.review_dir.mkdir()
        pending = self.review_dir / f".{fingerprint}.json.pending"
        _ = pending.write_bytes(b"{}")
        pending.chmod(0o200)
        with self.assertRaisesRegex(ValueError, "private regular file"):
            app.import_srt(VIDEO, subtitle)
        pending.chmod(0o600)
        with app.exclusive_job(), self.assertRaisesRegex(ValueError, "active"):
            app.import_srt(VIDEO, subtitle)
        app.import_srt(VIDEO, subtitle)
        self.assertEqual(self.asr().text, SRT)
        with self.assertRaisesRegex(ValueError, "already used"):
            app.arm(VIDEO, 2)
        self.assertEqual(self.provider.calls, [])

    def test_manually_reviewed_import_has_no_provider_call(self) -> None:
        app.arm(VIDEO, 2)
        self.reject_submission(ScribeError("review required"))
        self.assertEqual(self.asr().status_code, 502)
        subtitle = self.state_dir / "verified.srt"
        _ = subtitle.write_text("broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            app.import_srt(VIDEO, subtitle)
        self.assertEqual(self.asr().status_code, 409)
        fingerprint = hashlib.sha256(PCM).hexdigest()
        self.review_dir.mkdir()
        evidence = self.review_dir / f"{fingerprint}.json"
        evidence.symlink_to(subtitle)
        with self.assertRaisesRegex(ValueError, "private regular file"):
            app.import_srt(VIDEO, subtitle)
        evidence.unlink()
        _ = evidence.write_bytes(b"{}")
        evidence.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private regular file"):
            app.import_srt(VIDEO, subtitle)
        evidence.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "did not pass"):
            app.import_srt(VIDEO, subtitle)
        _ = subtitle.write_text(SRT, encoding="utf-8")
        app.import_srt(VIDEO, subtitle)
        self.assertEqual(self.asr().text, SRT)
        self.assertEqual(self.provider.calls, [TURKISH])

    def test_pre_submission_failure_requires_fresh_operator_permit(self) -> None:
        for index, reason in enumerate(("connection was not established", "missing key"), start=1):
            with self.subTest(reason=reason):
                app.arm(VIDEO, 2)
                self.reject_submission(NotSubmitted(reason))
                self.assertEqual(self.asr().status_code, 503)
                self.assertEqual(self.asr().status_code, 403)
                self.assertEqual(self.provider.calls, [TURKISH] * index)
        app.arm(VIDEO, 2)
        self.provider.respond = self.transcribe
        response = self.asr()
        self.assertEqual((response.status_code, response.text), (200, SRT))
        self.assertEqual(self.provider.calls, [TURKISH] * 3)

    def test_two_languages_require_separate_permits_and_cache_entries(self) -> None:
        app.arm(VIDEO, 2)
        self.assertEqual(self.asr(language="en").status_code, 403)
        turkish = self.asr()
        self.assertEqual((turkish.status_code, turkish.text), (200, SRT))
        self.assertEqual(self.asr(language="en").status_code, 403)
        app.arm(VIDEO, 2, ENGLISH)
        english = self.asr(language="en")
        self.assertEqual((english.status_code, english.text), (200, ENGLISH_SRT))
        self.assertEqual(self.asr().text, SRT)
        self.assertEqual(self.asr(language="en").text, ENGLISH_SRT)
        self.assertEqual(self.provider.calls, [TURKISH, ENGLISH])

    def test_review_evidence_is_isolated_by_language(self) -> None:
        fingerprint = hashlib.sha256(PCM).hexdigest()
        app.arm(VIDEO, 2, TURKISH)
        app.arm(VIDEO, 2, ENGLISH)
        with closing(app.connect()) as conn:
            self.assertEqual(app.claim(conn, fingerprint, VIDEO, 2, TURKISH), (202, None))
            self.assertEqual(app.claim(conn, fingerprint, VIDEO, 2, ENGLISH), (202, None))
        subtitle = self.state_dir / "verified.srt"
        _ = subtitle.write_text(SRT, encoding="utf-8")
        self.review_dir.mkdir()
        evidence = self.review_dir / f"{fingerprint}.json"
        _ = evidence.write_bytes(b"{}")
        evidence.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "no saved response"):
            app.import_srt(VIDEO, subtitle, ENGLISH)
        app.import_srt(VIDEO, subtitle, TURKISH)
        self.assertEqual(self.asr().text, SRT)
        self.assertEqual(self.asr(language="en").status_code, 409)
        english_dir = ENGLISH.evidence_dir(self.review_dir)
        english_dir.mkdir()
        english_evidence = english_dir / f"{fingerprint}.json"
        _ = english_evidence.write_bytes(b"{}")
        english_evidence.chmod(0o600)
        _ = subtitle.write_text(ENGLISH_SRT, encoding="utf-8")
        app.import_srt(VIDEO, subtitle, ENGLISH)
        self.assertEqual(self.asr(language="en").text, ENGLISH_SRT)
        self.assertEqual(self.provider.calls, [])

    def test_caption_config_and_vtt_reuse(self) -> None:
        english_captions = Profile("en", "eng", captions=True)
        app.arm(VIDEO, 2, english_captions)
        with patch.dict(os.environ, {"SCRIBE_CAPTIONS": "true"}):
            response = self.asr(language="en")
        self.assertEqual((response.status_code, response.text), (200, ENGLISH_SRT))
        vtt = self.asr(language="en", captions="true", output="vtt")
        self.assertEqual(vtt.status_code, 200)
        self.assertEqual(vtt.headers["content-type"].split(";")[0], "text/vtt")
        self.assertTrue(vtt.text.startswith("WEBVTT\n"))
        self.assertIn("00:00:00.500 --> 00:00:01.500\nHello", vtt.text)
        self.assertEqual(self.provider.calls, [english_captions])

    def test_release_archives_only_incomplete_private_pending_claim(self) -> None:
        fingerprint = hashlib.sha256(PCM).hexdigest()
        app.arm(VIDEO, 2)
        with closing(app.connect()) as conn:
            self.assertEqual(app.claim(conn, fingerprint, VIDEO, 2), (202, None))
        with app.exclusive_job(), self.assertRaisesRegex(ValueError, "active"):
            app.release(VIDEO)
        self.review_dir.mkdir()
        evidence = self.review_dir / f".{fingerprint}.json.pending"
        evidence.touch()
        with self.assertRaisesRegex(ValueError, "response exists"):
            app.release(VIDEO)
        self.assertEqual(self.asr().status_code, 409)
        evidence.chmod(0o200)
        inode = evidence.stat().st_ino
        app.release(VIDEO)
        (archive,) = self.review_dir.glob(f".{fingerprint}.json.incomplete-*")
        self.assertEqual(archive.stat().st_ino, inode)
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o200)
        self.assertFalse(evidence.exists())
        self.assertEqual(self.asr().status_code, 403)
        self.assertEqual(self.provider.calls, [])

    def test_legacy_turkish_database_preserves_cache_and_unused_permit(self) -> None:
        fingerprint = hashlib.sha256(PCM).hexdigest()
        other_video = VIDEO + ".new"
        with closing(sqlite3.connect(self.state_dir / "scribe.sqlite3")) as conn, conn:
            _ = conn.executescript("""
                CREATE TABLE permits (
                    path_hash TEXT PRIMARY KEY, expires REAL NOT NULL,
                    max_seconds REAL NOT NULL, claimed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE jobs (
                    fingerprint TEXT NOT NULL, revision TEXT NOT NULL, status TEXT NOT NULL,
                    srt TEXT, path_hash TEXT NOT NULL, duration REAL NOT NULL,
                    PRIMARY KEY (fingerprint, revision)
                );
            """)
            _ = conn.executemany(
                "INSERT INTO permits VALUES (?, ?, ?, ?)",
                [
                    (hashlib.sha256(VIDEO.encode("utf-8")).hexdigest(), time.time() + 600, 2, 1),
                    (
                        hashlib.sha256(other_video.encode("utf-8")).hexdigest(),
                        time.time() + 600,
                        2,
                        0,
                    ),
                ],
            )
            _ = conn.execute(
                "INSERT INTO jobs VALUES (?, 'scribe-v3:tr:srt:1', 'success', ?, ?, 2)",
                (fingerprint, SRT, hashlib.sha256(VIDEO.encode("utf-8")).hexdigest()),
            )
        self.assertEqual(self.asr().text, SRT)
        self.assertEqual(self.asr(language="en").status_code, 403)
        with self.assertRaisesRegex(ValueError, "already used"):
            app.arm(VIDEO, 2)
        with closing(app.connect()) as conn:
            other_fingerprint = hashlib.sha256(bytes(3200)).hexdigest()
            self.assertEqual(
                app.claim(conn, other_fingerprint, other_video, 0.1, ENGLISH), (403, None)
            )
            self.assertEqual(
                app.claim(conn, other_fingerprint, other_video, 0.1, TURKISH), (202, None)
            )
        self.assertEqual(self.provider.calls, [])
