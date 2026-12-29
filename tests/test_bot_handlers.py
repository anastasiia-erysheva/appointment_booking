import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery
from aiogram.types import (
    CallbackQuery,
    Chat,
    Contact,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    User,
)

from appointment_booking.bot.api_client import (
    ApiClientError,
    Booking,
    BookingConflictError,
    BookingForbiddenError,
    BookingRequest,
    BookingValidationError,
    Doctor,
    Patient,
    Service,
    Slot,
)
from appointment_booking.bot.handlers import (
    ACTION_BACK,
    ACTION_CANCEL,
    ACTION_CONFIRM,
    BOOKING_IN_PROGRESS_TEXT,
    CANCEL_OUTCOME_UNKNOWN_TEXT,
    DOCTORS_PER_PAGE,
    MY_BOOKING_BACK,
    MY_BOOKING_CANCEL_CONFIRM_PREFIX,
    MY_BOOKING_CANCEL_PREFIX,
    MY_BOOKINGS_PAGE_PREFIX,
    MY_BOOKINGS_PER_PAGE,
    NO_BOOKINGS_TEXT,
    OUTDATED_MENU_TEXT,
    SHARE_CONTACT_BUTTON_TEXT,
    SLOTS_PAGE_PREFIX,
    SLOTS_PER_PAGE,
    TELEGRAM_MESSAGE_LIMIT,
    UNAVAILABLE_TEXT,
    PageNavigationTracker,
    UserLockManager,
    build_booking_router,
    build_doctors_keyboard,
    cmd_cancel,
    cmd_my_bookings,
    cmd_start,
    format_bookings_list,
    on_booking_back,
    on_booking_cancel,
    on_booking_confirm,
    on_contact_entered,
    on_doctor_selected,
    on_doctors_page,
    on_my_booking_back,
    on_my_booking_cancel_confirm,
    on_my_booking_cancel_prompt,
    on_my_bookings_page,
    on_name_entered,
    on_phone_entered,
    on_service_selected,
    on_slot_selected,
    on_slots_page,
)
from appointment_booking.bot.states import BookingStates


def _make_doctors(count: int, *, start_id: int = 1) -> list[Doctor]:
    return [
        Doctor(
            doctor_id=idx,
            name=f"Doctor {idx}",
            specialty=f"Specialty {idx}",
        )
        for idx in range(start_id, start_id + count)
    ]


def _make_services(count: int, *, start_id: int = 1) -> list[Service]:
    return [
        Service(
            service_id=idx,
            name=f"Service {idx}",
            duration_minutes=30,
            price=1000 * idx,
        )
        for idx in range(start_id, start_id + count)
    ]


def _make_slots(
    count: int,
    *,
    doctor_id: int = 1,
    start_id: int = 1,
) -> list[Slot]:
    base = datetime(2027, 1, 10, 9, 0, tzinfo=UTC)
    return [
        Slot(
            slot_id=idx,
            doctor_id=doctor_id,
            room_number="101",
            start_time=base + timedelta(minutes=30 * (idx - start_id)),
            end_time=base + timedelta(minutes=30 * (idx - start_id + 1)),
            status="free",
        )
        for idx in range(start_id, start_id + count)
    ]


def _make_state(*, chat_id: int = 100, user_id: int = 42) -> FSMContext:
    storage = MemoryStorage()
    return FSMContext(
        storage=storage,
        key=StorageKey(bot_id=1, chat_id=chat_id, user_id=user_id),
    )


