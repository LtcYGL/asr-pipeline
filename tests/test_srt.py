"""字幕导出契约：单条时长、两行上限、单行字数、文本不丢字。

这几条是被真实任务（4h56m 中文 + 12m 英文街采）反复踩出来的：时长超过 7s 会让字幕在
播放器里被截断，超过两行会溢出画面，_wrap_lines 的 lo>hi 曾经整段漏行。
"""
import re

from app.pipeline import merge

ROWS = [{
    "idx": 0, "offset": 0.0, "duration": 26.0, "state": "done",
    "speaker": "说话人1", "words": None, "auto_sub": None,
    "text": ("这是一个用于测试的句子，它足够长所以必须被切成多条字幕才能满足单条时长上限。"
             "第二句话在这里出现，并且也足够长以便触发切分逻辑，用来验证换行预算是否生效。"),
}]

TS = re.compile(r"^(\d{2}):(\d{2}):(\d{2}),(\d{3}) --> (\d{2}):(\d{2}):(\d{2}),(\d{3})$")


def _sec(groups) -> float:
    h, m, s, ms = (int(x) for x in groups)
    return h * 3600 + m * 60 + s + ms / 1000.0


def _cues(srt: str):
    out = []
    for block in srt.strip().split("\n\n"):
        lines = [ln for ln in block.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        m = TS.match(lines[1].strip())
        assert m, "时间轴格式不对: " + repr(lines[1])
        g = m.groups()
        out.append((_sec(g[:4]), _sec(g[4:]), lines[2:]))
    return out


def test_srt_duration_and_wrapping():
    sents = merge.build_sentences(ROWS, [])
    srt = merge.build_srt(ROWS, [], sents)
    cues = _cues(srt)
    assert len(cues) >= 2, "长句应被切成多条字幕"
    for a, b, body in cues:
        assert 0 < b - a <= merge.CUE_MAX_SEC * 1.02, "cue 时长越界 " + str((a, b))
        assert len(body) <= 2, "字幕超过两行: " + repr(body)
        for line in body:
            assert len(line) <= merge.LINE_MAX, "单行超长: " + repr(line)


def test_wrap_lines_never_overflows():
    text = "字" * 130
    wrapped = merge._wrap_lines(text, merge.LINE_MAX)
    for line in wrapped.splitlines():
        assert len(line) <= merge.LINE_MAX


def test_split_text_keeps_all_chars():
    text = "大地有人心，隆冬将至。"
    parts = merge._split_text(text, 3)
    assert "".join(parts) == text
    assert len(parts) >= 3
