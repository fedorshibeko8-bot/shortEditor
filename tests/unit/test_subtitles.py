from __future__ import annotations

from pathlib import Path

import pytest

from shorteditor.core.config import SubtitlesConfig
from shorteditor.pipeline.subtitles import (
    build_ass,
    escape_text,
    format_ass_time,
    group_lines,
    prepare_text,
    sanitize_text,
    write_ass,
)
from shorteditor.pipeline.text import SubtitleLine
from shorteditor.pipeline.transcribe import Word


def line(*words: Word) -> SubtitleLine:
    return SubtitleLine(words=tuple(words), text=" ".join(word.text for word in words))


def config(**overrides: object) -> SubtitlesConfig:
    values: dict[str, object] = {
        "mode": "karaoke",
        "font_family": "Montserrat ExtraBold",
        "font_size": 68,
        "primary_color": "&H00FFFFFF",
        "outline_color": "&H00000000",
        "outline_px": 5,
        "shadow_px": 0,
        "margin_v_percent": 60,
        "max_chars_per_line": 25,
        "max_words_per_line": 6,
        "max_lines": 2,
        "uppercase": False,
    }
    values.update(overrides)
    return SubtitlesConfig(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0.0, "0:00:00.00"),
        (1.5, "0:00:01.50"),
        (61.234, "0:01:01.23"),
        (59.999, "0:01:00.00"),
        (3661.99, "1:01:01.99"),
        (-5.0, "0:00:00.00"),
    ],
)
def test_format_ass_time(seconds: float, expected: str) -> None:
    assert format_ass_time(seconds) == expected


def test_sanitize_text_removes_emoji_and_collapses_whitespace() -> None:
    assert sanitize_text("Привет 😅\tмир") == "Привет мир"
    assert sanitize_text("кто-то, «другой»") == "кто-то, другой"
    assert sanitize_text("😅😅") == ""


def test_escape_text_neutralises_ass_override_syntax() -> None:
    assert escape_text(r"a{b}\c") == "a(b)/c"
    assert prepare_text("  {\\k50}Привет  ") == "(/k50)Привет"


def test_group_lines_respects_max_lines_and_validates() -> None:
    lines = [line(Word(0, 1, str(index))) for index in range(5)]

    blocks = group_lines(lines, 2)

    assert [len(block) for block in blocks] == [2, 2, 1]
    with pytest.raises(ValueError):
        group_lines(lines, 0)


def test_group_lines_breaks_on_pause_instead_of_holding_line_one() -> None:
    lines = [
        line(Word(0.0, 1.0, "а")),
        line(Word(1.0, 2.0, "б")),
        line(Word(3.0, 4.0, "в", pause_before=True)),
    ]

    blocks = group_lines(lines, 2)

    assert [[item.text for item in block] for block in blocks] == [["а", "б"], ["в"]]


def test_build_ass_leaves_gap_in_silence_instead_of_holding_subtitle() -> None:
    lines = [
        line(Word(0.0, 0.5, "раз"), Word(0.5, 1.0, "два")),
        line(Word(2.0, 2.4, "три", pause_before=True)),
    ]

    script = build_ass(lines, config(max_lines=2))
    dialogue = [row for row in script.splitlines() if row.startswith("Dialogue:")]

    assert len(dialogue) == 2
    assert "0:00:01.00" in dialogue[0]  # субтитр гаснет до начала паузы
    assert "0:00:02.00" in dialogue[1]


def test_build_ass_matches_snapshot() -> None:
    lines = [line(Word(0.0, 0.5, "Привет"), Word(0.5, 1.2, "мир!"))]

    script = build_ass(lines, config())

    assert script == (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n"
        "WrapStyle: 2\n"
        "ScaledBorderAndShadow: yes\n"
        "YCbCr Matrix: TV.709\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, "
        "ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Montserrat ExtraBold,68,&H00FFFFFF,&H00FFFFFF,&H00000000,"
        "&H00000000,-1,0,0,0,100,100,0,0,1,5,0,5,40,40,0,1\n"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
        "Effect, Text\n"
        "Dialogue: 0,0:00:00.00,0:00:01.20,Default,,0,0,0,,"
        "{\\an5\\pos(540,1152)}{\\k50}Привет {\\k70}мир!\n"
    )


