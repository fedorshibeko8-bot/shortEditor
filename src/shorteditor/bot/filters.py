from __future__ import annotations

import html
import logging
from typing import Any

from pydantic import ValidationError

from shorteditor.core.config import AppConfig, ConfigManager, ParserConfig

logger = logging.getLogger(__name__)

EDITABLE_FILTERS: dict[str, tuple[str, Any]] = {
    "categories": ("Категории", list[str]),
    "channels_whitelist": ("Белый список каналов", list[str]),
    "channels_blacklist": ("Чёрный список каналов", list[str]),
    "title_keywords": ("Ключевые слова в названии", list[str]),
    "title_blocklist": ("Стоп-слова в названии", list[str]),
    "languages": ("Языки клипов", list[str]),
    "min_views": ("Минимум просмотров", int),
    "max_views": ("Максимум просмотров", int | None),
    "min_duration_seconds": ("Минимальная длительность, секунд", int),
    "max_duration_seconds": ("Максимальная длительность, секунд", int),
    "lookback_hours": ("Период поиска, часов", int),
    "max_candidates_per_poll": ("Кандидатов за опрос", int),
}

_LIST_FILTERS = {
    "categories",
    "channels_whitelist",
    "channels_blacklist",
    "title_keywords",
    "title_blocklist",
    "languages",
}
_USAGE = html.escape("Использование: /filters set <ключ> <значение>")


class FilterUpdateError(ValueError):
    """A filter command contains an unknown key or invalid value."""


def _unknown_key_error(key: str) -> FilterUpdateError:
    available = ", ".join(EDITABLE_FILTERS)
    return FilterUpdateError(f"Неизвестный фильтр «{key}». Доступны: {available}")


def parse_filter_value(key: str, raw: str) -> Any:
    if key not in EDITABLE_FILTERS:
        raise _unknown_key_error(key)

    value = raw.strip()
    if key in _LIST_FILTERS:
        if value in {"", "-"}:
            return []
        return [item.strip() for item in value.split(",") if item.strip()]

    if key == "max_views" and value.lower() in {"none", "null", "-"}:
        return None

    try:
        return int(value)
    except ValueError as exc:
        raise FilterUpdateError(f"{key}: ожидается целое число") from exc


def format_filters(config: ParserConfig) -> str:
    lines = ["<b>Фильтры парсера</b>"]
    for key, (label, _) in EDITABLE_FILTERS.items():
        value = getattr(config, key)
        if isinstance(value, list):
            display_value = ", ".join(value) if value else "—"
        elif value is None:
            display_value = "—"
        else:
            display_value = str(value)
        lines.append(
            f"<b>{html.escape(label)} ({html.escape(key)}):</b> "
            f"{html.escape(display_value)}"
        )
    lines.append("")
    lines.append(
        f"Изменить: {html.escape('/filters set <ключ> <значение>')}"
    )
    lines.append("Списки: значения через запятую; «-» очищает список.")
    lines.append("Для max_views используйте none, чтобы снять ограничение.")
    return "\n".join(lines)


def apply_filter_update(
    manager: ConfigManager,
    key: str,
    raw: str,
) -> AppConfig:
    if key not in EDITABLE_FILTERS:
        raise _unknown_key_error(key)
    value = parse_filter_value(key, raw)
    try:
        return manager.update_parser({key: value})
    except ValidationError as exc:
        first_error = exc.errors()[0]
        field = first_error["loc"][0] if first_error["loc"] else key
        raise FilterUpdateError(f"{field}: {first_error['msg']}") from exc


def parse_filters_command(text: str) -> tuple[str, str] | None:
    parts = text.strip().split(maxsplit=3)
    if not parts or parts[0].split("@", maxsplit=1)[0] != "/filters":
        return None
    if len(parts) != 4 or parts[1].lower() != "set" or not parts[3].strip():
        return None
    return parts[2], parts[3].strip()


def filters_command_response(
    manager: ConfigManager | None,
    text: str,
) -> str:
    if manager is None:
        return "Редактирование фильтров недоступно."

    parsed = parse_filters_command(text)
    if parsed is None:
        command = text.strip().split(maxsplit=1)
        if len(command) == 1 and command[0].split("@", maxsplit=1)[0] == "/filters":
            return format_filters(manager.parser)
        return _USAGE

    key, raw = parsed
    try:
        config = apply_filter_update(manager, key, raw)
    except FilterUpdateError as exc:
        return html.escape(str(exc))

    value = getattr(config.parser, key)
    display_value = (
        (", ".join(value) or "—")
        if isinstance(value, list)
        else "null"
        if value is None
        else str(value)
    )
    logger.info(
        "parser_filters_updated",
        extra={
            "event": "parser_filters_updated",
            "key": key,
            "value": value,
        },
    )
    return (
        f"Сохранено: {html.escape(key)} = {html.escape(display_value)}\n\n"
        f"{format_filters(config.parser)}"
    )