def _make_message(
    text: str = "",
    *,
    chat_id: int = 100,
    message_id: int = 200,
    user_id: int = 42,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> AsyncMock:
    message = AsyncMock(spec=Message)
    message.text = text
    message.chat = MagicMock(id=chat_id, type="private")
    message.from_user = MagicMock(id=user_id)
    message.message_id = message_id
    message.reply_markup = reply_markup
    message.answer = AsyncMock(return_value=MagicMock(message_id=message_id))
    message.edit_reply_markup = AsyncMock()
    message.edit_text = AsyncMock()
    return message


def _make_callback(
    data: str,
    *,
    chat_id: int = 100,
    message_id: int = 200,
    user_id: int = 42,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> tuple[AsyncMock, AsyncMock]:
    message = _make_message(
        chat_id=chat_id,
        message_id=message_id,
        reply_markup=reply_markup,
    )

    callback = AsyncMock(spec=CallbackQuery)
    callback.data = data
    callback.message = message
    callback.from_user = MagicMock(id=user_id)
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
    state = _make_state()
    await state.set_state(BookingStates.choosing_doctor)
    await state.update_data(flow_message_id=message.message_id)

    async def fake_answer(*args: object, **kwargs: object) -> None:
        events.append("answer")

    callback.answer.side_effect = fake_answer

    await on_doctors_page(callback, api_client, state, nav_tracker=tracker)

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
    state = _make_state(chat_id=10)
    await state.set_state(BookingStates.choosing_doctor)
    await state.update_data(flow_message_id=20)

    task1 = asyncio.create_task(
        on_doctors_page(cb1, api_client, state, nav_tracker=tracker)
    )
    try:
        await asyncio.wait_for(first_request_started.wait(), timeout=2.0)
        await on_doctors_page(cb2, api_client, state, nav_tracker=tracker)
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
    state = _make_state(chat_id=10)
    await state.set_state(BookingStates.choosing_doctor)
    await state.update_data(flow_message_id=20)

    async def slow_answer() -> None:
        first_answer_started.set()
        await release_first_answer.wait()

    cb1.answer.side_effect = slow_answer

    task1 = asyncio.create_task(
        on_doctors_page(cb1, api_client, state, nav_tracker=tracker)
    )
    try:
        await asyncio.wait_for(first_answer_started.wait(), timeout=2.0)
        await on_doctors_page(cb2, api_client, state, nav_tracker=tracker)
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
    state = _make_state()
    await state.set_state(BookingStates.choosing_doctor)
    await state.update_data(flow_message_id=message.message_id)

    await on_doctors_page(callback, api_client, state, nav_tracker=tracker)

    callback.answer.assert_awaited_once_with()
    message.answer.assert_awaited_once()
    assert "temporarily unavailable" in message.answer.call_args.args[0].lower()
    message.edit_reply_markup.assert_not_awaited()


async def test_full_booking_flow_multiple_services() -> None:
    doctors = _make_doctors(2)
    services = _make_services(2)
    slots = _make_slots(2, doctor_id=1, start_id=10)
    booking = Booking(
        slot_id=10,
        doctor_id=1,
        service_id=2,
        patient_id=7,
        room_number="101",
        start_time=slots[0].start_time,
        end_time=slots[0].end_time,
        status="booked",
        cancel_token="tok_123",
        doctor=doctors[0],
        service=services[1],
        patient=Patient(patient_id=7, name="Jane Doe", telephone="+905551234567"),
    )

    api_client = AsyncMock()
    api_client.get_doctors_page.return_value = doctors
    api_client.get_doctor_services.return_value = services
    api_client.get_doctor_slots_page.return_value = slots
    api_client.create_booking.return_value = booking

    state = _make_state(user_id=777)
    tracker = PageNavigationTracker()
    in_flight: set[int] = set()

    # 1. /start
    start_msg = _make_message("/start")
    await cmd_start(start_msg, api_client, state)
    assert await state.get_state() == BookingStates.choosing_doctor.state
    doctors_markup = start_msg.answer.call_args.kwargs["reply_markup"]

    # 2. Choose doctor -> shows 2 services
    cb_doc, doc_msg = _make_callback(
        "doctor:1", user_id=777, reply_markup=doctors_markup
    )
    await on_doctor_selected(cb_doc, api_client, state, nav_tracker=tracker)
    assert await state.get_state() == BookingStates.choosing_service.state
    services_markup = doc_msg.edit_text.call_args.kwargs["reply_markup"]

    # 3. Choose service -> shows free slots
    cb_srv, srv_msg = _make_callback(
        "service:2", user_id=777, reply_markup=services_markup
    )
    await on_service_selected(cb_srv, api_client, state, nav_tracker=tracker)
    assert await state.get_state() == BookingStates.choosing_slot.state
    slots_markup = srv_msg.edit_text.call_args.kwargs["reply_markup"]

    # 4. Choose slot -> asks for name
    cb_slot, _ = _make_callback("slot:10", user_id=777, reply_markup=slots_markup)
    await on_slot_selected(cb_slot, state)
    assert await state.get_state() == BookingStates.entering_name.state

    # 5. Enter name -> asks for phone
    name_msg = _make_message("  Jane Doe  ")
    await on_name_entered(name_msg, state)
    assert await state.get_state() == BookingStates.entering_phone.state

    # 6. Enter phone (with formatting) -> shows summary
    phone_msg = _make_message("+90 (555) 123-45-67")
    await on_phone_entered(phone_msg, state)
    assert await state.get_state() == BookingStates.confirming.state
    assert "+905551234567" in phone_msg.answer.call_args.args[0]

    # 7. Confirm booking -> calls POST /bookings with telegram_id and clears state
    cb_confirm, confirm_msg = _make_callback(ACTION_CONFIRM, user_id=777)
    await on_booking_confirm(
        cb_confirm, api_client, state, in_flight_bookings=in_flight
    )

    api_client.create_booking.assert_awaited_once_with(
        BookingRequest(
            slot_id=10,
            service_id=2,
            patient_name="Jane Doe",
            telephone="+905551234567",
            telegram_id="777",
        )
    )
    assert await state.get_state() is None
    assert not in_flight
    confirmed_text = confirm_msg.edit_text.call_args.args[0]
    assert "confirmed" in confirmed_text.lower()
    assert "101" in confirmed_text


async def test_single_service_auto_selected_and_back_returns_to_doctors() -> None:
    doctors = _make_doctors(2)
    services = _make_services(1)
    slots = _make_slots(2, doctor_id=1)

    api_client = AsyncMock()
    api_client.get_doctor_services.return_value = services
    api_client.get_doctor_slots_page.return_value = slots
    api_client.get_doctors_page.return_value = doctors

    state = _make_state()
    await state.set_state(BookingStates.choosing_doctor)
    await state.update_data(flow_message_id=200)
    tracker = PageNavigationTracker()

    cb_doc, _ = _make_callback("doctor:1", message_id=200)
    await on_doctor_selected(cb_doc, api_client, state, nav_tracker=tracker)

    assert await state.get_state() == BookingStates.choosing_slot.state
    data = await state.get_data()
    assert data["service_id"] == 1
    assert data["service_auto_selected"] is True

    cb_back, back_msg = _make_callback(ACTION_BACK)
    await on_booking_back(cb_back, api_client, state, nav_tracker=tracker)

    assert await state.get_state() == BookingStates.choosing_doctor.state
    assert "choose a doctor" in back_msg.edit_text.call_args.args[0].lower()


async def test_no_free_slots_shows_english_message_with_back_cancel() -> None:
    api_client = AsyncMock()
    api_client.get_doctor_slots_page.return_value = []

    state = _make_state()
    await state.set_state(BookingStates.choosing_service)
    await state.update_data(doctor_id=1, doctor_label="Doctor 1")
    tracker = PageNavigationTracker()

    cb_srv, srv_msg = _make_callback("service:2")
    await on_service_selected(cb_srv, api_client, state, nav_tracker=tracker)

    assert await state.get_state() == BookingStates.choosing_slot.state
    text = srv_msg.edit_text.call_args.args[0]
    assert "no available slots" in text.lower()
    markup = srv_msg.edit_text.call_args.kwargs["reply_markup"]
    assert [btn.callback_data for btn in markup.inline_keyboard[-1]] == [
        ACTION_BACK,
        ACTION_CANCEL,
    ]


async def test_on_slots_page_pagination_and_stale_discard() -> None:
    all_slots = _make_slots(25, doctor_id=1, start_id=1)
    release_first = asyncio.Event()
    first_started = asyncio.Event()

    api_client = AsyncMock()

    async def fake_slots(
        doctor_id: int, *, limit: int, offset: int = 0, only_free: bool = True
    ) -> list[Slot]:
        assert doctor_id == 1
        assert limit == SLOTS_PER_PAGE + 1
        if offset == 10:
            first_started.set()
            await release_first.wait()
        return all_slots[offset : offset + limit]

    api_client.get_doctor_slots_page.side_effect = fake_slots

    state = _make_state()
    await state.set_state(BookingStates.choosing_slot)
    await state.update_data(
        doctor_id=1, doctor_label="Doctor 1", service_label="Service 1"
    )
    tracker = PageNavigationTracker()

    cb1, message = _make_callback("slots_page:1", chat_id=10, message_id=20)
    cb2, _ = _make_callback("slots_page:2", chat_id=10, message_id=20)
    cb2.message = message

    task1 = asyncio.create_task(
        on_slots_page(cb1, api_client, state, nav_tracker=tracker)
    )
    try:
        await asyncio.wait_for(first_started.wait(), timeout=2.0)
        await on_slots_page(cb2, api_client, state, nav_tracker=tracker)
    finally:
        release_first.set()
        await task1

    assert message.edit_text.await_count == 1
    markup = message.edit_text.call_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].callback_data == "slot:21"
    assert not tracker._latest


async def test_validation_rejects_invalid_name_and_phone() -> None:
    state = _make_state()
    await state.set_state(BookingStates.entering_name)

    bad_name = _make_message("12345")
    await on_name_entered(bad_name, state)
    assert await state.get_state() == BookingStates.entering_name.state
    assert "valid name" in bad_name.answer.call_args.args[0].lower()

    await state.set_state(BookingStates.entering_phone)
    bad_phone = _make_message("89991234567")
    await on_phone_entered(bad_phone, state)
    assert await state.get_state() == BookingStates.entering_phone.state
    assert "e.164" in bad_phone.answer.call_args.args[0].lower()


async def test_cancel_button_and_command_clear_state() -> None:
    state = _make_state()
    await state.set_state(BookingStates.entering_phone)
    await state.update_data(doctor_id=1)

    cb_cancel, cancel_msg = _make_callback(ACTION_CANCEL)
    await on_booking_cancel(cb_cancel, state)
    assert await state.get_state() is None
    assert await state.get_data() == {}
    assert "cancelled" in cancel_msg.edit_text.call_args.args[0].lower()

    await state.set_state(BookingStates.entering_name)
    cmd_msg = _make_message("/cancel")
    await cmd_cancel(cmd_msg, state)
    assert await state.get_state() is None
    assert "cancelled" in cmd_msg.answer.call_args.args[0].lower()


async def test_confirm_409_slot_taken_clears_slot_id_and_reloads_slots() -> None:
    api_client = AsyncMock()
    api_client.create_booking.side_effect = BookingConflictError(
        "conflict", error_code="slot_taken"
    )
    api_client.get_doctor_slots_page.return_value = _make_slots(
        2, doctor_id=1, start_id=50
    )

    state = _make_state()
    await state.set_state(BookingStates.confirming)
    await state.update_data(
        doctor_id=1,
        doctor_label="Doctor 1",
        service_id=2,
        service_label="Service 2",
        slot_id=10,
        slot_label="Jan 10, 12:00-12:30",
        patient_name="Jane Doe",
        telephone="+905551234567",
        confirm_message_id=200,
    )

    cb, msg = _make_callback(ACTION_CONFIRM, message_id=200)
    await on_booking_confirm(cb, api_client, state, in_flight_bookings=set())

    assert await state.get_state() == BookingStates.choosing_slot.state
    data = await state.get_data()
    assert data["slot_id"] is None
    assert data["slot_label"] is None
    assert "just taken" in msg.edit_text.call_args.args[0].lower()
    api_client.get_doctor_slots_page.assert_awaited_once()


async def test_confirm_422_slot_in_past_clears_slot_id_and_reloads_slots() -> None:
    api_client = AsyncMock()
    api_client.create_booking.side_effect = BookingValidationError(
        "past", error_code="slot_in_past"
    )
    api_client.get_doctor_slots_page.return_value = _make_slots(
        1, doctor_id=1, start_id=60
    )

    state = _make_state()
    await state.set_state(BookingStates.confirming)
    await state.update_data(
        doctor_id=1,
        doctor_label="Doctor 1",
        service_id=2,
        service_label="Service 2",
        slot_id=10,
        slot_label="Jan 10, 12:00-12:30",
        patient_name="Jane Doe",
        telephone="+905551234567",
        confirm_message_id=200,
    )

    cb, msg = _make_callback(ACTION_CONFIRM, message_id=200)
    await on_booking_confirm(cb, api_client, state, in_flight_bookings=set())

    assert await state.get_state() == BookingStates.choosing_slot.state
    data = await state.get_data()
    assert data["slot_id"] is None
    assert data["slot_label"] is None
    assert "already passed" in msg.edit_text.call_args.args[0].lower()


async def test_confirm_409_telegram_conflict_returns_to_phone_step() -> None:
    api_client = AsyncMock()
    api_client.create_booking.side_effect = BookingConflictError(
        "conflict", error_code="patient_telegram_conflict"
    )

    state = _make_state()
    await state.set_state(BookingStates.confirming)
    await state.update_data(
        doctor_id=1,
        service_id=2,
        slot_id=10,
        patient_name="Jane Doe",
        telephone="+905551234567",
        confirm_message_id=200,
    )

    cb, msg = _make_callback(ACTION_CONFIRM, message_id=200)
    await on_booking_confirm(cb, api_client, state, in_flight_bookings=set())

    assert await state.get_state() == BookingStates.entering_phone.state
    assert "already linked" in msg.edit_text.call_args.args[0].lower()


async def test_confirm_double_click_is_ignored_with_callback_answer() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    slots = _make_slots(1, doctor_id=1, start_id=10)
    booking = Booking(
        slot_id=10,
        doctor_id=1,
        service_id=2,
        patient_id=7,
        room_number="101",
        start_time=slots[0].start_time,
        end_time=slots[0].end_time,
        status="booked",
        doctor=Doctor(doctor_id=1, name="Doctor 1", specialty="Spec"),
        service=Service(service_id=2, name="Service 2", duration_minutes=30, price=500),
        patient=Patient(patient_id=7, name="Jane Doe", telephone="+905551234567"),
    )

    api_client = AsyncMock()

    async def slow_create(payload: BookingRequest) -> Booking:
        started.set()
        await release.wait()
        return booking

    api_client.create_booking.side_effect = slow_create

    state = _make_state(user_id=55)
    await state.set_state(BookingStates.confirming)
    await state.update_data(
        doctor_id=1,
        service_id=2,
        slot_id=10,
        patient_name="Jane Doe",
        telephone="+905551234567",
        confirm_message_id=200,
    )
    in_flight: set[int] = set()

    cb1, _ = _make_callback(ACTION_CONFIRM, user_id=55, message_id=200)
    cb2, _ = _make_callback(ACTION_CONFIRM, user_id=55, message_id=200)

    task1 = asyncio.create_task(
        on_booking_confirm(cb1, api_client, state, in_flight_bookings=in_flight)
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=2.0)
        await on_booking_confirm(cb2, api_client, state, in_flight_bookings=in_flight)
    finally:
        release.set()
        await task1

    api_client.create_booking.assert_awaited_once()
    cb2.answer.assert_awaited_once_with(BOOKING_IN_PROGRESS_TEXT)
    assert not in_flight


async def test_on_slot_selected_rejects_stale_message_and_unlisted_slot() -> None:
    state = _make_state()
    await state.set_state(BookingStates.choosing_slot)
    await state.update_data(
        doctor_id=2,
        service_id=5,
        flow_message_id=300,
        visible_slot_ids=[20, 21],
    )

    # Stale slot message from earlier doctor A (message_id=200)
    cb_old, msg_old = _make_callback("slot:20", message_id=200)
    await on_slot_selected(cb_old, state)
    cb_old.answer.assert_awaited_once_with(OUTDATED_MENU_TEXT)
    assert await state.get_state() == BookingStates.choosing_slot.state
    msg_old.edit_text.assert_not_awaited()

    # Slot ID not present in visible_slot_ids even on current message
    cb_unlisted, msg_unlisted = _make_callback("slot:10", message_id=300)
    await on_slot_selected(cb_unlisted, state)
    cb_unlisted.answer.assert_awaited_once_with(OUTDATED_MENU_TEXT)
    assert await state.get_state() == BookingStates.choosing_slot.state
    msg_unlisted.edit_text.assert_not_awaited()


async def test_in_flight_booking_blocks_start_cancel_and_back() -> None:
    api_client = AsyncMock()
    state = _make_state(user_id=55)
    await state.set_state(BookingStates.confirming)
    await state.update_data(doctor_id=1, flow_message_id=200)
    tracker = PageNavigationTracker()
    in_flight = {55}

    start_msg = _make_message("/start", user_id=55)
    await cmd_start(
        start_msg,
        api_client,
        state,
        nav_tracker=tracker,
        in_flight_bookings=in_flight,
    )
    start_msg.answer.assert_awaited_once_with(BOOKING_IN_PROGRESS_TEXT)
    api_client.get_doctors_page.assert_not_awaited()
    assert await state.get_state() == BookingStates.confirming.state

    cancel_msg = _make_message("/cancel", user_id=55)
    await cmd_cancel(
        cancel_msg,
        state,
        nav_tracker=tracker,
        in_flight_bookings=in_flight,
    )
    cancel_msg.answer.assert_awaited_once_with(BOOKING_IN_PROGRESS_TEXT)
    assert await state.get_state() == BookingStates.confirming.state

    cb_cancel, _ = _make_callback(ACTION_CANCEL, user_id=55)
    await on_booking_cancel(
        cb_cancel,
        state,
        nav_tracker=tracker,
        in_flight_bookings=in_flight,
    )
    cb_cancel.answer.assert_awaited_once_with(BOOKING_IN_PROGRESS_TEXT)
    assert await state.get_state() == BookingStates.confirming.state

    cb_back, _ = _make_callback(ACTION_BACK, user_id=55, message_id=200)
    await on_booking_back(
        cb_back,
        api_client,
        state,
        nav_tracker=tracker,
        in_flight_bookings=in_flight,
    )
    cb_back.answer.assert_awaited_once_with(BOOKING_IN_PROGRESS_TEXT)
    assert await state.get_state() == BookingStates.confirming.state


async def test_cancel_invalidates_pending_navigation_response() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    api_client = AsyncMock()

    async def slow_services(doctor_id: int) -> list[Service]:
        started.set()
        await release.wait()
        return _make_services(2)

    api_client.get_doctor_services.side_effect = slow_services

    state = _make_state(chat_id=100, user_id=42)
    await state.set_state(BookingStates.choosing_doctor)
    await state.update_data(flow_message_id=200)
    tracker = PageNavigationTracker()

    cb_doc, doc_msg = _make_callback("doctor:1", chat_id=100, message_id=200)
    task = asyncio.create_task(
        on_doctor_selected(cb_doc, api_client, state, nav_tracker=tracker)
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=2.0)
        cancel_msg = _make_message("/cancel", chat_id=100, user_id=42)
        await cmd_cancel(cancel_msg, state, nav_tracker=tracker)
    finally:
        release.set()
        await task

    assert await state.get_state() is None
    assert await state.get_data() == {}
    doc_msg.edit_text.assert_not_awaited()


async def test_stale_confirm_and_back_messages_are_rejected() -> None:
    api_client = AsyncMock()
    state = _make_state()
    await state.set_state(BookingStates.confirming)
    await state.update_data(
        doctor_id=1,
        service_id=2,
        slot_id=10,
        patient_name="Jane Doe",
        telephone="+905551234567",
        flow_message_id=502,
        confirm_message_id=502,
    )
    tracker = PageNavigationTracker()

    cb_old_confirm, _ = _make_callback(ACTION_CONFIRM, message_id=501)
    await on_booking_confirm(
        cb_old_confirm, api_client, state, in_flight_bookings=set()
    )
    cb_old_confirm.answer.assert_awaited_once_with(OUTDATED_MENU_TEXT)
    api_client.create_booking.assert_not_awaited()

    cb_old_back, _ = _make_callback(ACTION_BACK, message_id=500)
    await on_booking_back(cb_old_back, api_client, state, nav_tracker=tracker)
    cb_old_back.answer.assert_awaited_once_with(OUTDATED_MENU_TEXT)
    assert await state.get_state() == BookingStates.confirming.state


async def test_confirm_409_slot_taken_reload_failure_leaves_recovery_state() -> None:
    api_client = AsyncMock()
    api_client.create_booking.side_effect = BookingConflictError(
        "conflict", error_code="slot_taken"
    )
    api_client.get_doctor_slots_page.side_effect = ApiClientError("down")

    state = _make_state()
    await state.set_state(BookingStates.confirming)
    await state.update_data(
        doctor_id=1,
        doctor_label="Doctor 1",
        service_id=2,
        service_label="Service 2",
        slot_id=10,
        slot_label="Jan 10, 12:00-12:30",
        patient_name="Jane Doe",
        telephone="+905551234567",
        flow_message_id=200,
        confirm_message_id=200,
    )

    cb, msg = _make_callback(ACTION_CONFIRM, message_id=200)
    await on_booking_confirm(cb, api_client, state, in_flight_bookings=set())

    assert await state.get_state() == BookingStates.choosing_slot.state
    data = await state.get_data()
    assert data["slot_id"] is None
    assert data["confirm_message_id"] is None
    msg.edit_text.assert_awaited_once()
    markup = msg.edit_text.call_args.kwargs["reply_markup"]
    assert [btn.callback_data for btn in markup.inline_keyboard[-1]] == [
        ACTION_BACK,
        ACTION_CANCEL,
    ]


async def test_confirm_clears_state_before_receipt_edit_and_falls_back_to_answer() -> (
    None
):
    slots = _make_slots(1, doctor_id=1, start_id=10)
    booking = Booking(
        slot_id=10,
        doctor_id=1,
        service_id=2,
        patient_id=7,
        room_number="101",
        start_time=slots[0].start_time,
        end_time=slots[0].end_time,
        status="booked",
        doctor=Doctor(doctor_id=1, name="Doctor 1", specialty="Spec"),
        service=Service(service_id=2, name="Service 2", duration_minutes=30, price=500),
        patient=Patient(patient_id=7, name="Jane Doe", telephone="+905551234567"),
    )
    api_client = AsyncMock()
    api_client.create_booking.return_value = booking

    state = _make_state()
    await state.set_state(BookingStates.confirming)
    await state.update_data(
        doctor_id=1,
        service_id=2,
        slot_id=10,
        patient_name="Jane Doe",
        telephone="+905551234567",
        confirm_message_id=200,
    )

    cb, msg = _make_callback(ACTION_CONFIRM, message_id=200)
    msg.edit_text.side_effect = TelegramBadRequest(
        method=AnswerCallbackQuery(callback_query_id="1"),
        message="message can't be edited",
    )

    await on_booking_confirm(cb, api_client, state, in_flight_bookings=set())

    assert await state.get_state() is None
    msg.answer.assert_awaited_once()
    assert "confirmed" in msg.answer.call_args.args[0].lower()


async def test_booking_router_restricts_to_private_chats() -> None:
    router = build_booking_router()

    private_msg = _make_message("/start")
    private_msg.chat.type = "private"
    group_msg = _make_message("/start")
    group_msg.chat.type = "group"

    assert (await router.message.check_root_filters(private_msg))[0] is True
    assert (await router.message.check_root_filters(group_msg))[0] is False

    private_cb, private_cb_msg = _make_callback("doctor:1")
    private_cb_msg.chat.type = "private"
    group_cb, group_cb_msg = _make_callback("doctor:1")
    group_cb_msg.chat.type = "supergroup"

    assert (await router.callback_query.check_root_filters(private_cb))[0] is True
    assert (await router.callback_query.check_root_filters(group_cb))[0] is False


async def test_slot_selection_invalidates_pending_slots_page_request() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    api_client = AsyncMock()

    async def slow_slots(
        doctor_id: int, *, limit: int, offset: int = 0, only_free: bool = True
    ) -> list[Slot]:
        started.set()
        await release.wait()
        return _make_slots(2, doctor_id=doctor_id, start_id=30)

    api_client.get_doctor_slots_page.side_effect = slow_slots

    state = _make_state(chat_id=100, user_id=42)
    await state.set_state(BookingStates.choosing_slot)
    await state.update_data(
        doctor_id=1,
        doctor_label="Doctor 1",
        service_id=2,
        service_label="Service 2",
        flow_message_id=200,
        visible_slot_ids=[10, 11],
    )
    tracker = PageNavigationTracker()

    cb_page, page_msg = _make_callback("slots_page:1", chat_id=100, message_id=200)
    cb_slot, _ = _make_callback("slot:10", chat_id=100, message_id=200)

    task = asyncio.create_task(
        on_slots_page(cb_page, api_client, state, nav_tracker=tracker)
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=2.0)
        await on_slot_selected(cb_slot, state, nav_tracker=tracker)
    finally:
        release.set()
        await task

    assert await state.get_state() == BookingStates.entering_name.state
    page_msg.edit_text.assert_not_awaited()


async def test_stale_doctor_and_pagination_callbacks_rejected_after_cancel_and_start() -> (
    None
):
    api_client = AsyncMock()
    api_client.get_doctors_page.return_value = _make_doctors(2)
    tracker = PageNavigationTracker()
    state = _make_state(chat_id=100, user_id=42)

    # Start session 1 -> flow_message_id = 200
    start1 = _make_message("/start", chat_id=100, message_id=200, user_id=42)
    await cmd_start(start1, api_client, state, nav_tracker=tracker)

    # Cancel clears state -> old doctor & page callbacks must be rejected
    cancel_msg = _make_message("/cancel", chat_id=100, message_id=201, user_id=42)
    await cmd_cancel(cancel_msg, state, nav_tracker=tracker)

    cb_doc_cancelled, _ = _make_callback("doctor:1", chat_id=100, message_id=200)
    await on_doctor_selected(cb_doc_cancelled, api_client, state, nav_tracker=tracker)
    cb_doc_cancelled.answer.assert_awaited_once_with(OUTDATED_MENU_TEXT)
    api_client.get_doctor_services.assert_not_awaited()

    cb_page_cancelled, _ = _make_callback("doctors_page:1", chat_id=100, message_id=200)
    await on_doctors_page(cb_page_cancelled, api_client, state, nav_tracker=tracker)
    cb_page_cancelled.answer.assert_awaited_once_with(OUTDATED_MENU_TEXT)

    # Start session 2 -> flow_message_id = 300; callbacks from 200 must be rejected
    start2 = _make_message("/start", chat_id=100, message_id=300, user_id=42)
    await cmd_start(start2, api_client, state, nav_tracker=tracker)

    cb_doc_old, _ = _make_callback("doctor:1", chat_id=100, message_id=200)
    await on_doctor_selected(cb_doc_old, api_client, state, nav_tracker=tracker)
    cb_doc_old.answer.assert_awaited_once_with(OUTDATED_MENU_TEXT)
    api_client.get_doctor_services.assert_not_awaited()

    cb_page_old, _ = _make_callback("doctors_page:1", chat_id=100, message_id=200)
    await on_doctors_page(cb_page_old, api_client, state, nav_tracker=tracker)
    cb_page_old.answer.assert_awaited_once_with(OUTDATED_MENU_TEXT)


async def test_confirm_rejects_when_confirm_message_id_is_none() -> None:
    api_client = AsyncMock()
    state = _make_state()
    await state.set_state(BookingStates.confirming)
    await state.update_data(
        doctor_id=1,
        service_id=2,
        slot_id=10,
        patient_name="Jane Doe",
        telephone="+905551234567",
        confirm_message_id=None,
    )

    cb, _ = _make_callback(ACTION_CONFIRM, message_id=200)
    await on_booking_confirm(cb, api_client, state, in_flight_bookings=set())

    cb.answer.assert_awaited_once_with(OUTDATED_MENU_TEXT)
    api_client.create_booking.assert_not_awaited()


async def test_confirm_rejection_reload_failure_offers_retry_preserving_selections() -> (
    None
):
    for exc in (
        BookingConflictError("conflict", error_code="slot_taken"),
        BookingValidationError("past", error_code="slot_in_past"),
    ):
        api_client = AsyncMock()
        api_client.create_booking.side_effect = exc
        api_client.get_doctor_slots_page.side_effect = [
            ApiClientError("down"),
            _make_slots(2, doctor_id=1, start_id=70),
        ]

        state = _make_state()
        await state.set_state(BookingStates.confirming)
        await state.update_data(
            doctor_id=1,
            doctor_label="Doctor 1",
            service_id=2,
            service_label="Service 2",
            service_auto_selected=True,
            slot_id=10,
            slot_label="Jan 10, 12:00-12:30",
            patient_name="Jane Doe",
            telephone="+905551234567",
            flow_message_id=200,
            confirm_message_id=200,
        )

        cb_confirm, confirm_msg = _make_callback(ACTION_CONFIRM, message_id=200)
        await on_booking_confirm(
            cb_confirm, api_client, state, in_flight_bookings=set()
        )

        assert await state.get_state() == BookingStates.choosing_slot.state
        markup = confirm_msg.edit_text.call_args.kwargs["reply_markup"]
        assert markup.inline_keyboard[0][0].text == "Retry"
        assert markup.inline_keyboard[0][0].callback_data == f"{SLOTS_PAGE_PREFIX}0"

        # Clicking Retry reloads slots while preserving doctor_id and service_id
        tracker = PageNavigationTracker()
        cb_retry, retry_msg = _make_callback(f"{SLOTS_PAGE_PREFIX}0", message_id=200)
        await on_slots_page(cb_retry, api_client, state, nav_tracker=tracker)

        data = await state.get_data()
        assert data["doctor_id"] == 1
        assert data["service_id"] == 2
        assert data["visible_slot_ids"] == [70, 71]
        retry_msg.edit_text.assert_awaited_once()


async def test_cancel_paused_at_callback_answer_does_not_cancel_started_confirm() -> (
    None
):
    cancel_paused = asyncio.Event()
    release_cancel = asyncio.Event()
    post_started = asyncio.Event()
    release_post = asyncio.Event()

    slots = _make_slots(1, doctor_id=1, start_id=10)
    booking = Booking(
        slot_id=10,
        doctor_id=1,
        service_id=2,
        patient_id=7,
        room_number="101",
        start_time=slots[0].start_time,
        end_time=slots[0].end_time,
        status="booked",
        doctor=Doctor(doctor_id=1, name="Doctor 1", specialty="Spec"),
        service=Service(service_id=2, name="Service 2", duration_minutes=30, price=500),
        patient=Patient(patient_id=7, name="Jane Doe", telephone="+905551234567"),
    )

    api_client = AsyncMock()

    async def slow_create(payload: BookingRequest) -> Booking:
        post_started.set()
        await release_post.wait()
        return booking

    api_client.create_booking.side_effect = slow_create

    state = _make_state(chat_id=100, user_id=55)
    await state.set_state(BookingStates.confirming)
    await state.update_data(
        doctor_id=1,
        service_id=2,
        slot_id=10,
        patient_name="Jane Doe",
        telephone="+905551234567",
        flow_message_id=200,
        confirm_message_id=200,
    )

    in_flight: set[int] = set()
    user_locks = UserLockManager()
    tracker = PageNavigationTracker()

    cb_cancel, cancel_msg = _make_callback(
        ACTION_CANCEL, chat_id=100, message_id=200, user_id=55
    )

    async def slow_cancel_answer(*args: object, **kwargs: object) -> None:
        cancel_paused.set()
        await release_cancel.wait()

    cb_cancel.answer.side_effect = slow_cancel_answer

    cb_confirm, confirm_msg = _make_callback(
        ACTION_CONFIRM, chat_id=100, message_id=200, user_id=55
    )

    cancel_task = asyncio.create_task(
        on_booking_cancel(
            cb_cancel,
            state,
            nav_tracker=tracker,
            in_flight_bookings=in_flight,
            user_locks=user_locks,
        )
    )
    confirm_task: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(cancel_paused.wait(), timeout=2.0)
        confirm_task = asyncio.create_task(
            on_booking_confirm(
                cb_confirm,
                api_client,
                state,
                in_flight_bookings=in_flight,
                user_locks=user_locks,
            )
        )
        await asyncio.wait_for(post_started.wait(), timeout=2.0)
        release_cancel.set()
        await cancel_task
        # Cancel must NOT have cleared FSM or claimed cancellation
        assert await state.get_state() == BookingStates.confirming.state
        cancel_msg.edit_text.assert_not_awaited()
    finally:
        release_cancel.set()
        release_post.set()
        await cancel_task
        if confirm_task is not None:
            await confirm_task

    api_client.create_booking.assert_awaited_once()
    confirm_msg.edit_text.assert_awaited_once()
    assert "confirmed" in confirm_msg.edit_text.call_args.args[0].lower()
    assert await state.get_state() is None
    assert not in_flight


async def test_cancel_after_completed_confirm_or_stale_message_does_not_edit() -> None:
    state = _make_state(chat_id=100, user_id=55)
    # Completed session has state=None -> Cancel must not overwrite the receipt
    cb_after_done, msg_after_done = _make_callback(
        ACTION_CANCEL, chat_id=100, message_id=200, user_id=55
    )
    await on_booking_cancel(cb_after_done, state)
    cb_after_done.answer.assert_awaited_once_with()
    msg_after_done.edit_text.assert_not_awaited()

    # Active session on message 300 -> stale Cancel from message 200 must be ignored
    await state.set_state(BookingStates.confirming)
    await state.update_data(flow_message_id=300, confirm_message_id=300)
    cb_stale, msg_stale = _make_callback(
        ACTION_CANCEL, chat_id=100, message_id=200, user_id=55
    )
    await on_booking_cancel(cb_stale, state)
    cb_stale.answer.assert_awaited_once_with()
    msg_stale.edit_text.assert_not_awaited()
    assert await state.get_state() == BookingStates.confirming.state


async def test_back_from_name_entry_reload_failure_sets_choosing_slot_with_retry() -> (
    None
):
    api_client = AsyncMock()
    api_client.get_doctor_slots_page.side_effect = ApiClientError("down")

    state = _make_state()
    await state.set_state(BookingStates.entering_name)
    await state.update_data(
        doctor_id=1,
        doctor_label="Doctor 1",
        service_id=2,
        service_label="Service 2",
        slot_id=10,
        slot_label="Jan 10, 12:00-12:30",
        flow_message_id=200,
    )
    tracker = PageNavigationTracker()

    cb_back, back_msg = _make_callback(ACTION_BACK, message_id=200)
    await on_booking_back(cb_back, api_client, state, nav_tracker=tracker)

    assert await state.get_state() == BookingStates.choosing_slot.state
    data = await state.get_data()
    assert data["slot_id"] is None
    back_msg.edit_text.assert_awaited_once()
    markup = back_msg.edit_text.call_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].text == "Retry"
    assert markup.inline_keyboard[0][0].callback_data == f"{SLOTS_PAGE_PREFIX}0"
    assert [btn.callback_data for btn in markup.inline_keyboard[-1]] == [
        ACTION_BACK,
        ACTION_CANCEL,
    ]


