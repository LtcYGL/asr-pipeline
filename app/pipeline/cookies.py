"""Cookie 导入：把用户从浏览器复制的东西统一变成 Netscape cookies.txt。

支持四种粘贴内容（自动识别）：
  1. DevTools 里整段 "Copy as cURL"（含 -H 'cookie: ...' 或 -b '...'）
  2. 浏览器 Cookie 导出插件的 JSON 数组
  3. 已有的 Netscape cookies.txt
  4. 裸 Cookie 头：SESSDATA=xxx; bili_jct=yyy

写出的文件是 yt-dlp / httpx 都能直接吃的 Netscape 格式，权限 600。
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

BILI_NAMES = {"sessdata", "bili_jct", "buvid3", "dedeuserid", "bili_ticket", "sid"}

# 站点 -> 默认 domain（前端让用户先选站点，输入框就只解析这一个站点，避免“B 站 cookie 写进 youtube.com”）
SITE_DOMAINS = {"bilibili": "bilibili.com", "youtube": "youtube.com"}
# 只有这些「登录态」cookie 才算已登录；yt-dlp 回写的 GPS/PREF/VISITOR_* 之类匿名 cookie 不算
SITE_AUTH = {
    "bilibili": ("SESSDATA",),
    "youtube": ("__Secure-1PSID", "__Secure-3PSID", "SAPISID", "LOGIN_INFO"),
}


def site_domain(site: str) -> str:
    return SITE_DOMAINS.get((site or "").lower(), "")


def clean_value(v: str) -> str:
    """去掉复制过程中混进来的转义符。

    某些工具（Windows cmd / 部分导出插件 / 中间代理）会把 cookie 里的 % 写成 ^%^，
    例如 SESSDATA 正常是 "uid%2Cexpiry%2C..."，粘进来变成 "uid^%^2Cexpiry..."，
    这样发给 B 站是无效值（返回 -101 未登录）。cookie 值里本来不会出现 ^，
    所以这里直接剔除它。
    """
    v = (v or "").strip().strip('"')
    if "^" in v:
        v = v.replace("^", "")
    return v


def _guess_domain(name: str) -> str:
    return "bilibili.com" if name.lower() in BILI_NAMES else "youtube.com"


def parse(text: str, fmt: str = "auto", site: str = ""):
    """返回 (cookies, detected_format)。cookies: [{domain, path, secure, expires, name, value}]

    site 非空时：裸 Cookie 头 / cURL 一律写进该站点的 domain；JSON / Netscape 里
    没有 domain 的条目也补成该站点（有 domain 的保留，方便一次粘整包）。
    """
    text = (text or "").strip()
    if not text:
        return [], "empty"
    if fmt == "auto":
        fmt = _guess(text)
    dom = site_domain(site)

    if fmt == "curl":
        items, detected = _parse_header(_extract_from_curl(text)), "curl"
    elif fmt == "json":
        items, detected = _parse_json(text), "json"
    elif fmt == "netscape":
        items, detected = _parse_netscape(text), "netscape"
    else:
        items, detected = _parse_header(_strip_header_prefix(text)), "header"
    if dom:
        for c in items:
            # 裸头 / cURL 没有可信的 domain，一律归到用户选的站点；
            # JSON / Netscape 里自带的 domain 保留（一次可以粘整包）
            if detected in ("header", "curl") or not c.get("domain"):
                c["domain"] = dom
    return items, detected


def _guess(text: str) -> str:
    low = text.lower()
    if text.lstrip().startswith(("[", "{")):
        return "json"
    if "# netscape" in low or re.search(r"(?m)^\S+\t(?:TRUE|FALSE)\t", text):
        return "netscape"
    if low.startswith("curl ") or "-h " in low or "--cookie" in low or " -b " in low:
        return "curl"
    return "header"


def _strip_header_prefix(text: str) -> str:
    return re.sub(r"(?i)^(cookie|set-cookie)\s*:\s*", "", text.strip())


def _extract_from_curl(text: str) -> str:
    m = re.search(r"(?i)(?:-H|--header)\s+['\"]cookie:\s*([^'\"]+)['\"]", text)
    if m:
        return m.group(1)
    m = re.search(r"(?i)(?:-b|--cookie)\s+['\"]([^'\"]+)['\"]", text)
    if m:
        return m.group(1)
    return text


def _parse_header(text: str):
    out = []
    for part in re.split(r";\s*", text.strip()):
        if "=" not in part:
            continue
        name, _, value = part.partition("=")
        name, value = name.strip(), clean_value(value)
        if not name or not re.fullmatch(r"[\w\-.~!#$%&'*^|]+", name):
            continue
        out.append({"domain": _guess_domain(name), "path": "/", "secure": True,
                    "expires": int(time.time()) + 180 * 86400, "name": name, "value": value})
    return out


def _parse_json(text: str):
    data = json.loads(text)
    if isinstance(data, dict):
        data = data.get("cookies") or data.get("Cookies") or []
    out = []
    for c in data if isinstance(data, list) else []:
        if not isinstance(c, dict) or not c.get("name"):
            continue
        exp = c.get("expirationDate") or c.get("expires") or c.get("expiry")
        dom = (c.get("domain") or "").lstrip(".") or _guess_domain(str(c["name"]))
        out.append({
            "domain": dom,
            "path": c.get("path") or "/",
            "secure": bool(c.get("secure", True)),
            "expires": int(float(exp)) if exp else int(time.time()) + 180 * 86400,
            "name": str(c["name"]),
            "value": clean_value(str(c.get("value", ""))),
        })
    return out


def _parse_netscape(text: str):
    out = []
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        f = line.split("\t")
        if len(f) < 7:
            continue
        out.append({"domain": f[0].lstrip("."), "path": f[2] or "/",
                    "secure": f[3].upper() == "TRUE",
                    "expires": int(float(f[4])) if f[4].isdigit() else 0,
                    "name": f[5], "value": clean_value(f[6])})
    return out


def write_netscape(cookies, path) -> int:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Netscape HTTP Cookie File", "# generated by asr-pipeline", ""]
    seen = set()
    for c in cookies:
        key = (c["domain"], c["path"], c["name"])
        if key in seen:
            continue
        seen.add(key)
        dom = c["domain"]
        lines.append("\t".join([
            dom if dom.startswith(".") else "." + dom,
            "TRUE",
            c.get("path") or "/",
            "TRUE" if c.get("secure") else "FALSE",
            str(int(c.get("expires") or 0)),
            c["name"], clean_value(c["value"]),
        ]))
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return len(seen)


def load_items(path) -> list[dict]:
    p = Path(path)
    if not p.is_file():
        return []
    try:
        return _parse_netscape(p.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return []


def upsert(cookies, path) -> dict:
    """同 (domain, path, name) 覆盖、新名追加；返回 {added, updated, total}。"""
    old = load_items(path)
    merged = {(c["domain"], c.get("path") or "/", c["name"]): c for c in old}
    added = updated = 0
    for c in cookies:
        key = (c["domain"], c.get("path") or "/", c["name"])
        if key in merged:
            updated += 1
        else:
            added += 1
        merged[key] = c
    total = write_netscape(list(merged.values()), path)
    return {"added": added, "updated": updated, "total": total}


def remove_item(domain: str, name: str, path) -> int:
    """删掉某个站点 + 名字的 cookie（行级删除）；返回剩余条数。"""
    dom = (domain or "").lstrip(".")
    keep = [c for c in load_items(path)
            if not (c["domain"].lstrip(".") == dom and c["name"] == name)]
    return write_netscape(keep, path)


def entries(path, site: str | None = None) -> list[dict]:
    """给 UI 的行级列表：不回显完整值（cookie 是凭证），只给长度与打码预览。"""
    dom = SITE_DOMAINS.get((site or "").lower(), "")
    out = []
    for c in load_items(path):
        if dom and not c["domain"].lstrip(".").endswith(dom):
            continue
        v = c.get("value") or ""
        out.append({
            "domain": c["domain"].lstrip("."),
            "name": c["name"],
            "path": c.get("path") or "/",
            "expires": int(c.get("expires") or 0),
            "value_len": len(v),
            "value_preview": (v[:6] + "…" + v[-4:]) if len(v) > 14 else "…",
        })
    return sorted(out, key=lambda r: (r["domain"], r["name"]))


def summary(path) -> dict:
    p = Path(path)
    if not p.is_file():
        return {"present": False, "bytes": 0, "domains": [], "count": 0,
                "sites": {s: False for s in SITE_DOMAINS}, "updated_at": 0}
    try:
        cookies = _parse_netscape(p.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        cookies = []
    names = {c["name"] for c in cookies}
    domains = sorted({c["domain"].lstrip(".") for c in cookies})
    return {"present": True, "bytes": p.stat().st_size,
            "domains": domains,
            "count": len(cookies),
            "sites": {s: any(n in names for n in auth) for s, auth in SITE_AUTH.items()},
            "updated_at": int(p.stat().st_mtime)}


def load_header(path) -> str:
    p = Path(path)
    if not p.is_file():
        return ""
    try:
        cookies = _parse_netscape(p.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return ""
    return "; ".join(c["name"] + "=" + clean_value(c["value"]) for c in cookies)
