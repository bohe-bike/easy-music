# Easy Music

现代美观、开箱即用的自托管音乐发现、在线试听与无损下载服务（单容器 All-in-One Docker 部署）。

## 核心特性

- **单容器零外部依赖**：内置 SQLite 数据库 + 前端静态托管 + 容器内置网易云 API（`@neteasecloudmusicapienhanced/api`，仅监听 `127.0.0.1:3000`），无需独立 MySQL 或 Nginx 容器。
- **基于本地曲库的每日歌曲推荐**：增量扫描 `/music` 目录，结合曲库画像与三路混合召回每天 06:00 生成个性化推荐，支持一键「播放全部」、单曲/批量无损下载、「换一批」与「不感兴趣（可撤销）」。
- **多音源与智能版本核对**：
  - **酷我音乐 (`kw`)**：默认主力源，免登录即支持搜索、FLAC 无损/320K 下载、高清封面与加密歌词解密。
  - **网易云音乐 (`netease`)**：容器内置 API，支持搜索、歌单/专辑解析、相似推荐与设置页扫码登录。
  - **QQ 音乐 (`qqvip`) / 酷狗 (`kg`)**：支持搜索、歌单解析与按需 Cookie 配置。
  - **严格版本核对 (`VersionPicker`)**：导入歌单或文本时优先核对录音版本（区分录音室版 / Live / 伴奏 / 翻唱）与时长，避免翻唱或试听片段误入曲库。
- **媒体库友好**：原子写入临时文件 → `mutagen` 校验格式与时长 → 自动写入 FLAC / MP3 / M4A 标签与封面 → 同步保存 `.lrc` 歌词，兼容 Emby / Jellyfin / Navidrome / 群晖 Audio Station / 飞牛 fnOS。

## 快速部署（Docker）

```bash
docker compose up -d --build
```

启动后访问 `http://<你的IP>:8080`。

### 常用环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `TZ` | `Asia/Shanghai` | 时区（影响每日推荐 06:00 刷新时间） |
| `AUTH_ENABLED` | `false` | 是否开启访问密码保护（局域网默认免登录） |
| `AUTH_PASSWORD` | 空 | `AUTH_ENABLED=true` 时必填 |
| `NCM_API_PORT` | `3000` | 容器内置网易云 API 内部端口 |
