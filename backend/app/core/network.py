from __future__ import annotations

import re
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.core.auth import get_setting_value
from app.core.config import settings
from app.core.database import AsyncSessionLocal

DEFAULT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
OVERSEAS_HOSTS = ("youtube.com", "youtu.be", "googlevideo.com", "ytimg.com", "googleusercontent.com", "spotify.com", "scdn.co", "lrclib.net")


def mask_proxy_url(url: str) -> str:
    """Mask user:pass credentials in proxy URL before returning to UI (#10)."""
    if not url:
        return ""
    try:
        sp = urlsplit(url)
        if sp.username or sp.password:
            host_part = sp.hostname or ""
            if sp.port:
                host_part = f"{host_part}:{sp.port}"
            user = sp.username or ""
            netloc = f"{user}:***@{host_part}" if user else f"***@{host_part}"
            return urlunsplit((sp.scheme, netloc, sp.path, sp.query, sp.fragment))
    except Exception:
        pass
    return re.sub(r"://([^:@/]+):([^@/]+)@", r"://\1:***@", url)


async def get_overseas_proxy_info() -> dict[str, str]:
    """
    Resolve 3 explicit proxy modes (#10):
    - inherit: use OVERSEAS_PROXY env var
    - direct: force direct connection even if OVERSEAS_PROXY is set
    - custom: use custom URL saved in SQLite
    """
    async with AsyncSessionLocal() as session:
        mode = (await get_setting_value(session, "overseas.proxy_mode", "")).strip().lower()
        saved_url = (await get_setting_value(session, "overseas.proxy_url", "")).strip()

    if not mode:
        mode = "custom" if saved_url else "inherit"

    if mode == "direct":
        effective = ""
    elif mode == "custom":
        effective = saved_url
    else:
        mode = "inherit"
        effective = settings.overseas_proxy.strip()

    return {
        "mode": mode,
        "effective_url": effective,
        "masked_url": mask_proxy_url(effective),
    }


async def get_overseas_proxy() -> str:
    info = await get_overseas_proxy_info()
    return info["effective_url"]


def is_overseas_url(url: str) -> bool:
    u = (url or "").lower()
    return any(h in u for h in OVERSEAS_HOSTS)


async def create_http_client(
    *,
    overseas: bool = False,
    url_hint: str = "",
    timeout: Any = 15.0,
    headers: Optional[dict[str, str]] = None,
    follow_redirects: bool = True,
) -> httpx.AsyncClient:
    """Unified HTTP client builder applying overseas proxy consistently across audio, covers, and APIs (#10)."""
    h = dict(headers or {})
    h.setdefault("User-Agent", DEFAULT_UA)
    kwargs: dict[str, Any] = {
        "timeout": timeout,
        "headers": h,
        "follow_redirects": follow_redirects,
    }
    if overseas or (url_hint and is_overseas_url(url_hint)):
        info = await get_overseas_proxy_info()
        if info["mode"] == "direct":
            kwargs["trust_env"] = False
        elif info["effective_url"]:
            kwargs["proxy"] = info["effective_url"]
    return httpx.AsyncClient(**kwargs)
