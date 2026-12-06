import argparse
import asyncio
import fcntl
import hashlib
import logging
import math
import os
import sqlite3
import stat
import time
from collections.abc import AsyncGenerator, Generator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import BinaryIO, cast, override
from uuid import uuid4

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from profiles import (
    DEFAULT_LEGACY_PROFILE,
    Profile,
    configured_languages,
    default_captions,
    format_subtitle,
    parse_captions,
    profile_for,
)
from scribe_provider import (
    KEY_PATH,
    REVIEW_DIR,
    STATE_DIR,
    NotSubmitted,
    ScribeError,
    transcribe,
    validate_srt,
)

logger = logging.getLogger(__name__)

_ = os.umask(0o077)

PCM_BYTES_PER_SECOND = 16_000 * 2
MAX_SECONDS = 3 * 60 * 60
MAX_PCM_BYTES = PCM_BYTES_PER_SECOND * MAX_SECONDS
MIN_PCM_BYTES = PCM_BYTES_PER_SECOND // 10
UPLOAD_TIMEOUT_SECONDS = 300
MULTIPART_OVERHEAD = 16 * 1024
CHUNK_BYTES = 256 * 1024


class UploadTooLarge(MultiPartException):
    pass


class AudioFormParser(MultiPartParser):
    def __init__(self, request: Request) -> None:
        self.complete: bool = False
        super().__init__(request.headers, self.upload_stream(request), max_files=1, max_fields=0)

    @override
    def on_end(self) -> None:
        self.complete = True

    async def upload_stream(self, request: Request) -> AsyncGenerator[bytes]:
        received = 0
        try:
            async for chunk in request.stream():
                received += len(chunk)
                if received > MAX_PCM_BYTES + MULTIPART_OVERHEAD:
                    raise UploadTooLarge("audio exceeds size limit")
                yield chunk
        except ClientDisconnect:
            raise MultiPartException("client disconnected") from None
        # Raising inside parse() lets Starlette close even unfinished part files.
        if not self.complete:
            raise MultiPartException("incomplete multipart form")


