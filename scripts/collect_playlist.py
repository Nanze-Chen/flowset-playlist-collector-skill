#!/usr/bin/env python3
"""Standalone NetEase Cloud Music & QQ Music playlist collector for Flowset ML.

Zero third-party dependencies (Python 3.9+ stdlib only).
Prioritizes unauthenticated full-playlist fetching (handling NetEase trackIds
batching and QQ Music 500-song pagination), supports local-only temporary
Cookie or raw-JSON authorization for private playlists, and enforces strict
credential/PII desensitization on all exported files.
"""
from __future__ import annotations

import argparse
import base64
import csv
from datetime import datetime, timedelta, timezone
import getpass
import gzip
import json
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.parse
import urllib.request

SCHEMA_VERSION = "flowset.collected-playlist/v1"
PLAYABLE_SWITCH_BIT = 0x01000000
NETEASE_BATCH_SIZE = 400
QQ_PAGE_SIZE = 500
DEFAULT_LINK_VERIFY_SAMPLE = 5
NETEASE_FAVORITES_ENTRY_URL = "https://music.163.com/#/my/"
QQ_FAVORITES_ENTRY_URL = "https://y.qq.com/n/ryqq/profile/like/song"

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'）)】\]]+")
_INVISIBLE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]+")
_WHITESPACE_RE = re.compile(r"[\s\xa0]+")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_NOISY_PAREN_RE = re.compile(
    r"\s*[\(\[（【]\s*(?:"
    r"explicit|clean|remaster(?:ed)?(?:\s+\d{4})?|live(?:\s+[^\)\]）】]*)?|"
    r"recorded\s+\d{4}|orchestral\s+version|album\s+version|single\s+version|radio\s+edit|"
    r"(?:feat|ft|prod)\.?\s+[^\)\]）】]+"
    r")\s*[\)\]）】]",
    re.IGNORECASE,
)
_TRAILING_CJK_NOTE_RE = re.compile(r"\s*[\(（][^\)）]*[\u4e00-\u9fff][^\)）]*[\)）]\s*$")

_FORBIDDEN_KEYS = {
    "cookie",
    "cookies",
    "music_u",
    "qm_keyst",
    "qqmusic_key",
    "authst",
    "p_skey",
    "skey",
    "uin",
    "host_uin",
    "encrypt_uin",
    "encrypt_ai_uin",
    "login_uin",
    "wxuin",
    "login",
    "headurl",
    "creator",
}

CSV_COLUMNS = (
    "order",
    "platform",
    "playlistId",
    "playlistName",
    "songId",
    "numericId",
    "title",
    "subtitle",
    "artist",
    "album",
    "duration",
    "releaseDate",
    "playable",
    "availability",
    "url",
    "importLine",
    "addedAt",
)


class PlaylistCollectorError(RuntimeError):
    """Base user-facing collection error."""


class PlaylistAuthRequiredError(PlaylistCollectorError):
    """Raised when a playlist is private or requires local Cookie authorization."""


def clean_text(value: Any, *, replace_delim: bool = False) -> str:
    text = _INVISIBLE_RE.sub("", str(value or ""))
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if replace_delim and " - " in text:
        text = text.replace(" - ", " · ")
    return text


def clean_artist(artist: Any) -> str:
    text = clean_text(artist, replace_delim=False)
    return text.replace(" - ", "-") if " - " in text else text


def normalize_user_tag(raw_tag: Any) -> str:
    """Validate and normalize a voluntary test-user alias, blocking accidental PII or credentials."""
    tag = clean_text(raw_tag, replace_delim=False)
    if not tag:
        return ""
    if len(tag) > 36:
        raise PlaylistCollectorError("用户标识（--user-tag）过长（请控制在 36 个字符以内的昵称或代号）。")
    if re.search(r"https?://", tag, re.IGNORECASE) or "@" in tag:
        raise PlaylistCollectorError("用户标识（--user-tag）请使用简短昵称或代号（如 alex、小王），请勿填入链接或邮箱。")
    if re.fullmatch(r"1[3-9]\d{9}", tag) or re.fullmatch(r"\d{6,}", tag):
        raise PlaylistCollectorError("为保护隐私，用户标识（--user-tag）请勿使用手机号或纯数字平台账号 ID，请改用昵称或代号（如 alex、user01）。")
    if "=" in tag or re.search(r"\b(?:cookie|music_u|qm_keyst|qqmusic_key|p_skey|skey|authst)\b", tag, re.IGNORECASE):
        raise PlaylistCollectorError("用户标识（--user-tag）检测到疑似 Cookie 凭据片段，已拦截。")
    return tag


def strip_noisy_title_tags(title: Any) -> str:
    text = clean_text(title, replace_delim=False)
    prev = None
    while prev != text:
        prev = text
        text = _NOISY_PAREN_RE.sub("", text).strip()
    m = _TRAILING_CJK_NOTE_RE.search(text)
    if m and m.start() >= 3:
        prefix = text[: m.start()].strip()
        if prefix and not _CJK_RE.search(prefix):
            text = prefix
    return clean_text(text, replace_delim=True)


def build_import_line(title: str, artists: Sequence[str]) -> str:
    t_clean = strip_noisy_title_tags(title) or clean_text(title, replace_delim=True) or "未知歌曲"
    cleaned_artists = [clean_artist(a) for a in artists if clean_artist(a)]
    if not cleaned_artists:
        a_clean = "未知歌手"
    elif 2 <= len(cleaned_artists) <= 3 and len("/".join(cleaned_artists)) <= 48:
        a_clean = "/".join(cleaned_artists)
    else:
        a_clean = cleaned_artists[0]
    return f"{t_clean} - {a_clean}"


def is_playable_qq_switch(switch_val: Any) -> bool:
    try:
        return (int(switch_val or 0) & PLAYABLE_SWITCH_BIT) != 0
    except (TypeError, ValueError):
        return False


def _epoch_ms_to_iso_and_year(ms_val: Any) -> tuple[str, int | None]:
    try:
        ms = int(ms_val or 0)
    except (TypeError, ValueError):
        return "", None
    if ms == 0:
        return "", None
    try:
        dt = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=ms)
        if 1900 <= dt.year <= 2100:
            return dt.strftime("%Y-%m-%d"), dt.year
    except OverflowError:
        pass
    return "", None


def _epoch_ms_to_timestamp_iso(ms_val: Any) -> str | None:
    try:
        ms = int(ms_val or 0)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    try:
        dt = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=ms)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except OverflowError:
        return None


def parse_cookie_input(raw_text: str, *, platform: str = "") -> str:
    """Extract a clean `k=v; k2=v2` Cookie header from raw text, cURL, PowerShell, fetch, or bare token."""
    text = (raw_text or "").strip()
    if not text:
        return ""

    # 1. Chrome/Edge "Copy as PowerShell": System.Net.Cookie("name", "value", ...)
    ps_pairs = re.findall(r'System\.Net\.Cookie\(\s*"([^"]+)"\s*,\s*"([^"]*)"', text)
    if ps_pairs:
        return "; ".join(f"{k}={v}" for k, v in ps_pairs)

    # 2. Chrome/Edge "Copy as cURL": -H 'cookie: ...' / -b '...' / --cookie "..."
    m_curl = re.search(
        r"""(?:(?:-H|--header)\s+['"]cookie:\s*([^'"]+)['"]|(?:-b|--cookie)\s+['"]([^'"]+)['"])""",
        text,
        re.IGNORECASE,
    )
    if m_curl:
        return (m_curl.group(1) or m_curl.group(2) or "").strip()

    # 3. Chrome/Edge "Copy as fetch": "cookie": "..."
    m_fetch = re.search(r'"cookie"\s*:\s*"([^"]+)"', text, re.IGNORECASE)
    if m_fetch:
        return m_fetch.group(1).strip()

    # 4. Leading "Cookie:" header prefix
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()
    text = " ".join(line.strip() for line in text.splitlines() if line.strip())

    # 5. Bare NetEase MUSIC_U hex/token value without '='
    if "=" not in text and re.fullmatch(r"[A-Za-z0-9_-]{24,}", text):
        if platform == "netease" or len(text) >= 32:
            return f"MUSIC_U={text}"
    return text


