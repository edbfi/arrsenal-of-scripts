"""Language selection, paid-transcription identity and subtitle output formats."""

import hashlib
import html
import os
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Profile:
    language: str
    provider_code: str
    captions: bool = False

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z]{2,3}", self.language) or not re.fullmatch(
            r"[a-z]{3}", self.provider_code
        ):
            raise ValueError(
                "use a Whisper language code paired with a three-letter Scribe language code"
            )

    def accepts_language(self, value: str) -> bool:
        return value.lower() in (self.language, self.provider_code)

    @property
    def revision(self) -> str:
        # Preserve the identity of previously authorized and billed Turkish dialogue.
        if self == DEFAULT_LEGACY_PROFILE:
            return "scribe-v3:tr:srt:1"
        style = "captions" if self.captions else "dialogue"
        return f"scribe-v3:{self.language}:{self.provider_code}:{style}:1"

    def permit_key(self, path: str) -> str:
        identity = path if self == DEFAULT_LEGACY_PROFILE else f"{self.revision}\0{path}"
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def evidence_dir(self, root: Path) -> Path:
        return root if self == DEFAULT_LEGACY_PROFILE else root / self.revision


DEFAULT_LEGACY_PROFILE = Profile("tr", "tur")


def _language_map() -> dict[str, str]:
    mapping: dict[str, str] = {}
    for pair in os.environ.get("SCRIBE_LANGUAGES", "en:eng,da:dan,ur:urd,tr:tur").split(","):
        language, separator, code = pair.strip().lower().partition(":")
        if not separator:
            raise ValueError("SCRIBE_LANGUAGES requires distinct language:provider-code pairs")
        profile = Profile(language.strip(), code.strip())
        if profile.language in mapping:
            raise ValueError("duplicate language in SCRIBE_LANGUAGES")
        mapping[profile.language] = profile.provider_code
    return mapping


def configured_languages() -> tuple[str, ...]:
    return tuple(_language_map())


def profile_for(language: str, captions: bool = False) -> Profile:
    language = language.lower()
    provider_code = _language_map().get(language)
    if provider_code is None:
        raise ValueError("source language is not enabled in SCRIBE_LANGUAGES")
    return Profile(language, provider_code, captions)


def parse_captions(value: str) -> bool:
    match value.strip().lower():
        case "true":
            return True
        case "false":
            return False
        case _:
            raise ValueError("captions must be true or false")


def default_captions() -> bool:
    return parse_captions(os.environ.get("SCRIBE_CAPTIONS", "false"))


def format_subtitle(srt: str, output: str) -> str:
    """Format the same validated transcript without issuing a second paid request."""
    if output == "srt":
        return srt
    if output != "vtt":
        raise ValueError("supported subtitle formats are srt and vtt")
    blocks: list[str] = []
    normalized = srt.removeprefix("\ufeff").replace("\r\n", "\n").strip("\n")
    for cue in re.split(r"\n(?:[ \t]*\n)+", normalized):
        index, timing, dialogue = cue.split("\n", 2)
        blocks.append(
            f"{index.strip()}\n{timing.strip().replace(',', '.')}\n{html.escape(dialogue, quote=False)}"
        )
    return "WEBVTT\n\n" + "\n\n".join(blocks) + "\n\n"