@contextmanager
def exclusive_job() -> Generator[bool]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (STATE_DIR / "job.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def connect() -> sqlite3.Connection:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(STATE_DIR / "scribe.sqlite3")
    with conn:
        _ = conn.execute("""
            CREATE TABLE IF NOT EXISTS permits (
                path_hash TEXT PRIMARY KEY, expires REAL NOT NULL,
                max_seconds REAL NOT NULL, claimed INTEGER NOT NULL DEFAULT 0
            )
        """)
        _ = conn.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                fingerprint TEXT NOT NULL, revision TEXT NOT NULL,
                status TEXT NOT NULL, srt TEXT,
                path_hash TEXT NOT NULL, duration REAL NOT NULL,
                PRIMARY KEY (fingerprint, revision)
            )
        """)
    return conn


def evidence_paths(profile: Profile, fingerprint: str) -> tuple[Path, Path]:
    directory = profile.evidence_dir(REVIEW_DIR)
    return directory / f"{fingerprint}.json", directory / f".{fingerprint}.json.pending"


def require_review_evidence(profile: Profile, fingerprint: str) -> None:
    for evidence_path in evidence_paths(profile, fingerprint):
        try:
            evidence = evidence_path.lstat()
        except FileNotFoundError:
            continue
        if (
            not stat.S_ISREG(evidence.st_mode)
            or evidence.st_uid != os.geteuid()
            or stat.S_IMODE(evidence.st_mode) != 0o600
        ):
            raise ValueError("review evidence must be a private regular file owned by the service")
        return
    raise ValueError("job has no saved response to review")


def arm(path: str, max_seconds: float, profile: Profile = DEFAULT_LEGACY_PROFILE) -> None:
    if (
        not path.startswith("/")
        or not math.isfinite(max_seconds)
        or not 0 < max_seconds <= MAX_SECONDS
    ):
        raise ValueError(
            "requires an absolute video path and positive duration within the three-hour limit"
        )
    with closing(connect()) as conn, conn:
        permit = conn.execute(
            """
            INSERT INTO permits (path_hash, expires, max_seconds) VALUES (?, ?, ?)
            ON CONFLICT(path_hash) DO UPDATE SET
                expires = excluded.expires, max_seconds = excluded.max_seconds
            WHERE permits.claimed = 0
            """,
            (profile.permit_key(path), time.time() + 86400, max_seconds),
        )
        if not permit.rowcount:
            raise ValueError("permit already used")


def claim(
    conn: sqlite3.Connection,
    fingerprint: str,
    video_file: str,
    duration: float,
    profile: Profile = DEFAULT_LEGACY_PROFILE,
) -> tuple[int, str | None]:
    permit_key = profile.permit_key(video_file)
    with conn:
        _ = conn.execute("BEGIN IMMEDIATE")
        # Connections use SQLite's default tuple row factory.
        row = cast(
            "tuple[object, object] | None",
            conn.execute(
                "SELECT status, srt FROM jobs WHERE fingerprint = ? AND revision = ?",
                (fingerprint, profile.revision),
            ).fetchone(),
        )
        if row is not None:
            status, srt = row
            if status != "success":
                return 409, None
            if not isinstance(srt, str):
                raise sqlite3.DatabaseError("cached subtitle is missing")
            return 200, srt

        permit = conn.execute(
            "UPDATE permits SET claimed = 1 WHERE path_hash = ? AND expires >= ? AND max_seconds >= ? AND claimed = 0",
            (permit_key, time.time(), duration),
        )
        if not permit.rowcount:
            return 403, None
        _ = conn.execute(
            "INSERT INTO jobs VALUES (?, ?, 'claimed', NULL, ?, ?)",
            (fingerprint, profile.revision, permit_key, duration),
        )
        return 202, None


def import_srt(
    video_file: str,
    file_path: Path,
    profile: Profile = DEFAULT_LEGACY_PROFILE,
) -> None:
    with file_path.open("rb") as file:
        data = file.read(4 * 1024 * 1024 + 1)
    if len(data) > 4 * 1024 * 1024:
        raise ValueError("subtitle exceeds the four MiB limit")
    with exclusive_job() as acquired:
        if not acquired:
            raise ValueError("a transcription is active")
        with closing(connect()) as conn, conn:
            _ = conn.execute("BEGIN IMMEDIATE")
            # Connections use SQLite's default tuple row factory.
            rows = cast(
                "list[tuple[object, object]]",
                conn.execute(
                    "SELECT fingerprint, duration FROM jobs WHERE revision = ? AND path_hash = ? AND status IN ('failed', 'claimed') LIMIT 2",
                    (profile.revision, profile.permit_key(video_file)),
                ).fetchall(),
            )
            if len(rows) != 1:
                raise ValueError("expected exactly one rejected transcription for the video path")
            fingerprint, duration = rows[0]
            if not isinstance(fingerprint, str) or not isinstance(duration, (int, float)):
                raise ValueError("invalid transcription record")
            require_review_evidence(profile, fingerprint)
            try:
                srt = data.decode("utf-8-sig")
                validate_srt(srt, duration)
            except ScribeError as error:
                raise ValueError(f"subtitle did not pass validation: {error}") from None
            except UnicodeError:
                raise ValueError("subtitle did not pass validation: invalid UTF-8") from None
            _ = conn.execute(
                "UPDATE jobs SET status = 'success', srt = ? WHERE fingerprint = ? AND revision = ?",
                (srt, fingerprint, profile.revision),
            )


def release(video_file: str, profile: Profile = DEFAULT_LEGACY_PROFILE) -> None:
    """Release an idle failed or claimed job with no saved provider response."""
    if not video_file.startswith("/"):
        raise ValueError("requires an absolute video path")
    with exclusive_job() as acquired:
        if not acquired:
            raise ValueError("a transcription is active")
        with closing(connect()) as conn, conn:
            _ = conn.execute("BEGIN IMMEDIATE")
            # Connections use SQLite's default tuple row factory.
            rows = cast(
                "list[tuple[object, object]]",
                conn.execute(
                    "SELECT fingerprint, status FROM jobs WHERE revision = ? AND path_hash = ? LIMIT 2",
                    (profile.revision, profile.permit_key(video_file)),
                ).fetchall(),
            )
            if len(rows) != 1 or rows[0][1] not in ("failed", "claimed"):
                raise ValueError("expected exactly one failed or claimed job")
            fingerprint = rows[0][0]
            if not isinstance(fingerprint, str):
                raise ValueError("invalid transcription record")
            published, pending = evidence_paths(profile, fingerprint)
            for path in (published, pending):
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                if (
                    path != pending
                    or not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o200
                ):
                    raise ValueError("saved response exists; keep the job blocked for review")
                # The operator confirmed no charge. Keep the interrupted upload
                # privately for inspection, clear of the next job's staging path.
                _ = pending.rename(pending.with_suffix(f".incomplete-{uuid4().hex}"))
                directory = os.open(pending.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            _ = conn.execute(
                "DELETE FROM jobs WHERE fingerprint = ? AND revision = ?",
                (fingerprint, profile.revision),
            )
            _ = conn.execute(
                "DELETE FROM permits WHERE path_hash = ?", (profile.permit_key(video_file),)
            )


def subtitle_response(srt: str, output: str) -> Response:
    media_type = "text/vtt" if output == "vtt" else "text/plain"
    return Response(format_subtitle(srt, output), media_type=media_type)


def process_audio(
    audio: BinaryIO, size: int, video_file: str, profile: Profile, output: str
) -> Response:
    digest = hashlib.sha256()
    while chunk := audio.read(CHUNK_BYTES):
        digest.update(chunk)
    fingerprint = digest.hexdigest()
    duration = size / PCM_BYTES_PER_SECOND

    with closing(connect()) as conn:
        status, srt = claim(conn, fingerprint, video_file, duration, profile)
        if srt is not None:
            return subtitle_response(srt, output)
        if status != 202:
            return Response(status_code=status)

        _ = audio.seek(0)
        try:
            srt = transcribe(audio, duration, profile)
            if not srt.strip():
                raise ScribeError("empty_result")
        except NotSubmitted:
            logger.warning("Scribe request failed local preflight; a new permit is required")
            # No upstream request started. A new operator permit is required to try again.
            with conn:
                _ = conn.execute(
                    "DELETE FROM jobs WHERE fingerprint = ? AND revision = ?",
                    (fingerprint, profile.revision),
                )
                _ = conn.execute(
                    "DELETE FROM permits WHERE path_hash = ?", (profile.permit_key(video_file),)
                )
            return Response(status_code=503)
        except Exception:
            try:
                require_review_evidence(profile, fingerprint)
            except OSError, ValueError:
                reason = "no verified complete response; check provider usage"
            else:
                reason = "saved provider response available for review"
            logger.warning("Scribe request failed for audio %s: %s", fingerprint, reason)
            with conn:
                _ = conn.execute(
                    "UPDATE jobs SET status = 'failed' WHERE fingerprint = ? AND revision = ?",
                    (fingerprint, profile.revision),
                )
            return Response(status_code=502)

        with conn:
            _ = conn.execute(
                "UPDATE jobs SET status = 'success', srt = ? WHERE fingerprint = ? AND revision = ?",
                (srt, fingerprint, profile.revision),
            )
        return subtitle_response(srt, output)


async def status(_request: Request) -> Response:
    return JSONResponse({"version": "ElevenLabs Scribe v3 adapter"})


async def healthz(_request: Request) -> Response:
    try:
        _ = configured_languages()
        _ = default_captions()
    except ValueError:
        return Response(status_code=503)
    ready = (
        KEY_PATH.is_file()
        and os.access(KEY_PATH, os.R_OK)
        and STATE_DIR.is_dir()
        and os.access(STATE_DIR, os.W_OK | os.X_OK)
    )
    return Response(status_code=200 if ready else 503)


async def detect_language(_request: Request) -> Response:
    return Response(status_code=422)


async def asr(request: Request) -> Response:
    params = request.query_params
    video_file = params.get("video_file", "")
    language = params.get("language", "")
    output = params.get("output", "")
    if (
        any(
            len(params.getlist(name)) != 1
            for name in ("task", "language", "output", "encode", "video_file")
        )
        or params.get("task") != "transcribe"
        or output not in ("srt", "vtt")
        or len(params.getlist("captions")) > 1
        or params.get("encode") != "false"
        or not video_file.startswith("/")
        or not request.headers.get("content-type", "").lower().startswith("multipart/form-data;")
    ):
        return Response(status_code=400)

    try:
        captions_arg = params.get("captions")
        captions = default_captions() if captions_arg is None else parse_captions(captions_arg)
        profile = profile_for(language, captions)
        declared_size = int(request.headers.get("content-length", "0"))
    except ValueError:
        return Response(status_code=400)
    if declared_size > MAX_PCM_BYTES + MULTIPART_OVERHEAD:
        return Response(status_code=413)

    try:
        with exclusive_job() as acquired:
            if not acquired:
                return Response(status_code=503)
            try:
                # The locked Starlette parser closes partial files on cancellation.
                async with asyncio.timeout(UPLOAD_TIMEOUT_SECONDS):
                    form = await AudioFormParser(request).parse()
            except TimeoutError:
                return Response(status_code=408)
            try:
                audio = form.get("audio_file")
                if not isinstance(audio, UploadFile) or not audio.size or audio.size % 2:
                    return Response(status_code=400)
                if audio.size > MAX_PCM_BYTES:
                    return Response(status_code=413)
                if audio.size < MIN_PCM_BYTES:
                    return Response(status_code=400)
                return await run_in_threadpool(
                    process_audio,
                    audio.file,
                    audio.size,
                    video_file,
                    profile,
                    output,
                )
            finally:
                await form.close()
    except UploadTooLarge:
        return Response(status_code=413)
    except MultiPartException:
        return Response(status_code=400)
    except sqlite3.Error:
        return Response(status_code=503)
    except Exception as error:
        logger.warning("Scribe request failed: %s", type(error).__name__)
        return Response(status_code=500)


async def empty_error(_request: Request, exc: Exception) -> Response:
    return Response(status_code=getattr(exc, "status_code", 500))


app = Starlette(
    routes=[
        Route("/status", status),
        Route("/healthz", healthz),
        Route("/detect-language", detect_language, methods=["POST"]),
        Route("/asr", asr, methods=["POST"]),
    ],
    exception_handlers={404: empty_error, 405: empty_error},
)


class OperatorArguments(argparse.Namespace):
    def __init__(self) -> None:
        super().__init__()
        self.arm: list[str] | None = None
        self.import_srt: list[str] | None = None
        self.release: str | None = None
        self.confirm_no_charge: bool = False
        self.language: str | None = None
        self.captions: bool | None = None


def main() -> None:
    parser = argparse.ArgumentParser()
    commands = parser.add_mutually_exclusive_group(required=True)
    _ = commands.add_argument("--arm", nargs=2, metavar=("BAZARR_VIDEO_PATH", "MAX_SECONDS"))
    _ = commands.add_argument("--import-srt", nargs=2, metavar=("BAZARR_VIDEO_PATH", "SRT_FILE"))
    _ = commands.add_argument("--release", metavar="BAZARR_VIDEO_PATH")
    _ = parser.add_argument("--confirm-no-charge", action="store_true")
    _ = parser.add_argument("--language", metavar="CODE")
    _ = parser.add_argument("--captions", action=argparse.BooleanOptionalAction, default=None)
    args = OperatorArguments()
    _ = parser.parse_args(namespace=args)
    try:
        language = args.language
        if language is None and "SCRIBE_LANGUAGES" not in os.environ:
            # Existing operator commands without a language authorized Turkish dialogue.
            language = DEFAULT_LEGACY_PROFILE.language
        if language is None:
            languages = configured_languages()
            if len(languages) != 1:
                parser.error("--language is required when multiple languages are configured")
            language = languages[0]
        captions = default_captions() if args.captions is None else args.captions
        profile = profile_for(language, captions)
        if args.arm is not None:
            try:
                max_seconds = float(args.arm[1])
            except ValueError:
                parser.error("invalid maximum duration")
            arm(args.arm[0], max_seconds, profile)
        elif args.import_srt is not None:
            import_srt(args.import_srt[0], Path(args.import_srt[1]), profile)
        elif args.release is not None:
            if not args.confirm_no_charge:
                parser.error("--release requires --confirm-no-charge after checking provider usage")
            release(args.release, profile)
    except OSError:
        parser.error("could not read subtitle or state")
    except sqlite3.Error:
        parser.error("could not read or update state")
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
