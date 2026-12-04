from __future__ import annotations

import pytest

from shorteditor.core.config import SubtitlesConfig
from shorteditor.pipeline.text import (
    MAX_TEXT_OVERRIDE_CHARS,
    SubtitleLine,
    TextOverrideError,
    cap_word_timings,
    collapse_repeats,
    normalize_word,
    override_lines,
    postprocess,
    remove_fillers,
    split_into_lines,
    validate_text_override,
)
from shorteditor.pipeline.transcribe import Word


def words(*texts: str, step: float = 0.5) -> list[Word]:
    return [
        Word(start=index * step, end=(index + 1) * step, text=text)
        for index, text in enumerate(texts)
    ]


def test_normalize_word_ignores_case_punctuation_and_spaces() -> None:
    assert normalize_word("  Ну,") == "ну"
    assert normalize_word("КТО-ТО!") == "ктото"
    assert normalize_word("...") == ""


def test_remove_fillers_drops_words_but_keeps_original_timings() -> None:
    source = words("Ну,", "это", "просто", "эм", "тест")
    cleaned = remove_fillers(source, ["ну", "эм"])

    assert [word.text for word in cleaned] == ["это", "просто", "тест"]
    assert [(word.start, word.end) for word in cleaned] == [
        (0.5, 1.0),
        (1.0, 1.5),
        (2.0, 2.5),
    ]


def test_remove_fillers_handles_multi_word_phrases() -> None:
    source = words("это", "как", "бы", "тест", "как", "дела")
    cleaned = remove_fillers(source, ["как бы"])

    assert [word.text for word in cleaned] == ["это", "тест", "как", "дела"]


def test_remove_fillers_without_matches_returns_copy() -> None:
    source = words("привет", "мир")
    cleaned = remove_fillers(source, ["ну"])

    assert cleaned == source
    assert cleaned is not source


def test_collapse_repeats_keeps_first_word_and_ignores_case() -> None:
    source = words("я", "Я", "я", "пошёл", "пошёл.", "домой")

    collapsed = collapse_repeats(source)

    assert [word.text for word in collapsed] == ["я", "пошёл", "домой"]
    assert [(word.start, word.end) for word in collapsed] == [
        (0.0, 0.5),
        (1.5, 2.0),
        (2.5, 3.0),
    ]


def test_collapse_repeats_keeps_non_consecutive_repeats() -> None:
    source = words("да", "нет", "да")

    assert [word.text for word in collapse_repeats(source)] == ["да", "нет", "да"]


def test_split_into_lines_respects_char_and_word_limits() -> None:
    source = words("один", "два", "три", "четыре", "пять", "шесть", "семь")

    lines = split_into_lines(source, max_chars_per_line=25, max_words_per_line=6)

    assert [len(line.words) for line in lines] == [5, 2]
    assert lines[0].text == "один два три четыре пять"
    assert lines[1].text == "шесть семь"
    assert all(len(line.text) <= 25 for line in lines)
    assert all(len(line.words) <= 6 for line in lines)


def test_split_into_lines_respects_word_limit_with_short_words() -> None:
    source = words("а", "б", "в", "г", "д", "е", "ж")

    lines = split_into_lines(source, max_chars_per_line=25, max_words_per_line=6)

    assert [len(line.words) for line in lines] == [6, 1]


def test_split_into_lines_breaks_on_character_limit() -> None:
    source = words("двадцать", "символов", "уже", "много")

    lines = split_into_lines(source, max_chars_per_line=20, max_words_per_line=6)

    assert [line.text for line in lines] == ["двадцать символов", "уже много"]
    assert all(len(line.text) <= 20 for line in lines)


def test_split_into_lines_keeps_long_word_alone() -> None:
    long_word = "длинное-слово-без-пробелов"
    assert len(long_word) > 25
    source = words("привет", long_word, "мир")

    lines = split_into_lines(source, max_chars_per_line=25, max_words_per_line=6)

    assert [line.text for line in lines] == ["привет", long_word, "мир"]


