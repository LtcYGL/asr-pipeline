"""句子层：把 chunk 级 ASR 结果切成句子，负责句级时间 / 说话人 / 文本。

chunk 只是并行与重试单元，不是语义单元。导出（SRT/MD/JSON）与校对台都以句子为
基本单位；chunk 仍然保留，用于并行、重试、diff 与热力图。

输入：chunks（含 text / offset / duration / words(JSON|null) / speaker）+ diar turns
输出：[{i, start, end, speaker, ambiguous, candidates, text, chunk}]

时间来源优先级：
1. ASR 自带词级时间戳（faster-whisper word_timestamps=True）——最准；
2. SenseVoice / 远端无词级时间戳时，按字符权重比例插值到 chunk 区间；
   误差上限就是一个 chunk（15~60s），且可以用 diar 说话人切换点吸附修正。
"""
from __future__ import annotations

import json
import re

END_PUNCT = "。！？!?…"
SEMI_PUNCT = "；;"
ALL_PUNCT = END_PUNCT + SEMI_PUNCT + ",，、."

# 英文句点不是句末的常见缩写（小写比较）
ABBREV = {"mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "no",
          "fig", "etc", "inc", "ltd", "e.g", "i.e", "u.s", "u.k", "a.m", "p.m"}

MIN_SENT_SEC = 1.0      # 短于这个时长且不够 6 个字符的句子并进相邻句
MIN_SENT_CHARS = 6
MAX_SENT_SEC = 22.0     # 超长句尝试在逗号处补切
GAP_BREAK_SEC = 0.45    # 词间静音超过这个值允许断句
WORD_MAX_SEC = 3.0      # 插值单词上限：稀疏文本不能把一句拉成几十秒
AMBIG_RATIO = 1.6       # best/second 低于这个比例视为说话人不确定

_LATIN = re.compile(r"[A-Za-z0-9'’]+")
_TOKEN = re.compile(r"[A-Za-z0-9'’]+|\s+|[^\s]")


def _is_latin_edge(ch: str) -> bool:
    return bool(ch) and ch.isascii() and ch.isalnum()


def _weight(tok: str) -> float:
    if tok.isspace():
        return 0.1
    if _LATIN.fullmatch(tok):
        return max(1.0, len(tok) / 3.0)
    if tok[0] in ALL_PUNCT:
        return 0.3
    return 1.0


def interp_words(text: str, start: float, duration: float) -> list[dict]:
    """没有词级时间戳时，按字符权重把文本铺到 [start, start+duration)。"""
    toks = [t for t in _TOKEN.findall(text or "") if not t.isspace()]
    if not toks or duration <= 0:
        return []
    weights = [_weight(t) for t in toks]
    total = sum(weights) or 1.0
    t = start
    out: list[dict] = []
    for tok, w in zip(toks, weights):
        d = duration * w / total
        # 单词上限：文本很稀（配乐/噪声段只识别出几个字）时按比例铺会把一句话拉成 30~40s，
        # 那是插值的假精度；封顶后句子在最后一个真词处收尾，后面留白。
        d = min(d, WORD_MAX_SEC)
        out.append({"w": tok, "s": round(t, 3), "e": round(t + d, 3)})
        t += d
    return out


def chunk_words(c: dict) -> list[dict]:
    """取一个 chunk 的词序列，时间统一换成绝对秒。"""
    off = float(c.get("offset") or 0.0)
    dur = float(c.get("duration") or 0.0)
    raw = c.get("words")
    if isinstance(raw, str) and raw:
        try:
            raw = json.loads(raw)
        except Exception:
            raw = None
    if isinstance(raw, list) and raw:
        out = []
        for w in raw:
            try:
                t = str(w.get("w") or "")
                s = float(w.get("s") or 0.0) + off
                e = float(w.get("e") or 0.0) + off
            except Exception:
                continue
            if not t.strip():
                continue
            out.append({"w": t, "s": round(s, 3), "e": round(max(e, s + 0.02), 3)})
        if out:
            return out
    return interp_words(c.get("text") or "", off, dur or 0.0)


