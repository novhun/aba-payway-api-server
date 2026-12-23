from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy import String, Text, DateTime, func
from model.database import Base

class Merchant(Base):
    __tablename__ = "merchant"
    
    code_merchant: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(191), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=True)
    merchant_logo_url: Mapped[str] = mapped_column(Text, nullable=True)
    payment_link_khr: Mapped[str] = mapped_column(Text, nullable=False)
    payment_link_usd: Mapped[str] = mapped_column(Text, nullable=False)
    telegram_chat_id: Mapped[str] = mapped_column(String(255), nullable=True, default="")
    webhook_url: Mapped[str] = mapped_column(Text, nullable=True, default="")
    timezone: Mapped[str] = mapped_column(String(64), nullable=True, default="")
    status: Mapped[str] = mapped_column(String(32), default="ACTIVE", index=True)
    
    created_at: Mapped[DateTime] = mapped_column(DateTime, server_default=func.now(), index=True)
    updated_at: Mapped[DateTime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())
