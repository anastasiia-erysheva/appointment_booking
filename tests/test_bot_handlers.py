import asyncio
from unittest.mock import AsyncMock, MagicMock

from aiogram.types import CallbackQuery, Message

from appointment_booking.bot.api_client import ApiClientError, Doctor
from appointment_booking.bot.handlers import (
    DOCTORS_PER_PAGE,
    PageNavigationTracker,
    build_doctors_keyboard,
    on_doctors_page,
)


def _make_doctors(count: int, *, start_id: int = 1) -> list[Doctor]:
    return [
        Doctor(
            doctor_id=idx,
            name=f"Doctor {idx}",
            specialty=f"Specialty {idx}",
        )
        for idx in range(start_id, start_id + count)
    ]


def _make_callback(
    data: str,
    *,
    chat_id: int = 100,
    message_id: int = 200,
) -> tuple[AsyncMock, AsyncMock]:
    message = AsyncMock(spec=Message)
    message.chat = MagicMock(id=chat_id)
    message.message_id = message_id
    message.answer = AsyncMock()
    message.edit_reply_markup = AsyncMock()
    message.edit_text = AsyncMock()

    callback = AsyncMock(spec=CallbackQuery)
    callback.data = data
    callback.message = message
    callback.answer = AsyncMock()
    return callback, message


def test_build_doctors_keyboard_single_page_has_no_navigation() -> None:
    doctors = _make_doctors(3)
    keyboard = build_doctors_keyboard(doctors, page=0, has_next=False)

    assert len(keyboard.inline_keyboard) == 3
    assert [row[0].callback_data for row in keyboard.inline_keyboard] == [
        "doctor:1",
        "doctor:2",
        "doctor:3",
    ]


def test_build_doctors_keyboard_navigation_buttons() -> None:
    first_page = build_doctors_keyboard(
        _make_doctors(10, start_id=1),
        page=0,
        has_next=True,
    )
    first_buttons = [btn for row in first_page.inline_keyboard for btn in row]
    assert len(first_buttons) <= 100
    assert [
        (btn.text, btn.callback_data) for btn in first_page.inline_keyboard[-1]
    ] == [("Next", "doctors_page:1")]

    middle_page = build_doctors_keyboard(
        _make_doctors(10, start_id=51),
        page=5,
        has_next=True,
    )
    assert [
        (btn.text, btn.callback_data) for btn in middle_page.inline_keyboard[-1]
    ] == [
        ("Previous", "doctors_page:4"),
        ("Next", "doctors_page:6"),
    ]

    last_page = build_doctors_keyboard(
        _make_doctors(5, start_id=101),
        page=10,
        has_next=False,
    )
    assert len(last_page.inline_keyboard) == 6
    assert [(btn.text, btn.callback_data) for btn in last_page.inline_keyboard[-1]] == [
        ("Previous", "doctors_page:9")
    ]


async def test_on_doctors_page_handles_over_100_doctors_with_limit_plus_one() -> None:
    all_doctors = _make_doctors(105)
    events: list[str] = []
    seen_queries: list[tuple[int, int]] = []

    api_client = AsyncMock()

    async def fake_get_doctors_page(*, limit: int, offset: int = 0) -> list[Doctor]:
        events.append("fetch")
        seen_queries.append((limit, offset))
        return all_doctors[offset : offset + limit]

    api_client.get_doctors_page.side_effect = fake_get_doctors_page
    tracker = PageNavigationTracker()

    callback, message = _make_callback("doctors_page:10")

    async def fake_answer(*args: object, **kwargs: object) -> None:
        events.append("answer")

    callback.answer.side_effect = fake_answer

    await on_doctors_page(callback, api_client, nav_tracker=tracker)

    assert events == ["answer", "fetch"]
    assert seen_queries == [(DOCTORS_PER_PAGE + 1, 100)]
    message.edit_reply_markup.assert_awaited_once()

    reply_markup = message.edit_reply_markup.call_args.kwargs["reply_markup"]
    all_buttons = [btn for row in reply_markup.inline_keyboard for btn in row]
    assert len(all_buttons) <= 100
    assert reply_markup.inline_keyboard[0][0].callback_data == "doctor:101"
    assert reply_markup.inline_keyboard[-2][0].callback_data == "doctor:105"
    assert [
        (btn.text, btn.callback_data) for btn in reply_markup.inline_keyboard[-1]
    ] == [("Previous", "doctors_page:9")]


