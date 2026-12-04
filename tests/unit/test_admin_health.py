from __future__ import annotations

import logging

import pytest

from shorteditor.bot.admin_health import AdminReachability, find_unreachable_admins


class FakeBot:
    def __init__(self, reachable: set[int]) -> None:
        self.reachable = reachable
        self.requested: list[int] = []

    async def get_chat(self, chat_id: int) -> object:
        self.requested.append(chat_id)
        if chat_id not in self.reachable:
            raise RuntimeError("Telegram server says - Bad Request: chat not found")
        return object()


@pytest.mark.asyncio
async def test_find_unreachable_admins_reports_only_failed_chats(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    bot = FakeBot(reachable={111})

    unreachable = await find_unreachable_admins(bot, [111, 222, 333])  # type: ignore[arg-type]

    assert unreachable == (222, 333)
    assert bot.requested == [111, 222, 333]
    per_chat = [r for r in caplog.records if r.event == "admin_chat_unreachable"]
    assert [r.chat_id for r in per_chat] == [222, 333]
    summary = [r for r in caplog.records if r.event == "admin_chats_unreachable_summary"]
    assert len(summary) == 1
    assert summary[0].unreachable == [222, 333]


@pytest.mark.asyncio
async def test_find_unreachable_admins_is_silent_when_everyone_responds(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    bot = FakeBot(reachable={111, 222})

    assert await find_unreachable_admins(bot, [111, 222]) == ()  # type: ignore[arg-type]
    assert not [r for r in caplog.records if r.event.startswith("admin_chat")]


@pytest.mark.asyncio
async def test_reachability_picks_up_admin_who_pressed_start(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Админ нажал Start после запуска — перепроверка включает его без рестарта."""
    caplog.set_level(logging.INFO)
    bot = FakeBot(reachable={111})
    reachability = AdminReachability([111, 222])

    await reachability.refresh(bot)  # type: ignore[arg-type]
    assert reachability.unreachable == {222}
    assert 222 in reachability

    bot.reachable.add(222)
    await reachability.refresh(bot)  # type: ignore[arg-type]

    assert reachability.unreachable == set()
    assert 222 not in reachability
    assert any(record.event == "admin_chat_reachable" for record in caplog.records)


@pytest.mark.asyncio
async def test_reachability_does_not_repeat_startup_warnings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    bot = FakeBot(reachable={111})
    reachability = AdminReachability([111, 222])

    await reachability.refresh(bot)  # type: ignore[arg-type]
    first = len([r for r in caplog.records if r.event == "admin_chat_unreachable"])
    await reachability.refresh(bot)  # type: ignore[arg-type]
    second = len([r for r in caplog.records if r.event == "admin_chat_unreachable"])

    assert first == 1
    assert second == 1
