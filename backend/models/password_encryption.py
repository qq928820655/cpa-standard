"""
Key 账户密码加密配置（单行表，id=1）
"""
from datetime import datetime
from sqlalchemy import Boolean, Integer, String, Text, DateTime
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class PasswordEncryptionConfig(Base):
    __tablename__ = "password_encryption_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    alg: Mapped[str] = mapped_column(String(50), default="x25519-sealedbox", nullable=False)
    kdf: Mapped[str] = mapped_column(String(30), default="scrypt", nullable=False)
    kdf_params: Mapped[str] = mapped_column(Text, nullable=True)
    salt: Mapped[str] = mapped_column(Text, nullable=True)
    public_key: Mapped[str] = mapped_column(Text, nullable=True)
    verifier: Mapped[str] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