async def test_dispatcher_duplicate_confirm_answered_immediately_and_not_replayed() -> (
    None
):
    post_started = asyncio.Event()
    release_post = asyncio.Event()

    api_client = AsyncMock()

    async def slow_failing_create(payload: BookingRequest) -> Booking:
        post_started.set()
        await release_post.wait()
        raise ApiClientError("temporary backend outage")

    api_client.create_booking.side_effect = slow_failing_create

    dp = Dispatcher()
    dp.include_router(build_booking_router())

    bot = AsyncMock(spec=Bot)
    bot.id = 1
    bot.return_value = True

    key = StorageKey(bot_id=1, chat_id=100, user_id=55)
    await dp.storage.set_state(key, BookingStates.confirming)
    await dp.storage.set_data(
        key,
        {
            "doctor_id": 1,
            "doctor_label": "Doctor 1",
            "service_id": 2,
            "service_label": "Service 2",
            "slot_id": 10,
            "slot_label": "Jan 10, 12:00-12:30",
            "patient_name": "Jane Doe",
            "telephone": "+905551234567",
            "flow_message_id": 200,
            "confirm_message_id": 200,
        },
    )

    def _make_confirm_update(update_id: int, cb_id: str) -> Update:
        return Update(
            update_id=update_id,
            callback_query=CallbackQuery(
                id=cb_id,
                from_user=User(id=55, is_bot=False, first_name="Jane"),
                chat_instance="inst",
                data=ACTION_CONFIRM,
                message=Message(
                    message_id=200,
                    date=datetime(2027, 1, 10, 9, 0, tzinfo=UTC),
                    chat=Chat(id=100, type="private"),
                    text="Please review your appointment details:",
                ),
            ),
        )

    update1 = _make_confirm_update(1, "cb-1")
    update2 = _make_confirm_update(2, "cb-2")

    task1 = asyncio.create_task(dp.feed_update(bot, update1, api_client=api_client))
    try:
        await asyncio.wait_for(post_started.wait(), timeout=2.0)
        # Duplicate Confirm completes immediately without waiting for task1
        await asyncio.wait_for(
            dp.feed_update(bot, update2, api_client=api_client),
            timeout=2.0,
        )
        answer_calls = [
            call.args[0]
            for call in bot.call_args_list
            if isinstance(call.args[0], AnswerCallbackQuery)
        ]
        assert any(
            call.callback_query_id == "cb-2" and call.text == BOOKING_IN_PROGRESS_TEXT
            for call in answer_calls
        )
    finally:
        release_post.set()
        await task1

    # First POST failed with ApiClientError (retaining confirming),
    # and the duplicate was NOT replayed.
    api_client.create_booking.assert_awaited_once()
    assert await dp.storage.get_state(key) == BookingStates.confirming.state


