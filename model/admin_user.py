from datetime import datetime
from sqlalchemy import Integer, String, Text, DateTime
from sqlalchemy.orm import Mapped, mapped_column
from model.database import Base


class AdminUser(Base):
    __tablename__ = "admin_user"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(32), default="ADMIN")
    status: Mapped[str] = mapped_column(String(32), default="ACTIVE", index=True)
    assigned_merchants: Mapped[str] = mapped_column(Text, nullable=True, default="")
    assigned_api_keys: Mapped[str] = mapped_column(Text, nullable=True, default="")
    is_weak_password: Mapped[int] = mapped_column(Integer, default=0)
    totp_secret: Mapped[str] = mapped_column(String(128), nullable=True, default="")
    totp_enabled: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