def test_karaoke_mode_has_one_tag_per_word_and_config_style() -> None:
    lines = [line(Word(0, 0.25, "раз"), Word(0.25, 1.0, "два"))]

    script = build_ass(lines, config(karaoke_highlight_color="&H0000FFFF"))

    assert script.count("\\k") == 2
    assert "{\\k25}раз" in script
    assert "{\\k75}два" in script
    assert "&H0000FFFF" in script
    assert "Montserrat ExtraBold,68" in script
    assert "1,5,0,5" in script
    assert "\\pos(540,1152)" in script


def test_lines_mode_has_no_karaoke_tags() -> None:
    lines = [line(Word(0, 0.5, "привет"), Word(0.5, 1.0, "мир"))]

    script = build_ass(lines, config(mode="lines"))

    assert "\\k" not in script
    assert (
        "Dialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,"
        "{\\an5\\pos(540,1152)}привет мир"
    ) in script


def test_two_lines_are_joined_into_one_event() -> None:
    lines = [
        line(Word(0.0, 0.5, "первая")),
        line(Word(0.5, 1.0, "вторая")),
        line(Word(1.0, 1.5, "третья")),
    ]

    script = build_ass(lines, config(max_lines=2))

    dialogues = [row for row in script.splitlines() if row.startswith("Dialogue:")]
    assert len(dialogues) == 2
    assert "первая\\N{\\k50}вторая" in dialogues[0]
    assert "0:00:00.00" in dialogues[0]
    assert "0:00:01.00" in dialogues[0]
    assert "третья" in dialogues[1]


def test_uppercase_applies_to_rendered_text() -> None:
    lines = [line(Word(0, 1, "привет"))]

    script = build_ass(lines, config(uppercase=True))

    assert "}ПРИВЕТ" in script


def test_emoji_only_word_is_removed_but_keeps_karaoke_timing() -> None:
    lines = [line(Word(0, 0.5, "😅"), Word(0.5, 1.0, "ок"))]

    script = build_ass(lines, config())

    assert "😅" not in script
    assert "{\\k50} {\\k50}ок" in script


def test_explicit_center_y_overrides_percentage_position() -> None:
    lines = [line(Word(0.0, 1.0, "под видео"))]

    script = build_ass(lines, config(), center_y=1592)

    assert "{\\an5\\pos(540,1592)}" in script
    assert "{\\an5\\pos(540,1152)}" not in script


def test_center_y_is_clamped_into_the_frame() -> None:
    lines = [line(Word(0.0, 1.0, "текст"))]

    assert "{\\an5\\pos(540,0)}" in build_ass(lines, config(), center_y=-50)
    assert "{\\an5\\pos(540,1920)}" in build_ass(lines, config(), center_y=5000)


def test_hook_is_rendered_as_separate_top_layer() -> None:
    lines = [line(Word(2.0, 3.0, "текст"))]

    script = build_ass(
        lines,
        config(hook={"enabled": True, "text": "Смотри до конца", "position_y_percent": 12}),
        height=1920,
    )

    assert "Style: Hook," in script
    assert "Dialogue: 1,0:00:02.00,0:00:03.00,Hook,,0,0,0,,{\\an8\\pos(540,230)}" in script


def test_empty_input_returns_header_without_dialogues() -> None:
    script = build_ass([], config())

    assert "[Events]" in script
    assert "Dialogue:" not in script


def test_build_ass_validates_mode_and_size() -> None:
    with pytest.raises(ValueError, match="mode"):
        build_ass([], config(mode="fancy"))
    with pytest.raises(ValueError, match="positive"):
        build_ass([], config(), width=0)


def test_write_ass_creates_utf8_file(tmp_path: Path) -> None:
    target = write_ass(tmp_path / "nested" / "subs.ass", build_ass([], config()))

    assert target.is_file()
    assert "PlayResX: 1080" in target.read_text(encoding="utf-8")


def test_subtitles_config_defaults_match_spec() -> None:
    config = SubtitlesConfig()

    assert config.mode == "karaoke"
    assert config.font_size == 48
    assert config.outline_px == 1
    assert 55 <= config.margin_v_percent <= 65
    assert config.max_lines == 2
