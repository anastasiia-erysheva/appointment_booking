import re

from httpx import AsyncClient

HTTP_METHODS = {"get", "post", "put", "patch", "delete", "options", "head", "trace"}
CAMEL_CASE_RE = re.compile(r"^[a-z][a-zA-Z0-9]*$")

EXPECTED_OPERATION_IDS = {
    ("get", "/doctors"): "listDoctors",
    ("post", "/doctors"): "createDoctor",
    ("get", "/doctors/{doctor_id}/services"): "listDoctorServices",
    ("get", "/doctors/{doctor_id}/slots"): "listDoctorSlots",
    ("post", "/bookings"): "createBooking",
    ("get", "/bookings/by-telegram/{telegram_id}"): "listBookingsByTelegram",
    ("patch", "/bookings/{slot_id}/cancel"): "cancelBooking",
    ("get", "/ping"): "ping",
    ("get", "/meta"): "getMeta",
}


async def test_openapi_explicit_camel_case_operation_ids(client: AsyncClient) -> None:
    response = await client.get("/openapi.json")
    assert response.status_code == 200

    schema = response.json()
    actual_operation_ids: dict[tuple[str, str], str] = {}

    for path, path_item in schema["paths"].items():
        for method, operation in path_item.items():
            if method.lower() not in HTTP_METHODS:
                continue
            operation_id = operation.get("operationId")
            assert operation_id is not None, (
                f"Missing operationId for {method.upper()} {path}"
            )
            assert "_" not in operation_id, (
                f"Auto-generated or snake_case operationId {operation_id!r} "
                f"for {method.upper()} {path}"
            )
            assert CAMEL_CASE_RE.match(operation_id), (
                f"operationId {operation_id!r} for {method.upper()} {path} "
                "is not valid camelCase"
            )
            actual_operation_ids[(method.lower(), path)] = operation_id

    for endpoint, expected_id in EXPECTED_OPERATION_IDS.items():
        assert actual_operation_ids.get(endpoint) == expected_id

    assert set(actual_operation_ids) == set(EXPECTED_OPERATION_IDS)
    assert len(set(actual_operation_ids.values())) == len(actual_operation_ids)
