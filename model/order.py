from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy import String, Integer, DateTime, Index, func
from model.database import Base

class OrderTracking(Base):
    __tablename__ = "order_tracking"
    __table_args__ = (
        Index("ix_order_tracking_status_updated", "status", "updated_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[str] = mapped_column(String, nullable=True)
    code_merchant: Mapped[str] = mapped_column(String, nullable=True, index=True)
    tran_id: Mapped[str] = mapped_column(String, nullable=True, index=True)
    amount: Mapped[str] = mapped_column(String, nullable=True)
    currency: Mapped[str] = mapped_column(String, nullable=True)
    merchant_name: Mapped[str] = mapped_column(String, default='KHQR MERCHANT', index=True)
    khqr_data: Mapped[str] = mapped_column(String, nullable=True)
    status: Mapped[str] = mapped_column(String, default='PENDING', index=True)
    receipt_link: Mapped[str] = mapped_column(String, nullable=True)
    callback_url: Mapped[str] = mapped_column(String, nullable=True)
    webhook_status: Mapped[str] = mapped_column(String, nullable=True, default='PENDING')
    updated_at: Mapped[DateTime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), index=True)
