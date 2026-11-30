from pathlib import Path

import pytest

from shorteditor.bot.filters import (
    FilterUpdateError,
    apply_filter_update,
    filters_command_response,
    format_filters,
    parse_filter_value,
    parse_filters_command,
)
from shorteditor.core.config import ConfigManager, ParserConfig


@pytest.mark.parametrize(
    ("key", "raw", "expected"),
    [
        ("min_views", " 42 ", 42),
        ("max_views", "none", None),
        ("max_views", "null", None),
        ("max_views", "-", None),
        ("categories", " Dota 2, , Just Chatting ", ["Dota 2", "Just Chatting"]),
        ("title_keywords", "-", []),
        ("channels_whitelist", "  ", []),
    ],
)
def test_parse_filter_value(key: str, raw: str, expected: object) -> None:
    assert parse_filter_value(key, raw) == expected


def test_parse_filter_value_reports_invalid_integer_in_russian() -> None:
    with pytest.raises(FilterUpdateError, match="min_views: ожидается целое число"):
        parse_filter_value("min_views", "many")


def test_format_filters_contains_keys_and_escapes_values() -> None:
    formatted = format_filters(ParserConfig(categories=["<script>"]))

    assert "Категории (categories)" in formatted
    assert "min_views" in formatted
    assert "&lt;script&gt;" in formatted
    assert "/filters set &lt;ключ&gt; &lt;значение&gt;" in formatted
    assert "—" in formatted


def test_apply_filter_update_persists_and_applies_to_manager(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    overlay_path = tmp_path / "overrides.yaml"
    config_path.write_text("parser:\n  min_views: 100\n", encoding="utf-8")
    manager = ConfigManager(config_path, overlay_path=overlay_path)

    updated = apply_filter_update(manager, "min_views", "250")

    assert updated.parser.min_views == 250
    assert manager.parser.min_views == 250
    assert "min_views: 250" in overlay_path.read_text(encoding="utf-8")


def test_apply_filter_update_rejects_unknown_key_and_invalid_value(
    tmp_path: Path,
) -> None:
    manager = ConfigManager(
        tmp_path / "missing.yaml",
        overlay_path=tmp_path / "overrides.yaml",
    )

    with pytest.raises(FilterUpdateError, match="Доступны:"):
        apply_filter_update(manager, "poll_interval_minutes", "5")
    with pytest.raises(FilterUpdateError, match="max_duration_seconds"):
        apply_filter_update(manager, "max_duration_seconds", "61")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/filters", None),
        (
            "/filters set categories Dota 2, Just Chatting",
            ("categories", "Dota 2, Just Chatting"),
        ),
        ("/filters set min_views", None),
        ("/status", None),
    ],
)
def test_parse_filters_command(
    text: str,
    expected: tuple[str, str] | None,
) -> None:
    assert parse_filters_command(text) == expected


def test_filters_command_without_manager_does_not_raise() -> None:
    assert filters_command_response(None, "/filters") == (
        "Редактирование фильтров недоступно."
    )


def test_filters_command_reports_invalid_syntax(tmp_path: Path) -> None:
    manager = ConfigManager(overlay_path=tmp_path / "overrides.yaml")

    assert filters_command_response(manager, "/filters set") == (
        "Использование: /filters set &lt;ключ&gt; &lt;значение&gt;"
    )