async def test_on_doctors_page_discards_stale_response() -> None:
    all_doctors = _make_doctors(35)
    release_first_request = asyncio.Event()
    first_request_started = asyncio.Event()

    api_client = AsyncMock()

    async def fake_get_doctors_page(*, limit: int, offset: int = 0) -> list[Doctor]:
        if offset == 10:
            first_request_started.set()
            await release_first_request.wait()
        return all_doctors[offset : offset + limit]

    api_client.get_doctors_page.side_effect = fake_get_doctors_page
    tracker = PageNavigationTracker()

    cb1, message = _make_callback("doctors_page:1", chat_id=10, message_id=20)
    cb2, _ = _make_callback("doctors_page:2", chat_id=10, message_id=20)
    cb2.message = message

    task1 = asyncio.create_task(on_doctors_page(cb1, api_client, nav_tracker=tracker))
    try:
        await asyncio.wait_for(first_request_started.wait(), timeout=2.0)
        await on_doctors_page(cb2, api_client, nav_tracker=tracker)
    finally:
        release_first_request.set()
        await task1

    assert message.edit_reply_markup.await_count == 1
    reply_markup = message.edit_reply_markup.call_args.kwargs["reply_markup"]
    assert reply_markup.inline_keyboard[0][0].callback_data == "doctor:21"
    assert not tracker._latest


async def test_on_doctors_page_records_token_before_callback_answer() -> None:
    all_doctors = _make_doctors(35)
    release_first_answer = asyncio.Event()
    first_answer_started = asyncio.Event()

    api_client = AsyncMock()

    async def fake_get_doctors_page(*, limit: int, offset: int = 0) -> list[Doctor]:
        return all_doctors[offset : offset + limit]

    api_client.get_doctors_page.side_effect = fake_get_doctors_page
    tracker = PageNavigationTracker()

    cb1, message = _make_callback("doctors_page:1", chat_id=10, message_id=20)
    cb2, _ = _make_callback("doctors_page:2", chat_id=10, message_id=20)
    cb2.message = message

    async def slow_answer() -> None:
        first_answer_started.set()
        await release_first_answer.wait()

    cb1.answer.side_effect = slow_answer

    task1 = asyncio.create_task(on_doctors_page(cb1, api_client, nav_tracker=tracker))
    try:
        await asyncio.wait_for(first_answer_started.wait(), timeout=2.0)
        await on_doctors_page(cb2, api_client, nav_tracker=tracker)
    finally:
        release_first_answer.set()
        await task1

    assert message.edit_reply_markup.await_count == 1
    reply_markup = message.edit_reply_markup.call_args.kwargs["reply_markup"]
    assert reply_markup.inline_keyboard[0][0].callback_data == "doctor:21"
    assert not tracker._latest


async def test_on_doctors_page_api_error_acknowledges_first_and_sends_message() -> None:
    api_client = AsyncMock()
    api_client.get_doctors_page.side_effect = ApiClientError("Backend error")
    tracker = PageNavigationTracker()

    callback, message = _make_callback("doctors_page:1")

    await on_doctors_page(callback, api_client, nav_tracker=tracker)

    callback.answer.assert_awaited_once_with()
    message.answer.assert_awaited_once()
    assert "temporarily unavailable" in message.answer.call_args.args[0].lower()
    message.edit_reply_markup.assert_not_awaited()
