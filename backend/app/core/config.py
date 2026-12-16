from __future__ import annotations

import os
from pathlib import Path
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    app_name: str = "Easy Music"
    app_version: str = "1.0.0"
    host: str = "0.0.0.0"
    port: int = 8080
    tz: str = os.getenv("TZ", "Asia/Shanghai")

    # Directories (Docker: /music, /data; Local dev: ./music, ./data)
    music_dir: str = os.getenv("MUSIC_DIR", str(Path(__file__).resolve().parents[3] / "music"))
    data_dir: str = os.getenv("DATA_DIR", str(Path(__file__).resolve().parents[3] / "data"))
    static_dir: str = os.getenv("STATIC_DIR", str(Path(__file__).resolve().parents[2] / "static"))

    # Built-in NetEase Cloud Music API (127.0.0.1:3000) & KuGou Music API (127.0.0.1:3001)
    ncm_api_host: str = os.getenv("NCM_API_HOST", "127.0.0.1")
    ncm_api_port: int = int(os.getenv("NCM_API_PORT", "3000"))
    netease_api_base_url: str = os.getenv("NETEASE_API_BASE_URL", "")
    kg_api_host: str = os.getenv("KG_API_HOST", "127.0.0.1")
    kg_api_port: int = int(os.getenv("KG_API_PORT", "3001"))
    kugou_api_base_url: str = os.getenv("KUGOU_API_BASE_URL", "")

    # Optional proxy ONLY for overseas providers (YouTube Music / Spotify / LRCLIB)
    overseas_proxy: str = os.getenv("OVERSEAS_PROXY", "")

    # Optional Auth (disabled by default for trusted LAN/NAS)
    auth_enabled: bool = os.getenv("AUTH_ENABLED", "false").lower() == "true"
    auth_password: str = os.getenv("AUTH_PASSWORD", "")
    secret_key: str = os.getenv("SECRET_KEY", "easy-music-secret-key-2026")

    class Config:
        env_file = ".env"
        extra = "ignore"

    @property
    def default_netease_url(self) -> str:
        if self.netease_api_base_url.strip():
            return self.netease_api_base_url.strip().rstrip("/")
        return f"http://{self.ncm_api_host}:{self.ncm_api_port}"

    @property
    def default_kugou_url(self) -> str:
        if self.kugou_api_base_url.strip():
            return self.kugou_api_base_url.strip().rstrip("/")
        return f"http://{self.kg_api_host}:{self.kg_api_port}"


settings = Settings()


def check_directories() -> dict[str, dict[str, bool | str]]:
    """Check readability/writability of data_dir and music_dir without crashing startup."""
    report: dict[str, dict[str, bool | str]] = {}
    for name, raw_path in [("data", settings.data_dir), ("music", settings.music_dir)]:
        p = Path(raw_path)
        exists = p.exists()
        if not exists:
            try:
                p.mkdir(parents=True, exist_ok=True)
                exists = True
            except OSError as exc:
                report[name] = {
                    "path": str(p),
                    "exists": False,
                    "readable": False,
                    "writable": False,
                    "error": str(exc),
                }
                continue
        readable = os.access(p, os.R_OK)
        writable = os.access(p, os.W_OK)
        if writable:
            # Verify actual write permission (important for NAS PUID/PGID mounts)
            probe = p / ".easy_music_write_probe"
            try:
                probe.write_text("ok", encoding="utf-8")
                probe.unlink(missing_ok=True)
            except OSError as exc:
                writable = False
                report[name] = {
                    "path": str(p),
                    "exists": True,
                    "readable": readable,
                    "writable": False,
                    "error": str(exc),
                }
                continue
        report[name] = {
            "path": str(p),
            "exists": exists,
            "readable": readable,
            "writable": writable,
            "error": "",
        }
    return report
