"""Submit PCM audio to ElevenLabs Scribe and render validated subtitles."""

import hashlib
import json
import logging
import math
import os
import re
import textwrap
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, TypeGuard, cast

import httpx

from profiles import DEFAULT_LEGACY_PROFILE, Profile

logger = logging.getLogger(__name__)

API_URL = "https://api.elevenlabs.io/v1/speech-to-text"
KEY_PATH = Path("/run/secrets/elevenlabs_key")
STATE_DIR = Path(os.environ.get("SCRIBE_STATE_DIR", "/state"))
REVIEW_DIR = STATE_DIR / "review"
RESPONSE_LIMIT = 32 * 1024 * 1024
TIMING_TOLERANCE = 0.250
MAX_CUE_SECONDS = 6.0
MIN_CUE_MS = 500
PAUSE_SECONDS = 0.75
LINE_WIDTH = 42
CLOSING_PUNCTUATION = ".,!?;:%…)]}»”’、。，．！？；：％）】」』〉》〕］｝၊။។៕؟؛،"
OPENING_PUNCTUATION = "([{«“‘（【「『〈《〔［｛"
UNSPACED_LANGUAGES = frozenset(
    {
        "ja",
        "jpn",
        "zh",
        "zho",
        "cmn",
        "yue",
        "th",
        "tha",
        "lo",
        "lao",
        "my",
        "mya",
        "km",
        "khm",
    }
)


class ScribeError(Exception):
    """A safe, short description of a failed transcription or review condition."""


class NotSubmitted(ScribeError):
    """A local check failed before the upstream request began."""


@dataclass(frozen=True)
class Word:
    text: str
    start: float
    end: float
    space_before: bool
    audio_event: bool


def transcribe(
    audio: BinaryIO,
    duration_seconds: float,
    profile: Profile = DEFAULT_LEGACY_PROFILE,
) -> str:
    """Upload seekable raw mono 16 kHz signed 16-bit little-endian PCM once."""
    if not math.isfinite(duration_seconds) or duration_seconds <= 0:
        raise NotSubmitted("Invalid audio duration")
    try:
        _ = audio.seek(0)
        digest = hashlib.sha256()
        for chunk in iter(lambda: audio.read(65536), b""):
            digest.update(chunk)
        _ = audio.seek(0)
        review_path = profile.evidence_dir(REVIEW_DIR) / f"{digest.hexdigest()}.json"
        pending_path = _pending_review_path(review_path)
        if (
            review_path.exists()
            or review_path.is_symlink()
            or pending_path.exists()
            or pending_path.is_symlink()
        ):
            raise ScribeError("A paid transcript is pending operator review")
    except OSError, ValueError:
        raise NotSubmitted("Unable to read PCM audio") from None

    try:
        key = KEY_PATH.read_text(encoding="utf-8").strip()
    except OSError, UnicodeError:
        raise NotSubmitted("ElevenLabs key is unavailable") from None
    if (
        not key
        or not key.isascii()
        or not key.isprintable()
        or any(character.isspace() for character in key)
    ):
        raise NotSubmitted("ElevenLabs key is invalid")

    try:
        staging, temporary = _open_review_staging(review_path)
    except OSError:
        raise NotSubmitted("Review storage is unavailable") from None

    completed = False
    try:
        with staging:
            try:
                os.posix_fallocate(staging.fileno(), 0, RESPONSE_LIMIT)
            except OSError:
                raise NotSubmitted("Cannot reserve review storage") from None
            _receive_response(audio, key, staging, profile)
            _ = staging.truncate(staging.tell())
            staging.flush()
            os.fsync(staging.fileno())
            # Import accepts mode 0600 only. A crash during receipt leaves mode 0200.
            os.fchmod(staging.fileno(), 0o600)
            os.fsync(staging.fileno())
            completed = True
        os.replace(temporary, review_path)
        directory_fd = os.open(review_path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if not completed:
            temporary.unlink(missing_ok=True)

    try:
        transcript = cast("object", json.loads(review_path.read_bytes()))
    except ValueError, RecursionError:
        raise ScribeError("ElevenLabs returned invalid transcript JSON") from None
    srt = render_srt(transcript, duration_seconds, profile=profile)
    validate_srt(srt, duration_seconds)
    return srt


def _pending_review_path(path: Path) -> Path:
    return path.with_name(f".{path.name}.pending")


def _open_review_staging(path: Path) -> tuple[BinaryIO, Path]:
    REVIEW_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    REVIEW_DIR.chmod(0o700)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent != REVIEW_DIR:
        path.parent.chmod(0o700)
    pending = _pending_review_path(path)
    descriptor = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o200)
    return os.fdopen(descriptor, "wb"), pending


