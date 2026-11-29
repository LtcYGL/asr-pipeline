"""Master 调度器：单线程事件循环 + 子进程池监督 + SQLite 状态机。

进程拓扑（同一容器内）：
    uvicorn/FastAPI  ──写 SQLite──┐
                                  ├─> master（本文件）──jobs──> 各 worker 池（spawn 子进程）
    master ──导出文件/心跳 json ──> API 读

- 任务由 API 写入 tasks(status=queued)，master 轮询拾取，无需进程间 RPC。
- 所有状态都在 SQLite（WAL）；容器重启后 processing -> pending，done 不重跑。
- 音频 Chunk 走 shared_memory：master 读一次写进 shm，worker attach 后 copy，用完 unlink。
"""
from __future__ import annotations

import json
import logging
import math
import multiprocessing as mp
import os
import queue
import signal
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from .. import db
from ..config import (CHUNK_STUCK_SEC, CPU_ENGINE, CPU_THREADS, CPU_WHISPER_WORKERS, CPU_WORKERS,
                      DIAR_CLUSTER_FLOOR_MAX, DIAR_CLUSTER_FLOOR_RATIO,
                      DIAR_MAX_SPEAKERS, DIAR_MAX_SPEAKERS_HARD, DIAR_MERGE_THRESHOLD,
                      DIAR_MIN_CLUSTER_SEC, DIAR_SLAB_SEC, DIAR_WORKERS, EXPORT_DIR,
                      GPU_QUEUE_WATERMARK, GPU_VRAM_RESERVE_MB, GPU_WORKERS, JOB_TIMEOUT_SEC,
                      MAX_ATTEMPTS, MEDIA_WORKERS, STATE_DIR, task_dir)
from . import diarseg, llm, merge, shm
from .worker import run_worker

log = logging.getLogger("master")

# 每个 slab 的局部 speaker + embedding 缓存：换阈值重聚类时不必重跑分离（53 分钟视频要 20 分钟）
DIAR_REPORTS = Path(STATE_DIR) / "diar"

POOLS = {"cpu": CPU_WORKERS, "gpu": GPU_WORKERS, "cpu_whisper": CPU_WHISPER_WORKERS,
         "media": MEDIA_WORKERS, "diar": DIAR_WORKERS}

# 句级润色的字幕参考：句子区间前后各放宽 2s，容忍平台字幕为补句做的时间填充/错位
POLISH_REF_PAD = 2.0
SUB_EXTS = (".json3", ".vtt", ".srt")
REF_TEXT_MAX = 1000


def _load_sub_cues(tid: str, sub_path: str | None) -> list[dict]:
    """任务级平台字幕 cue。优先 tasks.sub_path；文件缺失/失效时再扫任务目录的 src.* 字幕。"""
    from .media import parse_subs

    cues: list[dict] = []
    try:
        if sub_path:
            cues = parse_subs(sub_path)
    except Exception as exc:  # noqa: BLE001
        log.debug("任务 %s 字幕解析异常（%s）: %s", tid, sub_path, exc)
    if cues:
        return cues
    try:
        for f in sorted(task_dir(tid).iterdir()):
            # 只认下载阶段的平台字幕 src.*；transcript.srt 是 ASR 导出，不能拿来当参考
            if not f.is_file() or not f.name.startswith("src.") or f.suffix.lower() not in SUB_EXTS:
                continue
            try:
                cues = parse_subs(str(f))
            except Exception as exc:  # noqa: BLE001
                log.debug("任务 %s 字幕文件 %s 解析异常: %s", tid, f.name, exc)
                cues = []
            if cues:
                log.debug("任务 %s 改用任务目录字幕 %s（%d 条）", tid, f.name, len(cues))
                return cues
    except Exception as exc:  # noqa: BLE001
        log.debug("任务 %s 扫描字幕目录失败: %s", tid, exc)
    return []


def _sentence_refs(tid: str, t: dict, chunks: list[dict], sents: list[dict]) -> list[str]:
    """为每句拼一段平台字幕参考；取不到就空串（润色退回盲猜），绝不抛异常。"""
    refs: list[str] = []
    try:
        cues = _load_sub_cues(tid, t.get("sub_path"))
    except Exception as exc:  # noqa: BLE001
        log.debug("任务 %s 读取字幕失败: %s", tid, exc)
        cues = []
    # 分 chunk 兜底：老任务/字幕文件被清时，chunks.auto_sub 仍留着该 chunk 的参考文本
    chunk_sub: dict[int, str] = {}
    for c in chunks:
        txt = str(c.get("auto_sub") or "").strip()
        if not txt:
            continue
        try:
            chunk_sub[int(c.get("idx") or 0)] = txt
        except (TypeError, ValueError):
            log.debug("任务 %s chunk idx 非法，跳过 auto_sub 兜底", tid)
    clean: list[tuple[float, float, str]] = []
    for c in cues:
        try:
            a = float(c["start"])
            b = float(c["end"])
            txt = str(c.get("text") or "").strip()
            if not txt or not (math.isfinite(a) and math.isfinite(b)):
                continue
            if b < a:
                a, b = b, a
        except Exception as exc:  # noqa: BLE001
            log.debug("任务 %s 字幕 cue 时间/文本不可用，跳过: %s", tid, exc)
            continue
        clean.append((a, b, txt))
    clean.sort(key=lambda x: x[0])
    if not clean:
        log.debug("任务 %s 无平台字幕，句级润色按盲猜进行（%d 个 chunk 有 auto_sub 兜底）",
                  tid, len(chunk_sub))
    pos = 0
    for s in sents:
        try:
            a = float(s["start"])
            b = float(s["end"])
            if not (math.isfinite(a) and math.isfinite(b)):
                raise ValueError("non-finite")
        except Exception as exc:  # noqa: BLE001
            log.debug("任务 %s 句子缺时间字段，字幕参考留空: %s", tid, exc)
            refs.append("")
            continue
        if b < a:
            a, b = b, a
        if not clean:
            try:
                cidx = int(s.get("chunk") or 0)
            except (TypeError, ValueError):
                cidx = -1
            refs.append(chunk_sub.get(cidx, "")[:REF_TEXT_MAX])
            continue
        lo, hi = a - POLISH_REF_PAD, b + POLISH_REF_PAD
        while pos < len(clean) and clean[pos][1] <= lo:
            pos += 1
        parts: list[str] = []
        i = pos
        while i < len(clean) and clean[i][0] < hi:
            if clean[i][1] > lo:
                txt = clean[i][2]
                if not parts or parts[-1] != txt:
                    parts.append(txt)
            i += 1
        refs.append(" ".join(parts).strip()[:REF_TEXT_MAX])
    return refs


TICK = 0.2
HEARTBEAT = 1.0
DB_POLL = 0.5


class Job(dict):
    """in-flight 任务记录。"""

    @property
    def key(self) -> str:
        # 用 uid 而不是字段拼元组：worker 回传时少带一个 idx 就再也匹配不上，
        # in-flight 泄漏会让泵永久认为该池已满（2026-11-26 的 diar 停摆就是它）
        return self.get("uid")


