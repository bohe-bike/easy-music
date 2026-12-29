from __future__ import annotations

import re
import struct
import wave
from pathlib import Path
from typing import Any, Optional

from mutagen import File as MutagenFile
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TRCK, TPOS, USLT, ID3NoHeaderError
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover

ILLEGAL_CHARS_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def sanitize_filename(name: str, fallback: str = "Unknown") -> str:
    cleaned = ILLEGAL_CHARS_RE.sub("", (name or "").strip())
    cleaned = cleaned.strip(". ")
    return cleaned[:120] if cleaned else fallback


def build_target_path(
    music_root: str,
    title: str,
    artist: str,
    album: str,
    ext: str,
    template: str = "${artist}/${album}/${title}",
    version_tag: str = "",
) -> Path:
    primary_artist = artist.split("&")[0].split("/")[0].strip() if artist else "群星"
    safe_artist = sanitize_filename(primary_artist, "群星")
    safe_artists = sanitize_filename(artist, "群星")
    safe_album = sanitize_filename(album, "单曲")
    safe_title = sanitize_filename(title, "未命名歌曲")
    if version_tag and version_tag not in ("录音室版", "原版") and version_tag.lower() not in safe_title.lower():
        safe_title = f"{safe_title} ({sanitize_filename(version_tag)})"

    rendered = (
        template.replace("${artist}", safe_artist)
        .replace("${artists}", safe_artists)
        .replace("${album}", safe_album)
        .replace("${title}", safe_title)
        .replace("${musicName}", safe_title)
    )
    parts = [sanitize_filename(p) for p in re.split(r"[/\\]+", rendered) if p.strip()]
    if not parts:
        parts = [safe_artist, safe_album, safe_title]
    ext_clean = ext.lstrip(".").lower() or "mp3"
    target = Path(music_root).joinpath(*parts[:-1], f"{parts[-1]}.{ext_clean}")
    return target


def _detect_mutagen_format(audio: Any) -> str:
    """Detect real container/codec from mutagen object instead of filename suffix (#02)."""
    cls_name = type(audio).__name__.lower()
    if "flac" in cls_name:
        return "flac"
    if "mp3" in cls_name:
        return "mp3"
    if "mp4" in cls_name:
        return "m4a"
    if "oggopus" in cls_name:
        return "opus"
    if "oggvorbis" in cls_name:
        return "ogg"
    if "wave" in cls_name:
        return "wav"
    if "ape" in cls_name or "monkeysaudio" in cls_name:
        return "ape"
    mimes = getattr(audio, "mime", []) or []
    for m in mimes:
        ml = str(m).lower()
        if "flac" in ml:
            return "flac"
        if "mpeg" in ml or "mp3" in ml:
            return "mp3"
        if "mp4" in ml or "m4a" in ml or "aac" in ml:
            return "m4a"
        if "opus" in ml:
            return "opus"
        if "ogg" in ml:
            return "ogg"
        if "wav" in ml:
            return "wav"
    return ""