def _receive_response(audio: BinaryIO, key: str, staging: BinaryIO, profile: Profile) -> None:
    try:
        with httpx.Client(
            timeout=httpx.Timeout(connect=10, read=1800, write=120, pool=10),
            trust_env=False,
        ) as client:
            with client.stream(
                "POST",
                API_URL,
                headers={"xi-api-key": key},
                data={
                    "model_id": "scribe_v3",
                    "language_code": profile.provider_code,
                    "timestamps_granularity": "word",
                    "file_format": "pcm_s16le_16",
                    "tag_audio_events": str(profile.captions).lower(),
                    "diarize": "false",
                },
                files={"file": ("audio.pcm", audio, "application/octet-stream")},
            ) as response:
                if not response.is_success:
                    logger.warning("Scribe returned HTTP %d", response.status_code)
                    raise ScribeError(f"ElevenLabs returned HTTP {response.status_code}")
                total = 0
                for chunk in response.iter_bytes(chunk_size=65536):
                    total += len(chunk)
                    if total > RESPONSE_LIMIT:
                        raise ScribeError("ElevenLabs transcript exceeds the response limit")
                    _ = staging.write(chunk)
    except httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol:
        raise NotSubmitted("ElevenLabs connection was not established") from None
    except httpx.TimeoutException:
        raise ScribeError("ElevenLabs request timed out") from None
    except httpx.HTTPError, OSError, ValueError:
        raise ScribeError("ElevenLabs request failed") from None


SRT_INDEX = re.compile(r"[1-9][0-9]{0,11}")
SRT_TIME = r"([0-9]{2,8}):([0-5][0-9]):([0-5][0-9]),([0-9]{3})"
SRT_TIMING_LINE = re.compile(rf"{SRT_TIME}[ \t]+-->[ \t]+{SRT_TIME}")


def _timestamp_ms(parts: tuple[str, ...]) -> int:
    hours, minutes, seconds, milliseconds = map(int, parts)
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + milliseconds


def validate_srt(srt: str | bytes, duration_seconds: float) -> None:
    """Check UTF-8 SRT structure, cue order and timing against the source audio."""
    if not math.isfinite(duration_seconds) or duration_seconds <= 0:
        raise ScribeError("Invalid audio duration")
    try:
        if isinstance(srt, bytes):
            srt = srt.decode("utf-8-sig")
        else:
            _ = srt.encode("utf-8")
    except UnicodeError:
        raise ScribeError("SRT is not valid UTF-8") from None

    srt = srt.removeprefix("\ufeff").replace("\r\n", "\n").strip("\n")
    if not srt.strip():
        raise ScribeError("SRT is empty")

    previous_index = 0
    previous_end = 0
    duration_ms = round(duration_seconds * 1000)
    for cue in re.split(r"\n(?:[ \t]*\n)+", srt):
        lines = cue.split("\n")
        if len(lines) < 3 or not SRT_INDEX.fullmatch(lines[0].strip()):
            raise ScribeError("SRT has an invalid cue index or structure")
        index = int(lines[0])
        if index <= previous_index:
            raise ScribeError("SRT cue indices must increase")
        timing = SRT_TIMING_LINE.fullmatch(lines[1].strip())
        if timing is None:
            raise ScribeError("SRT has an invalid timing line")
        start = _timestamp_ms(timing.groups()[:4])
        end = _timestamp_ms(timing.groups()[4:])
        if start >= end or end > duration_ms:
            raise ScribeError("SRT cue timing falls outside the audio or has no duration")
        if start < previous_end:
            raise ScribeError("SRT cues overlap")
        if any(
            not line.strip()
            or "-->" in line
            or any(ord(character) < 32 and character != "\t" for character in line)
            for line in lines[2:]
        ):
            raise ScribeError("SRT has invalid or empty cue text")

        previous_index = index
        previous_end = end


def _seconds(value: object) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ScribeError("ElevenLabs returned missing or invalid word timings")
    try:
        seconds = float(value)
    except OverflowError:
        raise ScribeError("ElevenLabs returned invalid word timings") from None
    if not math.isfinite(seconds):
        raise ScribeError("ElevenLabs returned invalid word timings")
    return seconds


