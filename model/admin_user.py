from datetime import datetime
from sqlalchemy import Integer, String, DateTime
from sqlalchemy.orm import Mapped, mapped_column
from model.database import Base


class AdminUser(Base):
    __tablename__ = "admin_user"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String, unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String, nullable=False)
    role: Mapped[str] = mapped_column(String, default="ADMIN")
    status: Mapped[str] = mapped_column(String, default="ACTIVE", index=True)
    assigned_merchants: Mapped[str] = mapped_column(String, nullable=True, default="")
    assigned_api_keys: Mapped[str] = mapped_column(String, nullable=True, default="")
    is_weak_password: Mapped[int] = mapped_column(Integer, default=0)
    totp_secret: Mapped[str] = mapped_column(String, nullable=True, default="")
    totp_enabled: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
