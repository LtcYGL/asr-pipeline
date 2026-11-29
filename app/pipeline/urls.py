"""把用户从地址栏复制的链接归一化成 yt-dlp 能直接吃的规范地址。

用户只会 Ctrl+C 整个地址栏（带 spm_id_from / vd_source / si / feature 等追踪参数），
这里负责剥掉噪声、保留必要的 p（B 站分 P）与 t（YouTube 起播时间）。
"""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

BV = re.compile(r"(BV[0-9A-Za-z]{10}|av\d+)")
YT_ID = re.compile(r"^[\w-]{6,20}$")


def _to_seconds(v: str):
    v = v.strip()
    if v.isdigit():
        return int(v)
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", v)
    if not m or not any(m.groups()):
        return None
    h, mi, s = (int(x) if x else 0 for x in m.groups())
    return h * 3600 + mi * 60 + s


def _clean_youtube(u):
    host = (u.hostname or "").lower()
    vid = None
    if host in ("youtu.be", "www.youtu.be"):
        vid = u.path.strip("/").split("/")[0]
    elif "youtube.com" in host:
        parts = [p for p in u.path.split("/") if p]
        if parts and parts[0] in ("shorts", "live", "embed", "v"):
            vid = parts[1] if len(parts) > 1 else None
        else:
            qs = parse_qs(u.query)
            vid = (qs.get("v") or [None])[0]
    if not vid or not YT_ID.match(vid):
        return None
    qs = parse_qs(u.query)
    start = (qs.get("t") or qs.get("start") or [None])[0]
    out = "https://www.youtube.com/watch?v=" + vid
    if start:
        sec = _to_seconds(start)
        if sec:
            out += "&t=" + str(sec)
    return out


def _clean_bilibili(u, raw: str):
    m = BV.search(u.path) or BV.search(raw)
    if not m:
        return None
    page = (parse_qs(u.query).get("p") or [None])[0]
    out = "https://www.bilibili.com/video/" + m.group(1)
    if page and page.isdigit() and page != "1":
        out += "?p=" + page
    return out


ALLOW_HOSTS = ("youtube.com", "youtu.be", "bilibili.com", "b23.tv")
ALLOW_ANY = __import__("os").getenv("ASR_ALLOW_ANY_URL", "").strip().lower() in ("1", "true", "yes")


def is_supported(url: str) -> bool:
    """只放行 B 站 / YouTube。

    tasks 表里的 URL 会被直接拼进 yt-dlp 命令行，yt-dlp 的 generic extractor 什么地址都收，
    不设白名单等于把本机当成任意 URL 的下载代理（内网地址也能被拉取）。
    """
    if ALLOW_ANY:
        return True
    try:
        h = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return any(h == d or h.endswith("." + d) for d in ALLOW_HOSTS)


def canonicalize(raw: str, resolve_short: bool = True) -> str:
    """返回规范地址；识别不了平台的原样返回（去掉首尾空白）。"""
    raw = (raw or "").strip()
    if not raw:
        return raw
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw
    try:
        u = urlparse(raw)
    except Exception:
        return raw
    host = (u.hostname or "").lower()
    out = None
    if "youtube.com" in host or "youtu.be" in host:
        out = _clean_youtube(u)
    elif "bilibili.com" in host or "b23.tv" in host:
        out = _clean_bilibili(u, raw)
        if out is None and "b23.tv" in host and resolve_short:
            out = _resolve_b23(raw)
    return out or raw


def _resolve_b23(url: str):
    """b23.tv 短链必须跟一次 302 才知道 BV 号；失败就交给 yt-dlp 自己解。"""
    try:
        import httpx
        with httpx.Client(timeout=8, follow_redirects=False) as c:
            r = c.get(url, headers={"User-Agent": "Mozilla/5.0"})
            loc = r.headers.get("location") or ""
        if loc:
            return canonicalize(loc, resolve_short=False)
    except Exception:
        return None
    return None
