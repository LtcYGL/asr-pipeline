"""推理引擎封装：Silero VAD / SenseVoice / Faster-Whisper / pyannote(ONNX) 说话人分离。

全部模型都在进程启动时加载一次，之后只做推理；不引入 torch。
"""
from __future__ import annotations

import logging
import os
from typing import Any

import numpy as np

log = logging.getLogger(__name__)

SR = 16000
_CPU_THREADS = max(1, int(os.getenv("ASR_CPU_THREADS", "2")))  # 与 config.CPU_THREADS 同源


# ---------------------------------------------------------------- Silero VAD
class SileroVAD:
    """sherpa-onnx 内置 Silero VAD（silero_vad.onnx v5）。

    早期版本用 onnxruntime 手写 512 帧推理，语义不对：对真人语音概率只有 0.03~0.04，
    vad_segments 恒返回空 → 切片退回 60s 硬切。改用 sherpa 官方实现后同一音频能切出
    0.06-21.3 / 21.4-43.0 / 43.1-60.0 三段。这里只保留轻量句柄，推理在 vad_segments()
    里按本次参数构造检测器（只读 2MB 模型，开销可忽略），从而支持运行中改门限。
    """

    def __init__(self, model_path: str, threads: int = 1):
        self.model_path = str(model_path)
        self.threads = max(1, int(threads))

    def segments(self, samples: np.ndarray, threshold: float = 0.5,
                 min_silence: float = 0.35, min_speech: float = 0.25) -> list[tuple[float, float]]:
        return vad_segments(samples, self, threshold=threshold,
                            min_silence=min_silence, min_speech=min_speech)


def _drain_vad(det, out: list[list[float]]) -> None:
    while not det.empty():
        seg = det.front
        s = max(0.0, float(seg.start) / SR)
        e = s + len(seg.samples) / SR
        if e > s:
            out.append([s, e])
        det.pop()


def vad_segments(samples: np.ndarray, vad, threshold: float = 0.5,
                 min_silence: float = 0.35, min_speech: float = 0.25) -> list[tuple[float, float]]:
    """返回语音区间（秒）。门限 / 最短静音 / 最短语音交给 sherpa 检测器，这里只合并区间。"""
    import sherpa_onnx

    model = vad.model_path if isinstance(vad, SileroVAD) else str(vad)
    threads = getattr(vad, "threads", 1)
    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad.model = model
    cfg.silero_vad.threshold = float(threshold)
    cfg.silero_vad.min_silence_duration = float(min_silence)
    cfg.silero_vad.min_speech_duration = float(min_speech)
    cfg.silero_vad.window_size = 512
    cfg.sample_rate = SR
    cfg.num_threads = max(1, int(threads))
    # 环形缓冲只需装住"尚未取走的语音"；每帧后都 drain，60s 足够，避免按整段音频分配上百 MB
    det = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=60)
    raw: list[list[float]] = []
    x = np.asarray(samples, dtype=np.float32)
    step = 512
    for i in range(0, len(x), step):
        det.accept_waveform(x[i:i + step])
        _drain_vad(det, raw)
    det.flush()
    _drain_vad(det, raw)
    # 合并间隔极短的相邻段（同一句话被门限抖开）
    merged: list[list[float]] = []
    for s, e in raw:
        if merged and s - merged[-1][1] < 0.30:
            merged[-1][1] = e
        else:
            merged.append([s, e])
    total = len(x) / SR
    return [(max(0.0, s), min(total, e)) for s, e in merged]


