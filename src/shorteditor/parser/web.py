from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, Self
from urllib.parse import urlencode, urlsplit, urlunsplit

from shorteditor.core.config import ParserConfig
from shorteditor.parser.twitch import (
    TwitchClientError,
    TwitchClip,
    TwitchClipPage,
)

logger = logging.getLogger(__name__)

CLIPS_PATH = "/directory/category/{slug}/clips"
CHANNEL_CLIPS_PATH = "/{login}/clips"
_DURATION_RE = re.compile(r"\b(\d{1,2}):([0-5]\d)\b")
_VIEWS_RE = re.compile(
    r"([\d\u00a0\u202f.,]+(?:[^\S\r\n][\d\u00a0\u202f.,]+)*[kK]?)"
    r"[^\S\r\n]*(?:просмотров|просмотра|просмотр|views?)\b",
    re.IGNORECASE,
)
_AGE_RE = re.compile(
    r"(\d+|[а-яёa-z]+)\s+"
    r"(день|дня|дней|day|days|час|часа|часов|hour|hours|"
    r"минут[а-яё]*|minutes?|недел[а-яё]*|weeks?|месяц[а-яё]*|months?)\b",
    re.IGNORECASE,
)
_CREATOR_RE = re.compile(r"(?:Автор клипа|Clipped by)\s*:\s*([@\w.-]+)", re.IGNORECASE)
_LANGUAGE_NAMES: dict[str, tuple[str, ...]] = {
    "ru": ("Русский", "Russian"),
    "en": ("English", "Английский"),
    "de": ("Deutsch", "German"),
    "fr": ("Français", "French"),
    "es": ("Español", "Spanish"),
    "it": ("Italiano", "Italian"),
    "pt": ("Português", "Portuguese"),
    "tr": ("Türkçe", "Turkish"),
    "uk": ("Українська", "Ukrainian"),
    "kk": ("Қазақша", "Kazakh"),
}
_PERIOD_FILTERS = (
    (24, "today"),
    (168, "last_week"),
    (720, "last_month"),
)


class WebParserError(TwitchClientError):
    """A public Twitch page could not be loaded or understood."""


@dataclass(frozen=True, slots=True)
class WebCard:
    """The raw DOM payload for one clip card."""

    href: str
    title: str
    text: str
    thumbnail_url: str


_CARD_JS = """(anchors) => anchors.map((a) => {
    let el = a;
    for (let i = 0; i < 7 && el.parentElement; i++) {
        el = el.parentElement;
        const text = el.innerText || '';
        if (/\\d{1,2}:\\d{2}/.test(text) && text.length < 1500) break;
    }
    const imgs = Array.from(el.querySelectorAll('img'))
        .map((img) => img.currentSrc || img.src || img.getAttribute('src') || '')
        .filter(Boolean);
    const thumb = imgs.find((url) => /twitch-video-assets|clips-media/.test(url)) ||
                  imgs.find((url) => /static-cdn\\.jtvnw\\.net/.test(url)) ||
                  imgs[0] || '';
    return {
        href: a.href || a.getAttribute('href') || '',
        title: (a.getAttribute('aria-label') || a.textContent || '').trim().slice(0, 300),
        text: (el.innerText || '').slice(0, 2000),
        thumbnail: thumb
    };
})"""


class CardExtractor(Protocol):
    async def extract(self, page: Any) -> list[WebCard]: ...