async def test_confirm_submits_reviewed_snapshot_not_mutated_live_name() -> None:
    slots = _make_slots(1, doctor_id=1, start_id=10)
    booking = Booking(
        slot_id=10,
        doctor_id=1,
        service_id=2,
        patient_id=7,
        room_number="101",
        start_time=slots[0].start_time,
        end_time=slots[0].end_time,
        status="booked",
        doctor=Doctor(doctor_id=1, name="Doctor 1", specialty="Spec"),
        service=Service(service_id=2, name="Service 2", duration_minutes=30, price=500),
        patient=Patient(patient_id=7, name="Reviewed Name", telephone="+905551234567"),
    )
    api_client = AsyncMock()
    api_client.create_booking.return_value = booking

    state = _make_state(user_id=77)
    await state.set_state(BookingStates.entering_phone)
    await state.update_data(
        doctor_id=1,
        doctor_label="Doctor 1",
        service_id=2,
        service_label="Service 2",
        slot_id=10,
        slot_label="Jan 10, 12:00-12:30",
        patient_name="Reviewed Name",
    )

    phone_msg = _make_message("+905551234567", message_id=300, user_id=77)
    await on_phone_entered(phone_msg, state)

    # Simulate an overlapping write mutating live patient_name after summary was sent
    await state.update_data(patient_name="Different Name")

    cb_confirm, _ = _make_callback(ACTION_CONFIRM, message_id=300, user_id=77)
    await on_booking_confirm(cb_confirm, api_client, state, in_flight_bookings=set())

    api_client.create_booking.assert_awaited_once_with(
        BookingRequest(
            slot_id=10,
            service_id=2,
            patient_name="Reviewed Name",
            telephone="+905551234567",
            telegram_id="77",
        )
    )


