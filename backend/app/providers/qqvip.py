from __future__ import annotations

import base64
import hashlib
import json
import random
import re
import time
import uuid as uuid_lib
from typing import Any, Optional

import httpx

from app.models.schemas import AlbumItem, ArtistItem, StreamResult, TrackItem
from app.providers.base import CapabilityCheck, MusicProvider, PlaylistParseResult
from app.services.matcher import extract_version_tag

QQ_API_URL = "https://u.y.qq.com/cgi-bin/musicu.fcg"
QQ_HEADERS = {
    "Content-Type": "application/json;charset=utf-8",
    "Referer": "https://y.qq.com/",
    "User-Agent": "QQ%E9%9F%B3%E4%B9%90/73222 CFNetwork/1406.0.3 Darwin/22.4.0",
}


def qq_sign(payload: str) -> str:
    """Ported from sqmusic QQMusicUtil.sign."""
    md5_hex = hashlib.md5(payload.encode("utf-8")).hexdigest().upper()
    head_pos = [21, 4, 9, 26, 16, 20, 27, 30]
    tail_pos = [18, 11, 3, 2, 1, 7, 6, 25]
    ol = [212, 45, 80, 68, 195, 163, 163, 203, 157, 220, 254, 91, 204, 79, 104, 6]

    head_str = "".join(md5_hex[i] for i in head_pos)
    tail_str = "".join(md5_hex[i] for i in tail_pos)

    mid_bytes = bytearray()
    for j in range(16):
        one = int(md5_hex[j * 2], 16)
        two = int(md5_hex[j * 2 + 1], 16)
        mid_bytes.append(((one * 16) ^ two) ^ ol[j])

    mid_b64 = base64.b64encode(bytes(mid_bytes)).decode("ascii")
    raw = f"zzb{head_str}{mid_b64}{tail_str}".lower()
    return raw.replace("/", "").replace("+", "").replace("=", "")


