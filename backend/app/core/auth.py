from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Optional

from fastapi import Depends, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.db_models import AppSetting

# Active session tokens (in-memory + persisted secret)
_valid_tokens: set[str] = set()


def _hash_password(password: str) -> str:
    return hashlib.sha256(f"{settings.secret_key}:{password}".encode("utf-8")).hexdigest()


async def get_setting_value(session: AsyncSession, key: str, default: str = "") -> str:
    row = await session.get(AppSetting, key)
    return row.value if row is not None else default


async def set_setting_value(session: AsyncSession, key: str, value: str, *, commit: bool = True) -> None:
    row = await session.get(AppSetting, key)
    if row is None:
        session.add(AppSetting(key=key, value=value))
    else:
        row.value = value
    if commit:
        await session.commit()
    else:
        await session.flush()


async def is_auth_enabled() -> bool:
    async with AsyncSessionLocal() as session:
        val = await get_setting_value(session, "auth.enabled", "")
        if val != "":
            return val.lower() == "true"
    return settings.auth_enabled


async def get_configured_password_hash() -> str:
    async with AsyncSessionLocal() as session:
        val = await get_setting_value(session, "auth.password_hash", "")
        if val:
            return val
    if settings.auth_password:
        return _hash_password(settings.auth_password)
    return ""


async def verify_password(password: str) -> bool:
    stored_hash = await get_configured_password_hash()
    if not stored_hash:
        return False
    return hmac.compare_digest(stored_hash, _hash_password(password))


async def set_auth_config(enabled: bool, new_password: Optional[str] = None) -> None:
    async with AsyncSessionLocal() as session:
        if new_password is not None:
            if not new_password.strip():
                raise ValueError("密码不能为空")
            await set_setting_value(session, "auth.password_hash", _hash_password(new_password.strip()))
        if enabled:
            pw_hash = await get_setting_value(session, "auth.password_hash", "")
            if not pw_hash and not settings.auth_password:
                raise ValueError("启用鉴权前必须先设置密码")
        await set_setting_value(session, "auth.enabled", "true" if enabled else "false")


def issue_token() -> str:
    token = secrets.token_urlsafe(32)
    _valid_tokens.add(token)
    return token


def revoke_token(token: str) -> None:
    _valid_tokens.discard(token)


def validate_token(token: Optional[str]) -> bool:
    if not token:
        return False
    return token in _valid_tokens


async def require_auth(
    request: Request,
    token: Optional[str] = Query(default=None),
) -> None:
    """Uniformly protects API, SSE, and audio endpoints when auth is enabled."""
    if not await is_auth_enabled():
        return
    # Check Authorization header, cookie, or query param (for SSE / <audio> tags)
    auth_header = request.headers.get("Authorization", "")
    bearer = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
    cookie_token = request.cookies.get("easy_music_token", "")
    candidate = bearer or cookie_token or (token or "")
    if not validate_token(candidate):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="需要登录访问 Easy Music",
        )
