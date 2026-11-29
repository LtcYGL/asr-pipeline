"""Worker 进程入口。一个文件四种角色：cpu / gpu / cpu_whisper / media / diar。

协议：
  收到 job: {kind, task_id, idx?, ...}
  发出 res: {kind, worker, pid, ok, task_id, idx?, data?, error?, oom?}
"""
from __future__ import annotations

import logging
import os
import signal
import sys
import time
import traceback
from multiprocessing import Queue

import numpy as np

from ..config import (CPU_THREADS, CPU_WHISPER_DIR, DIAR_EMB_MODEL, DIAR_SEG_MODEL,
                      DIAR_THREADS, SENSEVOICE_DIR, VAD_MODEL, WHISPER_DIR)
from . import media
from .engines import Diarizer, SenseVoice, SileroVAD, Whisper
from .shm import get, put, read_wav_float

log = logging.getLogger("worker")


class Worker:
    def __init__(self, role: str, jobs: Queue, results: Queue):
        self.role = role
        self.jobs = jobs
        self.results = results
        self.pid = os.getpid()
        self.sense: SenseVoice | None = None
        self.whisper: Whisper | None = None
        self.big: Whisper | None = None  # accurate 档位用的 large-v3，按需懒加载
        self.vad: SileroVAD | None = None
        self.diar: Diarizer | None = None
        self._load()

    # ------------------------------------------------------------ 模型加载
    def _load(self) -> None:
        # CPU 池默认与 GPU 同族（faster-whisper）；SenseVoice 只是可选的“中文加速”实验开关
        try:
            from . import rtsettings
            cpu_engine = str(((rtsettings.get("asr") or {}).get("cpu_engine"))
                             or os.getenv("ASR_CPU_ENGINE", "whisper") or "whisper").lower()
        except Exception:
            cpu_engine = (os.getenv("ASR_CPU_ENGINE", "whisper") or "whisper").strip().lower()
        if self.role == "cpu":
            if cpu_engine == "sensevoice":
                self.sense = SenseVoice(str(SENSEVOICE_DIR), threads=CPU_THREADS)
            else:
                self.whisper = Whisper(str(CPU_WHISPER_DIR), device="cpu")
        # GPU 角色不预加载 SenseVoice：它只在任务真的派了 sensevoice 引擎时才需要，
        # 常驻会让每个 GPU worker 白占约 0.7GB 内存（16G 的 VM 上很贵）。
        if self.role == "gpu":
            # 运行时可切 turbo / large-v3；模型目录不存在时回落到 large-v3
            from ..config import gpu_model_dir
            from . import rtsettings
            want = (rtsettings.get("asr") or {}).get("gpu_model")
            self.whisper = Whisper(str(gpu_model_dir(want)), device="cuda")
        elif self.role == "cpu_whisper":
            # 降级池用 small：large-v3 光加载就 3GB，会把 15G 的 VM 顶到 OOM
            self.whisper = Whisper(str(CPU_WHISPER_DIR), device="cpu")
        if self.role == "media":
            self.vad = SileroVAD(str(VAD_MODEL), threads=1)
        if self.role == "diar":
            # 分离跑在整个 wav 上，是长视频的瓶颈，线程数给足（ASR 只用 12/16 线程）
            self.diar = Diarizer(str(DIAR_SEG_MODEL), str(DIAR_EMB_MODEL),
                                 threads=DIAR_THREADS)

    def sense_model(self):
        """SenseVoice 懒加载：只有 engine=sensevoice 的任务才会触发。"""
        if self.sense is None:
            self.sense = SenseVoice(str(SENSEVOICE_DIR), threads=CPU_THREADS)
        return self.sense

    def big_model(self):
        """large-v3（accurate 档位）懒加载；只在 GPU worker 上生效。

        常驻模型可能被配置成 turbo，quality=accurate 的任务要的是精度所以单独再挂一份。
        加载失败（显存不够 / 模型缺失）时退回常驻模型，不让任务失败。
        """
        if self.role != "gpu":
            return self.whisper
        if self.big is None:
            try:
                log.info("加载 large-v3（accurate 档位）%s", WHISPER_DIR)
                self.big = Whisper(str(WHISPER_DIR), device="cuda")
            except Exception as exc:
                log.warning("large-v3 加载失败，退回常驻模型: %s", exc)
                self.big = self.whisper
        return self.big or self.whisper

    def send(self, payload: dict) -> None:
        payload.setdefault("uid", getattr(self, "cur_uid", None))
        payload.update({"worker": self.role, "pid": self.pid, "ts": time.time()})
        try:
            self.results.put(payload, timeout=30)
        except Exception:
            log.exception("结果回传失败")

    # ------------------------------------------------------------ 主循环
    def serve(self) -> None:
        self.send({"kind": "ready"})
        log.info("worker %s 就绪 pid=%s", self.role, self.pid)
        while True:
            try:
                job = self.jobs.get(timeout=1.0)
            except Exception:
                continue
            if job is None:
                return
            self.cur_uid = job.get("uid")
            try:
                self.handle(job)
            except Exception as exc:
                log.error("job 失败 %s: %s\n%s", job.get("kind"), exc, traceback.format_exc()[-1200:])
                self.send({"kind": job.get("kind"), "stage": job.get("stage"),
                           "task_id": job.get("task_id"), "idx": job.get("idx"),
                           "ok": False, "error": f"{type(exc).__name__}: {exc}"[:800],
                           "oom": "out of memory" in str(exc).lower() or "cuda" in str(exc).lower() and "memory" in str(exc).lower()})

    def handle(self, job: dict) -> None:
        kind = job.get("kind")
        if kind == "asr":
            self.do_asr(job)
        elif kind == "probe":
            self.do_probe(job)
        elif kind == "media":
            self.do_media(job)
        elif kind == "diar":
            self.do_diar(job)
        else:
            self.send({"kind": kind, "ok": False, "task_id": job.get("task_id"),
                       "error": f"未知任务 {kind}"})

    # ------------------------------------------------------------ ASR
    def do_asr(self, job: dict) -> None:
        samples = get(job["shm"])
        t0 = time.time()
        lang = job.get("lang") or None
        engine = job.get("engine", "sensevoice")
        out = {}
        try:
            if engine == "sensevoice":
                sens = self.sense_model()
                r = sens.transcribe(samples)
                out = {"text": r["text"], "lang": r["lang"] or (lang or ""),
                       "engine": "cpu" if self.role == "cpu" else "gpu",
                       "model": sens.name, "confidence": None}
            else:
                model = self.whisper
                # accurate 档位：任务要求 large-v3 时用大模型（懒加载，失败退回常驻模型）
                if engine == "whisper-large":
                    model = self.big_model()
                if model is None:
                    raise RuntimeError("该 worker 未加载 Whisper")
                # word_ts=True：句子层要词级时间戳；拿不到时句子层会退化成按字符插值
                r = model.transcribe(samples, language=lang if lang not in ("", "auto") else None,
                                     word_ts=True)
                # 引擎标签按真实设备写：CUDA 初始化失败时 Whisper 会静默回落 CPU，
                # 原来按角色写死 gpu，DB 里就出现“gpu 上跑着 cpu 模型”的假记录
                real = "gpu" if getattr(model, "device", "") == "cuda" else "cpu"
                out = {"text": r["text"], "lang": r["lang"] or (lang or ""),
                       "engine": real,
                       "model": model.name, "confidence": r.get("confidence"),
                       "words": r.get("words")}
        except Exception as exc:
            # 本地优先；本地确实跑不动（OOM / 缺模型 / 崩溃）且配置了远端供应商时才兜底
            from . import providers
            try:
                text, prov = providers.transcribe_remote(samples, lang or None, job.get("task_id"))
            except Exception as rexc:
                raise RuntimeError(f"本地 ASR 失败({type(exc).__name__}: {exc})；远端兜底也不可用({rexc})") from exc
            log.warning("本地 ASR 失败，已走远端兜底 %s: %s", prov, exc)
            out = {"text": text, "lang": lang or "", "engine": "remote",
                   "model": prov, "confidence": None, "fallback": True}
        out.update({"kind": "asr", "task_id": job["task_id"], "idx": job["idx"],
                    "ok": True, "dur": round(time.time() - t0, 3),
                    "audio_dur": round(len(samples) / 16000, 2)})
        self.send(out)

    def do_probe(self, job: dict) -> None:
        samples = get(job["shm"])
        if self.sense is not None:
            r = self.sense.transcribe(samples)
            lang, text = r["lang"], r["text"]
        elif self.whisper is not None:
            # 统一 Whisper 后语种探测也走同一个模型，避免“CPU 池没有 SenseVoice 就探测不了”
            r = self.whisper.transcribe(samples, language=None)
            lang, text = r["lang"], r["text"]
        else:
            self.send({"kind": "probe", "task_id": job["task_id"], "idx": job.get("idx"),
                       "ok": False, "error": "该 worker 未加载任何 ASR 模型"})
            return
        self.send({"kind": "probe", "task_id": job["task_id"], "idx": job.get("idx"),
                   "ok": True, "lang": lang or "", "text": (text or "")[:120]})

    # ------------------------------------------------------------ 媒体 / VAD
    def do_media(self, job: dict) -> None:
        stage = job["stage"]
        tid = job["task_id"]
        if stage == "download":
            data = media.download(tid, job["url"], job.get("platform") or "")
        elif stage == "extract":
            data = media.extract_wav(job["audio"], tid)
        elif stage == "segment":
            data = media.segment(tid, job["wav"], self.vad)
            # 顺手把前/中/后 30s 样本放进共享内存，供语种探测
            samples = read_wav_float(job["wav"])
            probes = []
            for a, b in media.probe_windows(job["wav"], len(samples) / 16000):
                if b - a >= 1600:
                    probes.append(put(samples[a:b]))
            data["probes"] = probes
        else:
            raise RuntimeError(f"未知 media stage {stage}")
        self.send({"kind": "media", "stage": stage, "task_id": tid, "ok": True, "data": data})

    def do_diar(self, job: dict) -> None:
        # 只读自己那一段（长视频整段读进来会浪费几百 MB 内存）
        start = float(job.get("start") or 0.0)
        end = float(job.get("end") or 0.0)
        if end > start:
            import soundfile as sf
            with sf.SoundFile(job["wav"]) as f:
                sr = f.samplerate
                f.seek(int(start * sr))
                samples = f.read(int((end - start) * sr), dtype="float32", always_2d=False)
        else:
            samples = read_wav_float(job["wav"])
        if samples.ndim > 1:
            samples = samples.mean(axis=1)
        samples = np.ascontiguousarray(samples, dtype=np.float32)
        if samples.size < 1600:      # 不到 0.1s：切片越界/任务被截断，别让分离模型在空数组上崩
            log.warning("diar slab %.0f-%.0f 无有效音频，返回空结果", start, end)
            self.send({"kind": "diar", "task_id": job["task_id"], "stage": job.get("stage"),
                       "idx": job.get("idx"), "start": start, "end": end, "ok": True,
                       "data": {"segments": [], "emb": {}, "dur": 0.0}})
            return
        log.info("diar slab %.0f-%.0f (%.0fs audio, %.1fMB)", start, end,
                 len(samples) / 16000.0, samples.nbytes / 1e6)
        t0 = time.time()
        data = self.diar.run_slab(samples, offset=start)
        log.info("diar slab %.0f-%.0f 用时 %.0fs -> %d 段", start, end,
                 time.time() - t0, len(data["segments"]))
        self.send({"kind": "diar", "task_id": job["task_id"], "stage": job.get("stage"),
                   "idx": job.get("idx"), "start": start, "end": end, "ok": True, "data": data})


def run_worker(role: str, jobs: Queue, results: Queue) -> None:
    logging.basicConfig(level=logging.INFO,
                        format=f"%(asctime)s [%(levelname)s] {role}: %(message)s")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    Worker(role, jobs, results).serve()