class QQMusicProvider(MusicProvider):
    name = "qqvip"
    display_name = "QQ 音乐"
    default_enabled = True
    requires_login_for_download = True

    def __init__(self, cookie_json: str = "") -> None:
        self.cookie_json = cookie_json

    def configure(self, cookie: Optional[str] = None) -> None:
        if cookie is not None:
            self.cookie_json = cookie.strip()

    def _parse_cookie(self) -> dict[str, str]:
        if not self.cookie_json:
            return {}
        try:
            data = json.loads(self.cookie_json)
            if isinstance(data, dict):
                return {
                    "musickey": str(data.get("musickey") or ""),
                    "musicid": str(data.get("musicid") or data.get("str_musicid") or data.get("uin") or ""),
                    "loginType": str(data.get("loginType") or data.get("login_type") or "2"),
                    "refresh_key": str(data.get("refresh_key") or data.get("refreshKey") or ""),
                }
        except Exception:
            pass
        # Allow raw key=value cookie string fallback
        out: dict[str, str] = {}
        for part in self.cookie_json.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                k = k.strip()
                v = v.strip()
                if k in ("qm_keyst", "musickey"):
                    out["musickey"] = v
                elif k in ("uin", "musicid"):
                    out["musicid"] = re.sub(r"\D", "", v)
        if out.get("musickey") and out.get("musicid"):
            out.setdefault("loginType", "2")
        return out

    def has_valid_cookie(self) -> bool:
        c = self._parse_cookie()
        return bool(c.get("musickey") and c.get("musicid"))

    def _client(self, timeout: float = 12.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(headers=QQ_HEADERS, timeout=timeout, follow_redirects=True)

    async def _post_cgi(self, body: dict[str, Any], signed: bool = False) -> dict[str, Any]:
        payload = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        url = QQ_API_URL
        if signed:
            sig = qq_sign(payload)
            url = f"{QQ_API_URL}?sign={sig}&signature={sig}"
        async with self._client() as client:
            r = await client.post(url, content=payload.encode("utf-8"))
            return r.json()

    def _parse_song(self, item: dict[str, Any]) -> TrackItem:
        mid = str(item.get("mid") or item.get("songmid") or "").strip()
        title = str(item.get("name") or item.get("title") or "").strip()
        singers = item.get("singer") or []
        artists = [str(s.get("name") or "").strip() for s in singers if s.get("name")]
        album_obj = item.get("album") or {}
        album_name = str(album_obj.get("name") or "").strip()
        album_mid = str(album_obj.get("mid") or "").strip()
        cover = f"https://y.qq.com/music/photo_new/T002R500x500M000{album_mid}.jpg" if album_mid else ""
        dur_ms = int(item.get("interval") or 0) * 1000
        file_info = item.get("file") or {}
        qualities: list[str] = []
        if int(file_info.get("size_flac") or 0) > 0:
            qualities.append("flac")
        if int(file_info.get("size_320mp3") or 0) > 0:
            qualities.append("320k")
        if int(file_info.get("size_128mp3") or 0) > 0 or not qualities:
            qualities.append("128k")
        return TrackItem(
            source=self.name,
            song_id=mid,
            title=title,
            artist=" & ".join(artists),
            artists=artists,
            album=album_name,
            album_id=album_mid,
            cover_url=cover,
            duration_ms=dur_ms,
            qualities=qualities,
            version_tag=extract_version_tag(title),
        )

    async def search_songs(self, keyword: str, page: int = 1, page_size: int = 15) -> tuple[list[TrackItem], int]:
        body = {
            "comm": {"ct": "19", "cv": "1859", "uin": "0"},
            "req": {
                "method": "DoSearchForQQMusicDesktop",
                "module": "music.search.SearchCgiService",
                "param": {
                    "search_type": 0,
                    "query": keyword,
                    "page_num": page,
                    "num_per_page": min(page_size, 15),
                    "grp": 1,
                },
            },
        }
        data = await self._post_cgi(body)
        req_data = ((data.get("req") or {}).get("data") or {})
        meta = req_data.get("meta") or {}
        total = int(meta.get("sum") or 0)
        song_list = ((req_data.get("body") or {}).get("song") or {}).get("list") or []
        return [self._parse_song(s) for s in song_list if s.get("mid")], total

    async def search_tips(self, keyword: str) -> list[str]:
        url = f"https://c.y.qq.com/splcloud/fcgi-bin/smartbox_new.fcg?key={keyword}&format=json"
        try:
            async with self._client(6.0) as client:
                r = await client.get(url)
                data = r.json()
                items = ((data.get("data") or {}).get("song") or {}).get("itemlist") or []
                return [f"{i.get('name', '')} {i.get('singer', '')}".strip() for i in items[:10]]
        except Exception:
            return []

    async def get_lyric(self, song_id: str) -> str:
        body = {
            "music.musichallSong.PlayLyricInfo.GetPlayLyricInfo": {
                "module": "music.musichallSong.PlayLyricInfo",
                "method": "GetPlayLyricInfo",
                "param": {"trans_t": 0, "roma_t": 0, "crypt": 0, "lrc_t": 0, "version": 19, "songMid": song_id},
            }
        }
        try:
            data = await self._post_cgi(body)
            lrc_b64 = ((data.get("music.musichallSong.PlayLyricInfo.GetPlayLyricInfo") or {}).get("data") or {}).get("lyric") or ""
            if lrc_b64:
                return base64.b64decode(lrc_b64).decode("utf-8", errors="ignore").strip()
        except Exception:
            pass
        return ""

    async def get_stream_url(self, song_id: str, quality: str = "flac") -> Optional[StreamResult]:
        cookie = self._parse_cookie()
        if not cookie.get("musickey") or not cookie.get("musicid"):
            return None
        prefix, suffix, br_label = ("F000", "flac", "flac")
        if quality == "128k":
            prefix, suffix, br_label = ("M500", "mp3", "128k")
        elif quality == "320k":
            prefix, suffix, br_label = ("M800", "mp3", "320k")

        filename = f"{prefix}{song_id}{song_id}.{suffix}"
        guid = str(random.randint(1000000000, 9999999999))
        body = {
            "comm": {
                "cv": 13020508,
                "v": 13020508,
                "ct": "24",
                "tmeAppID": "qqmusic",
                "format": "json",
                "inCharset": "utf-8",
                "outCharset": "utf-8",
                "uid": "3931641530",
                "qq": cookie["musicid"],
                "authst": cookie["musickey"],
                "tmeLoginType": cookie.get("loginType", "2"),
            },
            "music.vkey.GetVkey.UrlGetVkey": {
                "module": "music.vkey.GetVkey",
                "method": "UrlGetVkey",
                "param": {
                    "filename": [filename],
                    "guid": guid,
                    "songmid": [song_id],
                    "songtype": [0],
                    "uin": cookie["musicid"],
                    "loginflag": 1,
                    "platform": "20",
                },
            },
        }
        data = await self._post_cgi(body, signed=True)
        vkey_node = data.get("music.vkey.GetVkey.UrlGetVkey") or {}
        if int(vkey_node.get("code", -1)) != 0:
            return None
        vdata = vkey_node.get("data") or {}
        mid_info = (vdata.get("midurlinfo") or [{}])[0]
        purl = str(mid_info.get("wifiurl") or mid_info.get("purl") or "").strip()
        if not purl:
            return None
        sips = [s for s in (vdata.get("sip") or []) if s]
        base = random.choice(sips) if sips else "https://isure.stream.qqmusic.qq.com/"
        return StreamResult(
            url=f"{base}{purl}",
            audio_format=suffix,
            bitrate=br_label,
            resolved_source=self.name,
            resolved_song_id=song_id,
        )

    def can_handle_url(self, url: str) -> bool:
        return "y.qq.com" in url.lower()

    async def parse_url(self, url: str) -> Optional[PlaylistParseResult]:
        target_url = url
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=8.0, headers={"User-Agent": QQ_HEADERS["User-Agent"]}) as client:
                r = await client.get(url)
                target_url = str(r.url)
        except Exception:
            pass

        m_pl = re.search(r"playlist/(\d+)|id=(\d+)", target_url)
        if m_pl:
            tid = int(m_pl.group(1) or m_pl.group(2))
            body = {
                "req_0": {
                    "module": "music.srfDissInfo.aiDissInfo",
                    "method": "uniform_get_Dissinfo",
                    "param": {"disstid": tid, "enc_host_uin": "", "tag": 1, "userinfo": 1, "song_begin": 0, "song_num": 300},
                },
                "comm": {"g_tk": 5381, "uin": 0, "format": "json", "platform": "h5"},
            }
            data = await self._post_cgi(body)
            ddata = (data.get("req_0") or {}).get("data") or {}
            dirinfo = ddata.get("dirinfo") or {}
            songlist = ddata.get("songlist") or []
            tracks = [self._parse_song(s) for s in songlist if s.get("mid")]
            return PlaylistParseResult(
                name=str(dirinfo.get("title") or f"QQ音乐歌单 {tid}"),
                source=self.name,
                cover_url=str(dirinfo.get("picurl") or ""),
                tracks=tracks,
            )
        return None

    async def refresh_cookie(self) -> Optional[str]:
        cookie = self._parse_cookie()
        if not cookie.get("musickey") or not cookie.get("refresh_key"):
            return None
        body = {
            "comm": {
                "fPersonality": "0",
                "tmeLoginType": cookie.get("loginType", "2"),
                "qq": cookie["musicid"],
                "authst": cookie["musickey"],
                "ct": "11",
                "cv": "12080008",
                "v": "12080008",
                "tmeAppID": "qqmusic",
            },
            "req1": {
                "module": "music.login.LoginServer",
                "method": "Login",
                "param": {
                    "str_musicid": cookie["musicid"],
                    "musickey": cookie["musickey"],
                    "refresh_key": cookie["refresh_key"],
                },
            },
        }
        try:
            data = await self._post_cgi(body)
            res = (data.get("req1") or {}).get("data") or {}
            if res.get("musickey"):
                self.cookie_json = json.dumps(res, ensure_ascii=False)
                return self.cookie_json
        except Exception:
            pass
        return None

    @staticmethod
    def _sig_hash(s: str, seed: int = 0) -> int:
        h = seed
        for ch in s:
            h = (h << 5) + h + ord(ch)
        return h & 0x7FFFFFFF

    async def get_qr_login(self, mode: str = "qq") -> dict[str, Any]:
        """Generate QQ or WeChat QR code for QQ Music login (ported from sqmusic QQLoginHelp)."""
        if mode == "wechat":
            uuid_url = (
                "https://open.weixin.qq.com/connect/qrconnect"
                "?appid=wx48db31d50e334801"
                "&redirect_uri=https://y.qq.com/portal/wx_redirect.html?login_type=2&surl=https://y.qq.com/"
                "&response_type=code&scope=snsapi_login&state=STATE"
            )
            async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
                r1 = await client.get(uuid_url)
                m = re.search(r'uuid=([^"&]+)', r1.text)
                if not m:
                    return {"supported": True, "error": "无法获取微信登录二维码 UUID"}
                wx_uuid = m.group(1)
                r2 = await client.get(
                    f"https://open.weixin.qq.com/connect/qrcode/{wx_uuid}",
                    headers={"Referer": "https://open.weixin.qq.com/connect/qrconnect"},
                )
                r2.raise_for_status()
                b64 = base64.b64encode(r2.content).decode("ascii")
            return {
                "supported": True,
                "mode": "wechat",
                "key": f"wechat:{wx_uuid}",
                "qr_image": f"data:image/jpeg;base64,{b64}",
                "message": "请使用微信扫一扫登录 QQ 音乐",
            }

        # Default: QQ QR login
        qr_url = (
            "https://ssl.ptlogin2.qq.com/ptqrshow?appid=716027609&e=2&l=M&s=3&d=72&v=4"
            f"&t={random.random()}&daid=383&pt_3rd_aid=100497308"
        )
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=False) as client:
            r = await client.get(qr_url, headers={"Referer": "https://xui.ptlogin2.qq.com/"})
            r.raise_for_status()
            qrsig = r.cookies.get("qrsig") or ""
            if not qrsig:
                for sc in r.headers.get_list("set-cookie"):
                    if "qrsig=" in sc:
                        qrsig = sc.split("qrsig=", 1)[1].split(";", 1)[0]
                        break
            if not qrsig:
                return {"supported": True, "error": "未能获取 QQ 二维码签名 (qrsig)"}
            b64 = base64.b64encode(r.content).decode("ascii")
        return {
            "supported": True,
            "mode": "qq",
            "key": f"qq:{qrsig}",
            "qr_image": f"data:image/png;base64,{b64}",
            "message": "请使用手机 QQ 扫一扫登录 QQ 音乐",
        }

    async def check_qr_login(self, key: str = "") -> dict[str, Any]:
        if not key or ":" not in key:
            return {"status": "error", "message": "无效的二维码标识"}
        mode, token = key.split(":", 1)
        if mode == "wechat":
            return await self._check_wechat_qr(token)
        return await self._check_qq_qr(token)

    async def _check_wechat_qr(self, wx_uuid: str) -> dict[str, Any]:
        url = f"https://lp.open.weixin.qq.com/connect/l/qrconnect?uuid={wx_uuid}&_={int(time.time())}"
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get(url, headers={"Referer": "https://open.weixin.qq.com/"})
            m = re.search(r"window\.wx_errcode=(\d+);window\.wx_code='([^']*)'", r.text)
            if not m:
                return {"status": "waiting", "message": "等待微信扫码..."}
            errcode = int(m.group(1))
            wx_code = m.group(2)
            if errcode == 408:
                return {"status": "waiting", "message": "等待微信扫码..."}
            if errcode == 404:
                return {"status": "scanned", "message": "已扫码，请在微信中确认登录"}
            if errcode in (402, 403):
                return {"status": "expired", "message": "二维码已过期或已取消"}
            if errcode == 405 and wx_code:
                # Exchange WeChat code for QQ Music cookie
                body = {
                    "comm": {
                        "tmeLoginType": "1",
                        "tmeAppID": "qqmusic",
                        "g_tk": 5381,
                        "platform": "yqq",
                        "ct": 24,
                        "cv": 0,
                    },
                    "req": {
                        "module": "music.login.LoginServer",
                        "method": "Login",
                        "param": {"strAppid": "wx48db31d50e334801", "code": wx_code},
                    },
                }
                data = await self._post_cgi(body)
                req_data = (data.get("req") or {}).get("data") or {}
                if req_data.get("musickey"):
                    req_data.setdefault("loginType", 1)
                    cookie_str = json.dumps(req_data, ensure_ascii=False)
                    self.cookie_json = cookie_str
                    return {"status": "confirmed", "cookie": cookie_str, "message": "微信登录 QQ 音乐成功！"}
                return {"status": "error", "message": "微信授权换取 QQ 音乐 Cookie 失败"}
            return {"status": "waiting", "message": "等待扫码..."}

    async def _check_qq_qr(self, qrsig: str) -> dict[str, Any]:
        ptqrtoken = self._sig_hash(qrsig)
        url = (
            "https://ssl.ptlogin2.qq.com/ptqrlogin"
            "?u1=https://graph.qq.com/oauth2.0/login_jump"
            f"&ptqrtoken={ptqrtoken}&ptredirect=0&h=1&t=1&g=1&from_ui=1&ptlang=2052"
            f"&action=0-0-{int(time.time() * 1000)}&js_ver=20102616&js_type=1"
            "&pt_uistyle=40&aid=716027609&daid=383&pt_3rd_aid=100497308&has_onekey=1"
        )
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=False) as client:
            r = await client.get(
                url,
                headers={"Referer": "https://xui.ptlogin2.qq.com/", "Cookie": f"qrsig={qrsig}"},
            )
            m = re.search(r"ptuiCB\((.*?)\)", r.text)
            if not m:
                return {"status": "waiting", "message": "等待 QQ 扫码..."}
            parts = [p.strip().strip("'\"") for p in m.group(1).split(",")]
            code = int(parts[0]) if parts and parts[0].isdigit() else -1
            if code == 66:
                return {"status": "waiting", "message": "等待手机 QQ 扫码..."}
            if code == 67:
                return {"status": "scanned", "message": "已扫码，请在手机 QQ 确认登录"}
            if code == 65:
                return {"status": "expired", "message": "二维码已过期，请刷新"}
            if code == 0:
                sigx_m = re.search(r"&ptsigx=([^&']+)", r.text)
                uin_m = re.search(r"&uin=([^&']+)", r.text)
                if not sigx_m or not uin_m:
                    return {"status": "error", "message": "未获取到授权签名参数"}
                sigx, uin = sigx_m.group(1), uin_m.group(1)

                # Step 1: check_sig to obtain p_skey + session cookies
                sig_url = (
                    "https://ssl.ptlogin2.graph.qq.com/check_sig"
                    f"?uin={uin}&pttype=1&service=ptqrlogin&nodirect=0&ptsigx={sigx}"
                    "&s_url=https://graph.qq.com/oauth2.0/login_jump&ptlang=2052&ptredirect=100"
                    "&aid=716027609&daid=383&j_later=0&low_login_hour=0&regmaster=0"
                    "&pt_login_type=3&pt_aid=0&pt_aaid=16&pt_light=0&pt_3rd_aid=100497308"
                )
                r1 = await client.get(sig_url, headers={"Referer": "https://xui.ptlogin2.qq.com/"})
                p_skey = r1.cookies.get("p_skey") or ""
                if not p_skey:
                    for sc in r1.headers.get_list("set-cookie"):
                        if "p_skey=" in sc:
                            p_skey = sc.split("p_skey=", 1)[1].split(";", 1)[0]
                            break
                if not p_skey:
                    return {"status": "error", "message": "未能提取 p_skey"}

                # Step 2: OAuth authorize to get code
                gtk = str(self._sig_hash(p_skey, 5381))
                form_data = {
                    "response_type": "code",
                    "client_id": "100497308",
                    "redirect_uri": "https://y.qq.com/portal/wx_redirect.html?login_type=1&surl=https://y.qq.com",
                    "state": "state",
                    "switch": "",
                    "from_ptlogin": "1",
                    "src": "1",
                    "update_auth": "1",
                    "openapi": "1010_1030",
                    "g_tk": gtk,
                    "auth_time": str(int(time.time() * 1000)),
                    "ui": str(uuid_lib.uuid4()),
                }
                r2 = await client.post(
                    "https://graph.qq.com/oauth2.0/authorize",
                    data=form_data,
                    headers={
                        "Referer": "https://graph.qq.com/oauth2.0/show?which=Login&display=pc&response_type=code&client_id=100497308",
                    },
                )
                loc = r2.headers.get("location") or ""
                cm = re.search(r"code=([^&]+)", loc)
                if not cm:
                    return {"status": "error", "message": "QQ 授权未返回 code"}
                auth_code = cm.group(1)

                # Step 3: Exchange code for QQ Music Cookie JSON
                body = {
                    "comm": {"g_tk": 5381, "platform": "yqq", "ct": 24, "cv": 0},
                    "req": {
                        "module": "QQConnectLogin.LoginServer",
                        "method": "QQLogin",
                        "param": {"code": auth_code},
                    },
                }
                data = await self._post_cgi(body)
                req_data = (data.get("req") or {}).get("data") or {}
                if req_data.get("musickey"):
                    req_data.setdefault("loginType", 2)
                    cookie_str = json.dumps(req_data, ensure_ascii=False)
                    self.cookie_json = cookie_str
                    return {"status": "confirmed", "cookie": cookie_str, "message": "QQ 扫码登录成功！"}
                return {"status": "error", "message": "QQ 授权换取 Cookie 失败"}
            return {"status": "waiting", "message": "等待扫码..."}

    async def check_health(self) -> list[CapabilityCheck]:
        results: list[CapabilityCheck] = []
        t0 = time.perf_counter()
        sample_mid = ""
        try:
            songs, total = await self.search_songs("周杰伦", page=1, page_size=3)
            ms = int((time.perf_counter() - t0) * 1000)
            if songs:
                sample_mid = songs[0].song_id
                results.append(CapabilityCheck("search", True, "ok", ms, f"公开搜索正常（返回 {total} 条）"))
            else:
                results.append(CapabilityCheck("search", False, "failed", ms, "搜索返回空"))
        except Exception as exc:
            results.append(CapabilityCheck("search", False, "failed", int((time.perf_counter() - t0) * 1000), str(exc)))

        results.append(CapabilityCheck("playlist", True, "ok", 0, "支持 QQ 音乐歌单链接解析"))
        if not self.has_valid_cookie():
            results.append(CapabilityCheck("stream", False, "degraded", 0, "未配置 QQ 登录 Cookie，无法直连试听"))
            results.append(CapabilityCheck("download", False, "degraded", 0, "需要配置 QQ Cookie 后下载（可自动跨源兜底酷我）"))
        elif sample_mid:
            t0 = time.perf_counter()
            try:
                st = await self.get_stream_url(sample_mid, "320k")
                ms = int((time.perf_counter() - t0) * 1000)
                if st and st.url:
                    results.append(CapabilityCheck("stream", True, "ok", ms, "直连试听正常"))
                    results.append(CapabilityCheck("download", True, "ok", ms, "Cookie 有效，支持下载"))
                else:
                    results.append(CapabilityCheck("stream", False, "degraded", ms, "Cookie 可能已失效，请重新配置"))
                    results.append(CapabilityCheck("download", False, "degraded", ms, "无法获取直链，Cookie 可能已失效"))
            except Exception as exc:
                ms = int((time.perf_counter() - t0) * 1000)
                results.append(CapabilityCheck("stream", False, "failed", ms, str(exc)))
                results.append(CapabilityCheck("download", False, "failed", ms, str(exc)))

        if sample_mid:
            t0 = time.perf_counter()
            try:
                lrc = await self.get_lyric(sample_mid)
                ms = int((time.perf_counter() - t0) * 1000)
                results.append(CapabilityCheck("lyric", bool(lrc), "ok" if lrc else "degraded", ms, "歌词接口正常" if lrc else "示例歌曲无歌词"))
            except Exception as exc:
                results.append(CapabilityCheck("lyric", False, "failed", int((time.perf_counter() - t0) * 1000), str(exc)))
        return results