async def test_start_and_cancel_are_serialized_with_user_locks() -> None:
    fetch_started = asyncio.Event()
    release_fetch = asyncio.Event()
    api_client = AsyncMock()

    async def slow_doctors(*, limit: int, offset: int = 0) -> list[Doctor]:
        fetch_started.set()
        await release_fetch.wait()
        return _make_doctors(2)

    api_client.get_doctors_page.side_effect = slow_doctors

    state = _make_state(chat_id=100, user_id=42)
    tracker = PageNavigationTracker()
    user_locks = UserLockManager()

    start_msg = _make_message("/start", chat_id=100, message_id=200, user_id=42)
    cancel_msg = _make_message("/cancel", chat_id=100, message_id=201, user_id=42)

    start_task = asyncio.create_task(
        cmd_start(
            start_msg,
            api_client,
            state,
            nav_tracker=tracker,
            user_locks=user_locks,
        )
    )
    cancel_task: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(fetch_started.wait(), timeout=2.0)
        cancel_task = asyncio.create_task(
            cmd_cancel(
                cancel_msg,
                state,
                nav_tracker=tracker,
                user_locks=user_locks,
            )
        )
        await asyncio.sleep(0)
        release_fetch.set()
        await start_task
        await cancel_task
    finally:
        release_fetch.set()
        await start_task
        if cancel_task is not None:
            await cancel_task

    assert await state.get_state() is None
    assert await state.get_data() == {}


async def test_back_paused_at_callback_answer_aborts_if_session_completed() -> None:
    answer_paused = asyncio.Event()
    release_answer = asyncio.Event()
    api_client = AsyncMock()
    tracker = PageNavigationTracker()

    state = _make_state(chat_id=100, user_id=55)
    await state.set_state(BookingStates.confirming)
    await state.update_data(flow_message_id=200, confirm_message_id=200)

    cb_back, back_msg = _make_callback(
        ACTION_BACK, chat_id=100, message_id=200, user_id=55
    )

    async def slow_answer(*args: object, **kwargs: object) -> None:
        answer_paused.set()
        await release_answer.wait()

    cb_back.answer.side_effect = slow_answer

    task = asyncio.create_task(
        on_booking_back(
            cb_back,
            api_client,
            state,
            nav_tracker=tracker,
            in_flight_bookings=set(),
        )
    )
    try:
        await asyncio.wait_for(answer_paused.wait(), timeout=2.0)
        # Confirm finishes and clears FSM while Back is paused at callback.answer()
        await state.clear()
        release_answer.set()
        await task
    finally:
        release_answer.set()
        await task

    back_msg.edit_text.assert_not_awaited()
    api_client.get_doctors_page.assert_not_awaited()
    assert await state.get_state() is None


async def test_service_and_slots_page_callbacks_rejected_outside_matching_state() -> (
    None
):
    api_client = AsyncMock()
    tracker = PageNavigationTracker()
    state = _make_state()
    await state.set_state(BookingStates.entering_name)
    await state.update_data(doctor_id=1, service_id=2, flow_message_id=200)

    cb_srv, srv_msg = _make_callback("service:2", message_id=200)
    await on_service_selected(cb_srv, api_client, state, nav_tracker=tracker)
    cb_srv.answer.assert_awaited_once_with(OUTDATED_MENU_TEXT)
    srv_msg.edit_text.assert_not_awaited()
    assert await state.get_state() == BookingStates.entering_name.state

    cb_page, page_msg = _make_callback("slots_page:1", message_id=200)
    await on_slots_page(cb_page, api_client, state, nav_tracker=tracker)
    cb_page.answer.assert_awaited_once_with(OUTDATED_MENU_TEXT)
    page_msg.edit_text.assert_not_awaited()
    assert await state.get_state() == BookingStates.entering_name.state


async def test_phone_entry_and_cancel_are_serialized_with_user_locks() -> None:
    send_started = asyncio.Event()
    release_send = asyncio.Event()

    state = _make_state(chat_id=100, user_id=42)
    await state.set_state(BookingStates.entering_phone)
    await state.update_data(
        doctor_id=1,
        doctor_label="Doctor 1",
        service_id=2,
        service_label="Service 2",
        slot_id=10,
        slot_label="Jan 10, 12:00-12:30",
        patient_name="Jane Doe",
    )

    user_locks = UserLockManager()
    tracker = PageNavigationTracker()

    phone_msg = _make_message("+905551234567", chat_id=100, message_id=300, user_id=42)

    async def slow_answer(*args: object, **kwargs: object) -> MagicMock:
        send_started.set()
        await release_send.wait()
        return MagicMock(message_id=300)

    phone_msg.answer.side_effect = slow_answer
    cancel_msg = _make_message("/cancel", chat_id=100, message_id=301, user_id=42)

    phone_task = asyncio.create_task(
        on_phone_entered(phone_msg, state, user_locks=user_locks)
    )
    cancel_task: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(send_started.wait(), timeout=2.0)
        cancel_task = asyncio.create_task(
            cmd_cancel(
                cancel_msg,
                state,
                nav_tracker=tracker,
                user_locks=user_locks,
            )
        )
        await asyncio.sleep(0)
        release_send.set()
        await phone_task
        await cancel_task
    finally:
        release_send.set()
        await phone_task
        if cancel_task is not None:
            await cancel_task

    assert await state.get_state() is None
    assert await state.get_data() == {}


def _make_contact_message(
    phone_number: str,
    *,
    contact_user_id: int | None,
    from_user_id: int = 42,
    chat_id: int = 100,
    message_id: int = 300,
) -> AsyncMock:
    message = _make_message(
        "",
        chat_id=chat_id,
        message_id=message_id,
        user_id=from_user_id,
    )
    message.text = None
    message.contact = Contact(
        phone_number=phone_number,
        first_name="Jane",
        user_id=contact_user_id,
    )
    return message


