"""后处理 LLM：交给 providers.chat 的 供应商×模型 两级链（云端优先，本地 provider 兜底）。

只处理整篇合并后的文本（润色 / 摘要 / 翻译），不碰单 Chunk。
"""
from __future__ import annotations

import json
import logging
import re

from . import providers

log = logging.getLogger("llm")

SYS = ("你是严谨的文字编辑。只做用户要求的改写，不添加原稿没有的信息，"
       "不解释、不寒暄，直接输出结果。")

# 单次处理上限（字符），长文分段送，保证显存与上下文都不炸
PIECE = 2400


def _messages(prompt: str) -> list[dict]:
    return [{"role": "system", "content": SYS}, {"role": "user", "content": prompt}]


def _chat(prompt: str, task_id: str | None = None) -> str:
    try:
        return providers.chat(_messages(prompt), task_id=task_id)
    except Exception as exc:
        log.warning("LLM 调用失败: %s", exc)
        raise


def _pieces(text: str, size: int = PIECE) -> list[str]:
    """按段落切，尽量不把一句话切开。"""
    paras = [p for p in text.splitlines() if p.strip()]
    out, buf = [], ""
    for p in paras:
        if len(buf) + len(p) + 1 > size and buf:
            out.append(buf)
            buf = p
        else:
            buf = (buf + "\n" + p) if buf else p
    if buf:
        out.append(buf)
    return out


def polish(text: str, task_id: str | None = None, progress=None) -> str:
    """标点/分段重排：逐段送模型，失败的分段保留原文。"""
    result = []
    ps = _pieces(text)
    for i, piece in enumerate(ps):
        prompt = ("修正下面这段语音转写文本的标点、断句和明显的同音错字，保持原意和说话人口吻，"
                  "不要增删内容，不要输出解释：\n\n" + piece)
        try:
            result.append(_chat(prompt, task_id))
        except Exception as exc:
            log.warning("polish 第 %d 段失败: %s", i, exc)
            result.append(piece)
        if progress:
            progress((i + 1) / max(1, len(ps)))
    return "\n\n".join(x for x in result if x.strip())


# 句级润色：窗口内按句改写，前后各带 POLISH_CTX 句只作理解上下文
POLISH_WIN = 1200
POLISH_CTX = 2
POLISH_MAX_SENT = 16
# 单句字幕参考的截断长度：参考只用来纠错字/专名，不能挤爆窗口 prompt
REF_MAX = 300