def _is_mapping(value: object) -> TypeGuard[Mapping[object, object]]:
    return isinstance(value, dict)


def _is_list(value: object) -> TypeGuard[Sequence[object]]:
    return isinstance(value, list)


def _words(transcript: object, duration_seconds: float, profile: Profile) -> list[Word]:
    if not _is_mapping(transcript):
        raise ScribeError("ElevenLabs returned an invalid word list")
    tokens = transcript.get("words")
    if not _is_list(tokens):
        raise ScribeError("ElevenLabs returned an invalid word list")

    for field in ("language_code", "language"):
        if field in transcript:
            language = transcript[field]
            if not isinstance(language, str) or not profile.accepts_language(language):
                raise ScribeError("ElevenLabs returned an unexpected transcript language")

    words: list[Word] = []
    recent_starts: deque[float] = deque()
    previous_dialogue_start = 0.0
    pending_space = False
    for token in tokens:
        if not _is_mapping(token):
            raise ScribeError("ElevenLabs returned an invalid transcript token")
        token_type = token.get("type")
        audio_event = token_type == "audio_event"
        if audio_event and not profile.captions:
            continue
        if token_type == "spacing":
            pending_space = True
            continue
        raw_text = token.get("text")
        if (token_type != "word" and not audio_event) or not isinstance(raw_text, str):
            raise ScribeError("ElevenLabs returned an invalid transcript token")
        if any(ord(character) < 32 and not character.isspace() for character in raw_text):
            raise ScribeError("ElevenLabs returned invalid subtitle text")
        text = " ".join(raw_text.split())
        if not text:
            pending_space = True
            continue
        if "-->" in text:
            raise ScribeError("ElevenLabs returned an invalid subtitle cue marker")
        try:
            _ = text.encode("utf-8")
        except UnicodeError:
            raise ScribeError("ElevenLabs returned invalid subtitle text") from None

        start = _seconds(token.get("start"))
        if audio_event and start >= duration_seconds:
            continue
        end = _seconds(token.get("end"))
        if audio_event:
            if end < 0 or (start < 0 and end == 0):
                continue
            start = max(0.0, start)
            end = min(duration_seconds, end)
        # Each sound has its own interval. Only spoken words depend on token order.
        previous_start = 0.0 if audio_event else previous_dialogue_start
        if (
            start < previous_start - TIMING_TOLERANCE
            or start > duration_seconds + TIMING_TOLERANCE
            or end < start - TIMING_TOLERANCE
            or end > duration_seconds + TIMING_TOLERANCE
        ):
            raise ScribeError("Word timings are inconsistent with the audio and need review")

        start = min(duration_seconds, max(previous_start, start))
        end = min(duration_seconds, max(start, end))
        if not audio_event:
            previous_dialogue_start = start

        # Punctuation can share a word's timestamp without adding spoken content.
        if not audio_event and any(character.isalnum() for character in text):
            while recent_starts and start - recent_starts[0] > 0.5:
                _ = recent_starts.popleft()
            recent_starts.append(start)
            if len(recent_starts) >= 24:
                raise ScribeError("An impossible word timing cluster needs review")

        explicit_space = pending_space or raw_text[:1].isspace()
        words.append(Word(text, start, end, explicit_space, audio_event))
        if not audio_event:
            pending_space = raw_text[-1:].isspace()

    if not words:
        message = "no words or audio events" if profile.captions else "no spoken words"
        raise ScribeError(f"ElevenLabs returned {message}")
    return words


def _groups(words: list[Word], unspaced: bool) -> list[list[Word]]:
    groups: list[list[Word]] = []
    cue = [words[0]]
    end = words[0].end
    for word in words[1:]:
        candidate = [*cue, word]
        if (
            round(word.start * 1000) > round(cue[0].start * 1000)
            and not _attaches(cue[-1], word)
            and (
                word.start - end > PAUSE_SECONDS
                or word.end - cue[0].start > MAX_CUE_SECONDS
                or len(_wrap(candidate, unspaced)) > 2
            )
        ):
            groups.append(cue)
            candidate = [word]
            end = word.end
        cue = candidate
        end = max(end, word.end)
    groups.append(cue)
    return groups


def _attaches(previous: Word, word: Word) -> bool:
    return not word.space_before and (
        word.text[0] in CLOSING_PUNCTUATION or previous.text[-1] in OPENING_PUNCTUATION
    )