class Master:
    def __init__(self) -> None:
        self.ctx = mp.get_context("spawn")
        self.queues: dict[str, mp.Queue] = {}
        self.results: mp.Queue = self.ctx.Queue()
        self.procs: dict[str, list[mp.Process]] = {}
        self.inflight: dict[tuple, Job] = {}
        self.media_tries: dict[tuple, int] = {}
        self.prefer_cpu: set[tuple] = set()
        self.oom_tries: dict[tuple, int] = {}
        self.deaths: dict[str, list[float]] = {}
        self.diar_started: dict[str, float] = {}
        self.diar_parts: dict[str, dict] = {}
        self.dead_since: dict[tuple, float] = {}
        self.probe_buf: dict[str, dict] = {}
        self.probe_sent: set[tuple] = set()
        self.llm_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="llm")
        self.gpu = None
        self.gpu_name = ""
        self.stop = False
        self.t_last_hb = 0.0
        self.t_last_db = 0.0
        self.tasks: dict[str, dict] = {}
        # 运行时可调：Settings 保存后就地增删 worker，不必重建容器
        self.pools: dict[str, int] = dict(POOLS)
        self.settings_sig = ""
        self.gpu_model_name = ""
        self.cpu_engine = CPU_ENGINE
        self.t_last_rt = 0.0
        self._init_gpu()
        self._init_db()

    # ------------------------------------------------------------------ 初始化
    def _init_gpu(self) -> None:
        try:
            import pynvml
            pynvml.nvmlInit()
            self.pynvml = pynvml
            self.gpu = pynvml.nvmlDeviceGetHandleByIndex(0)
            self.gpu_name = pynvml.nvmlDeviceGetName(self.gpu)
            if isinstance(self.gpu_name, bytes):
                self.gpu_name = self.gpu_name.decode()
            log.info("GPU 准入控制已启用: %s", self.gpu_name)
        except Exception as exc:
            self.pynvml = None
            log.warning("pynvml 不可用（%s），GPU 准入控制关闭", exc)

    def _init_db(self) -> None:
        db.init()
        conn = db.connect()
        with db.tx(conn):
            n = conn.execute("UPDATE chunks SET state='pending' WHERE state='processing'").rowcount
            m = conn.execute("UPDATE tasks SET status='queued' WHERE status IN "
                             "('downloading','extracting','segmenting')").rowcount
            conn.execute("UPDATE tasks SET status='transcribing' "
                         "WHERE status IN ('merging','polishing')")
            conn.execute("UPDATE tasks SET diar_state='' WHERE diar_state='running'")
            db.log(conn, None, f"启动恢复: 重置 {n} 个 processing chunk, {m} 个中断任务")
        conn.close()
        if n or m:
            log.info("重启恢复: chunks=%s tasks=%s", n, m)

    def vram_free_mb(self) -> int:
        if not self.gpu or not self.pynvml:
            return 10 ** 6
        try:
            info = self.pynvml.nvmlDeviceGetMemoryInfo(self.gpu)
            return int(info.free / 1024 / 1024)
        except Exception:
            return 10 ** 6

    # ------------------------------------------------------------------ 进程池
    @staticmethod
    def _kill(p) -> None:
        """terminate 后必须 join：不 join 会留下僵尸占住 pid，且下一轮 spawn 可能先撞上旧的。"""
        try:
            if p.is_alive():
                p.terminate()
            p.join(timeout=5)
            if p.is_alive():
                p.kill()
                p.join(timeout=3)
        except Exception:
            log.debug("结束 worker 失败", exc_info=True)

    def spawn(self, role: str, n: int) -> None:
        q = self.queues.get(role)
        if q is None:
            q = self.queues[role] = self.ctx.Queue()
        lst = self.procs.setdefault(role, [])
        for _ in range(n):
            p = self.ctx.Process(target=run_worker, args=(role, q, self.results),
                                 name=f"{role}", daemon=True)
            p.start()
            lst.append(p)
            log.info("启动 worker %s pid=%s", role, p.pid)

    def supervise(self) -> None:
        """监督子进程：死了就补，但同一角色反复死要退避（OOM 打死循环会把日志刷爆）。"""
        dead_roles = []
        now = time.time()
        for role, lst in self.procs.items():
            for i, p in enumerate(lst):
                if p.is_alive():
                    self.dead_since.pop((role, i), None)
                    continue
                key = (role, i)
                if key not in self.dead_since:
                    self.dead_since[key] = now
                    hist = [t for t in self.deaths.get(role, []) if now - t < 300]
                    hist.append(now)
                    self.deaths[role] = hist
                    log.error("worker %s(pid=%s) 退出 code=%s（近5分钟第 %s 次）",
                              role, p.pid, p.exitcode, len(hist))
                back = (0, 5, 15, 60)[min(len(self.deaths.get(role, [])) - 1, 3)]
                if now - self.dead_since[key] < back:
                    continue
                log.warning("重启 worker %s（退避 %ss）", role, back)
                p.join(timeout=1)
                np_ = self.ctx.Process(target=run_worker,
                                       args=(role, self.queues[role], self.results),
                                       name=role, daemon=True)
                np_.start()
                lst[i] = np_
                self.dead_since.pop(key, None)
                dead_roles.append(role)
        # 该池丢掉的 in-flight 任务重新入队（不计入 attempts）
        if dead_roles:
            for key, job in list(self.inflight.items()):
                if job["role"] in dead_roles:
                    self.requeue(job, keep_attempt=(key[0] == "asr"))

    def cap(self, role: str) -> int:
        return self.pools.get(role, 0)

    def watermark(self) -> int:
        from . import rtsettings
        return int((rtsettings.get("runtime") or {}).get("gpu_queue_watermark", GPU_QUEUE_WATERMARK))

    def vram_reserve(self) -> int:
        from . import rtsettings
        return int((rtsettings.get("runtime") or {}).get("gpu_vram_reserve_mb", GPU_VRAM_RESERVE_MB))

    # ------------------------------------------------------------------ 运行时热调
    def reload_runtime(self) -> None:
        """Settings 里改了池大小或 GPU 模型：就地增删进程，不重建容器。"""
        from . import rtsettings
        rt = rtsettings.get("runtime") or {}
        # 注意：settings 里的键带 _workers 后缀，池名不带
        want = {k: max(0, int(rt.get(k + "_workers", self.pools.get(k, 0))))
                for k in ("cpu", "cpu_whisper", "gpu", "media", "diar")}
        if rt.get("auto"):
            # 自动模式：每个 tick 按真实核数/可用内存/显存重新推导，
            # 给 VM 加核加内存后无需改 env、无需重建容器，池子会自己长。
            sug = rtsettings.suggest()
            want = {k: max(0, int(sug.get(k + "_workers", want[k]))) for k in want}
        asr = rtsettings.get("asr") or {}
        model = str(asr.get("gpu_model") or "")
        engine = str(asr.get("cpu_engine") or CPU_ENGINE or "whisper").lower()
        if engine != self.cpu_engine:
            log.info("CPU 引擎切换: %s -> %s（重启 cpu/cpu_whisper 池）", self.cpu_engine, engine)
            self.cpu_engine = engine
            self.restart_role("cpu")
            self.restart_role("cpu_whisper")
        sig = json.dumps([want, model, engine], sort_keys=True)
        if sig == self.settings_sig:
            return
        first = not self.settings_sig
        self.settings_sig = sig
        if first and model:
            self.gpu_model_name = model
        for role, n in want.items():
            lst = self.procs.setdefault(role, [])
            if n > len(lst):
                log.info("热调 %s: %s -> %s", role, len(lst), n)
                self.spawn(role, n - len(lst))
            elif n < len(lst):
                log.info("热调 %s: %s -> %s", role, len(lst), n)
                for p in lst[n:]:
                    self._kill(p)
                del lst[n:]
                for key, job in list(self.inflight.items()):
                    if job.get("role") == role:
                        self.requeue(job, keep_attempt=True)
        self.pools.update(want)
        if model and not first and model != self.gpu_model_name:
            self.gpu_model_name = model
            log.info("GPU 模型切到 %s，重启 gpu worker", model)
            self.restart_role("gpu")

    def restart_role(self, role: str) -> None:
        for p in self.procs.get(role) or []:
            self._kill(p)
        self.procs[role] = []
        for key, job in list(self.inflight.items()):
            if job.get("role") == role:
                self.requeue(job, keep_attempt=True)
        if self.pools.get(role, 0):
            self.spawn(role, self.pools[role])

    def busy(self, role: str) -> int:
        return sum(1 for j in self.inflight.values() if j["role"] == role)

    def free(self, role: str) -> int:
        return self.cap(role) - self.busy(role)

    def gpu_backlog(self) -> int:
        return self.busy("gpu")

    # ------------------------------------------------------------------ 派发
    def send(self, role: str, payload: dict) -> str:
        payload = dict(payload)
        payload["uid"] = uuid.uuid4().hex[:12]
        job = Job(payload)
        job["role"] = role
        job["sent_at"] = time.time()
        self.inflight[job.key] = job
        try:
            self.queues[role].put(dict(payload), timeout=10)
        except Exception:
            log.exception("入队失败 %s", role)
            self.inflight.pop(job.key, None)
        return payload["uid"]

    def requeue(self, job: Job, keep_attempt: bool = False) -> None:
        self.inflight.pop(job.key, None)
        h = job.get("shm")
        if h:
            shm.drop(h)
        if job.get("kind") == "diar":
            st = self.diar_parts.get(job.get("task_id"))
            if st and job.get("start") is not None:
                st["todo"].insert(0, [job["start"], job["end"]])
            return
        if job.get("kind") == "media":
            back = {"download": "queued", "extract": "extracting",
                    "segment": "segmenting"}.get(job.get("stage"))
            if back:
                conn = db.connect()
                try:
                    with db.tx(conn):
                        conn.execute("UPDATE tasks SET status=? WHERE id=?", (back, job.get("task_id")))
                finally:
                    conn.close()
            return
        if job.get("kind") != "asr":
            return
        conn = db.connect()
        try:
            with db.tx(conn):
                # attempts 只在失败回调里累加（= 已失败次数）；池子热调/重启导致的 requeue
                # 不算一次失败，所以这里不做增减。
                conn.execute("UPDATE chunks SET state='pending' WHERE task_id=? AND idx=?",
                             (job["task_id"], job["idx"]))
        finally:
            conn.close()

    # ------------------------------------------------------------------ 结果处理
    def drain(self) -> None:
        for _ in range(200):
            try:
                res = self.results.get_nowait()
            except queue.Empty:
                return
            except Exception:
                return
            try:
                self.on_result(res)
            except Exception:
                log.exception("处理结果失败 %s", res)

    def on_result(self, res: dict) -> None:
        kind = res.get("kind")
        if kind == "ready":
            return
        key = res.get("uid")
        job = self.inflight.pop(key, None) if key else None
        if job is None:
            # 没有 uid / uid 不认识（超时重置、worker 重启后的迟到回包）：直接丢弃。
            # 绝不能按 (kind, task_id) 猜一个 in-flight 任务，否则回包会写到同任务的另一个 idx 上。
            log.warning("丢弃无主结果 %s task=%s uid=%s", kind, res.get("task_id"), key)
            return
        if job and job.get("shm") and kind != "probe":
            shm.drop(job["shm"])
        if kind == "media":
            self.on_media(res)
        elif kind == "asr":
            self.on_asr(res, job)
        elif kind == "probe":
            self.on_probe(res)
        elif kind == "diar":
            self.on_diar(res)

    # ---- 媒体阶段
    def on_media(self, res: dict) -> None:
        tid = res["task_id"]
        stage = res.get("stage")
        conn = db.connect()
        try:
            if not res.get("ok"):
                n = self.media_tries.get((tid, stage), 0) + 1
                self.media_tries[(tid, stage)] = n
                if n >= MAX_ATTEMPTS:
                    db.set_status(conn, tid, "failed", error=f"{stage}: {res.get('error')}")
                    db.log(conn, tid, f"媒体阶段 {stage} 失败: {res.get('error')}", "error")
                else:
                    db.log(conn, tid, f"媒体阶段 {stage} 第 {n} 次失败，将重试: {res.get('error')}", "warn")
                    back = {"download": "queued", "extract": "extracting",
                            "segment": "segmenting"}[stage]
                    with db.tx(conn):
                        conn.execute("UPDATE tasks SET status=? WHERE id=?", (back, tid))
                return
            d = res["data"]
            if stage == "download":
                with db.tx(conn):
                    conn.execute("UPDATE tasks SET audio_path=?, sub_path=?, title=?, uploader=?, "
                                 "duration=?, thumb=?, platform=COALESCE(?,platform), "
                                 "status='extracting', updated_at=? WHERE id=?",
                                 (d["audio"], d.get("sub"), d.get("title"), d.get("uploader"),
                                  d.get("duration"), d.get("thumb"), d.get("platform"),
                                  db.now(), tid))
                db.log(conn, tid, f"下载完成: {d.get('title')}")
            elif stage == "extract":
                with db.tx(conn):
                    conn.execute("UPDATE tasks SET wav_path=?, duration=?, status='segmenting', "
                                 "updated_at=? WHERE id=?", (d["wav"], d["duration"], db.now(), tid))
                db.log(conn, tid, f"提取 16k WAV 完成，时长 {d['duration']:.0f}s")
            elif stage == "segment":
                from .media import overlap_text, parse_subs
                row = db.task(conn, tid)
                cues = parse_subs(row["sub_path"] if row else None)
                with db.tx(conn):
                    conn.execute("DELETE FROM chunks WHERE task_id=?", (tid,))
                    for c in d["chunks"]:
                        sub = None
                        if cues:
                            sub = overlap_text(cues, c["offset"], c["offset"] + c["duration"]) or None
                        conn.execute("INSERT INTO chunks(task_id,idx,offset,duration,wav_path,auto_sub,"
                                     "state) VALUES(?,?,?,?,?,?,'pending')",
                                     (tid, c["idx"], c["offset"], c["duration"], c["wav_path"], sub))
                    conn.execute("UPDATE tasks SET status='transcribing', updated_at=? WHERE id=?",
                                 (db.now(), tid))
                    db.recompute_counts(conn, tid)
                db.log(conn, tid, f"VAD 切片完成: {len(d['chunks'])} 个 Chunk")
                probes = d.get("probes") or []
                if probes:
                    self.probe_buf[tid] = {"handles": probes, "langs": [], "due": time.time() + 60}
                self.start_diar(tid, conn)
        finally:
            conn.close()

    def start_diar(self, tid: str, conn) -> None:
        """把整段音频按 slab 切片，分给多个 diar worker 并行分离（整段单进程是 1x 实时，太慢）。"""
        row = db.task(conn, tid)
        if not row:
            return
        opts = json.loads(row["opts"] or "{}")
        if not opts.get("diarize") or not row["wav_path"]:
            return
        if row["diar_state"] in ("running", "done"):
            return
        cached = DIAR_REPORTS / f"{tid}.json"
        if cached.is_file():
            try:
                reports = json.loads(cached.read_text())
            except Exception:
                reports = None
            if reports:
                with db.tx(conn):
                    conn.execute("UPDATE tasks SET diar_state='running' WHERE id=?", (tid,))
                db.log(conn, tid, f"复用 {len(reports)} 片缓存 embedding 重新聚类")
                st = {"todo": [], "total": 0, "done": 0, "reports": reports,
                      "slab": 0, "wav": row["wav_path"]}
                self.diar_parts[tid] = st
                self.finish_diar(conn, tid, st)
                return
        if self.cap("diar") <= 0:
            return
        dur = float(row["duration"] or 0)
        if dur <= 0:
            try:
                import soundfile as sf
                info = sf.info(row["wav_path"])
                dur = info.frames / info.samplerate
            except Exception:
                return
        # 断点续跑：容器重启/重新部署后，已完成的分片直接复用，不重算。
        # slab 尺寸按任务首次的取值（partial 里记着），否则改了 DIAR_SLAB_SEC 会把在跑的任务打回重来。
        part = DIAR_REPORTS / f"{tid}.partial.json"
        blob, slab = None, DIAR_SLAB_SEC
        if part.is_file():
            try:
                blob = json.loads(part.read_text())
                slab = float(blob.get("slab") or 0) or 0.0
                if not slab:
                    rs = blob.get("reports") or []
                    if rs and rs[0].get("start") is not None:
                        slab = round(float(rs[0]["end"]) - float(rs[0]["start"]), 3)
            except Exception as e:  # noqa: BLE001
                log.warning("读 diar 断点失败 %s: %s", tid, e)
                blob = None
        if not slab or slab <= 1:
            slab = DIAR_SLAB_SEC
        todo, s = [], 0.0
        while s < dur - 5:
            e = min(dur, s + slab)
            todo.append([round(s, 3), round(e, 3)])
            s = e
        if not todo:
            return
        done_parts, resumed = set(), []
        if blob and int(blob.get("total") or 0) == len(todo):
            resumed = blob.get("reports") or []
            for r in resumed:
                if r.get("start") is not None and r.get("end") is not None:
                    done_parts.add((round(float(r["start"]), 3), round(float(r["end"]), 3)))
        if resumed:
            todo = [t for t in todo if (round(t[0], 3), round(t[1], 3)) not in done_parts]
        with db.tx(conn):
            conn.execute("UPDATE tasks SET diar_state='running' WHERE id=?", (tid,))
        self.diar_started[tid] = time.time()
        self.diar_parts[tid] = {"todo": todo, "total": len(todo) + len(resumed),
                                "done": len(resumed), "reports": list(resumed),
                                "slab": slab, "wav": row["wav_path"]}
        db.log(conn, tid, (f"说话人分离续跑: 已完成 {len(resumed)} 段，剩 {len(todo)} 段" if resumed
                           else f"说话人分离开始: {len(todo)} 段并行"))
        self.pump_diar(conn, tid)

    def pump_diar(self, conn, tid: str, budget: int | None = None) -> None:
        st = self.diar_parts.get(tid)
        if not st:
            return
        sent = 0
        while st["todo"] and self.free("diar") > 0 and (budget is None or sent < budget):
            sent += 1
            s, e = st["todo"].pop(0)
            st.setdefault("tries", {})
            payload = {"kind": "diar", "task_id": tid, "idx": int(s),
                       "stage": f"{s}-{e}", "wav": st["wav"], "start": s, "end": e}
            uid = self.send("diar", payload)
            st.setdefault("sent", {})[uid] = (s, e)

    def on_diar(self, res: dict) -> None:
        tid = res["task_id"]
        st = self.diar_parts.get(tid)
        conn = db.connect()
        try:
            if not st:
                return
            if res.get("ok"):
                data = res.get("data") or {}
                st["reports"].append({"start": res.get("start"), "end": res.get("end"),
                                      "segments": data.get("segments") or [],
                                      "emb": data.get("emb") or {}})
                self._save_diar_partial(tid, st)
            else:
                log.warning("diar slab 失败 %s: %s", tid, str(res.get("error"))[:200])
                # 单片失败（多为内存紧张时 libsndfile 打不开 wav）不该留空洞：
                # 放回队列重试，最多 2 次；仍失败才计入已完成
                rng = st.get("sent", {}).pop(res.get("uid"), None)
                if rng is None and res.get("start") is not None:
                    rng = (res.get("start"), res.get("end"))
                tries = st.setdefault("tries", {})
                key = tuple(rng) if rng else None
                n_try = (tries.get(key, 0) + 1) if key else 99
                if rng and n_try <= 2:
                    tries[key] = n_try
                    st["todo"].append([rng[0], rng[1]])
                    log.info("diar %s slab %.0f-%.0f 重试 %d/2", tid, rng[0], rng[1], n_try)
                    self.pump_diar(conn, tid)
                    return
            st.setdefault("sent", {}).pop(res.get("uid"), None)
            st["done"] += 1
            nseg = len((res.get("data") or {}).get("segments") or [])
            log.info("diar %s slab %s/%s ok=%s segs=%s", tid, st["done"], st["total"],
                     res.get("ok"), nseg)
            if st["done"] >= st["total"]:
                self.finish_diar(conn, tid, st)
            else:
                self.pump_diar(conn, tid)
        finally:
            conn.close()

    def _save_diar_partial(self, tid: str, st: dict) -> None:
        """每完成一片就落盘：容器重启后从断点续跑，不白扔掉已算的 embedding。"""
        try:
            DIAR_REPORTS.mkdir(parents=True, exist_ok=True)
            (DIAR_REPORTS / f"{tid}.partial.json").write_text(json.dumps(
                {"total": st["total"], "slab": st.get("slab") or 0,
                 "reports": st["reports"]}))
        except Exception as e:  # noqa: BLE001
            log.warning("写 diar 断点失败 %s: %s", tid, e)

    def _save_diar_reports(self, tid: str, reports: list[dict]) -> None:
        try:
            DIAR_REPORTS.mkdir(parents=True, exist_ok=True)
            (DIAR_REPORTS / f"{tid}.json").write_text(json.dumps(reports))
        except Exception as e:  # 缓存失败不该影响出片
            log.warning("写 diar 缓存失败 %s: %s", tid, e)

    def finish_diar(self, conn, tid: str, st: dict) -> None:
        """所有 slab 的局部说话人做全局层次聚类（实现见 diarseg.cluster）。

        旧实现是逐片贪心（每个局部身份只与已存在质心比一次，够不上就新建身份），
        53 分钟 3 人播客会裂成 100+ 个说话人。
        """
        reports = st["reports"]
        self._save_diar_reports(tid, reports)
        try:
            (DIAR_REPORTS / f"{tid}.partial.json").unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
        total_sec = max((float(r.get("end") or 0) for r in reports), default=0.0)
        cap = diarseg.speaker_cap(total_sec, DIAR_MAX_SPEAKERS, DIAR_MAX_SPEAKERS_HARD)
        # 噪声簇下限：绝对 12s 对长视频太松（4h56m 会留下片尾配乐身份），
        # 再按语音总时长给 1%（上限 150s），长视频里只出现几十秒的身份一律并入最相似处。
        speech_sec = sum(max(0.0, float(s.get("end") or 0) - float(s.get("start") or 0))
                         for r in reports for s in (r.get("segments") or []))
        floor = max(DIAR_MIN_CLUSTER_SEC,
                    min(DIAR_CLUSTER_FLOOR_MAX, speech_sec * DIAR_CLUSTER_FLOOR_RATIO))
        segs, n_spk = diarseg.cluster(reports, threshold=DIAR_MERGE_THRESHOLD,
                                      max_speakers=cap,
                                      min_cluster_sec=floor)
        log.info("diar %s 聚类: 阈值 %.2f, 片数 %s, 上限 %s 人, 噪声下限 %.0fs", tid,
                 DIAR_MERGE_THRESHOLD, len(reports), cap, floor)
        raw_n = len(segs)
        segs = diarseg.postpass(segs)
        if segs:
            n_spk_post = len({s["speaker"] for s in segs})
        else:
            n_spk_post = n_spk
        with db.tx(conn):
            conn.execute("UPDATE tasks SET diar=?, diar_state='done' WHERE id=?",
                         (json.dumps(segs), tid))
        db.log(conn, tid, f"说话人分离完成: {len(segs)} 段 / {n_spk_post} 人"
                            f"（后处理 {raw_n} -> {len(segs)} 段）")
        log.info("diar %s 全局聚类: %s 个局部身份 -> %s 个说话人", tid,
                 sum(len(r.get("emb") or {}) for r in reports), n_spk)
        self.diar_parts.pop(tid, None)
        self.apply_diar(conn, tid)

    def apply_diar(self, conn, tid: str) -> None:
        """分离是异步的：拿到结果后回填 chunks.speaker 并重写导出（正文不用重跑 ASR/LLM）。"""
        row = db.task(conn, tid)
        if not row:
            return
        t = dict(row)
        diar = json.loads(t.get("diar") or "[]")
        if not diar:
            return
        chunks = [dict(r) for r in conn.execute(
            "SELECT * FROM chunks WHERE task_id=? ORDER BY idx", (tid,))]
        labels = merge.assign_speakers(chunks, diar)
        if not labels:
            return
        with db.tx(conn):
            for idx, spk in labels.items():
                conn.execute("UPDATE chunks SET speaker=? WHERE task_id=? AND idx=?",
                             (spk, tid, idx))
        for c in chunks:
            c["speaker"] = labels.get(c["idx"], c.get("speaker"))
        conn.commit()
        self.write_exports(t, chunks, t.get("summary") or "", conn)
        self.write_polish(t, chunks, diar)
        db.log(conn, tid, f"说话人标签已回填: {len(set(labels.values()))} 人")

    # ---- ASR
    def on_asr(self, res: dict, job: Job | None) -> None:
        tid, idx = res.get("task_id"), res.get("idx")
        conn = db.connect()
        try:
            if res.get("ok"):
                with db.tx(conn):
                    words = res.get("words")
                    conn.execute(
                        "UPDATE chunks SET state='done', text=?, lang=?, engine=?, model=?, "
                        "confidence=?, finished_at=?, words=? WHERE task_id=? AND idx=?",
                        (res.get("text"), res.get("lang"), res.get("engine"), res.get("model"),
                         res.get("confidence"), db.now(),
                         json.dumps(words, ensure_ascii=False) if words else None, tid, idx))
                    db.recompute_counts(conn, tid)
                    # 文本变了，句表/导出必须重建，否则校对台与导出长期是旧句子
                    conn.execute("UPDATE tasks SET sentences=NULL WHERE id=?", (tid,))
                    self.progress(conn, tid)
                    # 语种探测可能被 ASR 挤掉：whisper 自动检测可靠，直接用它回填任务语种
                    if res.get("lang"):
                        row = conn.execute("SELECT lang FROM tasks WHERE id=?", (tid,)).fetchone()
                        if row is not None and not row["lang"]:
                            conn.execute("UPDATE tasks SET lang=?, lang_conf=? WHERE id=?",
                                         (res["lang"], res.get("confidence"), tid))
                            db.log(conn, tid, f"语种判定: {res['lang']}（ASR 自动检测）")
                self.prefer_cpu.discard((tid, idx))
                self.oom_tries.pop((tid, idx), None)
            else:
                row = conn.execute("SELECT attempts FROM chunks WHERE task_id=? AND idx=?",
                                   (tid, idx)).fetchone()
                att = (row["attempts"] if row else 0) + 1
                oom = bool(res.get("oom"))
                oom_n = self.oom_tries.get((tid, idx), 0) + 1
                if oom:
                    self.oom_tries[(tid, idx)] = oom_n
                    self.prefer_cpu.add((tid, idx))
                # OOM 也必须有硬上限：GPU 与 CPU 两个池都 OOM 时，旧逻辑会让该 chunk 永远 pending，
                # 整个任务永远不结束。给两次 OOM 机会（第二次已强制 CPU），再失败就判失败。
                if att >= MAX_ATTEMPTS or oom_n >= 2:
                    with db.tx(conn):
                        conn.execute("UPDATE chunks SET state='failed', error=?, attempts=? "
                                     "WHERE task_id=? AND idx=?", (res.get("error", "")[:800], att, tid, idx))
                        db.recompute_counts(conn, tid)
                    self.oom_tries.pop((tid, idx), None)
                    db.log(conn, tid, f"Chunk {idx} 最终失败: {res.get('error')}", "error")
                else:
                    with db.tx(conn):
                        conn.execute("UPDATE chunks SET state='pending', attempts=?, error=? "
                                     "WHERE task_id=? AND idx=?", (att, res.get("error", "")[:800], tid, idx))
                    if oom:
                        db.log(conn, tid, f"Chunk {idx} OOM，改派 CPU 降级", "warn")
        finally:
            conn.close()

    def progress(self, conn, tid: str) -> None:
        row = db.task(conn, tid)
        if not row:
            return
        total = row["n_chunks"] or 1
        done = (row["n_done"] or 0) + (row["n_failed"] or 0)
        p = min(1.0, 0.05 + 0.9 * done / total)
        conn.execute("UPDATE tasks SET progress=?, updated_at=? WHERE id=?", (round(p, 3), db.now(), tid))

    def on_probe(self, res: dict) -> None:
        tid = res["task_id"]
        buf = self.probe_buf.get(tid)
        if res.get("ok") and buf is not None and res.get("lang"):
            buf["langs"].append(res["lang"])
        self.probe_sent.discard((tid, res.get("idx")))

    # ------------------------------------------------------------------ 轮询任务
    def poll(self) -> None:
        conn = db.connect()
        try:
            # 语种兜底：chunk 已经识别出语言但任务表还空（老任务/探测被挤掉）就直接取第一条
            conn.execute(
                "UPDATE tasks SET lang=(SELECT c.lang FROM chunks c "
                "WHERE c.task_id=tasks.id AND c.lang IS NOT NULL AND c.lang<>'' LIMIT 1) "
                "WHERE (lang IS NULL OR lang='') AND EXISTS(SELECT 1 FROM chunks c "
                "WHERE c.task_id=tasks.id AND c.lang IS NOT NULL AND c.lang<>'')")
            # 耗时兜底：有些分支直接 UPDATE status，没经过 db.set_status，这里补 started_at
            conn.execute(
                "UPDATE tasks SET started_at=COALESCE(started_at, updated_at) "
                "WHERE started_at IS NULL AND status IN "
                "('downloading','extracting','segmenting','transcribing','merging','polishing')")
            # 卡死兜底：处理中的 chunk 超过 CHUNK_STUCK_SEC 没人回报（重启把在飞任务打死、worker 崩溃）就重置，
            # 并把「有 pending chunk 但任务已不在转写态」的任务拉回 transcribing，否则它会永远停在 ready。
            n_stuck = conn.execute(
                "UPDATE chunks SET state='pending', error=COALESCE(error, '执行超时重置') "
                "WHERE state='processing' AND started_at IS NOT NULL AND started_at < ?",
                (time.time() - CHUNK_STUCK_SEC,)).rowcount
            n_back = conn.execute(
                "UPDATE tasks SET status='transcribing', updated_at=? "
                "WHERE status IN ('ready','failed','polishing','merging') AND EXISTS("
                "SELECT 1 FROM chunks WHERE task_id=tasks.id AND state='pending')",
                (db.now(),)).rowcount
            if n_stuck or n_back:
                log.warning("恢复卡死 chunk %s 个，拉回转写任务 %s 个", n_stuck, n_back)
            conn.commit()
            rows = conn.execute(
                "SELECT * FROM tasks WHERE status IN "
                "('queued','downloading','extracting','segmenting','transcribing') ORDER BY created_at"
            ).fetchall()
            self.tasks = {r["id"]: dict(r) for r in rows}
            for row in rows:
                self.step_task(conn, dict(row))
            self.sweep_diar(conn)
        finally:
            conn.close()

    def sweep_diar(self, conn) -> None:
        """已出片的任务也要补分离：出厂时 diar 可能还没做完，或容器重启把它打断了。"""
        for r in conn.execute(
                "SELECT id FROM tasks WHERE (diar_state IS NULL OR diar_state='') "
                "AND status IN ('ready','polishing','transcribing') ORDER BY created_at").fetchall():
            self.start_diar(r["id"], conn)
        tids = list(self.diar_parts)
        # 先给每个任务一片，避免小任务排在长任务后面干等
        for tid in tids:
            self.pump_diar(conn, tid, budget=1)
        for tid in tids:
            self.pump_diar(conn, tid)

    def step_task(self, conn, t: dict) -> None:
        tid, status = t["id"], t["status"]
        # --- 媒体阶段：queued->下载, extracting->转 WAV, segmenting->VAD 切片
        if status in ("queued", "downloading", "extracting", "segmenting"):
            # downloading 也要进派发：worker 崩了/超时被 requeue 后没有别的路径把它拉回来。
            # dispatch_media 用 (media, tid, None, stage) 做 in-flight 去重，正常下载中重复调用是空操作。
            if status in ("queued", "downloading"):
                self.dispatch_media(conn, t, "download")
            elif status == "extracting" and t.get("audio_path"):
                self.dispatch_media(conn, t, "extract")
            elif status == "segmenting" and t.get("wav_path"):
                self.dispatch_media(conn, t, "segment")
            return
        if status != "transcribing":
            return

        if not t.get("n_chunks"):
            if not conn.execute("SELECT 1 FROM chunks WHERE task_id=? LIMIT 1", (tid,)).fetchone():
                return  # 切片尚未落库
            with db.tx(conn):
                db.set_status(conn, tid, "failed", error="VAD 未产生任何 Chunk")
            return

        # --- 语种探测
        buf = self.probe_buf.get(tid)
        if buf and len(buf["langs"]) < 3 and time.time() < buf["due"]:
            for i, h in enumerate(buf["handles"]):
                k = (tid, i)
                if k in self.probe_sent or (i < len(buf["langs"]) and False):
                    continue
                # probe 不该被 ASR 饿死：cpu_whisper 满了就借 GPU 的空位（1.2s/30s，很便宜）
                cands = ["cpu", "gpu"] if self.cpu_engine == "sensevoice" else ["cpu_whisper", "gpu"]
                probe_role = next((r for r in cands
                                   if self.pools.get(r) and self.free(r) > 0), None)
                if probe_role is None:
                    break
                self.probe_sent.add(k)
                self.send(probe_role, {"kind": "probe", "task_id": tid, "idx": i, "stage": None,
                                       "shm": h, "engine": self.cpu_engine})
        if buf and (len(buf["langs"]) >= 3 or time.time() >= buf["due"]) and not t.get("lang"):
            self.commit_lang(conn, tid, buf)
            buf["handles"] = []

        # --- 说话人分离（未启动则补发；有积压的 slab 就继续灌给空闲 diar worker）
        if t.get("diar_state") in (None, ""):
            self.start_diar(tid, conn)
        elif tid in self.diar_parts:
            self.pump_diar(conn, tid)

        # --- 派发 Chunk
        # 派发一个 chunk = 整段 wav 读盘 + 写 shared_memory（可达数十 MB）。一次抓 200 个会把
        # 主循环阻塞上百毫秒；只取「池子容量 × 2」个，下一 tick 继续。
        slots = max(4, sum(self.pools.values()) * 2)
        todo = conn.execute("SELECT * FROM chunks WHERE task_id=? AND state='pending' "
                            "ORDER BY idx LIMIT ?", (tid, slots)).fetchall()
        for c in todo:
            c = dict(c)
            role, engine = self.route(t, c)
            if role is None:
                break
            path = c.get("wav_path")
            if not path or not os.path.exists(path):
                with db.tx(conn):
                    conn.execute("UPDATE chunks SET state='failed', error='缺少音频文件' "
                                 "WHERE task_id=? AND idx=?", (tid, c["idx"]))
                    db.recompute_counts(conn, tid)
                continue
            samples = shm.read_wav_float(path)
            handle = shm.put(samples)
            with db.tx(conn):
                conn.execute("UPDATE chunks SET state='processing', started_at=? "
                             "WHERE task_id=? AND idx=?", (db.now(), tid, c["idx"]))
            self.send(role, {"kind": "asr", "task_id": tid, "idx": c["idx"], "stage": None,
                             "shm": handle, "lang": t.get("lang") or None, "engine": engine})
        # --- 合并
        row = db.task(conn, tid)
        if row and row["n_chunks"] and (row["n_done"] + row["n_failed"]) >= row["n_chunks"]:
            if not conn.execute("SELECT 1 FROM chunks WHERE task_id=? AND state IN "
                                "('pending','processing') LIMIT 1", (tid,)).fetchone():
                nf = int(row["n_failed"] or 0)
                if nf:
                    # 全绿才算完成：有分片最终失败就不合并，任务直接判失败（可人工重跑失败片）
                    if row["status"] not in ("failed", "ready", "archived"):
                        with db.tx(conn):
                            db.set_status(conn, tid, "failed",
                                          error=f"{nf}/{row['n_chunks']} 个分片最终失败")
                        db.log(conn, tid, f"{nf} 个分片最终失败，任务未完成", "error")
                else:
                    self.start_merge(tid)

    def commit_lang(self, conn, tid: str, buf: dict) -> None:
        langs = [x for x in buf["langs"] if x]
        lang = ""
        if langs:
            lang = max(set(langs), key=langs.count)
            if langs.count(lang) < 2 and len(langs) == 3:
                lang = lang if langs.count(lang) >= 1 else ""
        with db.tx(conn):
            conn.execute("UPDATE tasks SET lang=?, lang_conf=? WHERE id=?",
                         (lang, len(langs) / 3.0 if langs else 0, tid))
        for h in buf.get("handles") or []:
            shm.drop(h)
        buf["handles"] = []
        db.log(conn, tid, f"语种判定: {lang or 'auto'} ({langs})")

    def dispatch_media(self, conn, t: dict, stage: str) -> None:
        tid = t["id"]
        key = ("media", tid, None, stage)
        if key in self.inflight or self.free("media") <= 0:
            return
        payload = {"kind": "media", "task_id": tid, "idx": None, "stage": stage}
        if stage == "download":
            payload.update({"url": t["url"], "platform": t.get("platform")})
            conn.execute("UPDATE tasks SET status='downloading', updated_at=? WHERE id=?",
                         (db.now(), tid))
        elif stage == "extract":
            payload["audio"] = t["audio_path"]
        else:
            payload["wav"] = t["wav_path"]
        self.send("media", payload)

    # ------------------------------------------------------------------ 路由
    def route(self, t: dict, c: dict) -> tuple[str | None, str]:
        lang = (t.get("lang") or c.get("lang") or "")
        dur = float(c.get("duration") or 0)
        forced = (t["id"], c["idx"]) in self.prefer_cpu
        gpu_busy = self.gpu_backlog() >= (self.pools.get("gpu", 1) + self.watermark())
        gpu_ok = bool(self.gpu) or not self.pynvml
        vram_ok = self.vram_free_mb() > self.vram_reserve()
        # 任务级引擎档位：accurate 只认 GPU large-v3（拿不到就排队等），
        # fast 只走 CPU（turbo int8 / SenseVoice），auto 用下面的均衡策略。
        _o = t.get("opts") or "{}"
        if not isinstance(_o, dict):
            try:
                _o = json.loads(_o)
            except Exception:
                _o = {}
        quality = str(_o.get("asr") or "auto").lower()
        if quality not in ("fast", "accurate"):
            quality = "auto"

        def take(role: str) -> bool:
            return self.free(role) > 0

        if quality == "accurate":
            # gpu 上要 large-v3（worker 懒加载），拿不到位子就排队等；实在不行才退 CPU turbo
            big = "whisper-large"
            if forced:
                return ("gpu", big) if take("gpu") else (None, big)
            if gpu_ok and vram_ok and not gpu_busy and take("gpu"):
                return "gpu", big
            if gpu_ok and vram_ok and take("gpu"):
                return "gpu", big
            if not gpu_ok and take("cpu_whisper"):
                return "cpu_whisper", "whisper"
            return None, big

        if quality == "fast":
            # SenseVoice 只擅长中文（英文会丢词/串行），非中文语言一律走 CPU turbo。
            # 注意 "cpu" 池加载的是哪一个引擎由 cpu_engine 决定：sensevoice 模式下它没有 whisper，
            # 把 whisper 任务派过去会报「该 worker 未加载 Whisper」（实测于英文任务）。
            eng = "sensevoice" if (self.cpu_engine == "sensevoice" and lang in ("zh", "yue", "")) else "whisper"
            if take("cpu_whisper"):
                return "cpu_whisper", "whisper"
            if eng == "sensevoice" and take("cpu"):
                return "cpu", eng
            if eng == "whisper" and self.cpu_engine != "sensevoice" and take("cpu"):
                return "cpu", "whisper"
            return None, eng

        # 默认同族策略：中英与小语种都走 faster-whisper（GPU turbo / CPU int8），
        # 保证两条链的 tokenizer 与基线一致；SenseVoice 仅作为可选的中文加速实验开关。
        if self.cpu_engine != "sensevoice":
            eng = "whisper"
            if forced:
                return ("cpu_whisper", eng) if take("cpu_whisper") else (None, eng)
            if gpu_ok and vram_ok and not gpu_busy and take("gpu"):
                return "gpu", eng
            if take("cpu_whisper"):
                return "cpu_whisper", eng
            if gpu_ok and vram_ok and take("gpu"):
                return "gpu", eng
            return None, eng

        if lang in ("zh", "yue", ""):
            # SenseVoice 只用于中文；英文走 GPU turbo / CPU int8 的 whisper 链
            eng = "sensevoice"
            if forced:
                return ("cpu", eng) if take("cpu") else (None, eng)
            if dur < 10.0 and take("cpu"):
                return "cpu", eng
            if gpu_ok and vram_ok and not gpu_busy and take("gpu") and dur >= 10.0:
                return "gpu", "whisper"
            if take("cpu"):
                return "cpu", eng
            if gpu_ok and vram_ok and take("gpu"):
                return "gpu", "whisper"
            if take("cpu_whisper"):
                return "cpu_whisper", "whisper"
            return None, eng
        # 小语种：Whisper
        eng = "whisper"
        if forced:
            return ("cpu_whisper", eng) if take("cpu_whisper") else (None, eng)
        if gpu_ok and vram_ok and not gpu_busy and take("gpu"):
            return "gpu", eng
        if take("cpu_whisper"):
            return "cpu_whisper", eng
        if gpu_ok and vram_ok and take("gpu"):
            return "gpu", eng
        return None, eng

    # ------------------------------------------------------------------ 合并 + LLM
    def start_merge(self, tid: str) -> None:
        conn = db.connect()
        try:
            row = db.task(conn, tid)
            if not row or row["status"] in ("merging", "polishing", "ready", "archived", "failed"):
                return
            t = dict(row)
            with db.tx(conn):
                conn.execute("UPDATE tasks SET status='merging', progress=0.96, updated_at=? WHERE id=?",
                             (db.now(), tid))
            chunks = [dict(r) for r in conn.execute(
                "SELECT * FROM chunks WHERE task_id=? ORDER BY idx", (tid,))]
            diar = json.loads(t["diar"]) if t.get("diar") else []
            labels = merge.assign_speakers(chunks, diar)
            for c in chunks:
                c["speaker"] = labels.get(c["idx"])
            if labels:
                with db.tx(conn):
                    for _idx, _spk in labels.items():
                        conn.execute("UPDATE chunks SET speaker=? WHERE task_id=? AND idx=?",
                                     (_spk, tid, _idx))
            opts = json.loads(t.get("opts") or "{}")
            self.write_exports(t, chunks, "", conn)
            if opts.get("llm") or opts.get("translate"):
                with db.tx(conn):
                    conn.execute("UPDATE tasks SET status='polishing', updated_at=? WHERE id=?",
                                 (db.now(), tid))
                self.llm_pool.submit(self.do_llm, dict(t), chunks, opts)
            else:
                with db.tx(conn):
                    conn.execute("UPDATE tasks SET status='ready', progress=1, finished_at=?, "
                                 "updated_at=? WHERE id=?", (db.now(), db.now(), tid))
                db.log(conn, tid, "合并完成")
        except Exception:
            log.exception("合并失败 %s", tid)
            with db.tx(conn):
                db.set_status(conn, tid, "failed", error="合并失败")
        finally:
            conn.close()

    def write_polish(self, t: dict, chunks: list[dict], diar: list[dict],
                     conn=None) -> None:
        """按当前说话人标签重写润色版（tasks.polish 存的已是润色后的句子表）。

        润色在 diar 完成前就可能跑完，那时写出的 *.polish.md 没有说话人段头；
        diar 回填后必须重排一次，否则两份导出对不上。
        """
        raw = t.get("polish")
        if not raw:
            return
        try:
            pol = json.loads(raw) if isinstance(raw, str) else list(raw)
        except Exception:
            log.warning("润色句表解析失败 %s", t.get("id"))
            return
        if not pol:
            return
        # 润色句表可能是 diar 完成前生成的（speaker 为空/旧的局部 id）。
        # 用最终的句表（tasks.sentences）按 start 对齐一次，否则段头会写成「说话人不确定」。
        try:
            fresh = t.get("sentences")
            if isinstance(fresh, str):
                fresh = json.loads(fresh)
            if fresh:
                by_start = {}
                for x in fresh:
                    try:
                        by_start[round(float(x["start"]), 1)] = x.get("speaker") or ""
                    except Exception:
                        continue
                for p in pol:
                    try:
                        sp = by_start.get(round(float(p["start"]), 1))
                    except Exception:
                        continue
                    p["speaker"] = sp or ""
        except Exception:
            log.debug("润色版说话人对齐失败 %s", t.get("id"))
        try:
            md = merge.build_markdown(t, chunks, "", diar, pol)
            (task_dir(t["id"]) / "transcript.polish.md").write_text(md, encoding="utf-8")
            (EXPORT_DIR / f"{t['id']}.polish.md").write_text(md, encoding="utf-8")
        except Exception:
            log.exception("润色版重写失败 %s", t.get("id"))

    def write_exports(self, t: dict, chunks: list[dict], summary: str, conn=None,
                      sents: list[dict] | None = None) -> None:
        """句子层 -> md/json/srt。句子表同时落库（tasks.sentences），校对台直接读。"""
        d = task_dir(t["id"])
        raw = t.get("diar")
        diar: list[dict] = []
        if raw:
            try:
                diar = json.loads(raw) if isinstance(raw, str) else list(raw)
            except Exception:
                diar = []
        try:
            if not sents:
                sents = merge.build_sentences(chunks, diar)
            (d / "transcript.md").write_text(
                merge.build_markdown(t, chunks, summary, diar, sents), encoding="utf-8")
            (d / "transcript.json").write_text(
                merge.build_json(t, chunks, summary, diar, sents), encoding="utf-8")
            (d / "transcript.srt").write_text(
                merge.build_srt(chunks, diar, sents), encoding="utf-8")
            if conn is not None:
                conn.execute("UPDATE tasks SET sentences=? WHERE id=?",
                             (json.dumps(sents, ensure_ascii=False), t["id"]))
            for ext in ("md", "json", "srt"):
                src = d / f"transcript.{ext}"
                dst = EXPORT_DIR / f"{t['id']}.{ext}"
                dst.write_bytes(src.read_bytes())
        except Exception:
            log.exception("导出失败 %s", t["id"])

    def do_llm(self, t: dict, chunks: list[dict], opts: dict) -> None:
        tid = t["id"]
        raw = t.get("diar")
        try:
            diar = json.loads(raw) if isinstance(raw, str) else list(raw or [])
        except Exception:
            diar = []
        sents = merge.build_sentences(chunks, diar)
        text = "\n".join((c.get("text") or "").strip() for c in chunks if (c.get("text") or "").strip())
        summary = ""
        pol_sents: list[dict] = []
        llm_err = ""
        try:
            if opts.get("llm") and sents:
                # 句级润色：句数与时间不变，只改文字；结果写润色版，句子表仍存 ASR 原文供校对
                # 平台字幕时间轴可能偏移，只作为每句的纠错参考（ASR 仍是断句基准）
                refs = _sentence_refs(tid, t, chunks, sents)
                n_ref = sum(1 for r in refs if r)
                new_texts, bad = llm.polish_sentences([s["text"] for s in sents], tid, refs=refs)
                pol = [dict(s, text=nt) for s, nt in zip(sents, new_texts)]
                pol_sents = pol
                polished = merge.build_markdown(t, chunks, "", diar, pol)
                text = "\n".join(s["text"] for s in pol)
                (task_dir(tid) / "transcript.polish.md").write_text(polished, encoding="utf-8")
                (EXPORT_DIR / f"{tid}.polish.md").write_text(polished, encoding="utf-8")
                log.info("句级润色完成 %s：%d 句（%d 句带字幕参考），%d 个窗口保底",
                         tid, len(pol), n_ref, bad)
            elif opts.get("llm"):
                polished = llm.polish(text, tid)
                if polished.strip():
                    text = polished  # 无句子表时退回整篇润色
                    (task_dir(tid) / "transcript.polish.md").write_text(
                        polished, encoding="utf-8")
                    (EXPORT_DIR / f"{tid}.polish.md").write_text(polished, encoding="utf-8")
            if opts.get("translate"):
                tr = llm.translate(text, opts["translate"], tid)
                t["translated"] = tr
                (task_dir(tid) / f"transcript.{opts['translate']}.md").write_text(tr, encoding="utf-8")
            summary = llm.summarize(text, tid) if opts.get("llm") else ""
        except Exception as e:  # noqa: BLE001
            # 润色/翻译失败不该让整篇任务失败，但必须留下痕迹：UI 的 events 里能看到原因。
            llm_err = f"{type(e).__name__}: {e}"[:500]
            log.exception("LLM 后处理失败 %s", tid)
        conn = db.connect()
        try:
            with db.tx(conn):
                # polish 落库：diar 迟到时 apply_diar 要靠它重写带说话人标签的润色版
                conn.execute("UPDATE tasks SET summary=?, status='ready', progress=1, "
                             "finished_at=?, updated_at=?, polish=COALESCE(?, polish) WHERE id=?",
                             (summary, db.now(), db.now(),
                              json.dumps(pol_sents, ensure_ascii=False) if pol_sents else None, tid))
            if llm_err:
                db.log(conn, tid, f"后处理有错（已保底原文）: {llm_err}", "error")
            db.log(conn, tid, "后处理完成" if summary else "后处理完成（无摘要）")
            fresh = dict(db.task(conn, tid) or {})
            chunks2 = [dict(r) for r in conn.execute(
                "SELECT * FROM chunks WHERE task_id=? ORDER BY idx", (tid,))]
            self.write_exports(fresh, chunks2, summary, conn)
        finally:
            conn.close()

    # ------------------------------------------------------------------ 超时 + 心跳
    def check_timeouts(self) -> None:
        now = time.time()
        for key, job in list(self.inflight.items()):
            if now - job["sent_at"] < JOB_TIMEOUT_SEC:
                continue
            log.warning("任务超时 %s", key)
            self.inflight.pop(key, None)
            h = job.get("shm")
            if h:
                shm.drop(h)
            kind = job.get("kind")
            if kind == "asr":
                tid, idx = job.get("task_id"), job.get("idx")
                conn = db.connect()
                try:
                    with db.tx(conn):
                        conn.execute("UPDATE chunks SET state='failed', error='超时' "
                                     "WHERE task_id=? AND idx=?", (tid, idx))
                        db.recompute_counts(conn, tid)
                finally:
                    conn.close()
            elif kind == "media":
                # 下载/切片超时：把状态退回可重新派发的阶段，否则任务永远停在 downloading
                back = {"download": "queued", "extract": "extracting",
                        "segment": "segmenting"}.get(job.get("stage"))
                if back:
                    conn = db.connect()
                    try:
                        with db.tx(conn):
                            conn.execute("UPDATE tasks SET status=? WHERE id=?",
                                         (back, job.get("task_id")))
                    finally:
                        conn.close()
            elif kind == "diar":
                st = self.diar_parts.get(job.get("task_id"))
                if st and job.get("start") is not None:
                    st["todo"].insert(0, [job["start"], job["end"]])

    def heartbeat(self) -> None:
        conn = db.connect()
        try:
            pending = conn.execute("SELECT COUNT(*) n FROM chunks WHERE state='pending'").fetchone()["n"]
            processing = conn.execute("SELECT COUNT(*) n FROM chunks WHERE state='processing'").fetchone()["n"]
            failed = conn.execute("SELECT COUNT(*) n FROM chunks WHERE state='failed'").fetchone()["n"]
        finally:
            conn.close()
        data = {
            "ts": time.time(),
            "workers": {r: len(v) for r, v in self.procs.items()},
            "alive": {r: sum(1 for p in v if p.is_alive()) for r, v in self.procs.items()},
            "inflight": {r: self.busy(r) for r in self.pools},
            "pools": dict(self.pools),
            "queues": {"chunks_pending": pending, "chunks_processing": processing,
                       "chunks_failed": failed, "gpu_backlog": self.gpu_backlog()},
            "gpu": {"name": self.gpu_name, "free_mb": self.vram_free_mb()} if self.gpu else None,
        }
        path = STATE_DIR / "master.json"
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(path)
        except Exception:
            pass

    # ------------------------------------------------------------------ 主循环
    def run(self) -> None:
        for role, n in self.pools.items():
            if n > 0:
                self.spawn(role, n)
        log.info("master 启动，池配置 %s", self.pools)
        while not self.stop:
            self.drain()
            self.check_timeouts()
            self.supervise()
            now = time.time()
            if now - self.t_last_rt >= 2.0:
                self.t_last_rt = now
                try:
                    self.reload_runtime()
                except Exception:
                    log.exception("热调失败")
            if now - self.t_last_db >= DB_POLL:
                self.t_last_db = now
                try:
                    self.poll()
                except Exception:
                    log.exception("轮询失败")
            if now - self.t_last_hb >= HEARTBEAT:
                self.t_last_hb = now
                self.heartbeat()
            time.sleep(TICK)

    def shutdown(self) -> None:
        self.stop = True
        for role, lst in self.procs.items():
            for p in lst:
                try:
                    self.queues[role].put(None)
                except Exception:
                    pass
        for role, lst in self.procs.items():
            for p in lst:
                p.join(timeout=3)
                if p.is_alive():
                    p.terminate()
        self.llm_pool.shutdown(wait=False)


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] master: %(message)s")
    m = Master()

    def _stop(*_):
        m.shutdown()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        m.run()
    finally:
        m.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