def _strip_fence(s: str) -> str:
    s = s.strip()
    if not s.startswith("```"):
        return s
    lines = s.splitlines()[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _clean_item(x: str) -> str:
    """去掉模型顺手带上的编号、「1. 」「- 」前缀和包裹引号。"""
    x = re.sub(r"^\s*(?:\d+[.、)]|[-*])\s*", "", str(x).strip())
    if len(x) >= 2 and x[0] == x[-1] and x[0] in "\"'“”「」":
        x = x[1:-1].strip()
    return x


def _parse_list(out: str, n: int) -> list[str] | None:
    """把模型输出解析成 n 条文本；失败返回 None。"""
    s = _strip_fence(out)
    a, b = s.find("["), s.rfind("]")
    if a >= 0 and b > a:
        try:
            arr = json.loads(s[a:b + 1])
            if isinstance(arr, list) and len(arr) == n:
                got = [_clean_item(x) for x in arr]
                if all(got):
                    return got
        except Exception:
            pass
    lines = [_clean_item(x) for x in s.splitlines()]
    # 带字幕参考的 prompt 里，模型偶尔把「[字幕参考] ...」也当成一句抄回来；它不是输出内容
    lines = [x for x in lines if x and not x.startswith("[字幕参考]")]
    if len(lines) == n:
        return lines
    return None


def _clip_ref(ref: str) -> str:
    """字幕参考压成一行并截断；空串表示该句没有参考。"""
    s = re.sub(r"\s+", " ", str(ref or "")).strip()
    if len(s) > REF_MAX:
        s = s[:REF_MAX].rstrip() + "…"
    return s


def polish_sentences(texts: list[str], task_id: str | None = None,
                     progress=None, refs: list[str] | None = None) -> tuple[list[str], int]:
    """句级润色：返回 (新句子文本列表, 失败窗口数)。

    句数与顺序严格不变 —— 时间与说话人只由句子层决定，润色只改文字。
    refs 可选：与 texts 等长的平台字幕参考（时间轴可能偏移），只用于纠错字/专名；
    为空串或 None 的句子按原文盲润色，行为与无 refs 时完全一致。
    """
    if refs is not None and len(refs) != len(texts):
        log.debug("polish_sentences refs 长度 %d 与 texts %d 不一致，忽略 refs",
                  len(refs), len(texts))
        refs = None
    out = list(texts)
    windows: list[tuple[int, int]] = []
    i = 0
    n = len(texts)
    while i < n:
        j = i
        size = 0
        while j < n and j - i < POLISH_MAX_SENT:
            add = len(texts[j]) + 4
            if j > i and size + add > POLISH_WIN:
                break
            size += add
            j += 1
        windows.append((i, j))
        i = j
    bad = 0
    for k, (a, b) in enumerate(windows):
        win_refs = [_clip_ref(x) for x in refs[a:b]] if refs is not None else []
        lines = []
        for x in range(a, b):
            lines.append(f"{x - a + 1}. {texts[x]}")
            if win_refs and win_refs[x - a]:
                # 缩进行明确不是待改写内容，避免模型把它当成第 N+1 句
                lines.append("   [字幕参考] " + win_refs[x - a])
        body = "\n".join(lines)
        pre = [texts[x] for x in range(max(0, a - POLISH_CTX), a)]
        post = [texts[x] for x in range(b, min(n, b + POLISH_CTX))]

        def plain_prompt() -> str:
            """不带字幕参考的兜底提示：模型两次都合并不该合并的句子时退回盲猜润色。"""
            p = ("下面是同一段语音转写的若干句（带编号）。请只修正标点、断句和明显的同音错字，"
                 "保持原意与说话人口吻。句数必须与输入完全一致，不许合并或拆分，不许增删内容。"
                 f"严格输出 JSON 字符串数组，长度 {b - a}，不要任何解释。\n\n")
            if pre:
                p += "上文（仅供理解，不要改写）：\n" + "\n".join(pre) + "\n\n"
            p += f"待修正（共 {b - a} 句）：\n" + "\n".join(
                f"{x - a + 1}. {texts[x]}" for x in range(a, b))
            if post:
                p += "\n\n下文（仅供理解，不要改写）：\n" + "\n".join(post)
            return p

        if any(win_refs):
            prompt = ("下面是同一段语音转写的若干句（带编号）。请只修正每句的标点、断句和明显的同音错字，"
                      "保持原意与说话人口吻。句数必须与输入完全一致，不许合并或拆分，不许增删内容。\n"
                      "每句后面缩进的「[字幕参考]」是平台自动字幕（时间轴可能偏移），只作纠错参考："
                      "用于纠正听错/同音错字与专有名词；它不是待改写内容，不要照抄，也不要因为参考字幕"
                      "改变该句的断句、句数或增删内容，更不要为参考行单独输出句子。地名、机构名、人名等专有名词，若参考字幕给出明显更准确或更规范的拼写，必须采用参考的写法（例如 Santahamina、Bundeswehr），不要沿用 ASR 的听错版本。\n"
                      f"严格输出 JSON 字符串数组，长度 {b - a}，每个元素只含该句修正后的文字（不带编号、"
                      "不含字幕参考行），不要任何解释。\n"
                      f"**无论参考字幕把几句话连成一行，都必须逐句一一对应输出，正好 {b - a} 个元素："
                      "不能合并、不能拆分、不能增删。**\n\n")
        else:
            prompt = ("下面是同一段语音转写的若干句（带编号）。请只修正标点、断句和明显的同音错字，"
                      "保持原意与说话人口吻。句数必须与输入完全一致，不许合并或拆分，不许增删内容。"
                      f"严格输出 JSON 字符串数组，长度 {b - a}，不要任何解释。\n\n")
        if pre:
            prompt += "上文（仅供理解，不要改写）：\n" + "\n".join(pre) + "\n\n"
        prompt += f"待修正（共 {b - a} 句）：\n" + body
        if post:
            prompt += "\n\n下文（仅供理解，不要改写）：\n" + "\n".join(post)
        try:
            got = _parse_list(_chat(prompt, task_id), b - a)
            if got is None and any(win_refs):
                # 带字幕参考时模型偶尔把相邻两句合并；再要一次，明确条数
                stricter = (prompt + f"\n\n上一次输出条数不等于 {b - a}（多为把相邻两句合并了）。"
                            f"请逐句一一对应重新输出，正好 {b - a} 个元素。")
                got = _parse_list(_chat(stricter, task_id), b - a)
            if got is None and any(win_refs):
                # 仍不合格：退回不带参考的盲猜润色，宁可不用字幕也不留原文
                got = _parse_list(_chat(plain_prompt(), task_id), b - a)
        except Exception as exc:
            log.warning("polish_sentences 窗口 %d 失败: %s", k, exc)
            got = None
        if got:
            out[a:b] = got
        else:
            bad += 1
            log.warning("polish_sentences 窗口 %d 输出不可用，保留原文", k)
        if progress:
            progress((k + 1) / max(1, len(windows)))
    return out, bad


def summarize(text: str, task_id: str | None = None) -> str:
    head = text[:6000]
    tail = text[-2000:] if len(text) > 8000 else ""
    prompt = ("用中文写一段 200-400 字的内容摘要：主题、核心论点、关键人物/机构、结论。"
              "只输出摘要正文。\n\n" + head + ("\n...(中略)...\n" + tail if tail else ""))
    try:
        return _chat(prompt, task_id)
    except Exception as exc:
        log.warning("summary 失败: %s", exc)
        return ""


def translate(text: str, target: str, task_id: str | None = None, progress=None) -> str:
    name = {"zh": "中文", "en": "英文", "ja": "日文", "ko": "韩文",
            "fr": "法文", "de": "德文", "ru": "俄文", "es": "西班牙文"}.get(target, target)
    pieces = _pieces(text)
    out = []
    for i, piece in enumerate(pieces):
        prompt = (f"把下面这段内容翻译成{name}，保留说话人标记和时间戳方括号，段落结构与原文一致，"
                  f"只输出译文：\n\n" + piece)
        try:
            out.append(_chat(prompt, task_id))
        except Exception as exc:
            log.warning("translate 第 %d 段失败: %s", i, exc)
            out.append(piece)
        if progress:
            progress((i + 1) / max(1, len(pieces)))
    return "\n\n".join(out)


def available() -> bool:
    return providers.ollama_ok() or bool(providers.list_providers("llm"))
