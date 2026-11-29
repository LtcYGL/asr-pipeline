"""接入与预处理：yt-dlp 下载 / ffmpeg 转 16k 单声道 / Silero VAD 切片 / 平台字幕解析。"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np

from ..config import (CHUNK_MAX, CHUNK_MIN, COOKIES_FILE, PROXY, VAD_MIN_SILENCE,
                      VAD_MIN_SPEECH, VAD_THRESHOLD, task_dir)
from .engines import SileroVAD, pack_chunks, vad_segments
from .shm import read_wav_float

log = logging.getLogger(__name__)

AUDIO_EXT = {".m4a", ".webm", ".opus", ".mp3", ".aac", ".flac", ".wav", ".ogg", ".mp4"}
SUB_EXT = {".json3", ".vtt", ".srt"}


def _yt_dlp(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    cmd = [sys.executable, "-m", "yt_dlp", "--no-playlist", "--no-warnings",
           "--no-progress", "--newline", "--socket-timeout", "20",
           "--retries", "3", "--fragment-retries", "10"] + args
    log.info("yt-dlp %s", " ".join(args)[:300])
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=7200)


def _fetch_subs(url: str, base_args: list[str], d: Path) -> None:
    sub_args = [a for a in base_args if a not in ("-f", "ba/b", "--write-info-json")]
    # 去掉 -f 的值（ba/b 已滤掉，这里防御格式参数残留）
    try:
        # --ignore-errors：YouTube 对部分轨（多为翻译轨）返回 429 时继续下其余轨，
        # 否则第一条 429 会让 yt-dlp 直接退出，已经可下的 en/en-orig 也不再写盘。
        # 轨道顺序把本片自带的英文放前面，避免翻译轨拖累。
        p = _yt_dlp(sub_args + ["--skip-download", "--write-subs", "--write-auto-subs",
                               "--sub-langs", "en,en-orig,zh-Hans,zh-CN,zh,en-US",
                               "--sub-format", "json3/vtt/best", "--ignore-errors", url], d)
        got = [f.name for f in sorted(d.iterdir()) if f.suffix.lower() in SUB_EXT]
        if not got:
            log.warning("字幕下载跳过: %s", (p.stderr or "").strip().splitlines()[-1:])
        elif p.returncode != 0:
            log.info("字幕部分成功: %s（yt-dlp rc=%s）", got, p.returncode)
    except Exception as exc:  # noqa: BLE001
        log.warning("字幕下载异常: %s", exc)


def download(task_id: str, url: str, platform: str) -> dict:
    d = task_dir(task_id)
    args = [
        "-f", "ba/b",
        "-o", "src.%(ext)s",
        "--write-info-json",
    ]
    # B 站直连更快；YouTube 必须走代理。代理可在 Settings 里实时改（空 = 直连）
    from . import rtsettings
    proxy = (rtsettings.get("proxy") or PROXY or "").strip()
    if proxy and platform != "bilibili":
        args += ["--proxy", proxy]
    if os.path.isfile(COOKIES_FILE) and os.path.getsize(COOKIES_FILE) > 120:
        args += ["--cookies", COOKIES_FILE]
    p = _yt_dlp(args + [url], d)
    if p.returncode != 0:
        tail = (p.stderr or p.stdout or "").strip().splitlines()[-6:]
        raise RuntimeError("yt-dlp 失败: " + " | ".join(tail)[:800])

    # 字幕单独一趟、失败不影响主流程（YouTube 常对字幕接口 429，B 站多数视频没有 CC）
    _fetch_subs(url, args, d)

    info = {}
    ip = d / "src.info.json"
    if ip.exists():
        try:
            info = json.loads(ip.read_text(encoding="utf-8"))
        except Exception:
            info = {}

    # 目录里可能有上一轮残留（重投/重试），按修改时间取最新的那个音频
    cands = [f for f in d.iterdir() if f.suffix.lower() in AUDIO_EXT and f.stem == "src"]
    audio = max(cands, key=lambda f: f.stat().st_mtime) if cands else None
    if audio is None:
        raise RuntimeError("没找到下载的音频文件")

    # 字幕优先 json3（带 word 级时间的事件流），其次 vtt/srt
    order = {ext: i for i, ext in enumerate(SUB_EXT)}
    subs_ = [f for f in d.iterdir() if f.suffix.lower() in SUB_EXT]
    sub = min(subs_, key=lambda f: order.get(f.suffix.lower(), 99)) if subs_ else None
    # yt-dlp 拿不到 B 站字幕时，用登录 cookie 直接问 x/player/v2（B 站 CC 只对有权限的账号开放）
    if sub is None and platform == "bilibili":
        cc = fetch_bili_cc(info, d, proxy=proxy)
        if cc:
            sub = Path(cc)

    return {
        "audio": str(audio),
        "sub": str(sub) if sub else None,
        "title": info.get("title") or "",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": float(info.get("duration") or 0.0),
        "thumb": info.get("thumbnail") or "",
        "platform": info.get("extractor_key", platform),
        "id": info.get("id"),
    }


def extract_wav(audio_path: str, task_id: str) -> dict:
    out = task_dir(task_id) / "audio16k.wav"
    if not Path(audio_path).exists() and out.exists():
        # 转码是幂等的：上一次已经转好并回包丢失（worker 重启/结果丢）时直接复用，
        # 不再因为源音频被清理而无限重试到 failed
        log.info("源音频已清理，复用已转好的 %s", out.name)
    else:
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", audio_path,
               "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(out)]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
        if p.returncode != 0 or not out.exists():
            raise RuntimeError("ffmpeg 失败: " + (p.stderr or "")[-600:])
    import soundfile as sf
    info = sf.info(str(out))
    return {"wav": str(out), "duration": float(info.frames / info.samplerate)}


def segment(task_id: str, wav_path: str, vad: SileroVAD) -> dict:
    from . import rtsettings
    p = rtsettings.chunk_params()
    samples = read_wav_float(wav_path)
    total = len(samples) / 16000.0
    segs = vad_segments(samples, vad, threshold=p["vad_threshold"],
                        min_silence=p["vad_min_silence"], min_speech=p["vad_min_speech"])
    chunks = pack_chunks(segs, total, cmin=p["min"], cmax=p["max"], target=p["target"])
    cdir = task_dir(task_id) / "chunks"
    cdir.mkdir(parents=True, exist_ok=True)
    import soundfile as sf
    items = []
    for i, (s, e) in enumerate(chunks):
        a, b = int(s * 16000), int(min(total, e) * 16000)
        if b - a < 1600:
            continue
        path = cdir / f"{i:05d}.wav"
        sf.write(str(path), samples[a:b], 16000, subtype="PCM_16")
        items.append({"idx": i, "offset": round(s, 3), "duration": round((b - a) / 16000, 3),
                      "wav_path": str(path)})
    speech = sum(e - s for s, e in segs)
    return {"chunks": items, "duration": total, "speech_segments": len(segs),
            "speech_ratio": round(min(1.0, speech / total), 3) if total > 0 else 0.0}


# ---------------------------------------------------------------- 平台字幕
def _ts_ms(v) -> float:
    return float(v) / 1000.0


def parse_subs(path: str | None) -> list[dict]:
    if not path or not os.path.exists(path):
        return []
    p = Path(path)
    try:
        if p.suffix == ".json3":
            data = json.loads(p.read_text(encoding="utf-8"))
            cues = []
            for ev in data.get("events", []):
                segs = ev.get("segs") or []
                text = "".join(s.get("utf8", "") for s in segs).replace("\n", " ").strip()
                if not text:
                    continue
                start = _ts_ms(ev.get("tStartMs", 0))
                dur = _ts_ms(ev.get("dDurationMs", 0))
                cues.append({"start": start, "end": start + max(dur, 0.8), "text": text})
            return _dedupe(cues)
        if p.suffix in (".vtt", ".srt"):
            return _dedupe(_parse_vtt(p.read_text(encoding="utf-8", errors="ignore")))
    except Exception as exc:
        log.warning("字幕解析失败 %s: %s", path, exc)
    return []


TIME_RE = re.compile(r"(\d{2}):(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[.,](\d{3})")


def _parse_vtt(text: str) -> list[dict]:
    cues = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = TIME_RE.search(line)
        if not m:
            continue
        g = [int(x) for x in m.groups()]
        start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
        end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
        body = []
        for nxt in lines[i + 1:]:
            if not nxt.strip():
                break
            if TIME_RE.search(nxt):
                break
            if nxt.strip() and not nxt.startswith(("NOTE", "WEBVTT")):
                body.append(re.sub(r"<[^>]+>", "", nxt).strip())
        t = " ".join(x for x in body if x).strip()
        if t:
            cues.append({"start": start, "end": end, "text": t})
    return cues


def _dedupe(cues: list[dict]) -> list[dict]:
    out, seen = [], set()
    for c in cues:
        key = (round(c["start"], 1), c["text"])
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
    return out


def overlap_text(cues: list[dict], start: float, end: float) -> str:
    parts = []
    for c in cues:
        if c["end"] <= start + 0.05 or c["start"] >= end - 0.05:
            continue
        t = c["text"].strip()
        if t and (not parts or parts[-1] != t):
            parts.append(t)
    return " ".join(parts)[:2000]


def probe_windows(wav_path: str, duration: float) -> list[tuple[int, int]]:
    """全片前/中/后各取 30s（不足则整段）。"""
    want = 30.0
    starts = [0.0, max(0.0, duration / 2 - want / 2), max(0.0, duration - want)]
    return [(int(s * 16000), int(min(duration, s + want) * 16000)) for s in starts]

# ---------------------------------------------------------------- B 站 CC 字幕
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")


def _vtt_ts(t: float) -> str:
    t = max(0.0, float(t))
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    return f"{h:02d}:{m:02d}:{t % 60:06.3f}"


def _cues_to_vtt(cues: list[dict]) -> str:
    out = ["WEBVTT", ""]
    for c in cues:
        out.append(f"{_vtt_ts(c['start'])} --> {_vtt_ts(c['end'])}")
        out.append(str(c["text"]))
        out.append("")
    return "\n".join(out)


def _bili_ids(info: dict) -> tuple[str, int]:
    """从 yt-dlp info 取 bvid 与分 P 号：多 P 时 id 形如 BV1xx_p2，或 URL 带 ?p=2。"""
    raw = str(info.get("id") or info.get("display_id") or "")
    m = re.search(r"(BV[0-9A-Za-z]{10})", raw)
    bvid = m.group(1) if m else ""
    if not bvid:
        m = re.search(r"(BV[0-9A-Za-z]{10})", str(info.get("webpage_url") or ""))
        bvid = m.group(1) if m else ""
    part = 0
    m = re.search(r"_p(\d+)$", raw)
    if m:
        part = int(m.group(1))
    if not part:
        m = re.search(r"[?&]p=(\d+)", str(info.get("webpage_url") or ""))
        part = int(m.group(1)) if m else 1
    return bvid, max(1, part)


def _bili_sub_url(url: str) -> str:
    if url.startswith("//"):
        return "https:" + url
    if url and not url.startswith("http"):
        return "https://" + url.lstrip("/")
    return url


def _bili_sub_owned(url: str, aid, cid) -> bool | None:
    """AI 字幕 URL 形如 /ai_subtitle/prod/{aid}{cid}{md5}，用它核对字幕是不是这个视频的。

    True=属于该 aid+cid；False=属于别的视频（player/v2 偶发串号）；None=无法判断（翻译轨只有 md5）。
    """
    base = url.split("?")[0]
    if "/ai_subtitle/prod/" not in base:
        return None
    seg = base.rsplit("/ai_subtitle/prod/", 1)[1].strip("/")
    if not re.fullmatch(r"[0-9a-f]+", seg) or len(seg) == 32:
        return None
    prefix = f"{aid}{cid}" if aid and cid else ""
    if prefix and len(seg) == len(prefix) + 32:
        return seg.startswith(prefix)
    return False


def _bili_lang_rank(entry: dict) -> tuple[int, str]:
    """中文轨优先（ai-zh / zh-* / lan_doc 含"中文"），其余按语言名排序。"""
    lan = str(entry.get("lan") or "").lower()
    doc = str(entry.get("lan_doc") or "")
    if lan.startswith("ai-zh") or lan.split("-")[0] == "zh" or "中文" in doc:
        return (0, lan)
    return (1, lan)


_BILI_PLAYER_APIS = ("https://api.bilibili.com/x/player/wbi/v2",
                     "https://api.bilibili.com/x/player/v2")


def _bili_player_cues(cli, cookie: str, bvid: str, aid, cid, duration: float,
                      attempts: int = 6) -> tuple[list[dict], str]:
    """向 player 接口要字幕：偶发返回空 subtitle_url 或别的视频的字幕，所以校验归属+重试。"""
    for i in range(attempts):
        api = _BILI_PLAYER_APIS[0] if i < attempts - 2 else _BILI_PLAYER_APIS[-1]
        try:
            payload = cli.get(api, params={"bvid": bvid, "cid": cid},
                              headers={"Cookie": cookie}).json()
        except Exception as exc:  # noqa: BLE001
            log.info("B站 CC 字幕接口异常（第 %d 次）: %s", i + 1, exc)
            continue
        subs = (((payload.get("data") or {}).get("subtitle") or {}).get("subtitles") or [])
        entries = [s for s in subs if s.get("subtitle_url")]
        # 同一批返回里至少有一条 URL 能自证 aid+cid，才信任这批数据
        verified = any(_bili_sub_owned(_bili_sub_url(s["subtitle_url"]), aid, cid) is True
                       for s in entries)
        for s in sorted(entries, key=_bili_lang_rank):
            su = _bili_sub_url(s["subtitle_url"])
            owned = _bili_sub_owned(su, aid, cid)
            if owned is False or (owned is None and not verified):
                continue
            try:
                body = cli.get(su, headers={"Referer": "https://www.bilibili.com/"}).json().get("body") or []
            except Exception:  # noqa: BLE001
                continue
            cues = [{"start": float(b.get("from") or 0),
                     "end": float(b.get("to") or 0) + 0.01,
                     "text": (b.get("content") or "").strip()}
                    for b in body if (b.get("content") or "").strip()]
            if not cues:
                continue
            if duration > 0 and max(c["end"] for c in cues) > duration * 1.02 + 10:
                log.info("B站 CC 字幕时间轴超出视频时长，丢弃 lan=%s", s.get("lan"))
                continue
            return cues, str(s.get("lan") or "")
    return [], ""


def fetch_bili_cc(info: dict, d: Path, proxy: str = "") -> str | None:
    """B 站 CC / AI 字幕：yt-dlp 取不到，需要 SESSDATA 调 player/v2，再拉 subtitle_url 的 JSON。

    player/v2 偶发返回空 subtitle_url 或别的视频的字幕（AI 字幕 URL 内嵌 aid+cid，可核对），
    所以这里按 bvid+cid（多 P 按分 P 的 cid）选字幕、校验归属并重试；取不到就放弃。
    """
    import httpx
    from .cookies import load_header

    cookie = load_header(COOKIES_FILE)
    if "sessdata" not in cookie.lower():
        log.info("B站 CC 字幕跳过：cookies 里没有 SESSDATA")
        return None
    bvid, part = _bili_ids(info)
    if not bvid:
        return None
    try:
        with httpx.Client(timeout=20, proxy=proxy or None,
                          headers={"User-Agent": UA, "Referer": "https://www.bilibili.com/"},
                          follow_redirects=True) as cli:
            v = cli.get("https://api.bilibili.com/x/web-interface/view",
                        params={"bvid": bvid}, headers={"Cookie": cookie}).json()
            vd = v.get("data") or {}
            if not vd:
                log.info("B站 CC 字幕跳过：view 接口 code=%s", v.get("code"))
                return None
            aid = vd.get("aid")
            pages = vd.get("pages") or []
            # yt-dlp 的 info.json 不带 cid；多 P 必须按分 P 号取对应的 cid
            cid = info.get("cid")
            if not cid and pages:
                page = pages[part - 1] if part <= len(pages) else pages[0]
                cid = page.get("cid")
                if len(pages) > 1:
                    log.info("B站多P：取第 %d/%d P「%s」(cid=%s)",
                             part, len(pages), page.get("part"), cid)
            cid = cid or vd.get("cid")
            if not cid:
                log.info("B站 CC 字幕跳过：拿不到 cid（bvid=%s p=%d code=%s）", bvid, part, v.get("code"))
                return None
            duration = float(info.get("duration") or vd.get("duration") or 0.0)
            cues, lan = _bili_player_cues(cli, cookie, bvid, aid, cid, duration)
        if not cues:
            log.info("B站 CC 字幕为空（player/v2 未返回该视频的可用字幕，稍后重试可能成功）")
            return None
        path = d / "src.bili.vtt"
        path.write_text(_cues_to_vtt(cues), encoding="utf-8")
        log.info("B站 CC 字幕 %d 条（%s, bvid=%s cid=%s）-> %s", len(cues), lan or "?", bvid, cid, path.name)
        return str(path)
    except Exception as exc:  # noqa: BLE001
        log.warning("B站 CC 字幕获取失败: %s", exc)
        return None