async def test_entering_phone_shows_share_contact_reply_keyboard() -> None:
    state = _make_state()
    await state.set_state(BookingStates.entering_name)

    name_msg = _make_message("Jane Doe")
    await on_name_entered(name_msg, state)

    assert await state.get_state() == BookingStates.entering_phone.state
    reply_markups = [
        call.kwargs.get("reply_markup") for call in name_msg.answer.call_args_list
    ]
    reply_kb = next(
        (m for m in reply_markups if isinstance(m, ReplyKeyboardMarkup)),
        None,
    )
    assert reply_kb is not None
    assert reply_kb.keyboard[0][0].text == SHARE_CONTACT_BUTTON_TEXT
    assert reply_kb.keyboard[0][0].request_contact is True


async def test_on_contact_entered_accepts_own_contact_and_removes_keyboard() -> None:
    for raw_phone in ("+905551234567", "905551234567"):
        state = _make_state(user_id=42)
        await state.set_state(BookingStates.entering_phone)
        await state.update_data(
            doctor_id=1,
            doctor_label="Doctor 1",
            service_id=2,
            service_label="Service 2",
            slot_id=10,
            slot_label="Jan 10, 12:00-12:30",
            patient_name="Jane Doe",
        )

        contact_msg = _make_contact_message(
            raw_phone,
            contact_user_id=42,
            from_user_id=42,
        )
        await on_contact_entered(contact_msg, state)

        assert await state.get_state() == BookingStates.confirming.state
        data = await state.get_data()
        assert data["telephone"] == "+905551234567"

        reply_markups = [
            call.kwargs.get("reply_markup")
            for call in contact_msg.answer.call_args_list
        ]
        assert isinstance(reply_markups[0], InlineKeyboardMarkup)
        assert isinstance(reply_markups[-1], ReplyKeyboardRemove)
        assert "+905551234567" in contact_msg.answer.call_args_list[0].args[0]


async def test_on_contact_entered_rejects_foreign_contact_and_none_user_id() -> None:
    for contact_user_id in (999, None):
        state = _make_state(user_id=42)
        await state.set_state(BookingStates.entering_phone)
        await state.update_data(patient_name="Jane Doe")

        contact_msg = _make_contact_message(
            "+905551234567",
            contact_user_id=contact_user_id,
            from_user_id=42,
        )
        await on_contact_entered(contact_msg, state)

        assert await state.get_state() == BookingStates.entering_phone.state
        data = await state.get_data()
        assert "telephone" not in data
        contact_msg.answer.assert_awaited_once()
        assert "own phone number" in contact_msg.answer.call_args.args[0].lower()
        assert isinstance(
            contact_msg.answer.call_args.kwargs.get("reply_markup"),
            ReplyKeyboardMarkup,
        )


async def test_manual_phone_entry_still_works_and_removes_reply_keyboard() -> None:
    state = _make_state(user_id=42)
    await state.set_state(BookingStates.entering_phone)
    await state.update_data(
        doctor_id=1,
        doctor_label="Doctor 1",
        service_id=2,
        service_label="Service 2",
        slot_id=10,
        slot_label="Jan 10, 12:00-12:30",
        patient_name="Jane Doe",
    )

    phone_msg = _make_message("+90 (555) 123-45-67", user_id=42)
    await on_phone_entered(phone_msg, state)

    assert await state.get_state() == BookingStates.confirming.state
    data = await state.get_data()
    assert data["telephone"] == "+905551234567"
    reply_markups = [
        call.kwargs.get("reply_markup") for call in phone_msg.answer.call_args_list
    ]
    assert isinstance(reply_markups[0], InlineKeyboardMarkup)
    assert isinstance(reply_markups[-1], ReplyKeyboardRemove)


async def test_cancel_and_back_from_entering_phone_remove_reply_keyboard() -> None:
    # 1. /cancel removes ReplyKeyboard
    state = _make_state(user_id=42)
    await state.set_state(BookingStates.entering_phone)
    cancel_cmd_msg = _make_message("/cancel", user_id=42)
    await cmd_cancel(cancel_cmd_msg, state)
    assert await state.get_state() is None
    assert isinstance(
        cancel_cmd_msg.answer.call_args.kwargs.get("reply_markup"),
        ReplyKeyboardRemove,
    )

    # 2. Inline Cancel during entering_phone removes ReplyKeyboard
    await state.set_state(BookingStates.entering_phone)
    await state.update_data(flow_message_id=200)
    cb_cancel, cancel_cb_msg = _make_callback(ACTION_CANCEL, message_id=200, user_id=42)
    await on_booking_cancel(cb_cancel, state)
    assert await state.get_state() is None
    assert isinstance(
        cancel_cb_msg.answer.call_args.kwargs.get("reply_markup"),
        ReplyKeyboardRemove,
    )

    # 3. Inline Back from entering_phone -> entering_name removes ReplyKeyboard
    api_client = AsyncMock()
    tracker = PageNavigationTracker()
    await state.set_state(BookingStates.entering_phone)
    await state.update_data(flow_message_id=200)
    cb_back, back_msg = _make_callback(ACTION_BACK, message_id=200, user_id=42)
    await on_booking_back(cb_back, api_client, state, nav_tracker=tracker)
    assert await state.get_state() == BookingStates.entering_name.state
    assert isinstance(
        back_msg.answer.call_args.kwargs.get("reply_markup"),
        ReplyKeyboardRemove,
    )


async def test_dispatcher_routes_contact_message_in_entering_phone_state() -> None:
    dp = Dispatcher()
    dp.include_router(build_booking_router())

    bot = AsyncMock(spec=Bot)
    bot.id = 1
    bot.return_value = MagicMock(message_id=400)

    key = StorageKey(bot_id=1, chat_id=100, user_id=55)
    await dp.storage.set_state(key, BookingStates.entering_phone)
    await dp.storage.set_data(
        key,
        {
            "doctor_id": 1,
            "doctor_label": "Doctor 1",
            "service_id": 2,
            "service_label": "Service 2",
            "slot_id": 10,
            "slot_label": "Jan 10, 12:00-12:30",
            "patient_name": "Jane Doe",
        },
    )

    update = Update(
        update_id=1,
        message=Message(
            message_id=300,
            date=datetime(2027, 1, 10, 9, 0, tzinfo=UTC),
            chat=Chat(id=100, type="private"),
            from_user=User(id=55, is_bot=False, first_name="Jane"),
            contact=Contact(
                phone_number="905551234567",
                first_name="Jane",
                user_id=55,
            ),
        ),
    )

    await dp.feed_update(bot, update, api_client=AsyncMock())

    assert await dp.storage.get_state(key) == BookingStates.confirming.state
    stored_data = await dp.storage.get_data(key)
    assert stored_data["telephone"] == "+905551234567"


async def test_cmd_cancel_without_locks_during_phone_entry_sends_only_cancel() -> None:
    state = _make_state(user_id=42)
    await state.set_state(BookingStates.entering_phone)

    cancel_msg = _make_message("/cancel", user_id=42)
    await cmd_cancel(cancel_msg, state)

    assert await state.get_state() is None
    cancel_msg.answer.assert_awaited_once()
    assert "cancelled" in cancel_msg.answer.call_args.args[0].lower()
    assert isinstance(
        cancel_msg.answer.call_args.kwargs.get("reply_markup"),
        ReplyKeyboardRemove,
    )


async def test_cmd_start_always_removes_reply_keyboard_even_without_fsm_state() -> None:
    api_client = AsyncMock()
    api_client.get_doctors_page.return_value = _make_doctors(2)
    state = _make_state(user_id=42)

    start_msg = _make_message("/start", user_id=42)
    await cmd_start(start_msg, api_client, state)

    assert await state.get_state() == BookingStates.choosing_doctor.state
    reply_markups = [
        call.kwargs.get("reply_markup") for call in start_msg.answer.call_args_list
    ]
    assert any(isinstance(m, ReplyKeyboardRemove) for m in reply_markups)
    assert isinstance(reply_markups[-1], InlineKeyboardMarkup)


async def test_on_name_entered_preserves_transition_if_share_prompt_fails() -> None:
    state = _make_state(user_id=42)
    await state.set_state(BookingStates.entering_name)

    name_msg = _make_message("Jane Doe", message_id=250, user_id=42)
    name_msg.answer.side_effect = [
        MagicMock(message_id=251),
        TelegramBadRequest(
            method=AnswerCallbackQuery(callback_query_id="1"),
            message="temporary error",
        ),
    ]

    await on_name_entered(name_msg, state)

    assert await state.get_state() == BookingStates.entering_phone.state
    data = await state.get_data()
    assert data["patient_name"] == "Jane Doe"
    assert data["flow_message_id"] == 251


async def test_phone_transition_order_handles_summary_and_removal_failures() -> None:
    # 1. Summary send fails -> state stays entering_phone, keyboard is not removed
    state = _make_state(user_id=42)
    await state.set_state(BookingStates.entering_phone)
    await state.update_data(patient_name="Jane Doe")

    phone_msg = _make_message("+905551234567", user_id=42)
    phone_msg.answer.side_effect = TelegramBadRequest(
        method=AnswerCallbackQuery(callback_query_id="1"),
        message="summary failed",
    )

    try:
        await on_phone_entered(phone_msg, state)
    except TelegramBadRequest:
        pass
    assert await state.get_state() == BookingStates.entering_phone.state
    phone_msg.answer.assert_awaited_once()

    # 2. Summary succeeds, ReplyKeyboardRemove fails -> state is confirming
    phone_msg_ok = _make_message("+905551234567", message_id=310, user_id=42)
    phone_msg_ok.answer.side_effect = [
        MagicMock(message_id=311),
        TelegramBadRequest(
            method=AnswerCallbackQuery(callback_query_id="1"),
            message="remove failed",
        ),
    ]
    await on_phone_entered(phone_msg_ok, state)
    assert await state.get_state() == BookingStates.confirming.state
    data = await state.get_data()
    assert data["confirm_message_id"] == 311


