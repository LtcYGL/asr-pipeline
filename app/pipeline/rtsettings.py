"""运行时可调设置：存在 SQLite settings 表，API 写、master / worker 读。

key 一览（JSON）：
  runtime   {cpu_workers, cpu_whisper_workers, gpu_workers, media_workers, diar_workers,
             gpu_vram_reserve_mb, gpu_queue_watermark, auto}
  chunk     {min, target, max, vad_threshold, vad_min_silence, vad_min_speech}
  asr       {gpu_model: "turbo"|"large", cpu_engine: "whisper"|"sensevoice"}
  llm       {prefer_remote: bool}            # 模型在 providers[].models 里配
  proxy     string
  providers [{id,kind,name,base_url,api_key,rpm,tpm,max_concurrency,timeout_sec,retries,priority,enabled,
             models: [{id,model,priority,enabled}]}]
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from .. import config as C
from .. import db

LOCK = threading.Lock()
_cache: dict = {}
_cache_ts = 0.0
TTL = 0.5

KEYS = ("runtime", "chunk", "asr", "llm", "proxy", "providers")


def _detect_mem_gb() -> float:
    """容器内优先相信 cgroup 限额，其次才是宿主内存。"""
    for p in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            raw = Path(p).read_text().strip()
            if raw.isdigit() and int(raw) < 2 ** 60:
                return round(int(raw) / 2 ** 30, 1)
        except Exception:
            pass
    try:
        import psutil
        return round(psutil.virtual_memory().total / 2 ** 30, 1)
    except Exception:
        return 0.0


def _detect_vram_mb() -> int:
    try:
        import pynvml
        pynvml.nvmlInit()
        h = pynvml.nvmlDeviceGetHandleByIndex(0)
        return int(pynvml.nvmlDeviceGetMemoryInfo(h).total / 2 ** 20)
    except Exception:
        return 0


def detect() -> dict:
    return {"cores": os.cpu_count() or 0, "mem_gb": _detect_mem_gb(), "vram_mb": _detect_vram_mb()}


def suggest(det: dict | None = None) -> dict:
    """按真实核数 / 可用内存 / 显存推导池大小。

    内存预算（实测）：每个 SenseVoice worker 约 700MB；cpu_whisper(small) 约 650MB；
    diar worker 约 450MB；media worker 约 350MB；API + master 约 800MB；
    另留 2GB 给系统缓存与 ollama 抖动。
    """
    d = det or detect()
    cores = max(2, d["cores"] or 4)
    mem = d["mem_gb"] or 8.0
    # 分离是最慢的一段（120s 片约 90~100s，每个 worker 2 线程），16 核给 4 路并行
    diar = 4 if cores >= 12 else (2 if cores >= 8 else 1)
    media = 2 if cores >= 6 else 1
    budget = max(3.0, mem - 2.0)
    try:
        engine = str(((all().get("asr") or {}).get("cpu_engine")) or C.CPU_ENGINE or "whisper").lower()
    except Exception:
        engine = (C.CPU_ENGINE or "whisper").lower()
    if engine == "sensevoice":
        # SenseVoice 小模型：每进程约 700MB，靠数量吃满 CPU
        fixed = 0.65 + diar * 0.45 + media * 0.35 + 0.8
        by_mem = int((budget - fixed) / 0.85)
        by_cpu = int((cores - media - diar - 2) * 1.0 / max(1, C.CPU_THREADS))
        cpu = max(2, min(by_mem, by_cpu, 32))
        if C.CPU_THREADS > 1 and cpu * C.CPU_THREADS > cores - 2:
            cpu = max(2, (cores - 2) // max(1, C.CPU_THREADS))
        cpu_whisper = 1
    else:
        # 同族策略：CPU 只跑 faster-whisper int8 兜底池（每进程约 1.3GB，单进程多线程）。
        # 不按 SenseVoice 那样堆进程：turbo int8 在 CPU 上 RTF≈1.3，堆多了只会互相抢核。
        cpu = 0
        threads = max(2, C.CPU_THREADS)
        by_mem = int((budget - (0.65 + diar * 0.45 + media * 0.35 + 0.8)) / 1.35)
        by_cpu = int((cores - media - diar) / threads)
        cpu_whisper = max(1, min(by_mem, by_cpu, 3))
    return {"cpu_workers": cpu,
            "cpu_whisper_workers": cpu_whisper,
            "gpu_workers": 1,
            "media_workers": media,
            "diar_workers": diar,
            "gpu_vram_reserve_mb": C.GPU_VRAM_RESERVE_MB,
            "gpu_queue_watermark": C.GPU_QUEUE_WATERMARK,
            "auto": False}


def _defaults() -> dict:
    return {
        # 默认跟随环境变量（compose），suggest() 只作为 UI 里"按硬件自动推荐"的按钮
        "runtime": {"cpu_workers": C.CPU_WORKERS, "cpu_whisper_workers": C.CPU_WHISPER_WORKERS,
                    "gpu_workers": C.GPU_WORKERS, "media_workers": C.MEDIA_WORKERS,
                    "diar_workers": C.DIAR_WORKERS,
                    "gpu_vram_reserve_mb": C.GPU_VRAM_RESERVE_MB,
                    "gpu_queue_watermark": C.GPU_QUEUE_WATERMARK, "auto": False},
        "chunk": {"min": C.CHUNK_MIN, "target": C.CHUNK_TARGET, "max": C.CHUNK_MAX,
                  "vad_threshold": C.VAD_THRESHOLD, "vad_min_silence": C.VAD_MIN_SILENCE,
                  "vad_min_speech": C.VAD_MIN_SPEECH},
        "asr": {"gpu_model": C.ASR_GPU_MODEL, "cpu_engine": C.CPU_ENGINE},
        "llm": {"prefer_remote": True},
        "proxy": C.PROXY or "",
        "providers": [],
    }


def all(force: bool = False) -> dict:
    global _cache, _cache_ts
    now = time.time()
    with LOCK:
        if _cache and not force and now - _cache_ts < TTL:
            return _cache
    base = _defaults()
    try:
        c = db.connect()
        try:
            rows = c.execute("SELECT k, v FROM settings").fetchall()
        finally:
            c.close()
    except Exception as exc:
        import logging
        logging.getLogger("master").warning("运行时设置读库失败，退回环境默认: %s", exc)
        rows = []
    for r in rows:
        if r["k"] not in KEYS:
            continue
        try:
            val = json.loads(r["v"])
        except Exception:
            val = r["v"]
        if isinstance(base.get(r["k"]), dict) and isinstance(val, dict):
            base[r["k"]].update(val)
        else:
            base[r["k"]] = val
    with LOCK:
        _cache, _cache_ts = base, now
    return base


def get(key: str):
    return all().get(key)


def invalidate() -> None:
    global _cache_ts
    with LOCK:
        _cache_ts = 0.0


def update(patch: dict) -> dict:
    """只接受 KEYS 里的子集；写入后立刻失效缓存。"""
    clean = {}
    for k, v in (patch or {}).items():
        if k not in KEYS:
            continue
        if k == "runtime" and isinstance(v, dict):
            v = _clamp_runtime(v)
        if k == "chunk" and isinstance(v, dict):
            v = _clamp_chunk(v)
        clean[k] = v
    if not clean:
        return {}
    c = db.connect()
    try:
        with db.tx(c):
            for k, v in clean.items():
                c.execute("INSERT INTO settings(k, v) VALUES(?,?) "
                          "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                          (k, json.dumps(v, ensure_ascii=False)))
    finally:
        c.close()
    invalidate()
    return clean


def _clamp_runtime(v: dict) -> dict:
    out = {}
    for k in ("cpu_workers", "cpu_whisper_workers", "gpu_workers", "media_workers", "diar_workers"):
        if k in v:
            out[k] = max(0, min(64, int(v[k])))
    for k in ("gpu_vram_reserve_mb", "gpu_queue_watermark"):
        if k in v:
            out[k] = max(0, min(16000, int(v[k])))
    if "auto" in v:
        out["auto"] = bool(v["auto"])
    return out


def _clamp_chunk(v: dict) -> dict:
    out = {}
    for k in ("min", "target", "max"):
        if k in v:
            out[k] = max(2.0, min(120.0, float(v[k])))
    for k in ("vad_threshold",):
        if k in v:
            out[k] = max(0.05, min(0.95, float(v[k])))
    for k in ("vad_min_silence", "vad_min_speech"):
        if k in v:
            out[k] = max(0.05, min(3.0, float(v[k])))
    if "min" in out and "max" in out and out["min"] > out["max"]:
        out["min"], out["max"] = out["max"], out["min"]
    return out


def chunk_params() -> dict:
    c = get("chunk") or {}
    return {"min": float(c.get("min", C.CHUNK_MIN)),
            "target": float(c.get("target", C.CHUNK_TARGET)),
            "max": float(c.get("max", C.CHUNK_MAX)),
            "vad_threshold": float(c.get("vad_threshold", C.VAD_THRESHOLD)),
            "vad_min_silence": float(c.get("vad_min_silence", C.VAD_MIN_SILENCE)),
            "vad_min_speech": float(c.get("vad_min_speech", C.VAD_MIN_SPEECH))}