def _verify_container_integrity(file_path: Path, real_fmt: str, actual_size: int, duration_ms: int, bitrate_kbps: int) -> Optional[str]:
    """Verify container/payload completeness beyond header-only duration (catches truncated WAV/MP4/MP3)."""
    if real_fmt == "wav":
        try:
            with open(file_path, "rb") as f:
                riff_hdr = f.read(12)
                if len(riff_hdr) < 12 or riff_hdr[:4] != b"RIFF" or riff_hdr[8:12] != b"WAVE":
                    return "WAV 文件头损坏"
                riff_size = struct.unpack("<I", riff_hdr[4:8])[0]
                if riff_size + 8 > actual_size + 16:
                    return f"WAV 文件被截断（头部声明 {riff_size + 8} 字节，实际仅 {actual_size} 字节）"
                # Walk chunks to verify declared `data` chunk fits inside the actual file
                found_data = False
                pos = 12
                while pos + 8 <= actual_size:
                    f.seek(pos)
                    ch = f.read(8)
                    if len(ch) < 8:
                        break
                    cid, csize = ch[:4], struct.unpack("<I", ch[4:8])[0]
                    if cid == b"data":
                        found_data = True
                        if pos + 8 + csize > actual_size:
                            return f"WAV 音频数据被截断（声明 {csize} 字节，实际仅 {max(0, actual_size - pos - 8)} 字节）"
                        break
                    pos += 8 + csize + (csize & 1)
                if not found_data:
                    return "WAV 缺少有效音频数据块"

            with wave.open(str(file_path), "rb") as wf:
                nframes = wf.getnframes()
                nchannels = wf.getnchannels()
                sampwidth = wf.getsampwidth()
                framerate = wf.getframerate()
                if nframes <= 0 or framerate <= 0 or nchannels <= 0 or sampwidth <= 0:
                    return "WAV 音频帧参数异常"
                frame_bytes = nchannels * sampwidth
                expected_pcm = nframes * frame_bytes
                if actual_size < 44 + int(expected_pcm * 0.98):
                    return "WAV 音频内容不完整，疑似下载截断"
                # Seek to the final frame and verify it is actually readable
                wf.setpos(max(0, nframes - 1))
                tail = wf.readframes(1)
                if len(tail) < frame_bytes:
                    return "WAV 尾帧不可读，文件已截断"
        except Exception as exc:
            return f"WAV 完整性校验失败: {exc}"

    elif real_fmt == "m4a":
        try:
            with open(file_path, "rb") as f:
                pos = 0
                found_mdat = False
                while pos + 8 <= actual_size:
                    f.seek(pos)
                    hdr = f.read(8)
                    if len(hdr) < 8:
                        break
                    size, atom = struct.unpack(">I4s", hdr)
                    if size == 1:
                        ext_hdr = f.read(8)
                        if len(ext_hdr) < 8:
                            return "MP4/M4A 原子头损坏"
                        size = struct.unpack(">Q", ext_hdr)[0]
                    elif size == 0:
                        size = actual_size - pos
                    if size < 8 or pos + size > actual_size:
                        return "MP4/M4A 容器数据被截断"
                    if atom == b"mdat":
                        found_mdat = True
                    pos += size
                if not found_mdat:
                    return "MP4/M4A 缺少音频媒体数据块"
        except Exception as exc:
            return f"MP4/M4A 完整性校验失败: {exc}"

    elif real_fmt == "mp3":
        if duration_ms >= 10_000 and bitrate_kbps >= 32:
            expected_audio_bytes = int((bitrate_kbps * 1000 / 8) * (duration_ms / 1000))
            if actual_size < int(expected_audio_bytes * 0.65):
                return f"MP3 音频数据疑似截断（实际 {actual_size} 字节，远低于预期约 {expected_audio_bytes} 字节）"

    return None