def parse_cookie_dict(cookie_header: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (cookie_header or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if k:
                out[k] = v
    return out


def extract_cookie_secret_tokens(cookie_header: str) -> list[str]:
    """Collect non-trivial secret values from a Cookie header so export audit guarantees zero leakage."""
    secrets: list[str] = []
    for k, v in parse_cookie_dict(cookie_header).items():
        if len(v) >= 6 and not v.isdigit():
            secrets.append(v)
        elif k.lower() in ("uin", "wxuin", "o_cookie", "p_uin", "login_uin") and len(v) >= 5:
            secrets.append(v)
            digits = v.lstrip("oO0")
            if len(digits) >= 5:
                secrets.append(digits)
    return secrets


def compute_qq_gtk(key: str) -> int:
    h = 5381
    for ch in key or "":
        h += (h << 5) + ord(ch)
    return h & 0x7FFFFFFF


def _default_redirect_resolver(url: str, headers: dict[str, str]) -> str:
    # Build a cookie-free opener so short-link redirect hops never receive user credentials.
    opener = urllib.request.build_opener()
    safe_headers = {k: v for k, v in headers.items() if k.lower() != "cookie"}
    req = urllib.request.Request(url, headers=safe_headers, method="GET")
    with opener.open(req, timeout=12) as resp:
        final_url = resp.geturl()
        if final_url and final_url != url:
            return final_url
        body = resp.read(8192).decode("utf-8", errors="ignore")
    m_meta = re.search(r'url=([^\s"\'>]+)', body, re.IGNORECASE)
    return m_meta.group(1) if m_meta else url


def parse_playlist_input(
    raw_input: str,
    *,
    platform_hint: str = "",
    my_favorites: bool = False,
    redirect_resolver: Callable[[str, dict[str, str]], str] | None = None,
) -> dict[str, str]:
    """Resolve user-pasted share text, short link, playlist URL, profile URL, or raw ID."""
    hint = (platform_hint or "").strip().lower()
    if hint in ("163", "wy", "wangyiyun", "netease_cloud"):
        hint = "netease"
    elif hint in ("qqmusic", "tencent", "yqq"):
        hint = "qq"

    text = (raw_input or "").strip()
    if my_favorites and not text:
        if hint not in ("netease", "qq"):
            raise PlaylistCollectorError("使用 --my-favorites 时请通过 --platform netease 或 --platform qq 指定平台。")
        return {"platform": hint, "targetType": "user_favorites", "id": "self", "sourceUrl": ""}

    if not text:
        raise PlaylistCollectorError("未提供歌单链接或歌单 ID。")

    # Pure numeric ID with platform hint
    if re.fullmatch(r"\d{4,22}", text):
        if hint not in ("netease", "qq"):
            raise PlaylistCollectorError("输入纯数字歌单 ID 时，请同时指定 --platform netease 或 --platform qq。")
        return {"platform": hint, "targetType": "playlist", "id": text, "sourceUrl": ""}

    m_url = _URL_IN_TEXT_RE.search(text)
    url = m_url.group(0).rstrip(".,;，。；！!") if m_url else text
    resolver = redirect_resolver or _default_redirect_resolver

    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc.lower()
    if any(short_h in host for short_h in ("163cn.tv", "c6.y.qq.com", "url.cn")):
        url = resolver(url, {"User-Agent": BROWSER_UA})
        parsed = urllib.parse.urlsplit(url)
        host = parsed.netloc.lower()

    # Combine standard query params + hash-fragment query params (e.g. music.163.com/#/playlist?id=123)
    combined_path = parsed.path or ""
    query_params = dict(urllib.parse.parse_qsl(parsed.query))
    if parsed.fragment:
        frag_split = urllib.parse.urlsplit(parsed.fragment)
        combined_path = f"{combined_path}/{frag_split.path}"
        query_params.update(dict(urllib.parse.parse_qsl(frag_split.query)))

    if "163.com" in host or hint == "netease":
        if "/user/home" in combined_path or "/m/user" in combined_path:
            uid = query_params.get("id") or query_params.get("uid") or ""
            if uid:
                return {"platform": "netease", "targetType": "user_favorites", "id": str(uid), "sourceUrl": url}
        pid = query_params.get("id") or ""
        if not pid:
            m_p = re.search(r"/playlist/(\d+)", combined_path)
            if m_p:
                pid = m_p.group(1)
        if pid:
            return {"platform": "netease", "targetType": "playlist", "id": str(pid), "sourceUrl": url}
        raise PlaylistCollectorError(f"无法从网易云链接中解析出歌单 ID：{url}")

    if "qq.com" in host or hint == "qq":
        if "/profile/like" in combined_path and not (query_params.get("uin") or query_params.get("userid")):
            return {"platform": "qq", "targetType": "user_favorites", "id": "self", "sourceUrl": url}
        if "/profile" in combined_path:
            euin = query_params.get("uin") or query_params.get("userid") or query_params.get("hosteuin") or ""
            if euin:
                return {"platform": "qq", "targetType": "user_favorites", "id": str(euin), "sourceUrl": url}
        did = query_params.get("id") or query_params.get("disstid") or query_params.get("tid") or ""
        if not did:
            m_q = re.search(r"/(?:playlist|playsquare)/(\d+)", combined_path)
            if m_q:
                did = m_q.group(1)
        if did:
            return {"platform": "qq", "targetType": "playlist", "id": str(did), "sourceUrl": url}
        raise PlaylistCollectorError(f"无法从 QQ 音乐链接中解析出歌单 ID：{url}")

    raise PlaylistCollectorError(f"暂不支持或无法识别该链接所属平台（仅支持网易云音乐与 QQ 音乐）：{raw_input}")


def _default_http_post_form(url: str, form: Mapping[str, str], headers: Mapping[str, str]) -> dict[str, Any]:
    body = urllib.parse.urlencode(form).encode("utf-8")
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_err = exc
            time.sleep(0.35 * (attempt + 1))
    raise PlaylistCollectorError(f"请求接口失败 ({url}): {last_err}") from last_err


def _default_http_post_json(url: str, payload: Mapping[str, Any], headers: Mapping[str, str]) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    hdrs = {"Content-Type": "application/json", **dict(headers)}
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_err = exc
            time.sleep(0.35 * (attempt + 1))
    raise PlaylistCollectorError(f"请求接口失败 ({url}): {last_err}") from last_err


def _default_http_get_json(url: str, headers: Mapping[str, str]) -> dict[str, Any]:
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=dict(headers), method="GET")
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
                if raw.startswith("jsonCallback(") and raw.endswith(")"):
                    raw = raw[len("jsonCallback(") : -1]
                return json.loads(raw)
        except Exception as exc:
            last_err = exc
            time.sleep(0.35 * (attempt + 1))
    raise PlaylistCollectorError(f"请求接口失败 ({url}): {last_err}") from last_err


def _build_summary(tracks: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    playable_cnt = sum(1 for t in tracks if t.get("playable"))
    artists = {a for t in tracks for a in (t.get("artists") or []) if a}
    return {
        "totalTracks": len(tracks),
        "playableTracks": playable_cnt,
        "unavailableTracks": len(tracks) - playable_cnt,
        "totalDurationSec": sum(int(t.get("duration") or 0) for t in tracks),
        "uniqueArtistCount": len(artists),
    }


def _wrap_collection_doc(
    *,
    platform: str,
    playlist_id: str,
    playlist_name: str,
    kind: str,
    playlist_url: str,
    description: str,
    tags: list[str],
    declared_count: int,
    auth_mode: str,
    warnings: list[str],
    tracks: list[dict[str, Any]],
    user_tag: str = "",
) -> dict[str, Any]:
    return {
        "schemaVersion": SCHEMA_VERSION,
        "collectedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "userTag": user_tag or None,
        "platform": platform,
        "playlist": {
            "id": str(playlist_id),
            "name": playlist_name,
            "kind": kind,
            "url": playlist_url,
            "description": description,
            "tags": tags,
            "declaredTrackCount": declared_count,
            "exportedTrackCount": len(tracks),
            "isComplete": len(tracks) >= declared_count if declared_count > 0 else True,
            "authMode": auth_mode,
            "warnings": warnings,
        },
        "privacy": {
            "sanitized": True,
            "containsCredentials": False,
            "redactedCategories": [
                "session_credentials",
                "account_identifiers",
                "creator_profile",
                "avatar_url",
            ],
        },
        "summary": _build_summary(tracks),
        "extensions": {
            "preferenceProfile": None,
            "subPlaylists": None,
            "holdoutConfig": None,
        },
        "tracks": tracks,
    }


# ---------------------------------------------------------------------------
# NetEase Cloud Music collector
# ---------------------------------------------------------------------------


def _netease_headers(cookie_header: str = "") -> dict[str, str]:
    base_cookie = "os=pc; appver=2.10.13"
    merged_cookie = f"{base_cookie}; {cookie_header}" if cookie_header else base_cookie
    return {
        "User-Agent": BROWSER_UA,
        "Referer": "https://music.163.com/",
        "Cookie": merged_cookie,
    }


def resolve_netease_favorites_playlist_id(
    uid_or_self: str,
    *,
    cookie_header: str = "",
    http_post_form: Callable[[str, dict[str, str], dict[str, str]], dict[str, Any]] | None = None,
) -> str:
    post_fn = http_post_form or _default_http_post_form
    headers = _netease_headers(cookie_header)
    uid = uid_or_self
    if uid == "self":
        if not cookie_header:
            raise PlaylistAuthRequiredError(
                "拉取当前登录账号的网易云「我喜欢的音乐」需要本地临时授权（--prompt-cookie 或 --cookie-file），"
                "或者直接粘贴该歌单的公开分享链接免登录拉取。"
            )
        acc = post_fn("https://music.163.com/api/nuser/account/get", {}, headers)
        uid_val = ((acc.get("account") or {}).get("id")) or ((acc.get("profile") or {}).get("userId"))
        if not uid_val:
            raise PlaylistAuthRequiredError("本地网易云 Cookie 无效或已过期，未能识别登录账号。请重新复制或改用公开歌单链接。")
        uid = str(uid_val)

    up_doc = post_fn(
        "https://music.163.com/api/user/playlist/",
        {"uid": str(uid), "limit": "20", "offset": "0"},
        headers,
    )
    playlists = up_doc.get("playlist") or []
    if not playlists:
        raise PlaylistCollectorError(f"未找到该网易云用户的公开歌单（可能设为隐私）：UID={uid}")
    for pl in playlists:
        if int(pl.get("specialType") or 0) == 5:
            return str(pl["id"])
    return str(playlists[0]["id"])


def _normalize_netease_track(
    order: int,
    song: Mapping[str, Any],
    priv: Mapping[str, Any],
    added_at_ms: Any = None,
) -> dict[str, Any]:
    sid = str(song.get("id") or "")
    title = clean_text(song.get("name") or "") or f"未知歌曲_{sid}"
    aliases = [clean_text(x) for x in (song.get("alia") or song.get("tns") or []) if clean_text(x)]
    subtitle = " / ".join(aliases)
    ar_raw = song.get("ar") or song.get("artists") or []
    artists = [clean_artist(a.get("name")) for a in ar_raw if isinstance(a, Mapping) and clean_artist(a.get("name"))]
    artist_display = " / ".join(artists) if artists else "未知歌手"

    al_raw = song.get("al") or song.get("album") or {}
    album_name = clean_text(al_raw.get("name") if isinstance(al_raw, Mapping) else "")
    album_id = str(al_raw.get("id") or "") if isinstance(al_raw, Mapping) and al_raw.get("id") else ""

    dur_ms = int(song.get("dt") or song.get("duration") or 0)
    duration_sec = int(round(dur_ms / 1000.0)) if dur_ms > 0 else 0
    rel_date, rel_year = _epoch_ms_to_iso_and_year(song.get("publishTime"))

    st = int(priv.get("st") if priv.get("st") is not None else (song.get("st") or 0))
    fee = int(priv.get("fee") if priv.get("fee") is not None else (song.get("fee") or 0))
    if st < 0:
        playable = False
        availability = "grey_no_copyright"
    else:
        playable = True
        if fee == 1:
            availability = "vip"
        elif fee == 4:
            availability = "paid_album"
        else:
            availability = "free"

    return {
        "order": order,
        "id": sid,
        "songId": sid,
        "numericId": sid,
        "platform": "netease",
        "title": title,
        "subtitle": subtitle,
        "artist": artist_display,
        "artists": artists,
        "album": album_name,
        "albumId": album_id,
        "duration": duration_sec,
        "releaseDate": rel_date,
        "releaseYear": rel_year,
        "url": f"https://music.163.com/#/song?id={sid}" if sid else "",
        "playable": playable,
        "availability": availability,
        "importLine": build_import_line(title, artists),
        "addedAt": _epoch_ms_to_timestamp_iso(added_at_ms),
        "platformMeta": {
            "neteaseFee": fee,
            "neteaseStatus": st,
        },
    }


def collect_netease_playlist(
    playlist_id: str,
    *,
    cookie_header: str = "",
    max_tracks: int = 0,
    keep_raw_title: bool = False,
    http_post_form: Callable[[str, dict[str, str], dict[str, str]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    post_fn = http_post_form or _default_http_post_form
    headers = _netease_headers(cookie_header)
    auth_mode = "local_cookie" if cookie_header else "public_anonymous"

    doc = post_fn(
        "https://music.163.com/api/v6/playlist/detail",
        {"id": str(playlist_id), "n": "0", "s": "0"},
        headers,
    )
    code = int(doc.get("code") or 0)
    pl = doc.get("playlist") or {}
    if code in (401, 403, 20001) or (not pl and code != 200):
        raise PlaylistAuthRequiredError(
            f"该网易云歌单为私密歌单或受访问限制（code={code}）。"
            "可选择：① 在手机/电脑网易云临时将歌单设为「公开」1 分钟后免登录重跑；"
            "② 保持私密，加 --prompt-cookie 本地临时粘贴浏览器 Cookie（导出文件会自动彻底脱敏）。"
        )
    if not pl:
        raise PlaylistCollectorError(f"未找到网易云歌单（ID={playlist_id}，code={code}），请检查链接是否正确。")

    declared_count = int(pl.get("trackCount") or 0)
    privacy_flag = int(pl.get("privacy") or 0)
    track_id_entries = list(pl.get("trackIds") or [])
    inline_tracks = list(pl.get("tracks") or [])

    if declared_count > 0 and not track_id_entries and not inline_tracks:
        if privacy_flag != 0 and not cookie_header:
            raise PlaylistAuthRequiredError(
                "该网易云歌单已设为隐私（「仅自己可见」），免登录无法读取曲目。"
                "请临时改为公开后重跑，或添加 --prompt-cookie 使用本地临时授权。"
            )

    special_type = int(pl.get("specialType") or 0)
    raw_name = clean_text(pl.get("name") or "") or f"网易云歌单_{playlist_id}"
    is_favorites = special_type == 5 or raw_name == "我喜欢的音乐" or raw_name.endswith("喜欢的音乐")
    kind = "favorites" if is_favorites else "custom"
    # Strip account nickname prefix from NetEase '<昵称>喜欢的音乐' by default for privacy
    if is_favorites and not keep_raw_title and raw_name.endswith("喜欢的音乐"):
        playlist_name = "我喜欢的音乐"
    else:
        playlist_name = raw_name

    warnings: list[str] = []
    if not track_id_entries and inline_tracks:
        track_id_entries = [{"id": t.get("id")} for t in inline_tracks if t.get("id")]

    if max_tracks and max_tracks > 0 and len(track_id_entries) > max_tracks:
        warnings.append(f"按 --max-tracks={max_tracks} 截断（原歌单共 {len(track_id_entries)} 首）。")
        track_id_entries = track_id_entries[:max_tracks]

    song_by_id: dict[str, Mapping[str, Any]] = {str(t.get("id")): t for t in inline_tracks if t.get("id")}
    priv_by_id: dict[str, Mapping[str, Any]] = {
        str(p.get("id")): p for p in (doc.get("privileges") or []) if isinstance(p, Mapping) and p.get("id")
    }

    missing_ids = [str(item["id"]) for item in track_id_entries if item.get("id") and str(item["id"]) not in song_by_id]
    for start in range(0, len(missing_ids), NETEASE_BATCH_SIZE):
        chunk = missing_ids[start : start + NETEASE_BATCH_SIZE]
        c_payload = json.dumps([{"id": int(x) if x.isdigit() else x} for x in chunk], separators=(",", ":"))
        sd_doc = post_fn("https://music.163.com/api/v3/song/detail", {"c": c_payload}, headers)
        for s in sd_doc.get("songs") or []:
            if isinstance(s, Mapping) and s.get("id") is not None:
                song_by_id[str(s["id"])] = s
        for p in sd_doc.get("privileges") or []:
            if isinstance(p, Mapping) and p.get("id") is not None:
                priv_by_id[str(p["id"])] = p

    tracks: list[dict[str, Any]] = []
    missing_detail_count = 0
    for idx, entry in enumerate(track_id_entries, start=1):
        sid = str(entry.get("id") or "")
        if not sid:
            continue
        song_obj = song_by_id.get(sid)
        priv_obj = priv_by_id.get(sid) or {}
        if song_obj is None:
            missing_detail_count += 1
            tracks.append(
                {
                    "order": idx,
                    "id": sid,
                    "songId": sid,
                    "numericId": sid,
                    "platform": "netease",
                    "title": f"已下架或不可见曲目 ({sid})",
                    "subtitle": "",
                    "artist": "未知歌手",
                    "artists": [],
                    "album": "",
                    "albumId": "",
                    "duration": 0,
                    "releaseDate": "",
                    "releaseYear": None,
                    "url": f"https://music.163.com/#/song?id={sid}",
                    "playable": False,
                    "availability": "unavailable_deleted",
                    "importLine": "",
                    "addedAt": _epoch_ms_to_timestamp_iso(entry.get("at")),
                    "platformMeta": {"neteaseFee": 0, "neteaseStatus": -404},
                }
            )
        else:
            tracks.append(_normalize_netease_track(idx, song_obj, priv_obj, added_at_ms=entry.get("at")))

    if missing_detail_count:
        warnings.append(f"有 {missing_detail_count} 首曲目已被平台彻底删除或屏蔽元数据，仅保留歌曲 ID 与顺序占位。")
    if declared_count > len(tracks) and not (max_tracks and max_tracks > 0):
        warnings.append(
            f"歌单声明 {declared_count} 首，实际返回 {len(tracks)} 首（若含仅自己可见的网易云音乐云盘私传曲目，需附加本人 Cookie 才能拉出云盘曲目）。"
        )

    tags = [clean_text(t) for t in (pl.get("tags") or []) if clean_text(t)]
    desc = clean_text(pl.get("description") or "")
    return _wrap_collection_doc(
        platform="netease",
        playlist_id=str(pl.get("id") or playlist_id),
        playlist_name=playlist_name,
        kind=kind,
        playlist_url=f"https://music.163.com/#/playlist?id={pl.get('id') or playlist_id}",
        description=desc,
        tags=tags,
        declared_count=declared_count or len(tracks),
        auth_mode=auth_mode,
        warnings=warnings,
        tracks=tracks,
    )


# ---------------------------------------------------------------------------
# QQ Music collector
# ---------------------------------------------------------------------------


def _qq_headers(cookie_header: str = "") -> dict[str, str]:
    hdrs = {
        "User-Agent": BROWSER_UA,
        "Referer": "https://y.qq.com/",
    }
    if cookie_header:
        hdrs["Cookie"] = cookie_header
    return hdrs


def _qq_comm_from_cookie(cookie_header: str) -> dict[str, Any]:
    comm: dict[str, Any] = {"ct": 24, "cv": 10000, "format": "json"}
    if not cookie_header:
        return comm
    cdict = parse_cookie_dict(cookie_header)
    auth_key = cdict.get("qm_keyst") or cdict.get("qqmusic_key") or cdict.get("p_skey") or cdict.get("skey") or ""
    if auth_key:
        comm["authst"] = auth_key
        comm["g_tk"] = compute_qq_gtk(auth_key)
    wxuin = cdict.get("wxuin") or ""
    uin_raw = wxuin or cdict.get("uin") or cdict.get("p_uin") or cdict.get("o_cookie") or ""
    uin_digits = re.sub(r"\D+", "", uin_raw)
    if uin_digits:
        comm["uin"] = int(uin_digits) if len(uin_digits) < 18 else uin_digits
    if wxuin or cdict.get("login_type") == "2" or auth_key.startswith("W_X_"):
        comm["tmeLoginType"] = "1"
    elif uin_digits:
        comm["tmeLoginType"] = "2"
    return comm


def _normalize_qq_track(order: int, song: Mapping[str, Any]) -> dict[str, Any]:
    mid = clean_text(song.get("mid") or song.get("songmid") or "")
    num_id = str(song.get("id") or song.get("songid") or "")
    primary_id = mid or num_id
    title = clean_text(song.get("title") or song.get("name") or song.get("songname") or "") or f"未知歌曲_{primary_id}"
    subtitle = clean_text(song.get("subtitle") or "")

    raw_singers = song.get("singer") or []
    artists = [
        clean_artist(s.get("name") or s.get("title"))
        for s in raw_singers
        if isinstance(s, Mapping) and clean_artist(s.get("name") or s.get("title"))
    ]
    artist_display = " / ".join(artists) if artists else "未知歌手"

    album_obj = song.get("album")
    if isinstance(album_obj, Mapping):
        album_name = clean_text(album_obj.get("name") or album_obj.get("title") or "")
        album_id = clean_text(album_obj.get("mid") or album_obj.get("id") or "")
    else:
        album_name = clean_text(song.get("albumname") or "")
        album_id = clean_text(song.get("albummid") or "")

    duration_sec = int(song.get("interval") or 0)
    rel_date = clean_text(song.get("time_public") or "")
    rel_year: int | None = None
    if len(rel_date) >= 4 and rel_date[:4].isdigit():
        y = int(rel_date[:4])
        if 1900 <= y <= 2100:
            rel_year = y

    action = song.get("action") if isinstance(song.get("action"), Mapping) else {}
    switch_val = int(action.get("switch") or song.get("switch") or 0)
    pay = song.get("pay") if isinstance(song.get("pay"), Mapping) else {}
    playable = is_playable_qq_switch(switch_val)
    if not playable:
        availability = "grey_no_copyright"
    elif int(pay.get("pay_play") or 0) == 1:
        availability = "vip"
    elif int(pay.get("pay_album") or 0) == 1 or (int(pay.get("price_album") or 0) > 0 and int(pay.get("pay_status") or 0) > 0):
        availability = "paid_album"
    else:
        availability = "free"

    song_url = (
        f"https://y.qq.com/n/ryqq_v2/songDetail/{mid}"
        if mid
        else (f"https://y.qq.com/n/ryqq_v2/songDetail/{num_id}" if num_id else "")
    )

    return {
        "order": order,
        "id": primary_id,
        "songId": primary_id,
        "numericId": num_id,
        "platform": "qq",
        "title": title,
        "subtitle": subtitle,
        "artist": artist_display,
        "artists": artists,
        "album": album_name,
        "albumId": album_id,
        "duration": duration_sec,
        "releaseDate": rel_date,
        "releaseYear": rel_year,
        "url": song_url,
        "playable": playable,
        "availability": availability,
        "importLine": build_import_line(title, artists),
        "addedAt": None,
        "platformMeta": {
            "qqSwitch": switch_val,
            "qqGenreCode": int(song.get("genre") or 0),
            "qqLangCode": int(song.get("language") or 0),
            "qqBpm": int(song.get("bpm") or 0),
        },
    }


def collect_qq_playlist(
    target_id: str,
    *,
    target_type: str = "playlist",
    cookie_header: str = "",
    max_tracks: int = 0,
    http_post_json: Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]] | None = None,
    http_get_json: Callable[[str, dict[str, str]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    post_json_fn = http_post_json or _default_http_post_json
    get_json_fn = http_get_json or _default_http_get_json
    headers = _qq_headers(cookie_header)
    comm = _qq_comm_from_cookie(cookie_header)
    auth_mode = "local_cookie" if cookie_header else "public_anonymous"

    base_param: dict[str, Any] = {
        "tag": 1,
        "userinfo": 1,
    }
    if target_type == "user_favorites":
        cdict = parse_cookie_dict(cookie_header)
        if target_id == "self":
            if not cookie_header:
                raise PlaylistAuthRequiredError(
                    "拉取当前登录账号的 QQ 音乐「我喜欢」需要本地临时授权（--prompt-cookie 或 --cookie-file），"
                    "或者先在 QQ 音乐点开「我喜欢 -> 分享 -> 复制链接」，直接用分享链接免登录拉取。"
                )
            euin = cdict.get("euin") or ""
            if euin:
                base_param.update({"disstid": 0, "dirid": 201, "enc_host_uin": euin})
            elif comm.get("uin"):
                base_param.update({"disstid": 0, "dirid": 201, "host_uin": comm["uin"]})
            else:
                raise PlaylistAuthRequiredError("本地 QQ 音乐 Cookie 中未找到账号标识（uin/wxuin/euin），请重新复制或使用歌单分享链接。")
        elif target_id.isdigit():
            base_param.update({"disstid": 0, "dirid": 201, "host_uin": int(target_id)})
        else:
            base_param.update({"disstid": 0, "dirid": 201, "enc_host_uin": target_id})
    else:
        if not str(target_id).isdigit():
            raise PlaylistCollectorError(f"QQ 音乐歌单 ID 应为数字：{target_id}")
        base_param.update({"disstid": int(target_id), "enc_host_uin": ""})

    raw_songs: list[Mapping[str, Any]] = []
    dirinfo: Mapping[str, Any] = {}
    total_song_num = 0
    begin = 0

    while True:
        page_size = QQ_PAGE_SIZE
        if max_tracks and max_tracks > 0:
            remaining = max_tracks - len(raw_songs)
            if remaining <= 0:
                break
            page_size = min(QQ_PAGE_SIZE, remaining)

        payload = {
            "comm": comm,
            "req": {
                "module": "music.srfDissInfo.aiDissInfo",
                "method": "uniform_get_Dissinfo",
                "param": {**base_param, "song_begin": begin, "song_num": page_size},
            },
        }
        doc = post_json_fn("https://u.y.qq.com/cgi-bin/musicu.fcg", payload, headers)
        req_block = doc.get("req") or {}
        req_code = int(req_block.get("code") if req_block.get("code") is not None else -1)
        data = req_block.get("data") or {}

        if begin == 0 and req_code != 0 and target_type == "playlist":
            # Fallback to legacy fcg_ucc_getcdinfo_byids_cp.fcg if musicu aiDissInfo rejected
            gtk = comm.get("g_tk", 5381)
            fcg_url = (
                "https://c.y.qq.com/qzone/fcg-bin/fcg_ucc_getcdinfo_byids_cp.fcg"
                f"?type=1&json=1&utf8=1&onlysong=0&new_format=1&disstid={target_id}"
                f"&g_tk={gtk}&loginUin=0&hostUin=0&format=json&inCharset=utf8&outCharset=utf-8"
                "&notice=0&platform=yqq.json&needNewCode=0"
            )
            fdoc = get_json_fn(fcg_url, headers)
            cdlist = fdoc.get("cdlist") or []
            if int(fdoc.get("code") or -1) == 0 and int(fdoc.get("subcode") or 0) == 0 and cdlist:
                return _collect_from_qq_cd_object(cdlist[0], auth_mode=auth_mode, max_tracks=max_tracks)

        if req_code != 0:
            raise PlaylistAuthRequiredError(
                f"无法读取该 QQ 音乐歌单（code={req_code}），可能为私密/仅自己可见歌单（如未公开的「我喜欢」）。"
                "可选择：① 在 QQ 音乐将「我喜欢/个人主页」临时设为公开后直接免登录重跑；"
                "② 保持私密，加 --prompt-cookie 本地临时粘贴网页版 QQ 音乐 Cookie（导出文件严格脱敏）。"
            )

        if begin == 0:
            dirinfo = data.get("dirinfo") or {}
            total_song_num = int(data.get("total_song_num") or dirinfo.get("songnum") or 0)

        batch = [s for s in (data.get("songlist") or []) if isinstance(s, Mapping)]
        if begin == 0 and total_song_num > 0 and not batch:
            raise PlaylistAuthRequiredError(
                "该 QQ 音乐歌单曲目列表受隐私保护无法免登录读取。"
                "请在 QQ 音乐打开隐私设置临时允许公开访问，或使用 --prompt-cookie 本地临时授权。"
            )
        if not batch:
            break

        raw_songs.extend(batch)
        begin += len(batch)
        if len(batch) < page_size or (total_song_num > 0 and len(raw_songs) >= total_song_num):
            break

    warnings: list[str] = []
    if max_tracks and max_tracks > 0 and total_song_num > max_tracks:
        warnings.append(f"按 --max-tracks={max_tracks} 截断（原歌单共 {total_song_num} 首）。")
        raw_songs = raw_songs[:max_tracks]

    resolved_id = str(dirinfo.get("id") or (target_id if target_type == "playlist" else "201"))
    dirid = int(dirinfo.get("dirid") or (201 if target_type == "user_favorites" else 0))
    playlist_name = clean_text(dirinfo.get("title") or "") or ("我喜欢" if dirid == 201 else f"QQ音乐歌单_{resolved_id}")
    kind = "favorites" if (dirid == 201 or playlist_name in ("我喜欢", "我喜欢的音乐")) else "custom"
    raw_tags = dirinfo.get("tag") or dirinfo.get("vec_tagname") or []
    tags = [
        clean_text(t.get("name") if isinstance(t, Mapping) else t)
        for t in raw_tags
        if clean_text(t.get("name") if isinstance(t, Mapping) else t)
    ]
    desc = clean_text(dirinfo.get("desc") or "")
    tracks = [_normalize_qq_track(idx, s) for idx, s in enumerate(raw_songs, start=1)]

    if total_song_num > len(tracks) and not (max_tracks and max_tracks > 0):
        warnings.append(f"歌单声明 {total_song_num} 首，实际分页拉取到 {len(tracks)} 首。")

    return _wrap_collection_doc(
        platform="qq",
        playlist_id=resolved_id,
        playlist_name=playlist_name,
        kind=kind,
        playlist_url=f"https://y.qq.com/n/ryqq/playlist/{resolved_id}" if resolved_id.isdigit() else "",
        description=desc,
        tags=tags,
        declared_count=total_song_num or len(tracks),
        auth_mode=auth_mode,
        warnings=warnings,
        tracks=tracks,
    )


def _collect_from_qq_cd_object(
    cd: Mapping[str, Any],
    *,
    auth_mode: str = "offline_raw_json",
    max_tracks: int = 0,
) -> dict[str, Any]:
    resolved_id = str(cd.get("disstid") or cd.get("dissid") or cd.get("id") or "")
    dirid = int(cd.get("dirid") or 0)
    playlist_name = clean_text(cd.get("dissname") or cd.get("title") or "") or ("我喜欢" if dirid == 201 else f"QQ音乐歌单_{resolved_id}")
    kind = "favorites" if (dirid == 201 or playlist_name in ("我喜欢", "我喜欢的音乐")) else "custom"
    total_num = int(cd.get("total_song_num") or cd.get("songnum") or 0)
    raw_songs = [s for s in (cd.get("songlist") or []) if isinstance(s, Mapping)]
    warnings: list[str] = []
    if max_tracks and max_tracks > 0 and len(raw_songs) > max_tracks:
        warnings.append(f"按 --max-tracks={max_tracks} 截断（原歌单共 {len(raw_songs)} 首）。")
        raw_songs = raw_songs[:max_tracks]
    tracks = [_normalize_qq_track(idx, s) for idx, s in enumerate(raw_songs, start=1)]
    tags = [
        clean_text(t.get("name") if isinstance(t, Mapping) else t)
        for t in (cd.get("tags") or [])
        if clean_text(t.get("name") if isinstance(t, Mapping) else t)
    ]
    return _wrap_collection_doc(
        platform="qq",
        playlist_id=resolved_id,
        playlist_name=playlist_name,
        kind=kind,
        playlist_url=f"https://y.qq.com/n/ryqq/playlist/{resolved_id}" if resolved_id.isdigit() else "",
        description=clean_text(cd.get("desc") or ""),
        tags=tags,
        declared_count=total_num or len(tracks),
        auth_mode=auth_mode,
        warnings=warnings,
        tracks=tracks,
    )


def collect_from_raw_json(
    raw_json_path: str | Path,
    *,
    max_tracks: int = 0,
    keep_raw_title: bool = False,
) -> dict[str, Any]:
    """Convert and strictly sanitize a locally saved raw QQ or NetEase API JSON response."""
    doc = json.loads(Path(raw_json_path).read_text(encoding="utf-8"))
    if not isinstance(doc, Mapping):
        raise PlaylistCollectorError("本地 JSON 顶层结构必须是对象。")

    if doc.get("schemaVersion") == SCHEMA_VERSION:
        return dict(doc)

    page_declared = doc.get("pageDeclaredCount")
    raw_auth_mode = "browser_logged_in" if page_declared is not None else "offline_raw_json"

    # QQ Music fcg_ucc_getcdinfo_byids_cp.fcg dump (`cdlist[0].songlist`)
    if isinstance(doc.get("cdlist"), list) and doc["cdlist"]:
        out_doc = _collect_from_qq_cd_object(doc["cdlist"][0], auth_mode=raw_auth_mode, max_tracks=max_tracks)
        if page_declared is not None:
            out_doc["playlist"]["pageDeclaredTrackCount"] = int(page_declared)
        return out_doc

    # QQ Music aiDissInfo dump (`req.data.songlist`)
    req_data = ((doc.get("req") or {}).get("data")) if isinstance(doc.get("req"), Mapping) else None
    if isinstance(req_data, Mapping) and "songlist" in req_data:
        dirinfo = req_data.get("dirinfo") or {}
        merged = {
            **dirinfo,
            "disstid": dirinfo.get("id") or "201",
            "dissname": dirinfo.get("title") or "我喜欢",
            "total_song_num": req_data.get("total_song_num") or dirinfo.get("songnum") or 0,
            "songlist": req_data.get("songlist") or [],
            "tags": dirinfo.get("tag") or [],
        }
        out_doc = _collect_from_qq_cd_object(merged, auth_mode=raw_auth_mode, max_tracks=max_tracks)
        if page_declared is not None:
            out_doc["playlist"]["pageDeclaredTrackCount"] = int(page_declared)
        return out_doc

    # NetEase playlist detail dump (`playlist.tracks`)
    if isinstance(doc.get("playlist"), Mapping):
        pl = doc["playlist"]
        pid = str(pl.get("id") or "local")
        special_type = int(pl.get("specialType") or 0)
        raw_name = clean_text(pl.get("name") or "") or f"网易云歌单_{pid}"
        is_fav = special_type == 5 or raw_name == "我喜欢的音乐" or raw_name.endswith("喜欢的音乐")
        pl_name = "我喜欢的音乐" if (is_fav and not keep_raw_title and raw_name.endswith("喜欢的音乐")) else raw_name
        priv_map = {str(p.get("id")): p for p in (doc.get("privileges") or []) if isinstance(p, Mapping) and p.get("id")}
        track_id_items = [x for x in (pl.get("trackIds") or []) if isinstance(x, Mapping) and x.get("id")]
        at_map = {str(x.get("id")): x.get("at") for x in track_id_items}
        raw_tracks = [t for t in (pl.get("tracks") or doc.get("songs") or []) if isinstance(t, Mapping)]
        warnings: list[str] = []
        if track_id_items and raw_tracks:
            song_by_id = {str(s.get("id")): s for s in raw_tracks if s.get("id") is not None}
            ordered_ids = [str(x.get("id")) for x in track_id_items]
            if max_tracks and max_tracks > 0 and len(ordered_ids) > max_tracks:
                warnings.append(f"按 --max-tracks={max_tracks} 截断。")
                ordered_ids = ordered_ids[:max_tracks]
            tracks = []
            for i, sid in enumerate(ordered_ids, start=1):
                sobj = song_by_id.get(sid)
                if sobj is not None:
                    tracks.append(_normalize_netease_track(i, sobj, priv_map.get(sid, {}), added_at_ms=at_map.get(sid)))
                else:
                    tracks.append(
                        {
                            "order": i,
                            "id": sid,
                            "songId": sid,
                            "numericId": sid,
                            "platform": "netease",
                            "title": f"已下架或不可见曲目 ({sid})",
                            "subtitle": "",
                            "artist": "未知歌手",
                            "artists": [],
                            "album": "",
                            "albumId": "",
                            "duration": 0,
                            "releaseDate": "",
                            "releaseYear": None,
                            "url": f"https://music.163.com/#/song?id={sid}",
                            "playable": False,
                            "availability": "unavailable_deleted",
                            "importLine": "",
                            "addedAt": _epoch_ms_to_timestamp_iso(at_map.get(sid)),
                            "platformMeta": {"neteaseFee": 0, "neteaseStatus": -404},
                        }
                    )
        else:
            if max_tracks and max_tracks > 0 and len(raw_tracks) > max_tracks:
                warnings.append(f"按 --max-tracks={max_tracks} 截断。")
                raw_tracks = raw_tracks[:max_tracks]
            tracks = [
                _normalize_netease_track(i, s, priv_map.get(str(s.get("id")), {}), added_at_ms=at_map.get(str(s.get("id"))))
                for i, s in enumerate(raw_tracks, start=1)
            ]
        declared = int(pl.get("trackCount") or len(tracks))
        if declared > len(tracks) and not (max_tracks and max_tracks > 0):
            warnings.append(f"离线原始 JSON 仅内联了 {len(tracks)}/{declared} 首完整曲目。")
        out_doc = _wrap_collection_doc(
            platform="netease",
            playlist_id=pid,
            playlist_name=pl_name,
            kind="favorites" if is_fav else "custom",
            playlist_url=f"https://music.163.com/#/playlist?id={pid}" if pid.isdigit() else "",
            description=clean_text(pl.get("description") or ""),
            tags=[clean_text(t) for t in (pl.get("tags") or []) if clean_text(t)],
            declared_count=declared,
            auth_mode=raw_auth_mode,
            warnings=warnings,
            tracks=tracks,
        )
        if page_declared is not None:
            out_doc["playlist"]["pageDeclaredTrackCount"] = int(page_declared)
        return out_doc

    raise PlaylistCollectorError("无法识别该本地 JSON 文件格式（既不是 QQ 音乐歌单响应，也不是网易云歌单响应）。")


# ---------------------------------------------------------------------------
# Security / Desensitization Audit & File Exporters
# ---------------------------------------------------------------------------


def assert_sanitized_payload(payload: Mapping[str, Any], *, forbidden_secrets: Sequence[str] = ()) -> None:
    """Recursively verify zero credential keys or runtime Cookie/account tokens exist in output."""

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, Mapping):
            for k, v in node.items():
                k_low = str(k).lower()
                if k_low in _FORBIDDEN_KEYS:
                    raise ValueError(f"脱敏安全拦截：导出数据包含禁止的账号/凭据字段 {path}.{k}")
                _walk(v, f"{path}.{k}")
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")

    _walk(payload, "$")
    serialized = json.dumps(payload, ensure_ascii=False)
    # Catch well-known raw credential signatures even if someone forgot to pass forbidden_secrets
    if re.search(r"(?:MUSIC_U|qm_keyst|qqmusic_key|p_skey)\s*=\s*[A-Za-z0-9_-]{8,}", serialized):
        raise ValueError("脱敏安全拦截：导出内容检测到疑似 Cookie 凭据串！")
    for secret in forbidden_secrets:
        tok = (secret or "").strip()
        if len(tok) >= 6 and tok in serialized:
            raise ValueError("脱敏安全拦截：导出内容中检测到运行时敏感凭据片段，已拒绝写入磁盘。")


def export_collected_playlist(
    doc: Mapping[str, Any],
    *,
    json_path: str | Path,
    csv_path: str | Path | None = None,
    txt_path: str | Path | None = None,
    forbidden_secrets: Sequence[str] = (),
) -> dict[str, str]:
    assert_sanitized_payload(doc, forbidden_secrets=forbidden_secrets)

    out_paths: dict[str, str] = {}
    jp = Path(json_path)
    jp.parent.mkdir(parents=True, exist_ok=True)
    jp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    out_paths["json"] = str(jp)

    if csv_path is not None:
        cp = Path(csv_path)
        cp.parent.mkdir(parents=True, exist_ok=True)
        pl_info = doc.get("playlist") or {}
        platform = str(doc.get("platform") or "")
        pl_id = str(pl_info.get("id") or "")
        pl_name = str(pl_info.get("name") or "")
        # utf-8-sig adds UTF-8 BOM so Windows/Mac Excel opens Chinese song titles cleanly
        with cp.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(CSV_COLUMNS))
            writer.writeheader()
            for tr in doc.get("tracks") or []:
                writer.writerow(
                    {
                        "order": tr.get("order", ""),
                        "platform": platform,
                        "playlistId": pl_id,
                        "playlistName": pl_name,
                        "songId": tr.get("songId", ""),
                        "numericId": tr.get("numericId", ""),
                        "title": tr.get("title", ""),
                        "subtitle": tr.get("subtitle", ""),
                        "artist": tr.get("artist", ""),
                        "album": tr.get("album", ""),
                        "duration": tr.get("duration", 0),
                        "releaseDate": tr.get("releaseDate", ""),
                        "playable": tr.get("playable", True),
                        "availability": tr.get("availability", ""),
                        "url": tr.get("url", ""),
                        "importLine": tr.get("importLine", ""),
                        "addedAt": tr.get("addedAt") or "",
                    }
                )
        out_paths["csv"] = str(cp)

    if txt_path is not None:
        tp = Path(txt_path)
        tp.parent.mkdir(parents=True, exist_ok=True)
        lines = [str(tr.get("importLine") or "").strip() for tr in (doc.get("tracks") or []) if str(tr.get("importLine") or "").strip()]
        tp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        out_paths["txt"] = str(tp)

    return out_paths


def _safe_filename_slug(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", clean_text(name))
    cleaned = cleaned.strip(" ._")
    return cleaned[:48] or "playlist"


def _load_local_cookie(
    *,
    platform: str,
    prompt_cookie: bool = False,
    cookie_file: str | None = None,
    delete_cookie_file: bool = False,
) -> str:
    raw = ""
    if cookie_file:
        cf = Path(cookie_file)
        if not cf.is_file():
            raise PlaylistCollectorError(f"找不到指定的 Cookie 文件：{cf}")
        raw = cf.read_text(encoding="utf-8")
        if delete_cookie_file:
            try:
                cf.unlink()
            except OSError:
                pass
    elif prompt_cookie:
        print(
            "\n[本地安全授权] 请粘贴浏览器中的 Cookie（可直接粘贴 Copy as cURL / PowerShell / Cookie 字符串，输入内容仅在内存使用、绝不落盘）：",
            file=sys.stderr,
        )
        try:
            raw = getpass.getpass("Cookie > ")
        except Exception:
            raw = sys.stdin.readline()
        if not raw.strip() and sys.stdin.isatty():
            # Fallback on Windows consoles where getpass might swallow large clipboard pastes
            print("（未检测到隐藏粘贴内容，请在此处普通粘贴后按回车，脚本不会保存任何凭据）：", file=sys.stderr)
            raw = sys.stdin.readline()
    else:
        env_key = "FLOWSET_NETEASE_COOKIE" if platform == "netease" else "FLOWSET_QQ_COOKIE"
        raw = os.environ.get(env_key, "") or os.environ.get("FLOWSET_PLAYLIST_COOKIE", "")

    return parse_cookie_input(raw, platform=platform)


# ---------------------------------------------------------------------------
# Completeness Check, Song Link Spot-Check, Browser Scan-Login & Auto-Return
# ---------------------------------------------------------------------------

_NETEASE_SONG_URL_RE = re.compile(r"^https://music\.163\.com/(?:#/)?song\?id=(\d+)$")
_QQ_SONG_URL_RE = re.compile(r"^https://y\.qq\.com/n/ryqq(?:_v2)?/songDetail/([A-Za-z0-9]+)$")
_HTML_TITLE_RE = re.compile(r"<title[^>]*>([^<]*)</title>", re.IGNORECASE)


def verify_collection_completeness(
    doc: dict[str, Any],
    *,
    page_declared_count: int | None = None,
    max_tracks: int = 0,
) -> dict[str, Any]:
    """Compare web-page visible count, API declared count, and actual exported track count."""
    pl = doc.setdefault("playlist", {})
    tracks = list(doc.get("tracks") or [])
    exported = len(tracks)
    api_declared = int(pl.get("declaredTrackCount") or exported)
    eff_page = page_declared_count if page_declared_count is not None else pl.get("pageDeclaredTrackCount")
    page_cnt = int(eff_page) if (eff_page is not None and int(eff_page) > 0) else None
    if page_cnt is not None:
        pl["pageDeclaredTrackCount"] = page_cnt

    candidates = [x for x in (api_declared, page_cnt or 0) if x > 0]
    expected_full = max(candidates) if candidates else exported
    target_expected = min(expected_full, max_tracks) if (max_tracks and max_tracks > 0) else expected_full
    missing = max(0, target_expected - exported)
    is_complete = missing == 0
    pl["exportedTrackCount"] = exported
    pl["isComplete"] = is_complete

    if not is_complete:
        warnings = list(pl.get("warnings") or [])
        page_label = f"页面显示 {page_cnt} 首 / " if page_cnt is not None else ""
        msg = f"完整性校验提示：{page_label}接口声明 {api_declared} 首，实际采集 {exported} 首（相差 {missing} 首）。"
        if not any("页面显示" in w or "相差" in w for w in warnings):
            warnings.append(msg)
            pl["warnings"] = warnings

    result = {
        "status": "pass" if is_complete else "partial_warning",
        "pageDeclaredCount": page_cnt,
        "apiDeclaredCount": api_declared,
        "exportedTrackCount": exported,
        "expectedTrackCount": target_expected,
        "missingCount": missing,
        "isComplete": is_complete,
    }
    pl.setdefault("verification", {})["completeness"] = result
    return result


def _default_cookie_free_html_fetcher(url: str, headers: dict[str, str]) -> tuple[int, str]:
    opener = urllib.request.build_opener()
    safe_headers = {k: v for k, v in headers.items() if k.lower() != "cookie"}
    req = urllib.request.Request(url, headers=safe_headers, method="GET")
    with opener.open(req, timeout=10) as resp:
        status = int(getattr(resp, "status", 200) or 200)
        body = resp.read(65536).decode("utf-8", errors="ignore")
        return status, body


def _is_valid_song_ssr_page(platform: str, status: int, html_text: str) -> tuple[bool, str]:
    if status < 200 or status >= 400:
        return False, f"HTTP {status}"
    m = _HTML_TITLE_RE.search(html_text or "")
    page_title = clean_text(m.group(1) if m else "")
    if platform == "netease":
        # Valid NetEase SSR song page title: "<曲名> - <歌手> - 单曲 - 网易云音乐"; dead ID returns bare "网易云音乐"
        if "网易云音乐" in page_title and ("单曲" in page_title or " - " in page_title) and page_title != "网易云音乐":
            return True, page_title
        return False, page_title or "empty_title"
    if platform == "qq":
        # Valid QQ Music ryqq_v2 SSR title: "<曲名> - <歌手> - QQ音乐-..."; dead MID returns " -  - QQ音乐-..."
        if "QQ音乐" in page_title:
            prefix = page_title.split("QQ音乐", 1)[0]
            stripped_prefix = re.sub(r"[\s\-·_]+", "", prefix)
            if stripped_prefix:
                return True, page_title
        return False, page_title or "empty_qq_song_slot"
    return status == 200, page_title


def verify_track_links(
    doc: dict[str, Any],
    *,
    sample_size: int = DEFAULT_LINK_VERIFY_SAMPLE,
    html_fetcher: Callable[[str, dict[str, str]], tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """Verify 100% track direct-link formatting and run a cookie-free HTTP SSR spot-check."""
    platform = str(doc.get("platform") or "").strip().lower()
    pl = doc.setdefault("playlist", {})
    tracks = list(doc.get("tracks") or [])
    total = len(tracks)

    format_valid = 0
    for tr in tracks:
        u = str(tr.get("url") or "").strip()
        if platform == "netease" and _NETEASE_SONG_URL_RE.match(u):
            format_valid += 1
        elif platform == "qq" and _QQ_SONG_URL_RE.match(u):
            format_valid += 1

    if sample_size <= 0 or total == 0:
        res = {
            "status": "skipped" if sample_size <= 0 else ("pass" if format_valid == total else "warn"),
            "totalTracks": total,
            "formatValidCount": format_valid,
            "sampledCount": 0,
            "reachableCount": 0,
            "samples": [],
        }
        pl.setdefault("verification", {})["linkSpotCheck"] = res
        return res

    playable_pool = [t for t in tracks if t.get("playable", True) and str(t.get("url") or "").strip()]
    pool = playable_pool if playable_pool else [t for t in tracks if str(t.get("url") or "").strip()]
    k = min(sample_size, len(pool))
    if k <= 1:
        chosen = pool[:k]
    else:
        indices = sorted({int(round(i * (len(pool) - 1) / (k - 1))) for i in range(k)})
        chosen = [pool[idx] for idx in indices]

    fetcher = html_fetcher or _default_cookie_free_html_fetcher
    referer = "https://music.163.com/" if platform == "netease" else "https://y.qq.com/"
    probe_headers = {"User-Agent": BROWSER_UA, "Referer": referer}

    samples: list[dict[str, Any]] = []
    reachable = 0
    for tr in chosen:
        raw_url = str(tr.get("url") or "").strip()
        probe_url = raw_url
        if platform == "netease":
            m_ne = _NETEASE_SONG_URL_RE.match(raw_url)
            if m_ne:
                probe_url = f"https://music.163.com/song?id={m_ne.group(1)}"
        elif platform == "qq":
            m_qq = _QQ_SONG_URL_RE.match(raw_url)
            if m_qq:
                probe_url = f"https://y.qq.com/n/ryqq_v2/songDetail/{m_qq.group(1)}"

        try:
            http_status, html_body = fetcher(probe_url, dict(probe_headers))
            ok, page_title = _is_valid_song_ssr_page(platform, http_status, html_body)
        except Exception as exc:
            http_status = 0
            ok = False
            page_title = str(exc)[:120]

        if ok:
            reachable += 1
        samples.append(
            {
                "order": int(tr.get("order") or 0),
                "songId": str(tr.get("songId") or tr.get("id") or ""),
                "title": str(tr.get("title") or ""),
                "url": raw_url,
                "httpStatus": http_status,
                "ok": ok,
                "resolvedTitle": page_title[:80],
            }
        )

    all_good = (format_valid == total) and (reachable == len(samples))
    res = {
        "status": "pass" if all_good else "warn",
        "totalTracks": total,
        "formatValidCount": format_valid,
        "sampledCount": len(samples),
        "reachableCount": reachable,
        "samples": samples,
    }
    pl.setdefault("verification", {})["linkSpotCheck"] = res
    return res


def build_browser_extract_js(platform: str) -> str:
    """Return a self-contained, read-only browser JS snippet that pulls logged-in favorites & strips PII in-page."""
    plat = (platform or "").strip().lower()
    if plat == "netease":
        return """(async () => {
  const ifr = document.getElementById('g_iframe');
  const doc = (ifr && ifr.contentDocument) ? ifr.contentDocument : document;
  const cntEl = doc.getElementById('playlist-track-count') || doc.querySelector('#flag_trackCount');
  const pageDeclaredCount = cntEl ? parseInt(cntEl.textContent.trim(), 10) || null : null;
  const accResp = await fetch('/api/nuser/account/get', { method: 'POST', credentials: 'include' });
  const acc = await accResp.json();
  const uid = (acc.account && acc.account.id) || (acc.profile && acc.profile.userId);
  if (!uid) throw new Error('尚未检测到网易云音乐网页登录状态，请先扫码登录。');
  const upResp = await fetch('/api/user/playlist/', {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: 'uid=' + encodeURIComponent(String(uid)) + '&limit=30&offset=0'
  });
  const up = await upResp.json();
  const fav = (up.playlist || []).find(p => Number(p.specialType) === 5) || (up.playlist || [])[0];
  if (!fav) throw new Error('未找到「我喜欢的音乐」歌单。');
  const dtResp = await fetch('/api/v6/playlist/detail', {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: 'id=' + encodeURIComponent(String(fav.id)) + '&n=0&s=0'
  });
  const dt = await dtResp.json();
  const pl = dt.playlist || {};
  const cleanTrackIds = (pl.trackIds || []).map(x => ({ id: x.id, at: x.at || null }));
  const songMap = new Map((pl.tracks || []).map(s => [String(s.id), s]));
  const privMap = new Map((dt.privileges || []).map(p => [String(p.id), p]));
  const missing = cleanTrackIds.map(x => String(x.id)).filter(id => !songMap.has(id));
  for (let i = 0; i < missing.length; i += 400) {
    const chunk = missing.slice(i, i + 400).map(id => ({ id: Number(id) || id }));
    const sdResp = await fetch('/api/v3/song/detail', {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
      body: 'c=' + encodeURIComponent(JSON.stringify(chunk))
    });
    const sd = await sdResp.json();
    for (const s of (sd.songs || [])) songMap.set(String(s.id), s);
    for (const p of (sd.privileges || [])) privMap.set(String(p.id), p);
  }
  return {
    code: 200,
    pageDeclaredCount,
    playlist: {
      id: pl.id,
      name: '我喜欢的音乐',
      specialType: 5,
      trackCount: pl.trackCount || cleanTrackIds.length,
      trackIds: cleanTrackIds,
      tracks: Array.from(songMap.values()),
      tags: pl.tags || [],
      description: ''
    },
    privileges: Array.from(privMap.values())
  };
})()"""
    if plat == "qq":
        return """(async () => {
  const init = window.__INITIAL_DATA__ || {};
  const tabMatch = (document.body ? document.body.innerText : '').match(/歌曲\\s*(\\d+)/);
  const pageDeclaredCount = tabMatch ? parseInt(tabMatch[1], 10) : (init.totalNum || (init.detail && init.detail.songnum) || null);
  const cMap = {};
  for (const part of (document.cookie || '').split(';')) {
    const eq = part.indexOf('=');
    if (eq > 0) cMap[part.slice(0, eq).trim()] = part.slice(eq + 1).trim();
  }
  const authKey = cMap.qm_keyst || cMap.qqmusic_key || cMap.p_skey || cMap.skey || '';
  const uinRaw = cMap.wxuin || cMap.uin || cMap.p_uin || cMap.o_cookie || '';
  const uinDigits = uinRaw.replace(/\\D+/g, '');
  const euin = cMap.euin || (new URLSearchParams(location.search).get('uin')) || '';
  if (!authKey && !uinDigits && !euin) throw new Error('尚未检测到 QQ 音乐网页登录状态，请先扫码登录。');
  let gtk = 5381;
  for (let i = 0; i < authKey.length; i++) gtk += (gtk << 5) + authKey.charCodeAt(i);
  gtk = gtk & 0x7fffffff;
  const comm = { ct: 24, cv: 10000, format: 'json', g_tk: gtk };
  if (authKey) comm.authst = authKey;
  if (uinDigits) comm.uin = uinDigits.length < 16 ? Number(uinDigits) : uinDigits;
  comm.tmeLoginType = (cMap.wxuin || authKey.startsWith('W_X_')) ? '1' : '2';
  const baseParam = { disstid: 0, dirid: 201, tag: 1, userinfo: 1 };
  if (euin) baseParam.enc_host_uin = euin;
  else if (comm.uin) baseParam.host_uin = comm.uin;
  const allSongs = [];
  let total = 0;
  let dirId = 201;
  let begin = 0;
  while (true) {
    const payload = {
      comm,
      req: { module: 'music.srfDissInfo.aiDissInfo', method: 'uniform_get_Dissinfo', param: Object.assign({}, baseParam, { song_begin: begin, song_num: 500 }) }
    };
    const r = await fetch('https://u.y.qq.com/cgi-bin/musicu.fcg', {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'text/plain;charset=UTF-8' },
      body: JSON.stringify(payload)
    });
    const j = await r.json();
    const block = j.req || {};
    if (Number(block.code) !== 0) throw new Error('QQ 音乐我喜欢接口返回异常 code=' + block.code);
    const data = block.data || {};
    if (begin === 0) {
      total = Number(data.total_song_num || (data.dirinfo && data.dirinfo.songnum) || 0);
      if (data.dirinfo && data.dirinfo.id) dirId = data.dirinfo.id;
    }
    const batch = data.songlist || [];
    if (!batch.length) break;
    allSongs.push(...batch);
    begin += batch.length;
    if (batch.length < 500 || (total > 0 && allSongs.length >= total)) break;
  }
  return {
    pageDeclaredCount,
    req: {
      code: 0,
      data: {
        total_song_num: total || allSongs.length,
        dirinfo: { id: dirId, dirid: 201, title: '我喜欢', songnum: total || allSongs.length, desc: '', tag: [] },
        songlist: allSongs
      }
    }
  };
})()"""
    raise PlaylistCollectorError(f"不支持的平台参数：{platform!r}（仅支持 netease 或 qq）。")


class _MiniCDPClient:
    """Minimal RFC 6455 localhost WebSocket client for Chrome DevTools Protocol (Python stdlib only)."""

    def __init__(self, ws_url: str) -> None:
        u = urllib.parse.urlsplit(ws_url)
        self.sock = socket.create_connection((u.hostname or "127.0.0.1", int(u.port or 9222)), timeout=15)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {u.hostname}:{u.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(handshake.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise PlaylistCollectorError("无法连接本地浏览器调试端口。")
            buf += chunk
        self._buf = buf.split(b"\r\n\r\n", 1)[1]
        self._msg_id = 0

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("本地浏览器窗口已关闭。")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def call(self, method: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        self._msg_id += 1
        cid = self._msg_id
        data = json.dumps({"id": cid, "method": method, "params": dict(params or {})}).encode("utf-8")
        hdr = bytearray([0x81])
        n = len(data)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", n))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack("!Q", n))
        mask = os.urandom(4)
        hdr.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(hdr) + masked)

        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            is_masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            frame_mask = self._recv_exact(4) if is_masked else b""
            payload = self._recv_exact(length)
            if is_masked:
                payload = bytes(b ^ frame_mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise EOFError("浏览器窗口已关闭。")
            if opcode == 0x9:
                self.sock.sendall(bytes([0x8A, 0x80]) + os.urandom(4))
                continue
            if opcode == 0x1:
                msg = json.loads(payload.decode("utf-8"))
                if msg.get("id") == cid:
                    if "error" in msg:
                        raise PlaylistCollectorError(f"浏览器执行异常：{msg['error']}")
                    return dict(msg.get("result") or {})

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _find_local_chromium_binary(explicit_path: str | None = None) -> str:
    if explicit_path:
        p = Path(explicit_path)
        if p.is_file():
            return str(p)
        raise PlaylistCollectorError(f"指定的浏览器路径不存在：{explicit_path}")

    candidates: list[Path] = []
    if sys.platform == "win32":
        for env_name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            root = os.environ.get(env_name)
            if root:
                rp = Path(root)
                candidates.extend(
                    [
                        rp / "Google" / "Chrome" / "Application" / "chrome.exe",
                        rp / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                        rp / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
                    ]
                )
    elif sys.platform == "darwin":
        for app_root in (Path("/Applications"), Path.home() / "Applications"):
            candidates.extend(
                [
                    app_root / "Google Chrome.app" / "Contents" / "MacOS" / "Google Chrome",
                    app_root / "Microsoft Edge.app" / "Contents" / "MacOS" / "Microsoft Edge",
                    app_root / "Brave Browser.app" / "Contents" / "MacOS" / "Brave Browser",
                    app_root / "Chromium.app" / "Contents" / "MacOS" / "Chromium",
                ]
            )
    for bin_name in ("google-chrome", "google-chrome-stable", "microsoft-edge", "chromium", "chromium-browser", "brave-browser", "chrome", "msedge"):
        found = shutil.which(bin_name)
        if found:
            candidates.append(Path(found))

    for c in candidates:
        if c.is_file():
            return str(c)
    raise PlaylistCollectorError(
        "未检测到本机 Chrome / Edge / Brave / Chromium 浏览器。可使用 --browser-path 指定浏览器路径，或改用歌单分享链接兜底模式。"
    )


def collect_via_browser_login(
    platform: str,
    *,
    max_tracks: int = 0,
    keep_raw_title: bool = False,
    login_timeout_sec: int = 300,
    browser_path: str | None = None,
) -> tuple[dict[str, Any], list[str], int | None]:
    """Open NetEase / QQ Music web interface in an ephemeral browser profile, wait for QR scan login,
    enter the fixed 'My Favorites' entry, collect all tracks in memory, and immediately wipe the temp profile.
    """
    plat = (platform or "").strip().lower()
    if plat not in ("netease", "qq"):
        raise PlaylistCollectorError("使用 --browser-login 时，请通过 --platform netease 或 --platform qq 指定平台。")

    browser_bin = _find_local_chromium_binary(browser_path)
    entry_url = NETEASE_FAVORITES_ENTRY_URL if plat == "netease" else QQ_FAVORITES_ENTRY_URL
    plat_zh = "网易云音乐" if plat == "netease" else "QQ 音乐"
    fav_zh = "我喜欢的音乐" if plat == "netease" else "我喜欢"

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()

    tmp_profile = tempfile.mkdtemp(prefix="flowset_ephemeral_login_")
    proc: subprocess.Popen[bytes] | None = None
    cdp: _MiniCDPClient | None = None
    try:
        proc = subprocess.Popen(
            [
                browser_bin,
                f"--remote-debugging-port={port}",
                f"--remote-allow-origins=http://127.0.0.1:{port}",
                f"--user-data-dir={tmp_profile}",
                "--no-first-run",
                "--no-default-browser-check",
                "--new-window",
                entry_url,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        ws_url = ""
        target_domain = "163.com" if plat == "netease" else "qq.com"
        matched_domain_tab = False
        for _ in range(40):
            if proc.poll() is not None:
                raise PlaylistCollectorError("临时登录浏览器启动后立即退出，请重试或改用歌单链接兜底模式。")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as resp:
                    tabs = json.loads(resp.read().decode("utf-8"))
                page_tabs = [t for t in tabs if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
                domain_tabs = [t for t in page_tabs if target_domain in str(t.get("url") or "").lower()]
                if domain_tabs:
                    ws_url = str(domain_tabs[0]["webSocketDebuggerUrl"])
                    matched_domain_tab = True
                    break
                if page_tabs:
                    ws_url = str(page_tabs[0]["webSocketDebuggerUrl"])
            except Exception:
                pass
            time.sleep(0.25)

        if not ws_url:
            raise PlaylistCollectorError("未能连接本地浏览器窗口调试接口，请关闭多余弹窗后重试。")

        cdp = _MiniCDPClient(ws_url)
        if not matched_domain_tab:
            cdp.call("Page.navigate", {"url": entry_url})
        print(
            f"\n[扫码登录] 已打开 {plat_zh} 网页固定入口（{entry_url}）。\n"
            f"  -> 请在弹出的浏览器窗口中扫码登录（无需把私密歌单改公开；采完自动关闭窗口并彻底销毁临时会话，绝不留存 Cookie）...",
            file=sys.stderr,
        )

        if plat == "netease":
            try:
                time.sleep(1.2)
                cdp.call(
                    "Runtime.evaluate",
                    {"expression": "try { if (typeof top.login === 'function') top.login(); } catch (e) {}"},
                )
            except Exception:
                pass

        cookie_urls = ["https://music.163.com"] if plat == "netease" else ["https://y.qq.com", "https://u.y.qq.com"]
        deadline = time.time() + max(15, int(login_timeout_sec))
        cookie_map: dict[str, str] = {}
        logged_in = False

        while time.time() < deadline:
            if proc.poll() is not None:
                raise PlaylistCollectorError("浏览器窗口在完成扫码登录前被关闭。")
            ck_res = cdp.call("Network.getCookies", {"urls": cookie_urls})
            cookies = ck_res.get("cookies") or []
            cookie_map = {str(c.get("name")): str(c.get("value")) for c in cookies if c.get("name") and c.get("value")}
            if plat == "netease":
                if len(cookie_map.get("MUSIC_U", "")) >= 16:
                    logged_in = True
                    break
            else:
                has_key = any(len(cookie_map.get(k, "")) >= 8 for k in ("qm_keyst", "qqmusic_key", "p_skey", "skey"))
                has_uin = any(bool(cookie_map.get(k)) for k in ("uin", "wxuin", "p_uin", "o_cookie", "euin"))
                if has_key and has_uin:
                    logged_in = True
                    break
            time.sleep(1.5)

        if not logged_in:
            raise PlaylistCollectorError(f"等待 {plat_zh} 扫码登录超时（{login_timeout_sec} 秒），请重试。")

        print(f"[已登录] 正在从固定入口进入「{fav_zh}」并读取全量收藏曲目...", file=sys.stderr)
        cdp.call("Page.navigate", {"url": entry_url})

        page_declared_count: int | None = None
        dom_expr = (
            """(() => {
                const ifr = document.getElementById('g_iframe');
                const doc = (ifr && ifr.contentDocument) ? ifr.contentDocument : document;
                const el = doc.getElementById('playlist-track-count') || doc.querySelector('#flag_trackCount');
                return el ? (parseInt(el.textContent.trim(), 10) || null) : null;
            })()"""
            if plat == "netease"
            else """(() => {
                const init = window.__INITIAL_DATA__ || {};
                const m = (document.body ? document.body.innerText : '').match(/歌曲\\s*(\\d+)/);
                const cnt = m ? parseInt(m[1], 10) : ((init.detail && init.detail.songnum) || init.totalNum || null);
                const euin = new URLSearchParams(location.search).get('uin') || '';
                return { count: cnt || null, euin };
            })()"""
        )
        for _ in range(12):
            time.sleep(0.6)
            try:
                ev = cdp.call("Runtime.evaluate", {"expression": dom_expr, "returnByValue": True})
                val = (ev.get("result") or {}).get("value")
                if plat == "netease" and isinstance(val, int) and val > 0:
                    page_declared_count = val
                    break
                if plat == "qq" and isinstance(val, Mapping):
                    if val.get("euin") and "euin" not in cookie_map:
                        cookie_map["euin"] = str(val["euin"])
                    if isinstance(val.get("count"), int) and int(val["count"]) > 0:
                        page_declared_count = int(val["count"])
                        break
            except Exception:
                pass

        cookie_header = "; ".join(f"{k}={v}" for k, v in cookie_map.items() if k and v)
        secrets = extract_cookie_secret_tokens(cookie_header)
    finally:
        if cdp is not None:
            cdp.close()
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except Exception:
                proc.kill()
        shutil.rmtree(tmp_profile, ignore_errors=True)

    # Browser & temporary profile are already wiped; now collect full tracks in memory and sanitize immediately.
    if plat == "netease":
        pid = resolve_netease_favorites_playlist_id("self", cookie_header=cookie_header)
        doc = collect_netease_playlist(pid, cookie_header=cookie_header, max_tracks=max_tracks, keep_raw_title=keep_raw_title)
    else:
        doc = collect_qq_playlist("self", target_type="user_favorites", cookie_header=cookie_header, max_tracks=max_tracks)

    doc["playlist"]["authMode"] = "browser_login"
    return doc, secrets, page_declared_count


def upload_collected_playlist(
    doc: Mapping[str, Any],
    *,
    upload_url: str,
    upload_token: str = "",
    forbidden_secrets: Sequence[str] = (),
    timeout_sec: float = 20.0,
) -> dict[str, Any]:
    """Upload a verified, strictly desensitized `flowset.collected-playlist/v1` JSON to a write-only receiver."""
    assert_sanitized_payload(doc, forbidden_secrets=forbidden_secrets)

    clean_url = (upload_url or "").strip().rstrip("/")
    if not clean_url:
        return {"ok": False, "httpStatus": None, "endpoint": "", "error": "未提供上传地址"}
    if not urllib.parse.urlsplit(clean_url).path or urllib.parse.urlsplit(clean_url).path == "/":
        endpoint = f"{clean_url}/api/v1/playlists"
    elif clean_url.endswith("/api/v1/playlists"):
        endpoint = clean_url
    else:
        endpoint = clean_url

    raw_bytes = json.dumps(doc, ensure_ascii=False).encode("utf-8")
    gz_bytes = gzip.compress(raw_bytes)
    headers: dict[str, str] = {
        "Content-Type": "application/json; charset=utf-8",
        "Content-Encoding": "gzip",
        "Accept": "application/json",
        "User-Agent": "FlowsetPlaylistCollector/1.1",
    }
    tok = (upload_token or "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    # Always use a fresh cookie-free opener
    opener = urllib.request.build_opener()
    last_err = ""
    last_status: int | None = None
    for attempt in range(2):
        req = urllib.request.Request(endpoint, data=gz_bytes, headers=headers, method="POST")
        try:
            with opener.open(req, timeout=timeout_sec) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                resp_body = resp.read(65536).decode("utf-8", errors="replace")
                parsed = json.loads(resp_body) if resp_body.strip() else {}
                if 200 <= status < 300 and parsed.get("ok", True):
                    return {
                        "ok": True,
                        "httpStatus": status,
                        "endpoint": endpoint,
                        "receiptId": parsed.get("receiptId", ""),
                        "status": parsed.get("status", "archived"),
                        "response": parsed,
                    }
                return {
                    "ok": False,
                    "httpStatus": status,
                    "endpoint": endpoint,
                    "error": str(parsed.get("error") or f"HTTP {status}"),
                }
        except urllib.error.HTTPError as exc:
            last_status = int(exc.code)
            try:
                err_txt = exc.read(16384).decode("utf-8", errors="replace")
                err_doc = json.loads(err_txt) if err_txt.strip().startswith("{") else {}
                last_err = str(err_doc.get("error") or f"HTTP {exc.code}")
            except Exception:
                last_err = f"HTTP {exc.code}"
            if exc.code < 500:
                break
        except Exception as exc:
            last_err = str(exc)
        if attempt == 0:
            time.sleep(0.6)

    return {
        "ok": False,
        "httpStatus": last_status,
        "endpoint": endpoint,
        "error": last_err or "网络请求失败",
    }


def collect_and_export(
    *,
    raw_input: str = "",
    platform_hint: str = "",
    my_favorites: bool = False,
    browser_login: bool = False,
    browser_path: str | None = None,
    login_timeout_sec: int = 300,
    from_raw_json: str | None = None,
    delete_raw_json: bool = False,
    page_declared_count: int | None = None,
    user_tag: str = "",
    output_json: str | Path | None = None,
    output_csv: str | Path | None = None,
    output_txt: str | Path | None = None,
    export_csv_flag: bool = False,
    export_txt_flag: bool = False,
    output_dir: str | Path | None = None,
    prompt_cookie: bool = False,
    cookie_file: str | None = None,
    delete_cookie_file: bool = False,
    max_tracks: int = 0,
    keep_raw_title: bool = False,
    verify_links_sample: int | None = None,
    upload_url: str = "",
    upload_token: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    norm_user_tag = normalize_user_tag(user_tag)
    secrets: list[str] = []
    detected_page_count: int | None = page_declared_count

    if from_raw_json:
        raw_p = Path(from_raw_json)
        try:
            doc = collect_from_raw_json(raw_p, max_tracks=max_tracks, keep_raw_title=keep_raw_title)
        finally:
            if delete_raw_json and raw_p.is_file():
                try:
                    raw_p.unlink()
                except OSError:
                    pass
    elif browser_login:
        doc, browser_secrets, browser_page_cnt = collect_via_browser_login(
            platform_hint,
            max_tracks=max_tracks,
            keep_raw_title=keep_raw_title,
            login_timeout_sec=login_timeout_sec,
            browser_path=browser_path,
        )
        secrets.extend(browser_secrets)
        if detected_page_count is None:
            detected_page_count = browser_page_cnt
    else:
        target = parse_playlist_input(raw_input, platform_hint=platform_hint, my_favorites=my_favorites)
        platform = target["platform"]
        cookie_hdr = _load_local_cookie(
            platform=platform,
            prompt_cookie=prompt_cookie,
            cookie_file=cookie_file,
            delete_cookie_file=delete_cookie_file,
        )
        secrets.extend(extract_cookie_secret_tokens(cookie_hdr))

        if platform == "netease":
            pid = (
                resolve_netease_favorites_playlist_id(target["id"], cookie_header=cookie_hdr)
                if target["targetType"] == "user_favorites"
                else target["id"]
            )
            doc = collect_netease_playlist(
                pid,
                cookie_header=cookie_hdr,
                max_tracks=max_tracks,
                keep_raw_title=keep_raw_title,
            )
        else:
            doc = collect_qq_playlist(
                target["id"],
                target_type=target["targetType"],
                cookie_header=cookie_hdr,
                max_tracks=max_tracks,
            )

    if norm_user_tag:
        doc["userTag"] = norm_user_tag
    else:
        doc.setdefault("userTag", None)

    verify_collection_completeness(doc, page_declared_count=detected_page_count, max_tracks=max_tracks)
    eff_sample = (
        (0 if from_raw_json else DEFAULT_LINK_VERIFY_SAMPLE)
        if verify_links_sample is None
        else max(0, int(verify_links_sample))
    )
    verify_track_links(doc, sample_size=eff_sample)

    base_dir = Path(output_dir) if output_dir else (Path(__file__).resolve().parents[1] / "exports")
    effective_tag = str(doc.get("userTag") or "").strip()
    core_slug = f"{doc['platform']}_{_safe_filename_slug(doc['playlist']['name'])}_{doc['playlist']['id']}"
    slug = f"{_safe_filename_slug(effective_tag)}_{core_slug}" if effective_tag else core_slug
    json_p = Path(output_json) if output_json else (base_dir / f"{slug}.json")
    csv_p = Path(output_csv) if output_csv else ((json_p.with_suffix(".csv")) if export_csv_flag else None)
    txt_p = Path(output_txt) if output_txt else ((json_p.with_suffix(".txt")) if export_txt_flag else None)

    paths: dict[str, Any] = dict(
        export_collected_playlist(
            doc,
            json_path=json_p,
            csv_path=csv_p,
            txt_path=txt_p,
            forbidden_secrets=secrets,
        )
    )

    eff_upload_url = (upload_url or os.environ.get("FLOWSET_UPLOAD_URL") or "").strip()
    eff_upload_token = (upload_token or os.environ.get("FLOWSET_UPLOAD_TOKEN") or "").strip()
    if eff_upload_url:
        up_res = upload_collected_playlist(
            doc,
            upload_url=eff_upload_url,
            upload_token=eff_upload_token,
            forbidden_secrets=secrets,
        )
        paths["upload_ok"] = bool(up_res.get("ok"))
        paths["upload"] = up_res

    return doc, paths


def _run_interactive_wizard() -> int:
    print("=" * 68)
    print("  Flowset 收藏歌单采集与脱敏导出工具（支持 网易云音乐 / QQ 音乐）")
    print("  隐私承诺：无需把私密歌单改公开；本地即时脱敏，绝不保存或回传任何 Cookie")
    print("=" * 68)
    raw_tag = input("\n1. 请输入你的称呼或测试代号（如 alex、小王，仅用于给文件命名区分，直接回车默认 friend）：\n> ").strip()
    try:
        user_tag = normalize_user_tag(raw_tag or "friend")
    except PlaylistCollectorError as exc:
        print(f"\n[错误] {exc}", file=sys.stderr)
        return 1

    mode = input(
        "\n2. 请选择采集方式：\n"
        "   [1] 打开【网易云音乐】网页扫码登录，自动采集「我喜欢的音乐」（推荐，无需复制链接）\n"
        "   [2] 打开【QQ 音乐】网页扫码登录，自动采集「我喜欢」（推荐，无需复制链接）\n"
        "   [3] 降级兜底：粘贴歌单分享链接 / 个人主页链接拉取\n"
        "请输入 1 / 2 / 3（直接回车默认 1）> "
    ).strip() or "1"

    try:
        if mode in ("1", "2"):
            plat = "netease" if mode == "1" else "qq"
            doc, paths = collect_and_export(
                platform_hint=plat,
                browser_login=True,
                user_tag=user_tag,
                export_csv_flag=False,
                export_txt_flag=False,
            )
        else:
            raw = input("\n请直接粘贴【歌单分享链接 / 分享文案 / 个人主页链接】后回车：\n> ").strip()
            if not raw:
                print("未输入任何内容，已退出。")
                return 1
            try:
                doc, paths = collect_and_export(raw_input=raw, user_tag=user_tag, export_csv_flag=False, export_txt_flag=False)
            except PlaylistAuthRequiredError as exc:
                print(f"\n[提示] {exc}")
                ans = input("\n是否改为打开网页扫码登录采集（输入 b）或本地粘贴 Cookie（输入 c）？(b/c/N) > ").strip().lower()
                if ans == "b":
                    plat_guess = "qq" if "qq.com" in raw.lower() else "netease"
                    doc, paths = collect_and_export(
                        platform_hint=plat_guess,
                        browser_login=True,
                        user_tag=user_tag,
                        export_csv_flag=False,
                        export_txt_flag=False,
                    )
                elif ans in ("c", "y", "yes", "1", "是"):
                    doc, paths = collect_and_export(
                        raw_input=raw,
                        user_tag=user_tag,
                        prompt_cookie=True,
                        export_csv_flag=False,
                        export_txt_flag=False,
                    )
                else:
                    return 2
    except PlaylistCollectorError as exc:
        print(f"\n[错误] {exc}", file=sys.stderr)
        return 1

    _print_receipt(doc, paths)
    return 0


def _print_receipt(doc: Mapping[str, Any], paths: Mapping[str, Any]) -> None:
    pl = doc["playlist"]
    sm = doc["summary"]
    ver = pl.get("verification") or {}
    comp = ver.get("completeness") or {}
    lchk = ver.get("linkSpotCheck") or {}
    plat_zh = "网易云音乐" if doc["platform"] == "netease" else "QQ 音乐"
    utag = doc.get("userTag")
    tag_part = f" | 用户标识：{utag}" if utag else ""
    json_abs = str(Path(paths["json"]).resolve())
    print(f"\n采集成功！[{plat_zh}] 《{pl['name']}》（ID: {pl['id']}）{tag_part}")
    print(
        f"  曲目数：{sm['totalTracks']} 首（当前平台可播 {sm['playableTracks']} 首 / 灰歌或下架 {sm['unavailableTracks']} 首）"
        f" | 独立歌手：{sm['uniqueArtistCount']} 位"
    )
    if comp:
        page_str = f"页面总数 {comp['pageDeclaredCount']} / " if comp.get("pageDeclaredCount") is not None else ""
        comp_mark = "通过" if comp.get("isComplete") else f"差异 {comp.get('missingCount', 0)} 首"
        print(f"  完整性校验：{comp_mark}（{page_str}接口声明 {comp.get('apiDeclaredCount')} 首 / 实抓 {comp.get('exportedTrackCount')} 首）")
    if lchk and lchk.get("status") != "skipped":
        print(
            f"  直达链接校验：格式合法 {lchk.get('formatValidCount')}/{lchk.get('totalTracks')} 首"
            f" | 在线抽检 {lchk.get('reachableCount')}/{lchk.get('sampledCount')} 首可达"
        )
    for w in pl.get("warnings") or []:
        print(f"  注意：{w}")
    if "csv" in paths:
        print(f"  附加 CSV ：{Path(paths['csv']).resolve()}")
    if "txt" in paths:
        print(f"  附加 TXT ：{Path(paths['txt']).resolve()}")
    print("-" * 68)
    upload_info = paths.get("upload")
    if isinstance(upload_info, Mapping) and upload_info.get("ok"):
        rcpt = upload_info.get("receiptId") or "ok"
        print(f"  [自动回传成功] 已通过脱敏校验并加密自动回传至接收端（回执号：{rcpt}）！")
        print("  -> 你无需再手动发回 JSON 文件；本地脱敏备份保存在：")
        print(f"     {json_abs}")
    else:
        if isinstance(upload_info, Mapping) and not upload_info.get("ok"):
            print(f"  [自动回传未完成 -> 已自动降级为本地保存] 原因：{upload_info.get('error')}")
        print("  [请回传此文件] 请将下面这【1 个标准 JSON 文件】发回给邀请你的朋友：")
        print(f"  -> {json_abs}")
    print("  （自动隐私核验已通过：不包含任何账号 UIN/UID、昵称或 Cookie 凭据）")
    print("-" * 68)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="抓取并脱敏导出网易云音乐 / QQ 音乐收藏歌单（标准库零依赖，支持网页扫码直采、完整性与链接校验及自动回传）。"
    )
    p.add_argument("input", nargs="?", default="", help="可选（降级兜底模式）：歌单分享链接、分享文案、个人主页链接或纯数字歌单 ID")
    p.add_argument("--user-tag", "--user", dest="user_tag", default="", help="测试用户标识（简短昵称或代号，如 alex、小王，写入 JSON 并作为文件名前缀）")
    p.add_argument("--platform", choices=["netease", "qq"], default="", help="指定平台（--browser-login、纯数字 ID 或 --my-favorites 时使用）")
    p.add_argument("--browser-login", action="store_true", help="推荐：弹出独立浏览器打开网页界面请用户扫码登录，自动进入「我喜欢的音乐 / 我喜欢」全量采集并销毁临时会话")
    p.add_argument("--browser-path", default=None, help="可选：显式指定本机 Chrome / Edge 可执行文件路径")
    p.add_argument("--login-timeout", type=int, default=300, help="等待网页扫码登录的超时秒数（默认 300）")
    p.add_argument("--print-browser-js", choices=["netease", "qq"], default=None, help="输出供 Agent 浏览器工具在已登录页面执行的只读全量提取与前端脱敏 JS 脚本")
    p.add_argument("--my-favorites", action="store_true", help="配合本地 Cookie 直接抓取当前登录账号的「我喜欢的音乐 / 我喜欢」")
    p.add_argument("--from-raw-json", default=None, help="读取本地临时原始歌单 JSON 并脱敏转换为标准格式")
    p.add_argument("--delete-raw-json", action="store_true", help="读取 --from-raw-json 后立即自动删除该临时文件")
    p.add_argument("--page-total", type=int, default=None, help="可选：传入网页界面可见的歌单曲目总数以执行跨源完整性比对")
    p.add_argument("-o", "--output", default=None, help="指定输出的标准化 JSON 文件路径（默认输出到 exports/ 目录）")
    p.add_argument("--output-dir", default=None, help="指定默认输出目录（未传 -o 时生效）")
    p.add_argument("--csv", nargs="?", const="__AUTO__", default=None, help="可选：额外导出 UTF-8-BOM CSV 表格")
    p.add_argument("--txt", nargs="?", const="__AUTO__", default=None, help="可选：额外导出 `歌名 - 歌手` 纯文本清单")
    p.add_argument("--prompt-cookie", action="store_true", help="降级备选：在终端交互粘贴 Cookie（不进命令历史、不落盘）")
    p.add_argument("--cookie-file", default=None, help="降级备选：从本地临时文件读取 Cookie / Copy-as-cURL 文本")
    p.add_argument("--delete-cookie-file", action="store_true", help="读取 --cookie-file 后立即自动删除该临时凭据文件")
    p.add_argument("--verify-links", type=int, default=None, metavar="N", help="在线抽检 N 首歌曲直达链接可用性（默认在线采集抽检 5 首，传 0 跳过在线抽检）")
    p.add_argument("--no-verify-links", action="store_true", help="跳过歌曲直达链接的在线 HTTP 抽检（仅校验 URL 格式）")
    p.add_argument("--upload-url", default="", help="可选：只写接收端 HTTPS 地址（采集脱敏后自动回传，失败自动降级保留本地 JSON）")
    p.add_argument("--upload-token", default="", help="可选：随朋友邀请 Prompt 下发的可吊销只写上传口令（绝不硬编码入库）")
    p.add_argument("--max-tracks", type=int, default=0, help="最多导出前 N 首（默认 0 表示拉取全量曲目）")
    p.add_argument("--keep-raw-title", action="store_true", help="保留网易云红心歌单标题中的原始昵称前缀（默认自动脱敏为「我喜欢的音乐」）")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace")
            except Exception:
                pass

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if not raw_argv and sys.stdin.isatty():
        return _run_interactive_wizard()

    args = build_arg_parser().parse_args(raw_argv)
    if args.print_browser_js:
        print(build_browser_extract_js(args.print_browser_js))
        return 0

    verify_sample = 0 if args.no_verify_links else args.verify_links
    try:
        doc, paths = collect_and_export(
            raw_input=args.input,
            platform_hint=args.platform,
            my_favorites=bool(args.my_favorites),
            browser_login=bool(args.browser_login),
            browser_path=args.browser_path,
            login_timeout_sec=int(args.login_timeout or 300),
            from_raw_json=args.from_raw_json,
            delete_raw_json=bool(args.delete_raw_json),
            page_declared_count=args.page_total,
            user_tag=args.user_tag,
            output_json=args.output,
            output_csv=None if args.csv in (None, "__AUTO__") else args.csv,
            output_txt=None if args.txt in (None, "__AUTO__") else args.txt,
            export_csv_flag=args.csv is not None,
            export_txt_flag=args.txt is not None,
            output_dir=args.output_dir,
            prompt_cookie=bool(args.prompt_cookie),
            cookie_file=args.cookie_file,
            delete_cookie_file=bool(args.delete_cookie_file),
            max_tracks=int(args.max_tracks or 0),
            keep_raw_title=bool(args.keep_raw_title),
            verify_links_sample=verify_sample,
            upload_url=args.upload_url,
            upload_token=args.upload_token,
        )
    except PlaylistCollectorError as exc:
        print(f"[采集失败] {exc}", file=sys.stderr)
        return 2
    _print_receipt(doc, paths)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