def pack_chunks(segs: list[tuple[float, float]], total: float,
                cmin: float = 15.0, cmax: float = 60.0,
                target: float = 40.0) -> list[tuple[float, float]]:
    """把语音区间打包成 cmin~cmax 秒的 Chunk，块边界一律落在检测到的静音上。

    规则：从一段语音开始累加，达到 target 且遇到段间静音就断（段间静音由 VAD 保证），
    更长则继续累加，直到下一段会超过 cmax 才在上一段末尾断开 —— 绝不按固定时长硬切。
    连续语音没有任何停顿超过 cmax 时才硬切；不足 cmin 的块并入相邻块。
    """
    if not segs:
        # 整段没有语音（纯音乐/静音），只能按时长切，并交给下游失败处理
        out, t = [], 0.0
        while t < total:
            e = min(total, t + cmax)
            if e - t > 0.05:
                out.append((t, e))
            t = e
        return out or [(0.0, total)]

    out: list[tuple[float, float]] = []
    i, n = 0, len(segs)
    while i < n:
        s0, e0 = segs[i]
        i += 1
        while i < n:
            ns, ne = segs[i]
            if ne - s0 > cmax:
                break
            if ne - s0 >= target:
                break
            e0 = ne
            i += 1
        out.append((s0, e0))

    # 超长（连续语音无停顿）才硬切；短块并入前一块（跨度不超过 cmax）
    final: list[tuple[float, float]] = []
    for s, e in out:
        while e - s > cmax:
            final.append((s, s + cmax))
            s += cmax
        if e - s > 0.05:
            final.append((s, e))
    merged: list[tuple[float, float]] = []
    for s, e in final:
        if merged and (e - s) < cmin and (e - merged[-1][0]) <= cmax:
            merged[-1] = (merged[-1][0], e)
        else:
            merged.append((s, e))
    return merged


# ------------------------------------------------------------ SenseVoice
class SenseVoice:
    def __init__(self, model_dir: str, threads: int = 2, use_itn: bool = True):
        import sherpa_onnx
        model = os.path.join(model_dir, "model.int8.onnx")
        if not os.path.exists(model):
            model = os.path.join(model_dir, "model.onnx")
        tokens = os.path.join(model_dir, "tokens.txt")
        if not (os.path.exists(model) and os.path.exists(tokens)):
            raise FileNotFoundError(f"SenseVoice 模型缺失: {model_dir}")
        self.rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=model, tokens=tokens, num_threads=max(1, threads),
            use_itn=use_itn, language="auto", debug=False)
        self.name = "sensevoice-small-int8"

    def transcribe(self, samples: np.ndarray) -> dict:
        st = self.rec.create_stream()
        st.accept_waveform(SR, samples)
        self.rec.decode_stream(st)
        r = st.result
        lang = getattr(r, "lang", "") or ""
        text = (r.text or "").strip()
        return {"text": text, "lang": normalize_lang(lang), "emotion": getattr(r, "emotion", "")}


# ------------------------------------------------------------ Faster-Whisper
class Whisper:
    def __init__(self, model_dir: str, device: str = "cuda"):
        from faster_whisper import WhisperModel
        if device == "cuda":
            try:
                self.model = WhisperModel(model_dir, device="cuda", compute_type="int8_float16",
                                          local_files_only=True)
                self.device = "cuda"
            except Exception as exc:  # 显存/驱动问题自动落 CPU
                log.warning("whisper cuda 不可用(%s)，回落 CPU int8", exc)
                self.model = WhisperModel(model_dir, device="cpu", compute_type="int8",
                                          cpu_threads=_CPU_THREADS, local_files_only=True)
                self.device = "cpu"
        else:
            self.model = WhisperModel(model_dir, device="cpu", compute_type="int8",
                                      cpu_threads=_CPU_THREADS, local_files_only=True)
            self.device = "cpu"
        from pathlib import Path as _P
        self.name = f"{_P(model_dir).name}-{self.device}"

    def transcribe(self, samples: np.ndarray, language: str | None = None,
                   prompt: str | None = None, word_ts: bool = False) -> dict:
        """word_ts=True 时给出词级时间戳（faster-whisper 内部 DTW 对齐），单位秒、相对本段音频。

        句子层需要它来做句级时间轴；关闭时沿用旧的整段文本模式（更快，用于语种探测）。
        """
        segments, info = self.model.transcribe(
            samples, language=language, beam_size=5, vad_filter=False,
            condition_on_previous_text=False, initial_prompt=prompt,
            without_timestamps=not word_ts, word_timestamps=bool(word_ts))
        # faster-whisper 的 segment.text 不一定带前导空格（跨语种/被裁过），
        # 直接 join 会出现 "saveWall Street" 这种粘字；只在两侧都是拉丁字母数字时补空格。
        # 注意：segments 是生成器，只能迭代一次——文本与词级时间戳必须在同一个循环里收，
        # 否则第二次循环拿到空序列，chunks.words 永远是 NULL（句子层只能退回字符插值）。
        text = ""
        words: list[dict] | None = [] if word_ts else None
        for s in segments:
            t = (s.text or "").strip()
            if words is not None:
                for w in (getattr(s, "words", None) or []):
                    tok = (getattr(w, "word", "") or "").strip()
                    if tok:
                        words.append({"w": tok, "s": round(float(w.start), 3),
                                      "e": round(float(w.end), 3)})
            if not t:
                continue
            if not text:
                text = t
                continue
            a, b = text[-1], t[0]
            glue = " " if (a.isascii() and a.isalnum() and b.isascii() and b.isalnum()) else ""
            text += glue + t
        text = text.strip()
        if not words:
            words = None
        return {"text": text, "lang": normalize_lang(info.language or ""),
                "confidence": float(getattr(info, "language_probability", 0.0) or 0.0),
                "words": words}


