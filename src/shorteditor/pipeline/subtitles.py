from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Sequence
from pathlib import Path

from shorteditor.core.config import SubtitlesConfig
from shorteditor.pipeline.text import (
    SubtitleLine,
    cap_word_timings,
    split_into_lines,
)
from shorteditor.pipeline.transcribe import Word

# Punctuation and symbols that survive generation; everything outside letters,
# digits, marks and this set (emoji, pictographs, exotic glyphs) is dropped so
# libass does not substitute a foreign font and break line metrics (SPEC §3.5).
_ALLOWED_PUNCTUATION = set(" .,!?-—–:;'\"()[]/…%№+&*#@_=₽$€{}\\")
_WHITESPACE = set(" \t\r\n")

SCRIPT_INFO = """[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709
"""

_STYLE_FORMAT = (
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
    "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, "
    "ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
    "MarginL, MarginR, MarginV, Encoding"
)
_EVENT_FORMAT = (
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"
)


def format_ass_time(seconds: float) -> str:
    """`h:mm:ss.cc` as required by ASS, rounding to centiseconds."""
    total = round(max(0.0, seconds) * 100)
    hours, rest = divmod(total, 360_000)
    minutes, rest = divmod(rest, 6_000)
    secs, centis = divmod(rest, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"


def sanitize_text(text: str) -> str:
    """Keep only glyphs the bundled font can render and collapse whitespace."""
    kept: list[str] = []
    for char in text:
        if char in _WHITESPACE:
            kept.append(" ")
            continue
        if char in _ALLOWED_PUNCTUATION:
            kept.append(char)
            continue
        category = unicodedata.category(char)
        if category[0] in {"L", "N", "M"}:
            kept.append(char)
    return " ".join("".join(kept).split())


def escape_text(text: str) -> str:
    """Neutralise ASS override syntax (braces/backslash) in plain subtitle text."""
    return text.replace("\\", "/").replace("{", "(").replace("}", ")")


def prepare_text(text: str) -> str:
    return escape_text(sanitize_text(text))


def group_lines(
    lines: Sequence[SubtitleLine],
    max_lines: int,
) -> list[list[SubtitleLine]]:
    """Pack consecutive lines into on-screen blocks, breaking on long pauses.

    A block is one ASS event and therefore stays visible until its last word.
    Without the pause check, line 1 keeps hanging over a silence while line 2
    has not been spoken yet.
    """
    if max_lines < 1:
        raise ValueError("max_lines must be at least 1")
    blocks: list[list[SubtitleLine]] = []
    current: list[SubtitleLine] = []
    for line in lines:
        if current and (len(current) >= max_lines or line.words[0].pause_before):
            blocks.append(current)
            current = []
        current.append(line)
    if current:
        blocks.append(current)
    return blocks


def _centiseconds(seconds: float) -> int:
    return max(0, round(max(0.0, seconds) * 100))


def _karaoke_words(line: SubtitleLine) -> list[str]:
    parts: list[str] = []
    for word in line.words:
        text = prepare_text(word.text)
        tag = f"{{\\k{_centiseconds(word.end - word.start)}}}"
        parts.append(f"{tag}{text}" if text else tag)
    return parts


def _plain_words(line: SubtitleLine) -> list[str]:
    return [text for text in (prepare_text(word.text) for word in line.words) if text]


def _event_text(
    block: Sequence[SubtitleLine],
    config: SubtitlesConfig,
    *,
    karaoke: bool,
) -> str:
    rendered: list[str] = []
    for line in block:
        words = _karaoke_words(line) if karaoke else _plain_words(line)
        if words:
            rendered.append(" ".join(words))
    text = "\\N".join(rendered)
    return text.upper() if config.uppercase else text


def _style_line(
    name: str,
    *,
    font: str,
    size: int,
    primary: str,
    secondary: str,
    outline: str,
    outline_px: int,
    shadow_px: int,
    alignment: int,
    margin_v: int = 0,
) -> str:
    return (
        f"Style: {name},{font},{size},{primary},{secondary},{outline},&H00000000,"
        f"-1,0,0,0,100,100,0,0,1,{outline_px},{shadow_px},{alignment},"
        f"40,40,{margin_v},1"
    )


def build_ass(
    lines: Iterable[SubtitleLine],
    config: SubtitlesConfig,
    *,
    width: int = 1080,
    height: int = 1920,
    hook_text: str | None = None,
    center_y: int | None = None,
) -> str:
    """Render the whole `.ass` file: header, style(s) and dialogue events.

    `center_y` pins the vertical centre of the subtitle block (pixels). It is
    passed in when the caller knows where the source video ends, so subtitles
    can sit on the blurred background instead of on top of the picture. When
    omitted, `config.margin_v_percent` decides the position.
    """
    if width < 1 or height < 1:
        raise ValueError("width and height must be positive")
    if config.mode not in {"karaoke", "lines"}:
        raise ValueError(f"unsupported subtitles mode: {config.mode}")

    karaoke = config.mode == "karaoke"
    blocks = group_lines(list(lines), config.max_lines)
    center_x = width // 2
    if center_y is None:
        center_y = round(height * config.margin_v_percent / 100)
    center_y = min(max(0, center_y), height)
    secondary = config.karaoke_highlight_color or config.primary_color

    hook = prepare_text(hook_text or config.hook.text) if config.hook.enabled else ""
    if config.uppercase:
        hook = hook.upper()

    out: list[str] = [
        SCRIPT_INFO.format(width=width, height=height),
        "[V4+ Styles]",
        _STYLE_FORMAT,
        _style_line(
            "Default",
            font=config.font_family,
            size=config.font_size,
            primary=config.primary_color,
            secondary=secondary,
            outline=config.outline_color,
            outline_px=config.outline_px,
            shadow_px=config.shadow_px,
            alignment=5,
        ),
    ]
    if hook:
        out.append(
            _style_line(
                "Hook",
                font=config.font_family,
                size=config.hook.font_size,
                primary=config.primary_color,
                secondary=config.primary_color,
                outline=config.outline_color,
                outline_px=config.outline_px,
                shadow_px=config.shadow_px,
                alignment=8,
            )
        )

    out.extend(["", "[Events]", _EVENT_FORMAT])

    if hook and blocks:
        hook_end = blocks[-1][-1].end
        hook_y = round(height * config.hook.position_y_percent / 100)
        out.append(
            f"Dialogue: 1,{format_ass_time(blocks[0][0].start)},"
            f"{format_ass_time(hook_end)},Hook,,0,0,0,,"
            f"{{\\an8\\pos({center_x},{hook_y})}}{hook}"
        )

    position = f"{{\\an5\\pos({center_x},{center_y})}}"
    for block in blocks:
        text = _event_text(block, config, karaoke=karaoke)
        if not text:
            continue
        out.append(
            f"Dialogue: 0,{format_ass_time(block[0].start)},"
            f"{format_ass_time(block[-1].end)},Default,,0,0,0,,{position}{text}"
        )
    return "\n".join(out) + "\n"


def write_ass(path: str | Path, content: str) -> Path:
    """Write a generated script as UTF-8 and return its path."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(content, encoding="utf-8", newline="\n")
    return destination


def lines_from_segments(
    segments: Iterable[tuple[float, float, str]],
    *,
    max_chars_per_line: int = 25,
    max_words_per_line: int = 6,
    max_word_seconds: float = 1.0,
    pause_gap_seconds: float = 0.6,
) -> list[SubtitleLine]:
    """Subtitle lines for a dubbed clip: TTS text on Whisper timecodes.

    Each segment keeps its Whisper `start`/`end`; inside a segment the time is
    split between words by their length. Timings are never stretched to fit
    longer text — the text is what was actually synthesized, and long lines are
    broken, not widened (SPEC-DUBBING §6.6).
    """
    words: list[Word] = []
    for start, end, text in segments:
        tokens = [token for token in str(text).split() if token]
        if not tokens:
            continue
        span = max(0.0, float(end) - float(start))
        weights = [max(1, len(token)) for token in tokens]
        total = sum(weights)
        cursor = float(start)
        for index, (token, weight) in enumerate(zip(tokens, weights, strict=True)):
            last = index == len(tokens) - 1
            word_end = float(end) if last else round(cursor + span * weight / total, 3)
            words.append(
                Word(
                    round(cursor, 3),
                    word_end,
                    token,
                    pause_before=index == 0,
                )
            )
            cursor = word_end
    capped = cap_word_timings(
        words, max_seconds=max_word_seconds, pause_gap_seconds=pause_gap_seconds
    )
    return split_into_lines(
        capped,
        max_chars_per_line=max_chars_per_line,
        max_words_per_line=max_words_per_line,
    )
