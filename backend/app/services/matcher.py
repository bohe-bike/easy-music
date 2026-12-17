from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from app.models.schemas import TrackItem

# Ordered version patterns — restrict positional context so "Live Forever" is NOT misclassified (#07)
VERSION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "Live",
        re.compile(
            r"(?:[\(\[（【][^()\[\]（）【】]*\blive\b[^()\[\]（）【】]*[\)\]）】]|[-–—]\s*live\b|\blive\s*(?:version|ver\.?|版)|现场版?|演唱会|音乐会|unplugged)",
            re.IGNORECASE,
        ),
    ),
    ("伴奏", re.compile(r"(?:伴奏|纯音乐|\binstrumental\b|\binst\.?\b|karaoke|卡拉ok|和声伴奏)", re.IGNORECASE)),
    ("翻唱", re.compile(r"(?:翻唱|翻自|[\(\[（【][^()\[\]（）【】]*\bcover\b[^()\[\]（）【】]*[\)\]）】]|[-–—]\s*cover\b)", re.IGNORECASE)),
    ("Remix", re.compile(r"(?:\bremix\b|[\(\[（【][^()\[\]（）【】]*\bdj\b[^()\[\]（）【】]*[\)\]）】]|电音版|混音版)", re.IGNORECASE)),
    ("重制", re.compile(r"(?:重制|\bremaster(?:ed)?\b|复刻版)", re.IGNORECASE)),
    ("Acoustic", re.compile(r"(?:\bacoustic\b|不插电|木吉他版)", re.IGNORECASE)),
    ("Demo", re.compile(r"(?:[\(\[（【][^()\[\]（）【】]*\bdemo\b[^()\[\]（）【】]*[\)\]）】]|[-–—]\s*demo\b|小样)", re.IGNORECASE)),
]

BRACKET_RE = re.compile(r"[\(\[（【]([^()\[\]（）【】]+)[\)\]）】]")
TRAILING_OST_RE = re.compile(r"\s*[-–—]\s*《[^》]+》.*$")
OST_BRACKET_RE = re.compile(
    r"(?:《[^》]+》|主题曲|插曲|片尾曲|片头曲|推广曲|宣传曲|原声|电视剧|电影|影视|动画|游戏|\bost\b)",
    re.IGNORECASE,
)
STRICT_VERSION_KEEP_RE = re.compile(r"(?:tv\s*版|tv\s*size|short\s*ver|完整版|加长版)", re.IGNORECASE)
CLEAN_PUNCT_RE = re.compile(r"[^\w\u4e00-\u9fff]+", re.UNICODE)
QUALITY_RANK = {"flac": 3, "320k": 2, "192k": 1, "128k": 0}
DEFAULT_STUDIO_LABELS = {"录音室版", "原版", "studio", "original"}
SLASH_BAND_NAMES = {"ac/dc", "t/s", "o/a"}


def extract_version_tag(title: str, explicit_tag: str = "") -> str:
    cleaned = (explicit_tag or "").strip()
    if cleaned and cleaned.lower() not in DEFAULT_STUDIO_LABELS:
        return cleaned
    for label, pattern in VERSION_PATTERNS:
        if pattern.search(title or ""):
            return label
    return ""


def normalize_text(text: str) -> str:
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text).lower().strip()
    s = CLEAN_PUNCT_RE.sub("", s)
    return s


def normalize_base_title(title: str) -> str:
    """Strip bracketed version/OST annotations for base title comparison."""
    if not title:
        return ""
    s = unicodedata.normalize("NFKC", title)

    # Strip trailing "-《剧名》电视剧插曲" style OST subtitles (never strips version tags like "- Live")
    if not STRICT_VERSION_KEEP_RE.search(s):
        s = TRAILING_OST_RE.sub("", s)

    def _repl(m: re.Match[str]) -> str:
        inner = m.group(1)
        for _, pat in VERSION_PATTERNS:
            if pat.search(m.group(0)):
                return ""
        if STRICT_VERSION_KEEP_RE.search(inner):
            return m.group(0)
        if re.search(r"(?:feat\.?|ft\.?|版|ver\.?)", inner, re.IGNORECASE):
            return ""
        if OST_BRACKET_RE.search(inner):
            return ""
        return m.group(0)

    s = BRACKET_RE.sub(_repl, s)
    return normalize_text(s)