# ------------------------------------------------------------ 说话人分离
class Diarizer:
    """sherpa-onnx 的 pyannote segmentation-3.0 + 3D-Speaker embedding（纯 ONNX，CPU）。"""

    def __init__(self, seg_model: str, emb_model: str, threads: int = 2):
        import sherpa_onnx
        if not (os.path.exists(seg_model) and os.path.exists(emb_model)):
            raise FileNotFoundError("说话人分离模型缺失")
        n_threads = max(1, threads)
        cfg = sherpa_onnx.OfflineSpeakerDiarizationConfig(
            segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
                pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                    model=str(seg_model)),
                num_threads=n_threads),
            embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=str(emb_model), num_threads=n_threads),
            clustering=sherpa_onnx.FastClusteringConfig(num_clusters=-1, threshold=0.55),
            min_duration_on=0.8,   # 实测 0.25 会切出大量 <0.8s 的碎片段
            min_duration_off=0.5,
        )
        self.sd = sherpa_onnx.OfflineSpeakerDiarization(cfg)
        # 单独留一个 embedding 提取器：给每个局部说话人算一个向量，
        # 供 master 在多个 slab 之间把同一个人认回来（跨 slab 身份合并）。
        self.ext = sherpa_onnx.SpeakerEmbeddingExtractor(
            sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(emb_model), num_threads=n_threads))

    def run(self, samples: np.ndarray) -> list[dict]:
        res = self.sd.process(samples)
        try:
            res = res.sort_by_start_time()
        except Exception:
            pass
        out = []
        for seg in res:
            out.append({"start": float(seg.start), "end": float(seg.end),
                        "speaker": int(seg.speaker)})
        return out

    def run_slab(self, samples: np.ndarray, offset: float = 0.0) -> dict:
        """分离一段音频（slab），返回绝对时间戳的片段 + 每个局部说话人的平均 embedding。"""
        segs = self.run(samples)
        total = len(samples) / 16000.0
        embs: dict[str, list[float]] = {}
        for spk in {s["speaker"] for s in segs}:
            parts = sorted((s for s in segs if s["speaker"] == spk),
                           key=lambda x: x["end"] - x["start"], reverse=True)
            vec = None
            for s in parts[:3]:
                a = int(s["start"] * 16000)
                b = int(min(total, s["end"]) * 16000)
                if b - a < 8000:
                    continue
                try:
                    stream = self.ext.create_stream()
                    stream.accept_waveform(16000, samples[a:b])
                    v = np.asarray(self.ext.compute(stream), dtype=np.float32)
                except Exception:
                    continue
                n = float(np.linalg.norm(v)) or 1.0
                v = v / n
                vec = v if vec is None else vec + v
            if vec is not None:
                n = float(np.linalg.norm(vec)) or 1.0
                embs[str(spk)] = (vec / n).tolist()
        for s in segs:
            s["start"] = round(s["start"] + offset, 3)
            s["end"] = round(s["end"] + offset, 3)
        return {"segments": segs, "emb": embs}


LANG_MAP = {
    "zh": "zh", "cmn": "zh", "yue": "yue", "en": "en", "ja": "ja", "ko": "ko",
    "de": "de", "fr": "fr", "es": "es", "ru": "ru", "ar": "ar", "pt": "pt",
    "it": "it", "<|zh|>": "zh", "<|en|>": "en", "<|ja|>": "ja", "<|ko|>": "ko",
    "<|yue|>": "yue", "<|nospeech|>": "",
}


def normalize_lang(raw: str) -> str:
    if not raw:
        return ""
    v = str(raw).strip().lower()
    if v in LANG_MAP:
        return LANG_MAP[v]
    for k, out in LANG_MAP.items():
        if v.startswith(k.strip("<|>")):
            return out
    return v[:8]
