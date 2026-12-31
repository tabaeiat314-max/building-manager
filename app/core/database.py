import uuid
from datetime import datetime, timezone
from sqlalchemy import DateTime, String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator, CHAR
from app.core.config import get_settings

class GUID(TypeDecorator):
    impl = CHAR(36)
    cache_ok = True
    def load_dialect_impl(self, dialect):
        return dialect.type_descriptor(PG_UUID(as_uuid=True)) if dialect.name == "postgresql" else dialect.type_descriptor(CHAR(36))
    def process_bind_param(self, value, dialect):
        if value is None: return None
        return value if dialect.name == "postgresql" else str(value)
    def process_result_value(self, value, dialect):
        if value is None: return None
        return value if isinstance(value, uuid.UUID) else uuid.UUID(value)

def utcnow(): return datetime.now(timezone.utc)

class Base(DeclarativeBase): pass

class UUIDMixin:
    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)

class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

settings = get_settings()
engine = create_async_engine(settings.DATABASE_URL)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

async def get_db():
    async with SessionLocal() as session:
        yield session