def verify_audio_file(
    file_path: Path,
    expected_duration_ms: int = 0,
    expected_format: str = "",
    expected_bytes: int = 0,
    reject_unknown_duration_short_ms: int = 0,
) -> tuple[bool, dict]:
    """Read back downloaded file via mutagen to verify real container, readability, size, and duration (#02)."""
    if not file_path.exists():
        return False, {"reason": "文件不存在"}
    actual_size = file_path.stat().st_size
    if actual_size < 16_384:
        return False, {"reason": "文件为空或过小，疑似下载截断"}
    if expected_bytes > 0 and actual_size < int(expected_bytes * 0.98):
        return False, {"reason": f"下载不完整（实际 {actual_size} / 预期 {expected_bytes} 字节）"}

    try:
        audio = MutagenFile(file_path)
        if audio is None or audio.info is None:
            return False, {"reason": "音频文件头损坏，无法识别格式"}

        real_fmt = _detect_mutagen_format(audio)
        if not real_fmt:
            return False, {"reason": "无法确认实际音频容器格式"}

        if expected_format:
            exp_clean = expected_format.lstrip(".").lower()
            compat = {
                "m4a": {"m4a", "mp4", "aac"},
                "mp4": {"m4a", "mp4", "aac"},
                "mp3": {"mp3"},
                "flac": {"flac"},
                "ogg": {"ogg", "opus"},
                "opus": {"opus", "ogg"},
                "wav": {"wav"},
            }.get(exp_clean, {exp_clean})
            if real_fmt not in compat:
                return False, {"reason": f"音频格式不符（预期 {exp_clean.upper()}，实际 {real_fmt.upper()}）"}

        duration_ms = int(getattr(audio.info, "length", 0) * 1000)
        bitrate_kbps = int(getattr(audio.info, "bitrate", 0) // 1000)
        if duration_ms < 5_000:
            return False, {"reason": f"音频时长异常 ({duration_ms // 1000}s)", "duration_ms": duration_ms}

        integrity_err = _verify_container_integrity(file_path, real_fmt, actual_size, duration_ms, bitrate_kbps)
        if integrity_err:
            return False, {"reason": integrity_err}

        if (
            expected_duration_ms <= 0
            and reject_unknown_duration_short_ms > 0
            and duration_ms <= reject_unknown_duration_short_ms
        ):
            return False, {
                "reason": f"原曲时长未知且返回音频异常短 ({duration_ms // 1000}s)，疑似试听或提示音",
                "duration_ms": duration_ms,
                "unknown_duration_short": True,
            }

        # Strict duration tolerance: max(3s, expected * 2%) (#02)
        if expected_duration_ms > 0:
            tolerance_ms = duration_tolerance_ms(expected_duration_ms)
            diff_ms = abs(duration_ms - expected_duration_ms)
            if diff_ms > tolerance_ms:
                return False, {
                    "reason": f"音频时长偏差过大（实际 {duration_ms // 1000}s / 原曲 {expected_duration_ms // 1000}s）",
                    "duration_ms": duration_ms,
                    "expected_duration_ms": expected_duration_ms,
                    "tolerance_ms": tolerance_ms,
                }

        return True, {
            "duration_ms": duration_ms,
            "bitrate_kbps": bitrate_kbps,
            "format": real_fmt,
        }
    except Exception as exc:
        return False, {"reason": f"音频校验失败: {exc}"}


def duration_tolerance_ms(expected_duration_ms: int) -> int:
    """Shared duration tolerance for automatic and manual-supplement checks."""
    return max(3_000, int(expected_duration_ms * 0.02))


def write_audio_tags(
    file_path: Path,
    title: str,
    artist: str,
    album: str,
    year: str = "",
    track_number: str = "",
    disc_number: str = "",
    cover_bytes: Optional[bytes] = None,
    cover_mime: str = "image/jpeg",
    lyric_text: str = "",
) -> None:
    """Write standard Vorbis / ID3v2.3 / MP4 tags + embedded cover & lyrics."""
    suffix = file_path.suffix.lower()
    primary_artist = artist.split("&")[0].strip() if artist else ""

    if suffix == ".flac":
        audio = FLAC(file_path)
        audio["title"] = title
        if artist:
            audio["artist"] = artist
        if primary_artist:
            audio["albumartist"] = primary_artist
        if album:
            audio["album"] = album
        if year:
            audio["date"] = year
        if track_number:
            audio["tracknumber"] = track_number
        if disc_number:
            audio["discnumber"] = disc_number
        if lyric_text:
            audio["lyrics"] = lyric_text
        if cover_bytes:
            pic = Picture()
            pic.type = 3
            pic.mime = cover_mime
            pic.desc = "Cover"
            pic.data = cover_bytes
            audio.clear_pictures()
            audio.add_picture(pic)
        audio.save()

    elif suffix == ".mp3":
        try:
            tags = ID3(file_path)
        except ID3NoHeaderError:
            audio = MP3(file_path)
            audio.add_tags()
            tags = audio.tags

        tags.delall("TIT2")
        tags.add(TIT2(encoding=3, text=title))
        if artist:
            tags.delall("TPE1")
            tags.add(TPE1(encoding=3, text=artist))
        if primary_artist:
            tags.delall("TPE2")
            tags.add(TPE2(encoding=3, text=primary_artist))
        if album:
            tags.delall("TALB")
            tags.add(TALB(encoding=3, text=album))
        if year:
            tags.delall("TDRC")
            tags.add(TDRC(encoding=3, text=year))
        if track_number:
            tags.delall("TRCK")
            tags.add(TRCK(encoding=3, text=track_number))
        if disc_number:
            tags.delall("TPOS")
            tags.add(TPOS(encoding=3, text=disc_number))
        if lyric_text:
            tags.delall("USLT")
            tags.add(USLT(encoding=3, lang="zho", desc="", text=lyric_text))
        if cover_bytes:
            tags.delall("APIC")
            tags.add(APIC(encoding=3, mime=cover_mime, type=3, desc="Cover", data=cover_bytes))
        tags.save(file_path, v2_version=3)

    elif suffix in (".m4a", ".mp4", ".aac"):
        audio = MP4(file_path)
        audio["\xa9nam"] = [title]
        if artist:
            audio["\xa9ART"] = [artist]
        if primary_artist:
            audio["aART"] = [primary_artist]
        if album:
            audio["\xa9alb"] = [album]
        if year:
            audio["\xa9day"] = [year]
        if lyric_text:
            audio["\xa9lyr"] = [lyric_text]
        if cover_bytes:
            fmt = MP4Cover.FORMAT_PNG if "png" in cover_mime else MP4Cover.FORMAT_JPEG
            audio["covr"] = [MP4Cover(cover_bytes, imageformat=fmt)]
        audio.save()
