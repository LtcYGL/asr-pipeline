"""句子层：断句位置、最长句约束、插值单词时长。"""
from app.pipeline import sentences


def _chunk(words, text=None):
    return {"idx": 0, "offset": 0.0, "duration": words[-1]["e"], "state": "done",
            "speaker": "说话人1", "words": words,
            "text": text if text is not None else "".join(w["w"] for w in words)}


def test_build_splits_on_punctuation():
    # 每句都要有足够时长与字数：太短的句子会被 MIN_SENT_SEC/MIN_SENT_CHARS 并进相邻句
    words = [
        {"w": "第一", "s": 0.0, "e": 0.5}, {"w": "个", "s": 0.5, "e": 1.0},
        {"w": "完整", "s": 1.0, "e": 1.6}, {"w": "句子", "s": 1.6, "e": 2.2},
        {"w": "。", "s": 2.2, "e": 2.3},
        {"w": "第二", "s": 2.5, "e": 3.0}, {"w": "个", "s": 3.0, "e": 3.5},
        {"w": "句子", "s": 3.5, "e": 4.1}, {"w": "也", "s": 4.1, "e": 4.6},
        {"w": "完整", "s": 4.6, "e": 5.2}, {"w": "。", "s": 5.2, "e": 5.3},
    ]
    out = sentences.build([_chunk(words)], [])
    assert len(out) == 2
    assert out[0]["text"].startswith("第一")
    assert out[1]["text"].startswith("第二")
    assert all(s["end"] > s["start"] for s in out)


def test_sentences_respect_max_sec():
    words = []
    t = 0.0
    for i in range(60):
        words.append({"w": "词" if i % 12 else "词，", "s": round(t, 3),
                      "e": round(t + 0.5, 3)})
        t += 0.5
    out = sentences.build([_chunk(words)], [])
    assert out
    for s in out:
        assert s["end"] - s["start"] <= sentences.MAX_SENT_SEC + 5.0


def test_interp_words_cap_word_duration():
    words = sentences.interp_words("大地有人心。", 0.0, 17.0)
    assert words
    for w in words:
        assert w["e"] - w["s"] <= sentences.WORD_MAX_SEC + 1e-6