class PlaywrightCardExtractor:
    """Read clip cards from the rendered DOM with resilient anchor-based JS."""

    async def extract(self, page: Any) -> list[WebCard]:
        raw_cards = await page.locator('a[href*="/clip/"]').evaluate_all(_CARD_JS)
        cards: list[WebCard] = []
        for raw in raw_cards or []:
            if not isinstance(raw, dict):
                continue
            try:
                cards.append(
                    WebCard(
                        href=str(raw["href"]),
                        title=str(raw.get("title") or ""),
                        text=str(raw.get("text") or ""),
                        thumbnail_url=str(raw.get("thumbnail") or ""),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        return cards


class WebClipsClient:
    """Parse public Twitch clip pages instead of calling the Helix API.

    The browser does the JavaScript work; only the rendered DOM is read. A
    language filter is applied in the UI, so every card is assumed to have the
    configured language. The period is passed as a URL filter and is still
    enforced by the regular `evaluate_clip` lookback check.
    """

    def __init__(
        self,
        config: ParserConfig | None = None,
        *,
        extractor: CardExtractor | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config or ParserConfig()
        self._extractor = extractor or PlaywrightCardExtractor()
        self._sleep = sleep
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None

    async def __aenter__(self) -> Self:
        await self._start()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def close(self) -> None:
        if self._context is not None:
            await self._context.close()
            self._context = None
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None

    async def get_clips_page(
        self,
        *,
        first: int = 100,
        after: str | None = None,
        game_id: str | None = None,
        broadcaster_id: str | None = None,
        started_at: datetime | str | None = None,
        ended_at: datetime | str | None = None,
    ) -> TwitchClipPage:
        clips: list[TwitchClip] = []
        async for clip in self.iter_clips(
            first=first,
            game_id=game_id,
            broadcaster_id=broadcaster_id,
            started_at=started_at,
            ended_at=ended_at,
            max_pages=1,
            max_clips=first,
        ):
            clips.append(clip)
        return TwitchClipPage(clips=tuple(clips), after=None)

    async def iter_clips(
        self,
        *,
        first: int = 100,
        game_id: str | None = None,
        broadcaster_id: str | None = None,
        started_at: datetime | str | None = None,
        ended_at: datetime | str | None = None,
        max_pages: int = 100,
        max_clips: int = 1000,
    ) -> AsyncIterator[TwitchClip]:
        if max_pages < 1 or max_clips < 1:
            raise ValueError("max_pages and max_clips must be at least 1")
        await self._start()
        assert self._context is not None

        categories = self._categories(game_id, broadcaster_id)
        # Метка языка из UI — это фильтр выдачи, а не язык конкретного клипа:
        # стрим с тегом ru может содержать английскую речь (и наоборот).
        # Настоящий язык определяет AudioLanguageDetector по аудио (S6-01),
        # поэтому в карточку осознанно пишем "unknown", а не languages[0].
        language = "unknown"
        seen: set[str] = set()
        yielded = 0
        for target in categories:
            page = await self._context.new_page()
            try:
                await page.goto(
                    self._page_url(target, broadcaster_id is not None),
                    wait_until="domcontentloaded",
                    timeout=self.config.browser_timeout_seconds * 1000,
                )
                await page.wait_for_selector(
                    'a[href*="/clip/"]',
                    timeout=self.config.browser_timeout_seconds * 1000,
                )
                await self._apply_language_filter(page)
                await page.wait_for_selector(
                    'a[href*="/clip/"]',
                    timeout=self.config.browser_timeout_seconds * 1000,
                )
                previous_count = 0
                for _ in range(max_pages):
                    cards = await self._extractor.extract(page)
                    if not cards and previous_count == 0:
                        raise WebParserError("No clip cards found on the rendered page")
                    for card in cards:
                        clip = clip_from_card(
                            card,
                            category_name=target,
                            language=language,
                            now=datetime.now(UTC),
                        )
                        if clip is None or clip.id in seen:
                            continue
                        seen.add(clip.id)
                        yield clip
                        yielded += 1
                        if yielded >= max_clips:
                            return
                    if len(cards) <= previous_count:
                        break
                    previous_count = len(cards)
                    await page.evaluate("window.scrollBy(0, document.body.scrollHeight)")
                    if self._sleep is not None:
                        await self._sleep(0.5)
                    else:
                        await asyncio.sleep(0.5)
            finally:
                await page.close()

    def _categories(
        self,
        game_id: str | None,
        broadcaster_id: str | None,
    ) -> tuple[str, ...]:
        if broadcaster_id:
            return (broadcaster_id,)
        if game_id:
            return (game_id,)
        return tuple(self.config.categories)

    def _page_url(self, target: str, is_channel: bool) -> str:
        period = _period_for(self.config.lookback_hours)
        path = (
            CHANNEL_CLIPS_PATH.format(login=target)
            if is_channel
            else CLIPS_PATH.format(slug=_slugify(target))
        )
        query = urlencode({"filter": period}) if period else ""
        return urlunsplit(("https", "www.twitch.tv", path, query, ""))

    async def _apply_language_filter(self, page: Any) -> None:
        languages = [
            language.casefold()
            for language in self.config.languages
            if language.strip()
        ]
        if not languages:
            return
        try:
            opened = False
            labels = page.locator("[data-a-target='tw-core-button-label-text']")
            try:
                await labels.first.wait_for(timeout=3000)
            except Exception as exc:  # noqa: BLE001 - fallback locator below
                logger.debug(
                    "parser_language_label_wait_failed",
                    extra={"event": "parser_language_label_wait_failed", "error": str(exc)},
                )
            for index in range(min(await labels.count(), 50)):
                text = " ".join((await labels.nth(index).inner_text()).split()).casefold()
                if "язык" in text or "language" in text:
                    await labels.nth(index).click()
                    opened = True
                    break
            if not opened:
                buttons = page.locator("button, [role='button'], [data-a-target]")
                for index in range(min(await buttons.count(), 200)):
                    text = " ".join((await buttons.nth(index).inner_text()).split()).casefold()
                    if len(text) <= 80 and ("язык" in text or "language" in text):
                        await buttons.nth(index).click()
                        opened = True
                        break
            if not opened:
                logger.warning(
                    "parser_language_filter_not_found",
                    extra={"event": "parser_language_filter_not_found"},
                )
                return
            names = [
                name
                for language in languages
                for name in _LANGUAGE_NAMES.get(language, (language,))
            ]
            for name in names:
                labels = page.locator("label", has_text=name)
                if await labels.count():
                    await labels.first.click()
            await page.keyboard.press("Escape")
        except Exception as exc:  # noqa: BLE001 - UI filter is best-effort
            logger.warning(
                "parser_language_filter_failed",
                extra={"event": "parser_language_filter_failed", "error": str(exc)},
            )

    async def _start(self) -> None:
        if self._browser is not None:
            return
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise WebParserError(
                "HTML source needs Playwright: pip install playwright "
                "and python -m playwright install chromium"
            ) from exc
        self._playwright = await async_playwright().start()
        try:
            self._browser = await self._playwright.chromium.launch(headless=True)
            self._context = await self._browser.new_context(
                locale="ru-RU",
                extra_http_headers={"Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8"},
            )
        except Exception as exc:
            await self.close()
            raise WebParserError(f"Chromium could not be started: {exc}") from exc


def clip_from_card(
    card: WebCard,
    *,
    category_name: str,
    language: str,
    now: datetime,
) -> TwitchClip | None:
    """Convert one rendered card into the shared clip model, or skip it."""
    path = urlsplit(card.href).path.strip("/").split("/")
    if "clip" not in path or len(path) < 2:
        return None
    index = path.index("clip")
    slug = path[index + 1] if index + 1 < len(path) else ""
    login = path[index - 1] if index > 0 else ""
    if not slug or not re.fullmatch(r"[A-Za-z0-9_-]+", slug):
        return None

    duration = _parse_duration(card.text)
    views = _parse_views(card.text)
    if duration is None or views is None:
        logger.debug(
            "parser_card_missing_fields",
            extra={"event": "parser_card_missing_fields", "clip_id": slug},
        )
        return None

    creator = _CREATOR_RE.search(card.text)
    creator_login = creator.group(1).lstrip("@") if creator else ""
    created_at = _parse_age(card.text, now=now) or now
    return TwitchClip(
        id=slug,
        url=f"https://www.twitch.tv/{login}/clip/{slug}" if login else card.href,
        embed_url=f"https://clips.twitch.tv/embed?clip={slug}",
        title=_extract_title(card.text, fallback=card.title, login=login) or slug,
        broadcaster_id=login,
        broadcaster_name=login,
        creator_name=creator_login,
        game_id=category_name.casefold(),
        view_count=views,
        created_at=created_at,
        duration=duration,
        thumbnail_url=card.thumbnail_url,
        language=language,
        game_name=category_name,
        broadcaster_login=login,
        creator_login=creator_login,
    )


def _extract_title(text: str, *, fallback: str, login: str) -> str:
    """Prefer the card's own title over the channel link's aria-label."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    duration_index = next(
        (index for index, line in enumerate(lines) if _DURATION_RE.search(line)),
        len(lines),
    )
    for line in lines[:duration_index]:
        lowered = line.casefold()
        if lowered.startswith(("автор клипа", "clipped by")):
            continue
        if lowered == login.casefold() or "просмотр" in lowered or "views" in lowered:
            continue
        if _AGE_RE.search(line):
            continue
        return line[:300]
    return fallback


def _parse_duration(text: str) -> float | None:
    match = _DURATION_RE.search(text)
    if match is None:
        return None
    return float(int(match.group(1)) * 60 + int(match.group(2)))


def _parse_views(text: str) -> int | None:
    match = _VIEWS_RE.search(text)
    if match is None:
        return None
    raw = re.sub(r"[\s\u00a0\u202f]", "", match.group(1))
    if not raw:
        return None
    if raw[-1:].casefold() == "k":
        try:
            return int(float(raw[:-1].replace(",", ".")) * 1000)
        except ValueError:
            return None
    digits = re.sub(r"[.,]", "", raw)
    return int(digits) if digits.isdigit() else None


def _parse_age(text: str, *, now: datetime) -> datetime | None:
    match = _AGE_RE.search(text)
    if match is None:
        return None
    amount = _parse_amount(match.group(1))
    if amount is None:
        return None
    unit = match.group(2).casefold()
    if unit.startswith(("нед", "week")):
        return now - timedelta(weeks=amount)
    if unit.startswith(("мес", "month")):
        return now - timedelta(days=30 * amount)
    if unit.startswith(("час", "hour")):
        return now - timedelta(hours=amount)
    if unit.startswith(("мин", "minute")):
        return now - timedelta(minutes=amount)
    return now - timedelta(days=amount)


def _parse_amount(value: str) -> int | None:
    if value.isdigit():
        return int(value)
    word = value.casefold()
    amounts = {
        "день": 1,
        "дня": 2,
        "дней": 7,
        "day": 1,
        "days": 2,
        "час": 1,
        "часа": 2,
        "часов": 5,
        "hour": 1,
        "hours": 2,
        "неделя": 1,
        "недели": 2,
        "недель": 3,
        "week": 1,
        "weeks": 2,
    }
    return amounts.get(word, 1)


def _slugify(value: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", value.casefold())).strip("-")


def _period_for(lookback_hours: int) -> str | None:
    for hours, name in _PERIOD_FILTERS:
        if lookback_hours <= hours:
            return name
    return None
