"""合并：句子层 -> 全文 Markdown / JSON / SRT。

chunk 级 ASR 结果先经 sentences 层切成句子（句级时间 + 说话人），导出与校对台都用句子。
说话人编号在这里统一：按出现顺序映射成「说话人1..N」，chunk 与句子共用同一套编号。
"""
from __future__ import annotations

import json
import math
import time

from . import sentences as sentmod


def fmt_ts(sec: float) -> str:
    sec = max(0, int(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def srt_ts(sec: float) -> str:
    ms = max(0, int(round(sec * 1000)))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def label_map(chunks: list[dict], diar: list[dict]) -> dict[int, str]:
    """diar 的说话人 id -> 「说话人N」。先按 chunk 里首次出现排，再补只出现在句子里的。"""
    labels: dict[int, str] = {}
    if not diar:
        return labels
    # 按总语音时长编号：说得最多的是说话人1。
    # 曾按「谁先开口」排，结果片头一句 3 秒插话的人占掉 说话人2，主讲对方成了 说话人3，读起来很怪。
    total: dict[int, float] = {}
    for d in diar:
        spk = d.get("speaker")
        if spk is None:
            continue
        total[spk] = total.get(spk, 0.0) + max(0.0, (d.get("end") or 0.0) - (d.get("start") or 0.0))
    for spk, _ in sorted(total.items(), key=lambda kv: -kv[1]):
        labels[spk] = f"说话人{len(labels) + 1}"
    return labels


def assign_speakers(chunks: list[dict], diar: list[dict]) -> dict[int, str]:
    """按时间重叠最多的说话人给每个 Chunk 打标签；返回 {chunk_idx: 说话人N}。"""
    if not diar:
        return {}
    labels = label_map(chunks, diar)
    out: dict[int, str] = {}
    for c in chunks:
        s, e = c["offset"], c["offset"] + (c.get("duration") or 0)
        score: dict[int, float] = {}
        for d in diar:
            ov = min(e, d["end"]) - max(s, d["start"])
            if ov > 0:
                score[d["speaker"]] = score.get(d["speaker"], 0.0) + ov
        if not score:
            continue
        out[c["idx"]] = labels[max(score, key=score.get)]
    return out


def build_sentences(chunks: list[dict], diar: list[dict] | None = None) -> list[dict]:
    diar = diar or []
    return sentmod.build(chunks, diar, label_map(chunks, diar))


def build_markdown(task: dict, chunks: list[dict], summary: str = "",
                   diar: list[dict] | None = None, sents: list[dict] | None = None) -> str:
    lines = [f"# {task.get('title') or task['url']}", ""]
    meta = [f"来源: {task['url']}"]
    if task.get("uploader"):
        meta.append(f"UP主: {task['uploader']}")
    if task.get("duration"):
        meta.append(f"时长: {fmt_ts(task['duration'])}")
    if task.get("lang"):
        meta.append(f"语言: {task['lang']}")
    meta.append(f"Chunk: {len(chunks)}")
    if sents is not None:
        meta.append(f"句子: {len(sents)}")
    meta.append(f"生成: {time.strftime('%Y-%m-%d %H:%M')}")
    lines.append("> " + " | ".join(meta))
    lines.append("")
    if summary:
        lines += ["## 摘要", "", summary.strip(), ""]
    lines += ["## 正文", ""]
    sents = sents if sents is not None else build_sentences(chunks, diar)
    cur = None
    for s in sents:
        spk = s.get("speaker") or ""
        if spk != cur:
            if cur is not None:
                lines.append("")
            name = spk if spk and spk != "?" else "说话人不确定"
            head = f"**[{fmt_ts(s['start'])}] {name}**" if (spk or True) else f"**[{fmt_ts(s['start'])}]**"
            lines.append(head)
            cur = spk
        flag = "（说话人不确定）" if s.get("ambiguous") else ""
        lines.append((s.get("text") or "").strip() + flag)
    return "\n".join(lines).strip() + "\n"


LINE_MAX = 42          # 字幕单行上限（字）
CUE_MAX = LINE_MAX * 2  # 一条字幕最多两行
CUE_MAX_SEC = 7.0      # 一条字幕的舒适时长上限
CUE_MAX_CPS = 20.0     # 阅读速度上限（字/秒）
_CUE_PAUSE = ",，、；;:： "
_CUE_END = "。！？!?…"


def _split_text(text: str, n: int) -> list[str]:
    """把一段文本分成 n 块，切点尽量落在标点/空格上，长度尽量均匀。"""
    text = text.strip()
    if n <= 1 or len(text) <= 1:
        return [text] if text else []
    # 每块至少 3 个字；稀疏文本也要能按 7s 上限切成两条（此前 //6 让 6 字句无法切，出现 10s 长 cue）
    n = min(n, max(1, len(text) // 3))
    out: list[str] = []
    rest = text
    for k in range(n - 1, 0, -1):
        ideal = len(rest) * 1.0 / (k + 1)
        lo, hi = max(2, int(ideal * 0.55)), min(len(rest) - 2, int(ideal * 1.45))
        best, best_score = -1, None
        for i in range(lo, hi + 1):
            ch = rest[i - 1]
            if ch in _CUE_END:
                score = abs(i - ideal) - 6
            elif ch in _CUE_PAUSE:
                score = abs(i - ideal) - 3
            elif ch == " ":
                score = abs(i - ideal)
            else:
                continue
            if best_score is None or score < best_score:
                best, best_score = i, score
        if best < 0:
            best = int(round(ideal))
        out.append(rest[:best].strip())
        rest = rest[best:].lstrip(" ,，、")
        if not rest:
            break
    if rest.strip():
        out.append(rest.strip())
    return [x for x in out if x]


_BREAK = _CUE_PAUSE + _CUE_END + " "
_BREAK_LOOKBACK = 12   # 在行宽前 12 字内找标点/空格，找不到就硬切


def _wrap_lines(text: str, line_max: int = LINE_MAX) -> str:
    """折行，保证每行都不超过 line_max；英文优先空格、中文优先标点。

    旧实现是「一次切成两行」，当文本长度 > 2*line_max 时 lo>hi、循环根本不跑，
    最后 best 落到 hi，余下部分整段变成超长行（实测出现过 88 字一行）。
    这里改成贪心折行：每行都在 line_max 以内，找不到标点就硬切。
    """
    text = text.strip()
    if len(text) <= line_max:
        return text
    out: list[str] = []
    rest = text
    while len(rest) > line_max:
        cut = -1
        for i in range(line_max, max(0, line_max - _BREAK_LOOKBACK) - 1, -1):
            if rest[i - 1] in _BREAK:
                cut = i
                break
        if cut <= 0:
            cut = line_max
        chunk = rest[:cut].strip()
        if chunk:
            out.append(chunk)
        rest = rest[cut:].lstrip(" " + _CUE_PAUSE)
    if rest:
        out.append(rest.strip())
    return "\n".join(out)


def _sub_cues(s: dict, budget: int = CUE_MAX) -> list[tuple[float, float, str]]:
    """句子 -> 符合字幕规范的 cue：每条 <=2 行 x 42 字、<=7 秒、<=20 字/秒。

    budget：本句可用的字符数（带「说话人N: 」前缀时要扣掉前缀，否则折行后会溢出成 3 行）。
    """
    text = (s.get("text") or "").strip()
    if not text:
        return []
    dur = max(0.05, float(s["end"]) - float(s["start"]))
    n = max(1,
            math.ceil(len(text) / max(12, budget)),
            math.ceil(len(text) / (dur * CUE_MAX_CPS)),
            math.ceil(dur / CUE_MAX_SEC))
    parts = _split_text(text, n)
    if not parts:
        return []
    total = sum(len(x) for x in parts) or 1
    t = float(s["start"])
    out = []
    for part in parts:
        d = dur * len(part) / total
        out.append((round(t, 3), round(min(t + d, float(s["end"])), 3), part))
        t += d
    # 时长兜底：按字数比例分时长，若某块超出 7s（字数不均时会发生），再按时间把它切开
    for _ in range(3):
        fixed = []
        changed = False
        for a, b, part in out:
            d = b - a
            if d <= CUE_MAX_SEC * 1.02 or len(part) < 2:
                fixed.append((a, b, part))
                continue
            k = max(2, math.ceil(d / CUE_MAX_SEC))
            subs = _split_text(part, k) or [part]
            tot = sum(len(x) for x in subs) or 1
            tt = a
            for sub in subs:
                dd = d * len(sub) / tot
                fixed.append((round(tt, 3), round(min(tt + dd, b), 3), sub))
                tt += dd
            changed = True
        out = fixed
        if not changed:
            break
    return out


def build_srt(chunks: list[dict], diar: list[dict] | None = None,
              sents: list[dict] | None = None) -> str:
    sents = sents if sents is not None else build_sentences(chunks, diar)
    out: list[str] = []
    n = 0
    prev_spk = None
    for s in sents:
        spk = s.get("speaker") or ""
        prefix = f"{spk}: " if spk and spk != prev_spk else ""
        prev_spk = spk
        limit = max(12, LINE_MAX - len(prefix))
        # 预算必须 <= 两行可见宽度（2*limit），否则 _wrap_lines 折不下会漏出第三行
        budget = max(24, min(CUE_MAX - len(prefix), 2 * limit))
        for a, b, text in _sub_cues(s, budget):
            n += 1
            body = prefix + _wrap_lines(text, limit)
            out.append(f"{n}\n{srt_ts(a)} --> {srt_ts(b)}\n{body}\n")
    return "\n".join(out)


def build_json(task: dict, chunks: list[dict], summary: str = "",
               diar: list[dict] | None = None, sents: list[dict] | None = None) -> str:
    sents = sents if sents is not None else build_sentences(chunks, diar)
    doc = {
        "version": 2,
        "task": {
            "id": task["id"], "url": task["url"], "platform": task.get("platform"),
            "title": task.get("title"), "uploader": task.get("uploader"),
            "duration": task.get("duration"), "lang": task.get("lang"),
            "created_at": task.get("created_at"), "finished_at": task.get("finished_at"),
            "summary": summary, "n_sentences": len(sents),
        },
        "sentences": [
            {"i": s["i"], "start": s["start"], "end": s["end"], "speaker": s.get("speaker"),
             "ambiguous": bool(s.get("ambiguous")), "candidates": s.get("candidates") or s.get("cand") or [],
             "text": s.get("text"), "chunk": s.get("chunk")}
            for s in sents
        ],
        "chunks": [
            {"idx": c["idx"], "start": c["offset"], "end": c["offset"] + c["duration"],
             "duration": c["duration"], "speaker": c.get("speaker"),
             "lang": c.get("lang"), "text": c.get("text"),
             "auto_sub": c.get("auto_sub"), "engine": c.get("engine"),
             "model": c.get("model"), "state": c.get("state"),
             "words": _words_of(c)}
            for c in chunks
        ],
    }
    return json.dumps(doc, ensure_ascii=False, indent=1)


def _words_of(c: dict):
    raw = c.get("words")
    if not raw:
        return None
    if isinstance(raw, list):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return None
