"""Auth 相关的请求/响应模型。登录用 JSON body（而非 OAuth2PasswordRequestForm），避免引入 python-multipart。"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field, field_validator


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=255, description="邮箱")
    password: str = Field(min_length=1, max_length=128)


class RegisterRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=8, max_length=128)
    full_name: Optional[str] = Field(default=None, max_length=64)

    @field_validator("email")
    @classmethod
    def _normalize_email(cls, v: str) -> str:
        v = v.strip().lower()
        if "@" not in v or v.startswith("@") or v.endswith("@"):
            raise ValueError("邮箱格式不正确")
        return v


class UserRead(BaseModel):
    id: str
    email: str
    full_name: Optional[str] = None
    role: str
    is_active: bool
    created_at: float


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserUpdate(BaseModel):
    """管理员可改的字段；未提供的字段保持不变。"""

    is_active: Optional[bool] = None
    role: Optional[str] = Field(default=None, pattern="^(admin|user)$")
    full_name: Optional[str] = Field(default=None, max_length=64)
