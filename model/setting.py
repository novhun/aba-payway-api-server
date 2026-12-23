from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy import String, Text
from model.database import Base

class Setting(Base):
    __tablename__ = "setting"
    
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