def test_split_into_lines_preserves_hyphens_and_emoji() -> None:
    source = words("кто-то", "😅", "пришёл")

    lines = split_into_lines(source)

    assert lines[0].text == "кто-то 😅 пришёл"
    assert lines[0].words[0].text == "кто-то"
    assert lines[0].words[1].text == "😅"


def test_split_into_lines_skips_blank_words_and_returns_empty_for_empty_input() -> None:
    assert split_into_lines([]) == []
    lines = split_into_lines(words("привет", "   ", "мир"))
    assert lines[0].text == "привет мир"


@pytest.mark.parametrize(
    ("chars", "count"),
    [(0, 6), (25, 0)],
)
def test_split_into_lines_validates_limits(chars: int, count: int) -> None:
    with pytest.raises(ValueError):
        split_into_lines(words("тест"), max_chars_per_line=chars, max_words_per_line=count)


def test_cap_word_timings_trims_word_that_swallowed_a_pause() -> None:
    """Whisper растягивает слово до следующей фразы — субтитр висит в тишине."""
    source = [Word(7.56, 9.22, "как"), Word(9.22, 9.50, "и")]

    capped = cap_word_timings(source, max_seconds=1.0)

    assert capped[0] == Word(7.56, 8.56, "как")
    assert capped[1].text == "и" and capped[1].pause_before is True
    with pytest.raises(ValueError, match="positive"):
        cap_word_timings(source, max_seconds=0)


def test_split_into_lines_breaks_on_long_pause() -> None:
    source = [
        Word(0.0, 0.4, "раз"),
        Word(0.4, 0.8, "два"),
        Word(2.0, 2.4, "три", pause_before=True),
    ]

    lines = split_into_lines(source)

    assert [line.text for line in lines] == ["раз два", "три"]
    assert lines[0].end == 0.8
    assert lines[1].start == 2.0


def test_postprocess_combines_fillers_repeats_and_lines() -> None:
    source = words(
        "Ну,",
        "это",
        "это",
        "как",
        "бы",
        "простой",
        "тест",
        "тест",
        "строк",
    )

    lines = postprocess(source, max_chars_per_line=25, max_words_per_line=6)

    assert [line.text for line in lines] == ["это простой тест строк"]
    assert isinstance(lines[0], SubtitleLine)
    assert lines[0].start == 0.5
    assert lines[0].end == 4.5


def test_line_start_and_end_come_from_words() -> None:
    line = SubtitleLine(
        words=(Word(1.0, 1.4, "раз"), Word(1.4, 2.2, "два")),
        text="раз два",
    )

    assert line.start == 1.0
    assert line.end == 2.2


def test_subtitles_config_has_default_fillers() -> None:
    config = SubtitlesConfig()

    assert "ну" in config.fillers
    assert config.max_chars_per_line == 25
    assert config.max_words_per_line == 6


def test_override_lines_rewrites_text_and_keeps_timings() -> None:
    lines = split_into_lines(words("привет", "мир", "друзья"))

    result = override_lines(lines, "пока свет земля")

    assert [word.text for line in result for word in line.words] == [
        "пока",
        "свет",
        "земля",
    ]
    assert result[0].start == 0.0
    assert result[-1].end == 1.5


def test_override_lines_rejects_word_count_mismatch() -> None:
    lines = split_into_lines(words("привет", "мир"))

    with pytest.raises(TextOverrideError, match="слов"):
        override_lines(lines, "одно")


def test_override_lines_rejects_empty_text() -> None:
    lines = split_into_lines(words("привет", "мир"))

    with pytest.raises(TextOverrideError, match="пуст"):
        override_lines(lines, "   ")


def test_validate_text_override_normalises_and_limits_length() -> None:
    assert validate_text_override("  много   пробелов ") == "много пробелов"

    with pytest.raises(TextOverrideError, match="символов"):
        validate_text_override("а" * (MAX_TEXT_OVERRIDE_CHARS + 1))


def test_override_lines_respects_line_limits() -> None:
    lines = split_into_lines(words(*["слово"] * 6), max_words_per_line=6)

    result = override_lines(
        lines, "один два три четыре пять шесть", max_words_per_line=3
    )

    assert [len(line.words) for line in result] == [3, 3]