async def test_cancel_and_back_remove_reply_keyboard_even_when_edit_fails() -> None:
    bad_edit = TelegramBadRequest(
        method=AnswerCallbackQuery(callback_query_id="1"),
        message="message can't be edited",
    )

    # 1. Inline Cancel from entering_phone
    state = _make_state(user_id=42)
    await state.set_state(BookingStates.entering_phone)
    await state.update_data(flow_message_id=200)
    cb_cancel, cancel_msg = _make_callback(ACTION_CANCEL, message_id=200, user_id=42)
    cancel_msg.edit_text.side_effect = bad_edit

    try:
        await on_booking_cancel(cb_cancel, state)
    except TelegramBadRequest:
        pass

    assert await state.get_state() is None
    assert isinstance(
        cancel_msg.answer.call_args.kwargs.get("reply_markup"),
        ReplyKeyboardRemove,
    )

    # 2. Inline Back from entering_phone -> entering_name
    api_client = AsyncMock()
    tracker = PageNavigationTracker()
    await state.set_state(BookingStates.entering_phone)
    await state.update_data(flow_message_id=200)
    cb_back, back_msg = _make_callback(ACTION_BACK, message_id=200, user_id=42)
    back_msg.edit_text.side_effect = bad_edit

    try:
        await on_booking_back(cb_back, api_client, state, nav_tracker=tracker)
    except TelegramBadRequest:
        pass

    assert await state.get_state() == BookingStates.entering_name.state
    assert isinstance(
        back_msg.answer.call_args.kwargs.get("reply_markup"),
        ReplyKeyboardRemove,
    )


async def test_back_to_phone_and_cancel_are_serialized_with_user_locks() -> None:
    edit_started = asyncio.Event()
    release_edit = asyncio.Event()
    api_client = AsyncMock()
    tracker = PageNavigationTracker()
    user_locks = UserLockManager()

    state = _make_state(chat_id=100, user_id=42)
    await state.set_state(BookingStates.confirming)
    await state.update_data(flow_message_id=200, confirm_message_id=200)

    cb_back, back_msg = _make_callback(
        ACTION_BACK, chat_id=100, message_id=200, user_id=42
    )
    events: list[str] = []

    async def slow_edit(*args: object, **kwargs: object) -> None:
        edit_started.set()
        await release_edit.wait()

    async def track_back_answer(*args: object, **kwargs: object) -> MagicMock:
        if isinstance(kwargs.get("reply_markup"), ReplyKeyboardMarkup):
            events.append("show_keyboard")
        return MagicMock(message_id=201)

    back_msg.edit_text.side_effect = slow_edit
    back_msg.answer.side_effect = track_back_answer

    cancel_msg = _make_message("/cancel", chat_id=100, message_id=202, user_id=42)

    async def track_cancel_answer(*args: object, **kwargs: object) -> MagicMock:
        if isinstance(kwargs.get("reply_markup"), ReplyKeyboardRemove):
            events.append("remove_keyboard")
        return MagicMock(message_id=203)

    cancel_msg.answer.side_effect = track_cancel_answer

    back_task = asyncio.create_task(
        on_booking_back(
            cb_back,
            api_client,
            state,
            nav_tracker=tracker,
            user_locks=user_locks,
        )
    )
    cancel_task: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(edit_started.wait(), timeout=2.0)
        cancel_task = asyncio.create_task(
            cmd_cancel(
                cancel_msg,
                state,
                nav_tracker=tracker,
                user_locks=user_locks,
            )
        )
        await asyncio.sleep(0)
        release_edit.set()
        await back_task
        await cancel_task
    finally:
        release_edit.set()
        await back_task
        if cancel_task is not None:
            await cancel_task

    assert await state.get_state() is None
    assert events == ["show_keyboard", "remove_keyboard"]


async def test_inline_cancel_from_confirming_removes_reply_keyboard() -> None:
    state = _make_state(user_id=42)
    await state.set_state(BookingStates.confirming)
    await state.update_data(flow_message_id=200, confirm_message_id=200)

    cb_cancel, cancel_msg = _make_callback(ACTION_CANCEL, message_id=200, user_id=42)
    await on_booking_cancel(cb_cancel, state)

    assert await state.get_state() is None
    assert isinstance(
        cancel_msg.answer.call_args.kwargs.get("reply_markup"),
        ReplyKeyboardRemove,
    )


async def test_back_to_phone_still_sends_share_prompt_when_edit_fails() -> None:
    api_client = AsyncMock()
    tracker = PageNavigationTracker()
    state = _make_state(user_id=42)
    await state.set_state(BookingStates.confirming)
    await state.update_data(flow_message_id=200, confirm_message_id=200)

    cb_back, back_msg = _make_callback(ACTION_BACK, message_id=200, user_id=42)
    back_msg.edit_text.side_effect = TelegramBadRequest(
        method=AnswerCallbackQuery(callback_query_id="1"),
        message="message can't be edited",
    )

    try:
        await on_booking_back(cb_back, api_client, state, nav_tracker=tracker)
    except TelegramBadRequest:
        pass

    assert await state.get_state() == BookingStates.entering_phone.state
    reply_markup = back_msg.answer.call_args.kwargs.get("reply_markup")
    assert isinstance(reply_markup, ReplyKeyboardMarkup)
    assert reply_markup.keyboard[0][0].request_contact is True


async def test_confirm_success_removes_reply_keyboard_best_effort() -> None:
    slots = _make_slots(1, doctor_id=1, start_id=10)
    booking = Booking(
        slot_id=10,
        doctor_id=1,
        service_id=2,
        patient_id=7,
        room_number="101",
        start_time=slots[0].start_time,
        end_time=slots[0].end_time,
        status="booked",
        doctor=Doctor(doctor_id=1, name="Doctor 1", specialty="Spec"),
        service=Service(service_id=2, name="Service 2", duration_minutes=30, price=500),
        patient=Patient(patient_id=7, name="Jane Doe", telephone="+905551234567"),
    )
    api_client = AsyncMock()
    api_client.create_booking.return_value = booking

    state = _make_state(user_id=42)
    await state.set_state(BookingStates.confirming)
    await state.update_data(
        doctor_id=1,
        service_id=2,
        slot_id=10,
        patient_name="Jane Doe",
        telephone="+905551234567",
        confirm_message_id=200,
    )

    cb, msg = _make_callback(ACTION_CONFIRM, message_id=200, user_id=42)
    await on_booking_confirm(cb, api_client, state, in_flight_bookings=set())

    assert await state.get_state() is None
    msg.edit_text.assert_awaited_once()
    assert isinstance(
        msg.answer.call_args.kwargs.get("reply_markup"),
        ReplyKeyboardRemove,
    )


async def test_confirm_telegram_conflict_sends_share_prompt_when_edit_fails() -> None:
    api_client = AsyncMock()
    api_client.create_booking.side_effect = BookingConflictError(
        "conflict", error_code="patient_telegram_conflict"
    )

    state = _make_state(user_id=42)
    await state.set_state(BookingStates.confirming)
    await state.update_data(
        doctor_id=1,
        service_id=2,
        slot_id=10,
        patient_name="Jane Doe",
        telephone="+905551234567",
        confirm_message_id=200,
    )

    cb, msg = _make_callback(ACTION_CONFIRM, message_id=200, user_id=42)
    msg.edit_text.side_effect = TelegramBadRequest(
        method=AnswerCallbackQuery(callback_query_id="1"),
        message="message can't be edited",
    )

    try:
        await on_booking_confirm(cb, api_client, state, in_flight_bookings=set())
    except TelegramBadRequest:
        pass

    assert await state.get_state() == BookingStates.entering_phone.state
    reply_markup = msg.answer.call_args.kwargs.get("reply_markup")
    assert isinstance(reply_markup, ReplyKeyboardMarkup)
    assert reply_markup.keyboard[0][0].request_contact is True


def _make_sample_booking(
    slot_id: int = 10,
    *,
    cancel_token: str | None = "sample-cancel-token",
    doctor_name: str = "Doctor 1",
    doctor_specialty: str = "Therapist",
    service_name: str = "Consultation",
    room_number: str = "101",
) -> Booking:
    slot = _make_slots(1, doctor_id=1, start_id=slot_id)[0]
    return Booking(
        slot_id=slot_id,
        doctor_id=1,
        service_id=2,
        patient_id=7,
        room_number=room_number,
        start_time=slot.start_time,
        end_time=slot.end_time,
        status="booked",
        cancel_token=cancel_token,
        doctor=Doctor(doctor_id=1, name=doctor_name, specialty=doctor_specialty),
        service=Service(
            service_id=2, name=service_name, duration_minutes=30, price=1000
        ),
        patient=Patient(patient_id=7, name="Jane Doe", telephone="+905551234567"),
    )


async def test_cmd_my_bookings_with_active_bookings() -> None:
    booking = _make_sample_booking(slot_id=10, cancel_token="tok-10")
    expected_prefix = hashlib.sha256(b"tok-10").hexdigest()[:16]
    api_client = AsyncMock()
    api_client.get_bookings_by_telegram.return_value = [booking]
    message = _make_message("/my_bookings", user_id=42)

    await cmd_my_bookings(message, api_client, user_locks=UserLockManager())

    api_client.get_bookings_by_telegram.assert_awaited_once_with(
        "42", limit=MY_BOOKINGS_PER_PAGE + 1, offset=0
    )
    message.answer.assert_awaited_once()
    text = message.answer.call_args.args[0]
    assert "Doctor 1" in text
    assert "Consultation" in text
    assert "booked" in text
    markup = message.answer.call_args.kwargs["reply_markup"]
    assert isinstance(markup, InlineKeyboardMarkup)
    cb_data = markup.inline_keyboard[0][0].callback_data
    assert cb_data == f"{MY_BOOKING_CANCEL_PREFIX}10:0:{expected_prefix}"
    assert len(cb_data.encode()) <= 64
    assert markup.inline_keyboard[0][0].text.startswith("Cancel #1 — ")