def split_artists(artist_str: str, structured: list[str] | None = None) -> list[str]:
    """Split artist string while preserving slash-named bands like AC/DC (#07)."""
    if structured:
        cleaned = [a.strip() for a in structured if a and a.strip()]
        if cleaned:
            return cleaned
    if not artist_str:
        return []
    raw = artist_str.strip()
    if raw.lower() in SLASH_BAND_NAMES:
        return [raw]
    # Protect AC/DC before splitting
    protected = re.sub(r"\bAC/DC\b", "AC__SLASH__DC", raw, flags=re.IGNORECASE)
    # Split on &, comma, ideographic comma, semicolon, feat/ft, OR spaced slash " / "
    parts = re.split(r"\s*(?:[&,、;；]+|\s+/\s+|\bfeat\.?\b|\bft\.?\b)\s*", protected, flags=re.IGNORECASE)
    return [p.replace("AC__SLASH__DC", "AC/DC").strip() for p in parts if p.strip()]


def build_norm_key(title: str, artist: str, version_tag: str = "", artists_list: list[str] | None = None) -> str:
    v = extract_version_tag(title, version_tag)
    base = normalize_base_title(title) or normalize_text(title)
    artists = split_artists(artist, artists_list)
    primary = normalize_text(artists[0]) if artists else ""
    return f"{base}|{primary}|{v.lower()}"


def best_quality(qualities: list[str], preferred: str = "auto") -> str:
    if not qualities:
        return "unknown"
    ordered = sorted(qualities, key=lambda q: QUALITY_RANK.get(q, -1), reverse=True)
    if preferred == "auto":
        return ordered[0]
    if preferred in qualities:
        return preferred
    return ordered[0]


@dataclass
class MatchCandidate:
    track: TrackItem
    score: int
    version_tag: str
    duration_diff_ms: int
    diff_summary: str
    quality_downgraded: bool = False
    chosen_quality: str = "320k"
    title_exact: bool = False
    artist_exact: bool = False
    both_durations_known: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "track": self.track.model_dump(),
            "score": self.score,
            "version_tag": self.version_tag or "录音室版",
            "duration_diff_ms": self.duration_diff_ms,
            "diff_summary": self.diff_summary,
            "quality_downgraded": self.quality_downgraded,
            "chosen_quality": self.chosen_quality,
        }


@dataclass
class MatchDecision:
    status: str  # "auto_ready" | "needs_review" | "unmatched"
    selected: MatchCandidate | None = None
    candidates: list[MatchCandidate] = field(default_factory=list)
    reason: str = ""