def _join(words: list[dict]) -> str:
    """拼回文本：拉丁词之间补空格（插值得到的词序列没有空格 token）。"""
    s = ""
    for w in words:
        tok = w["w"]
        if not s:
            s = tok
            continue
        prev = s[-1]
        need = (_is_latin_edge(prev) and _is_latin_edge(tok[0])) or \
               (prev in ",.;:!?" and _is_latin_edge(tok[0]))
        s += (" " if need else "") + tok
    return s.strip()


def _speaker_at(turns: list[dict], t: float):
    for d in turns:
        if d["start"] <= t < d["end"]:
            return d["speaker"]
    return None


def _is_abbrev(words: list[dict]) -> bool:
    """句点前一个词是不是缩写/编号（Mr. / Dr. / etc. / No. ），是就不当句末。"""
    if len(words) < 2:
        return False
    prev = (words[-2]["w"] or "").strip().lower().rstrip(".")
    return prev in ABBREV


def _ends_sentence(words: list[dict], nxt: dict | None) -> bool:
    if not words:
        return False
    tail = words[-1]["w"]
    if not tail or tail[-1] not in END_PUNCT + SEMI_PUNCT + ".!?":
        return False
    if tail[-1] in END_PUNCT + SEMI_PUNCT:
        return True
    # 英文句点：缩写不算；后面紧跟数字（小数 / 版本号）也不算
    if _is_abbrev(words):
        return False
    if nxt is not None:
        first = nxt["w"][:1]
        if first.isdigit():
            return False
        if first.isalpha() and not first.isupper():
            return False
    return True


def _cut_points(words: list[dict], turns: list[dict]) -> list[int]:
    """返回断句位置（在该下标之前切），保证非空。"""
    cuts: list[int] = []
    for i, w in enumerate(words):
        nxt = words[i + 1] if i + 1 < len(words) else None
        if _ends_sentence(words[cuts[-1] if cuts else 0:i + 1], nxt):
            cuts.append(i + 1)
            continue
        if nxt is None:
            continue
        if nxt["s"] - w["e"] > GAP_BREAK_SEC:
            cuts.append(i + 1)
            continue
        if turns:
            a = _speaker_at(turns, max(w["e"] - 0.05, w["s"]))
            b = _speaker_at(turns, nxt["s"] + 0.02)
            if a is not None and b is not None and a != b:
                cuts.append(i + 1)
    return cuts


def _vote(turns: list[dict], a: float, b: float):
    sc: dict[int, float] = {}
    for d in turns:
        ov = min(b, d["end"]) - max(a, d["start"])
        if ov > 0:
            sc[d["speaker"]] = sc.get(d["speaker"], 0.0) + ov
    if not sc:
        return None, []
    span = max(b - a, 1e-6)
    ranked = sorted(sc.items(), key=lambda kv: kv[1], reverse=True)
    cand = [{"speaker": k, "share": round(min(1.0, v / span), 3)} for k, v in ranked[:2]]
    best = ranked[0]
    second = ranked[1] if len(ranked) > 1 else None
    if second is not None and second[1] > 0 and best[1] / second[1] < AMBIG_RATIO:
        return None, cand  # 两人都占了不少 -> 不确定
    return best[0], cand


def _split_once(g: list[dict], max_sec: float):
    """在超长句内部切一刀：优先逗号处，其次按时间中点强切；切不动返回 None。"""
    n = len(g)
    if n < 6:
        return None
    a0, b0 = g[0]["s"], g[-1]["e"]
    span = b0 - a0
    if span <= max_sec:
        return None
    mid = a0 + span / 2.0

    def parts(i):
        return g[i]["s"] - a0, b0 - g[i]["s"]

    cands = [i for i in range(2, n - 2) if g[i - 1]["w"][-1] in ",，、;；"]
    pick = None
    if cands:
        # 两边都不短于 MIN_PART_SEC 的候选优先，再取最接近时长中点
        good = [i for i in cands if min(parts(i)) >= 3.5]
        pool = good or cands
        pick = min(pool, key=lambda i: abs(g[i]["s"] - mid))
        if min(parts(pick)) < 1.5:
            pick = None
    if pick is None:
        # 没有可用逗号：按时间中点强切（插值时间本身按字数分配，切点误差很小）
        near = min(range(2, n - 2), key=lambda i: abs(g[i]["s"] - mid))
        if min(parts(near)) < 2.5:
            return None
        pick = near
    return [g[:pick], g[pick:]]


