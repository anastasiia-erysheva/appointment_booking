from appointment_booking.tasks.broker import broker


@broker.task
async def ping_task(message: str = "pong") -> dict[str, str]:
    """Minimal smoke task to verify TaskIQ worker and Redis queue wiring."""
    return {"status": "ok", "message": message}
