from __future__ import annotations

from datetime import UTC, datetime, timedelta

from shorteditor.core.config import ParserConfig
from shorteditor.parser.web import (
    WebCard,
    WebClipsClient,
    _period_for,
    _slugify,
    clip_from_card,
)

NOW = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)


def test_clip_from_card_parses_russian_card() -> None:
    card = WebCard(
        href="https://www.twitch.tv/200/clip/FineGrossSparrow-A1b2C3",
        title="Обещание Левина",
        text=(
            "0:18\n15 674 просмотра\n7 дней назад\n200\nАвтор клипа: mirronake"
        ),
        thumbnail_url="https://static-cdn.jtvnw.net/clips/thumb.jpg",
    )

    clip = clip_from_card(
        card,
        category_name="Grand Theft Auto VI",
        language="ru",
        now=NOW,
    )

    assert clip is not None
    assert clip.id == "FineGrossSparrow-A1b2C3"
    assert clip.url == "https://www.twitch.tv/200/clip/FineGrossSparrow-A1b2C3"
    assert clip.broadcaster_login == "200"
    assert clip.creator_login == "mirronake"
    assert clip.title == "Обещание Левина"
    assert clip.duration == 18
    assert clip.view_count == 15674
    assert clip.created_at == NOW - timedelta(days=7)
    assert clip.game_name == "Grand Theft Auto VI"
    assert clip.language == "ru"


def test_clip_from_card_parses_english_card_and_compact_views() -> None:
    card = WebCard(
        href="/happydies/clip/BashfulAntediluvian-Zz99",
        title="Funny moment",
        text="0:31\n15.2K views\n6 days ago\nHappyDies\nClipped by: mIRONAKE",
        thumbnail_url="https://static-cdn.jtvnw.net/clips/other.jpg",
    )

    clip = clip_from_card(card, category_name="Dota 2", language="en", now=NOW)

    assert clip is not None
    assert clip.duration == 31
    assert clip.view_count == 15200
    assert clip.created_at == NOW - timedelta(days=6)
    assert clip.creator_login == "mIRONAKE"
    assert clip.broadcaster_login == "happydies"


def test_clip_from_card_skips_card_without_required_fields() -> None:
    card = WebCard(
        href="/channel/clip/Slug-1",
        title="No metrics",
        text="just a title",
        thumbnail_url="",
    )

    assert clip_from_card(card, category_name="Dota 2", language="ru", now=NOW) is None


def test_clip_from_card_skips_non_clip_links() -> None:
    card = WebCard(
        href="https://www.twitch.tv/channel/video/123",
        title="Not a clip",
        text="0:10\n500 просмотров\n1 день назад",
        thumbnail_url="",
    )

    assert clip_from_card(card, category_name="Dota 2", language="ru", now=NOW) is None


def test_page_url_uses_category_slug_and_period_filter() -> None:
    client = WebClipsClient(ParserConfig(lookback_hours=168))

    assert client._page_url("Grand Theft Auto VI", is_channel=False) == (
        "https://www.twitch.tv/directory/category/grand-theft-auto-vi/clips"
        "?filter=last_week"
    )
    assert client._page_url("happydies", is_channel=True) == (
        "https://www.twitch.tv/happydies/clips?filter=last_week"
    )


def test_slugify_and_period_boundaries() -> None:
    assert _slugify("Grand Theft Auto VI") == "grand-theft-auto-vi"
    assert _period_for(24) == "today"
    assert _period_for(25) == "last_week"
    assert _period_for(168) == "last_week"
    assert _period_for(721) is None
