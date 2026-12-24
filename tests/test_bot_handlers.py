from appointment_booking.bot.api_client import Doctor
from appointment_booking.bot.handlers import (
    DOCTORS_PER_PAGE,
    build_doctors_keyboard,
)


def _make_doctors(count: int) -> list[Doctor]:
    return [
        Doctor(
            doctor_id=idx,
            name=f"Doctor {idx}",
            specialty=f"Specialty {idx}",
        )
        for idx in range(1, count + 1)
    ]


def test_build_doctors_keyboard_single_page_has_no_navigation() -> None:
    doctors = _make_doctors(3)
    keyboard = build_doctors_keyboard(doctors)

    assert len(keyboard.inline_keyboard) == 3
    assert [row[0].callback_data for row in keyboard.inline_keyboard] == [
        "doctor:1",
        "doctor:2",
        "doctor:3",
    ]


def test_build_doctors_keyboard_paginates_more_than_100_doctors() -> None:
    doctors = _make_doctors(105)

    first_page = build_doctors_keyboard(doctors, page=0)
    first_page_buttons = [btn for row in first_page.inline_keyboard for btn in row]
    assert len(first_page_buttons) <= 100
    assert len(first_page.inline_keyboard) == DOCTORS_PER_PAGE + 1
    assert first_page.inline_keyboard[0][0].callback_data == "doctor:1"
    assert first_page.inline_keyboard[-2][0].callback_data == "doctor:10"
    assert [
        (btn.text, btn.callback_data) for btn in first_page.inline_keyboard[-1]
    ] == [("Next", "doctors_page:1")]

    middle_page = build_doctors_keyboard(doctors, page=5)
    assert middle_page.inline_keyboard[0][0].callback_data == "doctor:51"
    assert middle_page.inline_keyboard[-2][0].callback_data == "doctor:60"
    assert [
        (btn.text, btn.callback_data) for btn in middle_page.inline_keyboard[-1]
    ] == [
        ("Previous", "doctors_page:4"),
        ("Next", "doctors_page:6"),
    ]

    last_page = build_doctors_keyboard(doctors, page=10)
    assert len(last_page.inline_keyboard) == 6
    assert last_page.inline_keyboard[0][0].callback_data == "doctor:101"
    assert last_page.inline_keyboard[-2][0].callback_data == "doctor:105"
    assert [(btn.text, btn.callback_data) for btn in last_page.inline_keyboard[-1]] == [
        ("Previous", "doctors_page:9")
    ]

    clamped_high = build_doctors_keyboard(doctors, page=999)
    assert clamped_high == last_page

    clamped_low = build_doctors_keyboard(doctors, page=-5)
    assert clamped_low == first_page
