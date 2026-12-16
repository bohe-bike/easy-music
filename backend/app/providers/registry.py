from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_setting_value, set_setting_value
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.db_models import DownloadTask, PlaylistMonitor, SourceHealthRecord
from app.providers.base import CapabilityCheck, MusicProvider
from app.providers.kg import KugouProvider
from app.providers.kw import KuwoProvider
from app.providers.netease import NeteaseProvider
from app.providers.qqvip import QQMusicProvider
from app.providers.ytmusic import YouTubeMusicProvider


class ProviderRegistry:
    def __init__(self) -> None:
        self.kw = KuwoProvider()
        self.netease = NeteaseProvider()
        self.qqvip = QQMusicProvider()
        self.kg = KugouProvider()
        self.ytmusic = YouTubeMusicProvider()
        self._providers: dict[str, MusicProvider] = {
            "kw": self.kw,
            "netease": self.netease,
            "qqvip": self.qqvip,
            "kg": self.kg,
            "ytmusic": self.ytmusic,
        }
        self._enabled: dict[str, bool] = {
            "kw": True,
            "netease": True,
            "qqvip": True,
            "kg": False,
            "ytmusic": True,
        }
        self.priority_order = ["kw", "netease", "qqvip", "kg", "ytmusic"]

    def get(self, name: str) -> Optional[MusicProvider]:
        return self._providers.get(name)

    def is_enabled(self, name: str) -> bool:
        return self._enabled.get(name, False)

    def enabled_providers(self) -> list[MusicProvider]:
        return [self._providers[n] for n in self.priority_order if self._enabled.get(n, False)]

    def detect_url_provider(self, url: str) -> Optional[MusicProvider]:
        """Only match enabled providers (#06)."""
        for name in self.priority_order:
            if not self._enabled.get(name, False):
                continue
            p = self._providers[name]
            if p.can_handle_url(url):
                return p
        return None

    async def load_from_db(self) -> None:
        async with AsyncSessionLocal() as session:
            for name, provider in self._providers.items():
                en = await get_setting_value(session, f"source.{name}.enabled", "")
                if en != "":
                    self._enabled[name] = en.lower() == "true"
                else:
                    self._enabled[name] = provider.default_enabled

            ne_url = await get_setting_value(session, "source.netease.api_base_url", "")
            ne_cookie = await get_setting_value(session, "source.netease.cookie", "")
            self.netease.configure(base_url=ne_url or settings.default_netease_url, cookie=ne_cookie)

            qq_cookie = await get_setting_value(session, "source.qqvip.cookie", "")
            self.qqvip.configure(cookie=qq_cookie)

            kg_url = await get_setting_value(session, "source.kg.api_base_url", "")
            kg_cookie = await get_setting_value(session, "source.kg.cookie", "")
            self.kg.configure(base_url=kg_url or settings.default_kugou_url, cookie=kg_cookie)

    async def update_source(
        self,
        name: str,
        enabled: Optional[bool] = None,
        api_base_url: Optional[str] = None,
        cookie: Optional[str] = None,
        auto_refresh: Optional[bool] = None,
    ) -> None:
        if name not in self._providers:
            raise KeyError(f"未知音源: {name}")
        async with AsyncSessionLocal() as session:
            if enabled is not None:
                self._enabled[name] = enabled
                await set_setting_value(session, f"source.{name}.enabled", "true" if enabled else "false")
            if api_base_url is not None:
                await set_setting_value(session, f"source.{name}.api_base_url", api_base_url.strip())
                if name == "netease":
                    self.netease.configure(base_url=api_base_url.strip() or settings.default_netease_url)
                elif name == "kg":
                    self.kg.configure(base_url=api_base_url.strip())
            if cookie is not None:
                await set_setting_value(session, f"source.{name}.cookie", cookie.strip())
                if name == "netease":
                    self.netease.configure(cookie=cookie.strip())
                elif name == "qqvip":
                    self.qqvip.configure(cookie=cookie.strip())
                elif name == "kg":
                    self.kg.configure(cookie=cookie.strip())
            if auto_refresh is not None:
                await set_setting_value(session, f"source.{name}.auto_refresh", "true" if auto_refresh else "false")

    async def run_health_check(self, name: str) -> list[CapabilityCheck]:
        provider = self._providers.get(name)
        if not provider:
            raise KeyError(f"未知音源: {name}")
        checks = await provider.check_health()
        now = datetime.utcnow()
        async with AsyncSessionLocal() as session:
            for c in checks:
                res = await session.execute(
                    select(SourceHealthRecord).where(
                        SourceHealthRecord.source == name,
                        SourceHealthRecord.capability == c.capability,
                    )
                )
                row = res.scalar_one_or_none()
                if row is None:
                    row = SourceHealthRecord(
                        source=name,
                        capability=c.capability,
                        ok=c.ok,
                        status=c.status,
                        latency_ms=c.latency_ms,
                        reason=c.reason,
                        checked_at=now,
                    )
                    session.add(row)
                else:
                    row.ok = c.ok
                    row.status = c.status
                    row.latency_ms = c.latency_ms
                    row.reason = c.reason
                    row.checked_at = now
            await session.commit()
        return checks

    async def get_sources_summary(self) -> list[dict[str, Any]]:
        async with AsyncSessionLocal() as session:
            health_rows = (await session.execute(select(SourceHealthRecord))).scalars().all()
            by_source: dict[str, list[SourceHealthRecord]] = {}
            for r in health_rows:
                by_source.setdefault(r.source, []).append(r)

            # Count affected failed/needs_review tasks & monitors per source (§5.3)
            tasks = (
                await session.execute(
                    select(DownloadTask).where(DownloadTask.status.in_(["failed", "needs_review"]))
                )
            ).scalars().all()
            monitors = (await session.execute(select(PlaylistMonitor))).scalars().all()

            summaries: list[dict[str, Any]] = []
            for name in self.priority_order:
                p = self._providers[name]
                enabled = self._enabled.get(name, False)
                caps = by_source.get(name, [])

                if not enabled:
                    overall = "disabled"
                elif not caps:
                    overall = "pending"
                else:
                    cap_map = {c.capability: c for c in caps}
                    search_ok = cap_map.get("search") and cap_map["search"].ok
                    dl_ok = cap_map.get("download") and cap_map["download"].ok
                    if search_ok and dl_ok:
                        overall = "healthy"
                    elif search_ok or any(c.ok for c in caps):
                        overall = "degraded"
                    else:
                        overall = "offline"

                affected_tasks = sum(1 for t in tasks if t.source == name)
                affected_monitors = sum(1 for m in monitors if m.enabled and (m.source == name or name in m.url))
                api_url = ""
                has_cookie = False
                if name == "netease":
                    api_url = self.netease.base_url
                    has_cookie = bool(self.netease.cookie)
                elif name == "qqvip":
                    has_cookie = self.qqvip.has_valid_cookie()
                elif name == "kg":
                    api_url = self.kg.base_url
                    has_cookie = bool(self.kg.cookie)

                auto_refresh = (await get_setting_value(session, f"source.{name}.auto_refresh", "true")) == "true"
                last_checked = max((c.checked_at for c in caps if c.checked_at), default=None)
                avg_latency = max((c.latency_ms for c in caps if c.latency_ms > 0), default=0)

                summaries.append(
                    {
                        "name": name,
                        "display_name": p.display_name,
                        "enabled": enabled,
                        "status": overall,  # healthy | degraded | offline | pending | disabled
                        "is_primary": name == "kw",
                        "requires_login_for_download": p.requires_login_for_download,
                        "has_cookie": has_cookie,
                        "auto_refresh": auto_refresh,
                        "api_base_url": api_url,
                        "latency_ms": avg_latency,
                        "last_checked_at": last_checked.isoformat() if last_checked else None,
                        "affected_tasks": affected_tasks,
                        "affected_monitors": affected_monitors,
                        "capabilities": [
                            {
                                "capability": c.capability,
                                "ok": c.ok,
                                "status": c.status,
                                "latency_ms": c.latency_ms,
                                "reason": c.reason,
                            }
                            for c in caps
                        ],
                    }
                )
            return summaries


registry = ProviderRegistry()