def _separator(previous: Word, word: Word, unspaced: bool) -> str:
    if _attaches(previous, word):
        return ""
    if unspaced and not word.space_before:
        return ""
    return " "


def _wrap(words: list[Word], unspaced: bool) -> list[str]:
    if not unspaced:
        text = words[0].text + "".join(
            _separator(previous, word, unspaced) + word.text
            for previous, word in zip(words, words[1:])
        )
        return textwrap.wrap(text, width=LINE_WIDTH, break_long_words=False, break_on_hyphens=False)

    # Scribe provides word boundaries in these languages without spacing tokens.
    # Wrap at those boundaries and keep attached punctuation with the adjacent word.
    lines: list[str] = []
    line = ""
    segment = words[0].text
    separator = ""
    for previous, word in zip(words, words[1:]):
        if _attaches(previous, word):
            segment += word.text
            continue
        if line and len(line) + len(separator) + len(segment) > LINE_WIDTH:
            lines.append(line)
            line = ""
        line += (separator if line else "") + segment
        separator = _separator(previous, word, unspaced)
        segment = word.text
    if line and len(line) + len(separator) + len(segment) > LINE_WIDTH:
        lines.append(line)
        line = ""
    lines.append(line + (separator if line else "") + segment)
    return lines


def _timestamp(milliseconds: int) -> str:
    seconds, ms = divmod(milliseconds, 1000)
    minutes, s = divmod(seconds, 60)
    hours, m = divmod(minutes, 60)
    return f"{hours:02}:{m:02}:{s:02},{ms:03}"


def render_srt(
    transcript: object,
    duration_seconds: float,
    profile: Profile = DEFAULT_LEGACY_PROFILE,
) -> str:
    """Render a Scribe verbose response or raise ScribeError for review."""
    if not math.isfinite(duration_seconds) or duration_seconds <= 0:
        raise ScribeError("Invalid audio duration")
    unspaced = (
        profile.language.lower() in UNSPACED_LANGUAGES
        or profile.provider_code.lower() in UNSPACED_LANGUAGES
    )
    tokens = _words(transcript, duration_seconds, profile)
    dialogue = [word for word in tokens if not word.audio_event]
    groups = _groups(dialogue, unspaced) if dialogue else []
    duration_ms = round(duration_seconds * 1000)
    intervals: list[tuple[int, int, str]] = []
    for index, words in enumerate(groups):
        start = round(words[0].start * 1000)
        limit = duration_ms
        if index + 1 < len(groups):
            limit = round(groups[index + 1][0].start * 1000)
        end = min(limit, max(start + MIN_CUE_MS, round(max(word.end for word in words) * 1000)))
        if start >= end:
            raise ScribeError("Word timings cannot form valid subtitle cues and need review")
        lines = "\n".join(_wrap(words, unspaced))
        intervals.append((start, end, lines))

    events = [word for word in tokens if word.audio_event]
    if events:
        # Keep each sound on its own timeline. When a sound overlaps dialogue,
        # render both only during their shared interval to keep SRT cues disjoint.
        for event in events:
            start = round(event.start * 1000)
            if start >= duration_ms:
                continue
            end = round(event.end * 1000)
            if end <= start:
                end = min(duration_ms, start + MIN_CUE_MS)
            intervals.append((start, end, event.text))
        if not intervals:
            raise ScribeError("Transcript has no timed content inside the audio")
        intervals = _overlay_intervals(intervals)
    return "".join(
        f"{index}\n{_timestamp(start)} --> {_timestamp(end)}\n{text}\n\n"
        for index, (start, end, text) in enumerate(intervals, 1)
    )


def _overlay_intervals(intervals: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    # Ends sort before starts at a shared boundary. IDs keep dialogue ahead of
    # sound labels and distinguish simultaneous sounds with identical wording.
    boundaries: list[tuple[int, bool, int]] = []
    for index, (start, end, _) in enumerate(intervals):
        boundaries.extend(((start, True, index), (end, False, index)))
    active: set[int] = set()
    result: list[tuple[int, int, str]] = []
    previous = 0
    for timestamp, starts, index in sorted(boundaries):
        if active and timestamp > previous:
            text = "\n".join(intervals[item][2] for item in sorted(active))
            result.append((previous, timestamp, text))
        if starts:
            active.add(index)
        else:
            active.remove(index)
        previous = timestamp
    return result