async def test_cmd_my_bookings_pagination_and_back_preserves_page() -> None:
    all_bookings = [_make_sample_booking(slot_id=idx) for idx in range(1, 8)]
    api_client = AsyncMock()

    async def fake_get_bookings(
        telegram_id: str, *, limit: int = 20, offset: int = 0
    ) -> list[Booking]:
        return all_bookings[offset : offset + limit]

    api_client.get_bookings_by_telegram.side_effect = fake_get_bookings
    locks = UserLockManager()

    # Page 0: has Next button
    msg = _make_message("/my_bookings", user_id=42)
    await cmd_my_bookings(msg, api_client, user_locks=locks)
    page0_markup = msg.answer.call_args.kwargs["reply_markup"]
    assert [(b.text, b.callback_data) for b in page0_markup.inline_keyboard[-1]] == [
        ("Next", f"{MY_BOOKINGS_PAGE_PREFIX}1")
    ]

    # Page 1: has Previous button and items 6..7
    cb_page1, page1_msg = _make_callback(f"{MY_BOOKINGS_PAGE_PREFIX}1", user_id=42)
    await on_my_bookings_page(cb_page1, api_client, user_locks=locks)
    page1_text = page1_msg.edit_text.call_args.args[0]
    assert "6. Doctor 1" in page1_text
    page1_markup = page1_msg.edit_text.call_args.kwargs["reply_markup"]
    assert page1_markup.inline_keyboard[0][0].text.startswith("Cancel #6 — ")
    assert [(b.text, b.callback_data) for b in page1_markup.inline_keyboard[-1]] == [
        ("Previous", f"{MY_BOOKINGS_PAGE_PREFIX}0")
    ]

    # Prompt from page 1 -> Back button preserves page 1
    first_cancel_cb_data = page1_markup.inline_keyboard[0][0].callback_data
    cb_prompt, prompt_msg = _make_callback(first_cancel_cb_data, user_id=42)
    await on_my_booking_cancel_prompt(cb_prompt, user_locks=locks)
    prompt_markup = prompt_msg.edit_text.call_args.kwargs["reply_markup"]
    assert prompt_markup.inline_keyboard[1][0].callback_data == f"{MY_BOOKING_BACK}:1"

    cb_back, back_msg = _make_callback(f"{MY_BOOKING_BACK}:1", user_id=42)
    await on_my_booking_back(cb_back, api_client, user_locks=locks)
    assert "6. Doctor 1" in back_msg.edit_text.call_args.args[0]


def test_format_bookings_list_respects_telegram_message_limit() -> None:
    huge_bookings = [
        _make_sample_booking(
            slot_id=idx,
            doctor_name="A" * 300,
            doctor_specialty="S" * 300,
            service_name="B" * 300,
            room_number="R" * 100,
        )
        for idx in range(1, MY_BOOKINGS_PER_PAGE + 1)
    ]

    text = format_bookings_list(huge_bookings)

    assert len(text) <= TELEGRAM_MESSAGE_LIMIT
    for idx in range(1, MY_BOOKINGS_PER_PAGE + 1):
        assert f"\n{idx}. " in text


async def test_cmd_my_bookings_empty() -> None:
    api_client = AsyncMock()
    api_client.get_bookings_by_telegram.return_value = []
    message = _make_message("/my_bookings", user_id=42)

    await cmd_my_bookings(message, api_client, user_locks=UserLockManager())

    api_client.get_bookings_by_telegram.assert_awaited_once_with(
        "42", limit=MY_BOOKINGS_PER_PAGE + 1, offset=0
    )
    message.answer.assert_awaited_once_with(NO_BOOKINGS_TEXT)


async def test_cmd_my_bookings_api_error() -> None:
    api_client = AsyncMock()
    api_client.get_bookings_by_telegram.side_effect = ApiClientError("down")
    message = _make_message("/my_bookings", user_id=42)

    await cmd_my_bookings(message, api_client, user_locks=UserLockManager())

    message.answer.assert_awaited_once_with(UNAVAILABLE_TEXT)


async def test_my_booking_cancel_prompt_and_back() -> None:
    booking = _make_sample_booking(slot_id=10, cancel_token="tok-10")
    expected_prefix = hashlib.sha256(b"tok-10").hexdigest()[:16]
    api_client = AsyncMock()
    api_client.get_bookings_by_telegram.return_value = [booking]
    locks = UserLockManager()

    cb_prompt, msg = _make_callback(
        f"{MY_BOOKING_CANCEL_PREFIX}10:0:{expected_prefix}", user_id=42
    )
    await on_my_booking_cancel_prompt(cb_prompt, user_locks=locks)

    cb_prompt.answer.assert_awaited_once()
    msg.edit_text.assert_awaited_once()
    prompt_markup = msg.edit_text.call_args.kwargs["reply_markup"]
    confirm_cb_data = prompt_markup.inline_keyboard[0][0].callback_data
    assert confirm_cb_data == f"{MY_BOOKING_CANCEL_CONFIRM_PREFIX}10:{expected_prefix}"
    assert len(confirm_cb_data.encode()) <= 64
    assert prompt_markup.inline_keyboard[1][0].callback_data == MY_BOOKING_BACK

    cb_back, back_msg = _make_callback(MY_BOOKING_BACK, user_id=42)
    await on_my_booking_back(cb_back, api_client, user_locks=locks)

    api_client.get_bookings_by_telegram.assert_awaited_once_with(
        "42", limit=MY_BOOKINGS_PER_PAGE + 1, offset=0
    )
    back_msg.edit_text.assert_awaited_once()
    assert "Doctor 1" in back_msg.edit_text.call_args.args[0]


async def test_my_booking_cancel_confirm_success() -> None:
    api_client = AsyncMock()
    api_client.cancel_booking.return_value = _make_slots(1, start_id=10)[0]
    token_prefix = "0123456789abcdef"
    cb, msg = _make_callback(
        f"{MY_BOOKING_CANCEL_CONFIRM_PREFIX}10:{token_prefix}", user_id=42
    )
    # Message author is the bot (id=999), while callback sender is user 42.
    msg.from_user = MagicMock(id=999)

    await on_my_booking_cancel_confirm(cb, api_client, user_locks=UserLockManager())

    cb.answer.assert_awaited_once()
    api_client.cancel_booking.assert_awaited_once_with(
        10, telegram_id="42", cancel_token_prefix=token_prefix
    )
    msg.edit_text.assert_awaited_once()
    assert "cancelled" in msg.edit_text.call_args.args[0].lower()
    assert msg.edit_text.call_args.kwargs["reply_markup"] is None


async def test_my_booking_cancel_confirm_validation_error() -> None:
    api_client = AsyncMock()
    api_client.cancel_booking.side_effect = BookingValidationError(
        "not found", error_code="slot_not_found"
    )
    cb, msg = _make_callback(f"{MY_BOOKING_CANCEL_CONFIRM_PREFIX}10", user_id=42)

    await on_my_booking_cancel_confirm(cb, api_client, user_locks=UserLockManager())

    msg.edit_text.assert_awaited_once()
    assert msg.edit_text.call_args.args[0] == "This booking can no longer be cancelled."


async def test_my_booking_cancel_confirm_forbidden() -> None:
    api_client = AsyncMock()
    api_client.cancel_booking.side_effect = BookingForbiddenError(
        "forbidden", error_code="booking_forbidden"
    )
    cb, msg = _make_callback(f"{MY_BOOKING_CANCEL_CONFIRM_PREFIX}10", user_id=42)

    await on_my_booking_cancel_confirm(cb, api_client, user_locks=UserLockManager())

    msg.edit_text.assert_awaited_once()
    assert "own bookings" in msg.edit_text.call_args.args[0].lower()


async def test_my_booking_cancel_confirm_already_cancelled() -> None:
    api_client = AsyncMock()
    api_client.cancel_booking.side_effect = BookingConflictError(
        "conflict", error_code="slot_not_booked"
    )
    cb, msg = _make_callback(f"{MY_BOOKING_CANCEL_CONFIRM_PREFIX}10", user_id=42)

    await on_my_booking_cancel_confirm(cb, api_client, user_locks=UserLockManager())

    msg.edit_text.assert_awaited_once()
    assert "already been cancelled" in msg.edit_text.call_args.args[0].lower()


async def test_my_booking_cancel_confirm_api_error() -> None:
    api_client = AsyncMock()
    api_client.cancel_booking.side_effect = ApiClientError("backend down")
    cb, msg = _make_callback(f"{MY_BOOKING_CANCEL_CONFIRM_PREFIX}10", user_id=42)

    await on_my_booking_cancel_confirm(cb, api_client, user_locks=UserLockManager())

    msg.edit_text.assert_awaited_once()
    assert msg.edit_text.call_args.args[0] == CANCEL_OUTCOME_UNKNOWN_TEXT
    assert "/my_bookings" in msg.edit_text.call_args.args[0]


async def test_my_booking_cancel_confirm_falls_back_to_answer_on_edit_error() -> None:
    api_client = AsyncMock()
    api_client.cancel_booking.return_value = _make_slots(1, start_id=10)[0]
    cb, msg = _make_callback(f"{MY_BOOKING_CANCEL_CONFIRM_PREFIX}10", user_id=42)
    msg.edit_text.side_effect = TelegramBadRequest(
        method=AnswerCallbackQuery(callback_query_id="1"),
        message="message can't be edited",
    )

    await on_my_booking_cancel_confirm(cb, api_client, user_locks=UserLockManager())

    api_client.cancel_booking.assert_awaited_once_with(10, telegram_id="42")
    msg.answer.assert_awaited_once()
    assert "cancelled" in msg.answer.call_args.args[0].lower()
