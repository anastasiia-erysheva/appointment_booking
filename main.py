from fastapi import FastAPI
from starlette.exceptions import HTTPException as StarletteHTTPException

from appointment_booking.admin import setup_admin
from appointment_booking.config import settings
from appointment_booking.database import engine
from appointment_booking.errors import http_exception_handler
from appointment_booking.routers.bookings import router as bookings_router
from appointment_booking.routers.doctors import router as doctors_router

app = FastAPI()
app.add_exception_handler(StarletteHTTPException, http_exception_handler)
app.include_router(doctors_router)
app.include_router(bookings_router)
setup_admin(app, engine)


@app.get("/ping", operation_id="ping")
def ping():
    return {"status": "ok"}


@app.get("/meta", operation_id="getMeta")
def get_meta() -> dict[str, str]:
    return {"clinic_timezone": settings.CLINIC_TIMEZONE}