def evaluate_candidates(
    orig_title: str,
    orig_artist: str,
    orig_album: str,
    orig_duration_ms: int,
    orig_version_tag: str,
    raw_candidates: list[TrackItem],
    requested_quality: str = "auto",
    duration_tolerance_ms: int = 3000,
) -> MatchDecision:
    """
    Evaluate cross-source candidates according to §3.3 and Audit #07:
    - Fuzzy matching finds candidates, but auto_ready strictly requires:
      1. Exact normalized base title (c_base == o_base)
      2. Exact normalized primary artist (c_primary == o_primary)
      3. Exact recording version match (Studio vs Live/伴奏/翻唱)
      4. Both durations known (>0) AND diff <= 3s
      5. No requested quality downgrade (e.g. FLAC requested -> must have FLAC)
    """
    if not raw_candidates:
        return MatchDecision(status="unmatched", reason="未在可用音源中找到候选歌曲")

    o_base = normalize_base_title(orig_title) or normalize_text(orig_title)
    o_artists = [normalize_text(a) for a in split_artists(orig_artist) if normalize_text(a)]
    o_primary = o_artists[0] if o_artists else ""
    o_album = normalize_text(orig_album)
    o_ver = extract_version_tag(orig_title, orig_version_tag)

    scored: list[MatchCandidate] = []
    for cand in raw_candidates:
        c_ver = extract_version_tag(cand.title, cand.version_tag)
        c_base = normalize_base_title(cand.title) or normalize_text(cand.title)
        c_artists = [normalize_text(a) for a in split_artists(cand.artist, cand.artists) if normalize_text(a)]
        c_primary = c_artists[0] if c_artists else ""
        c_album = normalize_text(cand.album)

        title_exact = bool(o_base) and (c_base == o_base)
        title_partial = bool(o_base) and (o_base in c_base or c_base in o_base)
        if not title_exact and not title_partial:
            continue

        # Artist exact vs fuzzy (#07: "Adele Tribute" must NOT be exact match for "Adele")
        artist_exact = bool(o_primary) and (c_primary == o_primary or o_primary in c_artists)
        artist_fuzzy = False
        if not o_primary:
            artist_fuzzy = True
        elif not artist_exact and o_primary in normalize_text(cand.artist):
            artist_fuzzy = True

        if not artist_exact and not artist_fuzzy:
            continue

        version_match = c_ver.lower() == o_ver.lower()
        both_dur = orig_duration_ms > 0 and cand.duration_ms > 0
        dur_diff = abs(cand.duration_ms - orig_duration_ms) if both_dur else 0
        dur_ok = both_dur and (dur_diff <= duration_tolerance_ms)
        album_match = bool(o_album and c_album and (o_album == c_album or o_album in c_album or c_album in o_album))

        chosen_q = best_quality(cand.qualities, requested_quality)
        if requested_quality == "flac":
            quality_downgraded = chosen_q != "flac"
        elif requested_quality == "320k":
            quality_downgraded = chosen_q not in ("flac", "320k")
        else:
            quality_downgraded = False

        score = 0
        if title_exact:
            score += 45
        elif title_partial:
            score += 18
        if artist_exact:
            score += 35
        elif artist_fuzzy:
            score += 12
        if version_match:
            score += 25
        if dur_ok:
            score += 18
        elif both_dur and dur_diff <= 10000:
            score += 4
        if album_match:
            score += 10
        score += QUALITY_RANK.get(chosen_q, 0) * 2
        if cand.is_trial_only:
            score -= 60

        notes: list[str] = []
        if not title_exact:
            notes.append(f"歌名差异：{cand.title}")
        if not artist_exact and o_primary:
            notes.append(f"歌手差异：{cand.artist}")
        if not version_match:
            notes.append(f"版本差异：{c_ver or '录音室版'}（原曲为{o_ver or '录音室版'}）")
        if not both_dur:
            notes.append("缺少时长无法核对")
        elif dur_diff > duration_tolerance_ms:
            diff_sec = round((cand.duration_ms - orig_duration_ms) / 1000)
            direction = f"长 {abs(diff_sec)} 秒" if diff_sec > 0 else f"短 {abs(diff_sec)} 秒"
            notes.append(f"比原曲{direction}")
        if quality_downgraded:
            lbl = "待解析" if chosen_q == "unknown" else chosen_q.upper()
            notes.append(f"未满足 {requested_quality.upper()}（候选：{lbl}）")
        if cand.is_trial_only:
            notes.append(f"仅试听 ({cand.trial_duration_ms // 1000}s)")
        if not notes:
            notes.append("与原曲专辑、版本及一致" if album_match else "版本与时长一致")

        scored.append(
            MatchCandidate(
                track=cand,
                score=score,
                version_tag=c_ver,
                duration_diff_ms=dur_diff,
                diff_summary=" · ".join(notes),
                quality_downgraded=quality_downgraded,
                chosen_quality="auto" if chosen_q == "unknown" else chosen_q,
                title_exact=title_exact,
                artist_exact=artist_exact,
                both_durations_known=both_dur,
            )
        )

    if not scored:
        return MatchDecision(status="unmatched", reason="未找到歌名与歌手匹配的候选版本")

    seen: set[tuple[str, str]] = set()
    unique_scored: list[MatchCandidate] = []
    for item in sorted(scored, key=lambda x: x.score, reverse=True):
        key = (item.track.source, item.track.song_id)
        if key not in seen:
            seen.add(key)
            unique_scored.append(item)
    top_candidates = unique_scored[:5]
    best = top_candidates[0]

    best_ver_match = best.version_tag.lower() == o_ver.lower()
    best_dur_ok = best.both_durations_known and (best.duration_diff_ms <= duration_tolerance_ms)

    has_conflict = False
    if len(top_candidates) > 1:
        second = top_candidates[1]
        if second.version_tag.lower() != best.version_tag.lower() and (
            best.score - second.score <= 15
            or (QUALITY_RANK.get(second.chosen_quality, -1) > QUALITY_RANK.get(best.chosen_quality, -1))
        ):
            has_conflict = True
        elif best.score == second.score and best.track.album != second.track.album:
            has_conflict = True

    if (
        best.title_exact
        and best.artist_exact
        and best_ver_match
        and best_dur_ok
        and not best.quality_downgraded
        and not best.track.is_trial_only
        and not has_conflict
    ):
        return MatchDecision(
            status="auto_ready",
            selected=best,
            candidates=top_candidates,
            reason=best.diff_summary,
        )

    reason_parts = []
    if not best.title_exact:
        reason_parts.append("歌名不完全一致")
    if not best.artist_exact:
        reason_parts.append("歌手不完全一致")
    if not best_ver_match:
        reason_parts.append("录音版本与原曲不一致")
    if not best.both_durations_known:
        reason_parts.append("缺少时长信息")
    elif best.duration_diff_ms > duration_tolerance_ms:
        reason_parts.append("时长差异超过 3 秒")
    if best.quality_downgraded:
        reason_parts.append("需确认降质")
    if has_conflict:
        reason_parts.append("存在多个版本候选")
    if best.track.is_trial_only:
        reason_parts.append("仅含试听片段")
    if not reason_parts:
        reason_parts.append("建议核对版本")

    return MatchDecision(
        status="needs_review",
        selected=best,
        candidates=top_candidates,
        reason="，".join(reason_parts),
    )