def _split_long(words: list[dict], start: float) -> list[list[dict]]:
    """反复补切，直到每句都不超过 MAX_SENT_SEC（长语音识别常整段只给逗号）。"""
    parts: list[list[dict]] = [words] if words else []
    out: list[list[dict]] = []
    guard = 0
    while parts and guard < 64:
        guard += 1
        g = parts.pop(0)
        split = _split_once(g, MAX_SENT_SEC)
        if split:
            parts[0:0] = split
        else:
            out.append(g)
    return out


def chunk_sentences(c: dict, turns: list[dict], labels: dict[int, str]) -> list[dict]:
    words = chunk_words(c)
    if not words:
        return []
    cuts = _cut_points(words, turns)
    groups: list[list[dict]] = []
    prev = 0
    for cut in cuts:
        if cut > prev:
            groups.append(words[prev:cut])
            prev = cut
    if prev < len(words):
        groups.append(words[prev:])

    # 长句补切
    expanded: list[list[dict]] = []
    for g in groups:
        expanded.extend(_split_long(g, g[0]["s"]))

    # 太短的句子并进相邻句（优先并前面）
    merged: list[list[dict]] = []
    for g in expanded:
        if merged:
            dur = g[-1]["e"] - g[0]["s"]
            chars = len(_join(g).replace(" ", ""))
            if dur < MIN_SENT_SEC and chars < MIN_SENT_CHARS:
                merged[-1].extend(g)
                continue
        merged.append(g)

    idx = int(c.get("idx") or 0)
    cf = []
    if turns:
        from .diarseg import conflicts as _cf
        cf = [x["t"] for x in _cf(turns)]
    out: list[dict] = []
    prev_spk = c.get("speaker") or None
    for g in merged:
        a, b = g[0]["s"], g[-1]["e"]
        spk_id, cand = _vote(turns, a, b) if turns else (None, [])
        cand = [{"speaker": labels.get(x["speaker"]) or f"S{x['speaker']}", "share": x["share"]}
                for x in cand]
        ambiguous = False
        if spk_id is not None:
            spk = labels.get(spk_id) or f"S{spk_id}"
        elif cand:
            spk = "?"
            ambiguous = True
        else:
            spk = prev_spk or ""
        prev_spk = spk if spk != "?" else prev_spk
        over = any(a + 0.05 < x < b - 0.05 for x in cf)
        out.append({"start": round(a, 3), "end": round(b, 3), "speaker": spk,
                    "ambiguous": ambiguous, "overlap": over, "candidates": cand,
                    "text": _join(g), "chunk": idx})
    return [s for s in out if s["text"]]


def build(chunks: list[dict], diar: list[dict], labels: dict[int, str] | None = None) -> list[dict]:
    """整任务句子表（按时间顺序，句序号连续）。"""
    if labels is None:
        from . import merge
        labels = merge.label_map(chunks, diar or [])
    turns = diar or []
    out: list[dict] = []
    for c in chunks:
        if (c.get("state") and c["state"] != "done") or not (c.get("text") or "").strip():
            continue
        try:
            out.extend(chunk_sentences(c, turns, labels))
        except Exception:
            # 句子层失败不能让整个任务挂掉：退化成一条整段句子
            txt = (c.get("text") or "").strip()
            if txt:
                out.append({"start": float(c["offset"]), "end": float(c["offset"]) + float(c.get("duration") or 0),
                            "speaker": c.get("speaker") or "", "ambiguous": False, "candidates": [],
                            "text": txt, "chunk": int(c.get("idx") or 0)})
    # 时长兜底：稀疏文本（配乐/噪声段只识别出几个字）会被插值铺满整个 chunk，
    # 出现「大地有人心。」占 17s、字幕挂十几秒不换行的情况。按字数给一个宽松上界，
    # 只有明显超界（>1.3 倍且 >8s）才收尾，正常语速的句子不受影响。
    for s in out:
        n_chars = len((s.get("text") or "").strip())
        hard = max(3.0, n_chars * 0.6 + 1.0)
        if (s["end"] - s["start"]) > hard and (s["end"] - s["start"]) > 6.0:
            s["end"] = round(s["start"] + hard, 3)
    for i, s in enumerate(out):
        s["i"] = i
    return out
