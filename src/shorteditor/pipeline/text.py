from __future__ import annotations

import re
from dataclasses import dataclass

from shorteditor.core.config import DEFAULT_FILLERS
from shorteditor.pipeline.transcribe import Word

_NON_WORD = re.compile(r"[^\w]+", re.UNICODE)


@dataclass(frozen=True, slots=True)
class SubtitleLine:
    """A subtitle line: display text plus the source words with their timings."""

    words: tuple[Word, ...]
    text: str

    @property
    def start(self) -> float:
        return self.words[0].start

    @property
    def end(self) -> float:
        return self.words[-1].end


def normalize_word(text: str) -> str:
    """Case- and punctuation-insensitive form used to compare words."""
    return _NON_WORD.sub("", text).casefold()


def remove_fillers(words: list[Word], fillers: tuple[str, ...] | list[str]) -> list[Word]:
    """Drop filler words and phrases; remaining words keep original timings."""
    phrases: list[tuple[str, ...]] = []
    for filler in fillers:
        key = tuple(
            part for part in (normalize_word(piece) for piece in filler.split()) if part
        )
        if key:
            phrases.append(key)
    if not phrases:
        return list(words)
    phrases.sort(key=len, reverse=True)

    result: list[Word] = []
    index = 0
    while index < len(words):
        matched = 0
        for phrase in phrases:
            end = index + len(phrase)
            candidate = tuple(normalize_word(word.text) for word in words[index:end])
            if candidate == phrase:
                matched = len(phrase)
                break
        if matched:
            index += matched
            continue
        result.append(words[index])
        index += 1
    return result


def collapse_repeats(words: list[Word]) -> list[Word]:
    """Collapse consecutive stutter repeats, keeping the first occurrence."""
    result: list[Word] = []
    previous: str | None = None
    for word in words:
        key = normalize_word(word.text)
        if key and key == previous:
            continue
        result.append(word)
        previous = key or None
    return result


def split_into_lines(
    words: list[Word],
    *,
    max_chars_per_line: int = 25,
    max_words_per_line: int = 6,
) -> list[SubtitleLine]:
    """Greedy line breaking by word boundaries within the configured limits."""
    if max_chars_per_line < 1:
        raise ValueError("max_chars_per_line must be at least 1")
    if max_words_per_line < 1:
        raise ValueError("max_words_per_line must be at least 1")

    lines: list[SubtitleLine] = []
    current: list[Word] = []
    current_length = 0
    for word in words:
        text = word.text.strip()
        if not text:
            continue
        clean = Word(word.start, word.end, text)
        extra = len(text) + (1 if current else 0)
        if current and (
            current_length + extra > max_chars_per_line
            or len(current) >= max_words_per_line
        ):
            lines.append(_line(current))
            current = []
            current_length = 0
            extra = len(text)
        current.append(clean)
        current_length += extra
    if current:
        lines.append(_line(current))
    return lines


def _line(words: list[Word]) -> SubtitleLine:
    return SubtitleLine(words=tuple(words), text=" ".join(word.text for word in words))


def postprocess(
    words: list[Word],
    *,
    max_chars_per_line: int = 25,
    max_words_per_line: int = 6,
    fillers: tuple[str, ...] | list[str] = DEFAULT_FILLERS,
) -> list[SubtitleLine]:
    """Fillers -> repeats -> line breaking; timings are never shifted."""
    cleaned = remove_fillers(words, fillers)
    cleaned = collapse_repeats(cleaned)
    return split_into_lines(
        cleaned,
        max_chars_per_line=max_chars_per_line,
        max_words_per_line=max_words_per_line,
    )


MAX_TEXT_OVERRIDE_CHARS = 1000


class TextOverrideError(ValueError):
    """The admin's subtitle text cannot be aligned with the stored timings."""


def validate_text_override(text: str) -> str:
    """Normalise admin input for a subtitle rewrite (SPEC §3.7: ≤ 1000 chars)."""
    normalised = " ".join(text.split())
    if not normalised:
        raise TextOverrideError("Текст субтитров пуст.")
    if len(normalised) > MAX_TEXT_OVERRIDE_CHARS:
        raise TextOverrideError(
            f"Текст длиннее {MAX_TEXT_OVERRIDE_CHARS} символов ({len(normalised)})."
        )
    return normalised


def override_lines(
    lines: list[SubtitleLine],
    text: str,
    *,
    max_chars_per_line: int = 25,
    max_words_per_line: int = 6,
) -> list[SubtitleLine]:
    """Rewrite subtitle text, keeping the original word timings.

    The admin edits exactly what is on screen, so the word count must match the
    post-processed transcript. Timings are never invented: a mismatch is an
    error, not something to stretch (SPEC §3.7).
    """
    base = [word for line in lines for word in line.words]
    tokens = validate_text_override(text).split()
    if len(tokens) != len(base):
        raise TextOverrideError(
            f"В новом тексте {len(tokens)} слов, в транскрипте {len(base)}. "
            "Число слов должно совпадать."
        )
    rewritten = [
        Word(word.start, word.end, token)
        for word, token in zip(base, tokens, strict=True)
    ]
    return split_into_lines(
        rewritten,
        max_chars_per_line=max_chars_per_line,
        max_words_per_line=max_words_per_line,
    )
