from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from appointment_booking.config import settings

TEST_DB_NAME = "appointment_booking_test"

_base_url = make_url(settings.database_url)
ADMIN_DATABASE_URL = _base_url.set(database="postgres").render_as_string(
    hide_password=False
)
TEST_DATABASE_URL = _base_url.set(database=TEST_DB_NAME).render_as_string(
    hide_password=False
)

test_engine = create_async_engine(TEST_DATABASE_URL, echo=False)
test_session_maker = async_sessionmaker(test_engine, expire_on_commit=False)
