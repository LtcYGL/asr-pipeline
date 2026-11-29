"""HTTP API（v3）。所有状态读写都走 SQLite；master 进程负责干活。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from pathlib import Path

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

from .. import __version__, db
from ..config import (COOKIES_FILE, CPU_WHISPER_DIR, DATA_DIR, EXPORT_DIR, MEDIA_DIR, MODELS_DIR,
                      OLLAMA_URL, SSE_INTERVAL, STATE_DIR, WHISPER_DIR, WHISPER_TURBO_DIR,
                      task_dir)
from ..pipeline import cookies as ck
from ..pipeline import merge, providers, rtsettings
from ..pipeline import urls as urlmod
from ..pipeline.media import parse_subs

router = APIRouter(prefix="/api")

STATUSES = {"queued", "downloading", "extracting", "segmenting", "transcribing",
            "merging", "polishing", "ready", "failed", "archived"}


def conn():
    return db.connect()


def task_dict(r) -> dict:
    d = dict(r)
    d["opts"] = json.loads(d.get("opts") or "{}")
    return d


def heat_states(c, tids: list) -> dict:
    """任务台迷你热力图用的 chunk 状态串（每任务一串）。
    p=待处理(首次) r=待处理(重试) b=处理中 d=完成 f=失败"""
    ids = [t for t in tids if t][:200]
    if not ids:
        return {}
    q = ",".join("?" * len(ids))
    rs = c.execute(f"SELECT task_id, idx, state, attempts FROM chunks "
                   f"WHERE task_id IN ({q}) ORDER BY task_id, idx", ids).fetchall()
    out: dict = {}
    for r in rs:
        st = r["state"]
        if st == "pending":
            ch = "r" if (r["attempts"] or 0) > 0 else "p"
        else:
            ch = {"processing": "b", "done": "d", "failed": "f"}.get(st, "p")
        out.setdefault(r["task_id"], []).append(ch)
    return {k: "".join(v) for k, v in out.items()}


def chunk_lite(r) -> dict:
    d = dict(r)
    text = d.pop("text", None) or ""
    d["text_preview"] = text[:200]
    d.pop("error", None) if d.get("state") != "failed" else None
    return d


def get_task_or_404(c, tid: str) -> dict:
    row = db.task(c, tid)
    if not row:
        raise HTTPException(404, "任务不存在")
    return task_dict(row)


# ------------------------------------------------------------------ 任务
@router.post("/tasks")
def create_tasks(body: dict = Body(...)):
    """批量投递：先清洗链接（去跟踪参数 / b23 短链 / 取 BV），同一链接不重复入队。"""
    raw = [u.strip() for u in (body.get("urls") or []) if u and str(u).strip()]
    if not raw:
        raise HTTPException(400, "urls 为空")
    opts = body.get("options") or {}
    # asr 档位：auto（默认，按池空闲自动均衡）/ fast（CPU 优先）/ accurate（GPU large-v3 优先）
    q = str(opts.get("asr") or "auto").lower()
    clean = {"translate": opts.get("translate") or None,
             "diarize": bool(opts.get("diarize", True)),
             "llm": bool(opts.get("llm", True)),
             "asr": q if q in ("fast", "accurate") else "auto"}
    created, skipped = [], []
    c = conn()
    try:
        existing = {r["url"] for r in c.execute(
            "SELECT url FROM tasks WHERE status!='archived'").fetchall()}
        # 同一批一次连接一个事务：原来每个链接要开 3 次连接
        with db.tx(c):
            for u in raw[:50]:
                cu = urlmod.canonicalize(u)
                if not cu.startswith("http"):
                    skipped.append({"url": u, "reason": "无法识别的链接"})
                    continue
                if not urlmod.is_supported(cu):
                    skipped.append({"url": u, "reason": "只支持 B 站 / YouTube 链接"})
                    continue
                if cu in existing:
                    skipped.append({"url": cu, "reason": "任务已存在"})
                    continue
                tid = db.new_task(cu, clean, conn=c)
                existing.add(cu)
                created.append(tid)
                db.log(c, tid, f"任务入队: {cu}" + ("" if cu == u else f"（原链接 {u}）"))
    finally:
        c.close()
    return {"created": created, "skipped": skipped}


@router.get("/tasks")
def list_tasks(limit: int = Query(100, ge=1, le=500)):
    c = conn()
    try:
        rows = c.execute("SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        tasks = [task_dict(r) for r in rows]
        heat = heat_states(c, [t["id"] for t in tasks])
        for t in tasks:
            t["cks"] = heat.get(t["id"], "")
        return {"tasks": tasks}
    finally:
        c.close()


@router.get("/tasks/{tid}")
def get_task(tid: str):
    c = conn()
    try:
        t = get_task_or_404(c, tid)
        t["usage"] = db.usage_of(c, tid)
        t["diar_segments"] = len(json.loads(t.get("diar") or "[]")) if t.get("diar") else 0
        rows = c.execute("SELECT * FROM chunks WHERE task_id=? ORDER BY idx", (tid,)).fetchall()
        return {"task": t, "chunks": [chunk_lite(r) for r in rows], "usage": t["usage"]}
    finally:
        c.close()


@router.get("/tasks/{tid}/sentences")
def get_sentences(tid: str, rebuild: int = 0):
    """句子表（句级时间 + 说话人）。老任务没落库时现场生成并写回，不重跑 ASR。"""
    c = conn()
    try:
        t = get_task_or_404(c, tid)
        raw = t.get("sentences")
        if raw and not rebuild:
            return {"sentences": json.loads(raw)}
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM chunks WHERE task_id=? ORDER BY idx", (tid,))]
        diar = json.loads(t.get("diar") or "[]") if t.get("diar") else []
        labels = merge.assign_speakers(rows, diar)
        for r in rows:
            r["speaker"] = labels.get(r["idx"], r.get("speaker"))
        sents = merge.build_sentences(rows, diar)
        with db.tx(c):
            c.execute("UPDATE tasks SET sentences=? WHERE id=?",
                      (json.dumps(sents, ensure_ascii=False), tid))
        return {"sentences": sents}
    finally:
        c.close()


@router.api_route("/tasks/{tid}/sentences/{i}", methods=["PUT", "PATCH"])
def update_sentence(tid: str, i: int, body: dict = Body(...)):
    """手工改一句的说话人 / 文本，并就地刷新导出（不重跑 ASR、不重写 chunk）。"""
    c = conn()
    try:
        t = get_task_or_404(c, tid)
        raw = t.get("sentences")
        if not raw:
            raise HTTPException(409, "句子表尚未生成")
        sents = json.loads(raw)
        hit = next((s for s in sents if int(s.get("i", -1)) == i), None)
        if hit is None:
            raise HTTPException(404, "句子不存在")
        if "speaker" in body:
            hit["speaker"] = str(body["speaker"] or "")[:40]
            hit["ambiguous"] = False
        if "text" in body:
            hit["text"] = str(body["text"])[:20000]
        with db.tx(c):
            c.execute("UPDATE tasks SET sentences=? WHERE id=?",
                      (json.dumps(sents, ensure_ascii=False), tid))
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM chunks WHERE task_id=? ORDER BY idx", (tid,))]
        diar = json.loads(t.get("diar") or "[]") if t.get("diar") else []
        d = task_dir(tid)
        summary = t.get("summary") or ""
        try:
            d.mkdir(parents=True, exist_ok=True)
            (d / "transcript.md").write_text(
                merge.build_markdown(t, rows, summary, diar, sents), encoding="utf-8")
            (d / "transcript.json").write_text(
                merge.build_json(t, rows, summary, diar, sents), encoding="utf-8")
            (d / "transcript.srt").write_text(
                merge.build_srt(rows, diar, sents), encoding="utf-8")
            for ext in ("md", "json", "srt"):
                (EXPORT_DIR / f"{tid}.{ext}").write_bytes((d / f"transcript.{ext}").read_bytes())
        except OSError:
            pass
        return {"ok": True, "sentence": hit}
    finally:
        c.close()


@router.post("/tasks/{tid}/speakers/merge")
def merge_speakers(tid: str, body: dict = Body(...)):
    """把 from 说话人并入 to：改写 diar 的聚类 id，随后重算 chunk 标签、句子与导出。"""
    src = str(body.get("from") or "").strip()
    dst = str(body.get("to") or "").strip()
    if not src or not dst:
        raise HTTPException(400, "需要 from 与 to")
    if src == dst:
        raise HTTPException(400, "不能并入自己")
    c = conn()
    try:
        t = get_task_or_404(c, tid)
        diar = json.loads(t.get("diar") or "[]")
        if not diar:
            raise HTTPException(409, "说话人分离尚未完成")
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM chunks WHERE task_id=? ORDER BY idx", (tid,))]
        inv = {v: k for k, v in merge.label_map(rows, diar).items()}
        a, b = inv.get(src), inv.get(dst)
        if a is None or b is None:
            raise HTTPException(404, "说话人不存在")
        for s in diar:
            if s.get("speaker") == a:
                s["speaker"] = b
        labels = merge.assign_speakers(rows, diar)
        for r in rows:
            r["speaker"] = labels.get(r["idx"])
        sents = merge.build_sentences(rows, diar)
        # diar / chunk 标签 / 句子表一次事务落库：原来三个独立事务，中途失败会留下不一致状态
        with db.tx(c):
            c.execute("UPDATE tasks SET diar=?, sentences=?, updated_at=? WHERE id=?",
                      (json.dumps(diar, ensure_ascii=False),
                       json.dumps(sents, ensure_ascii=False), db.now(), tid))
            for r in rows:
                c.execute("UPDATE chunks SET speaker=? WHERE task_id=? AND idx=?",
                          (r["speaker"], tid, r["idx"]))
        d = task_dir(tid)
        summary = t.get("summary") or ""
        try:
            d.mkdir(parents=True, exist_ok=True)
            (d / "transcript.md").write_text(
                merge.build_markdown(t, rows, summary, diar, sents), encoding="utf-8")
            (d / "transcript.json").write_text(
                merge.build_json(t, rows, summary, diar, sents), encoding="utf-8")
            (d / "transcript.srt").write_text(
                merge.build_srt(rows, diar, sents), encoding="utf-8")
            for ext in ("md", "json", "srt"):
                (EXPORT_DIR / f"{tid}.{ext}").write_bytes((d / f"transcript.{ext}").read_bytes())
        except OSError:
            pass
        return {"ok": True, "merged": f"{src} -> {dst}", "sentences": sents,
                "speakers": sorted(set(merge.label_map(rows, diar).values()))}
    finally:
        c.close()


@router.get("/tasks/{tid}/chunks")
def get_chunks(tid: str, full: int = 0):
    c = conn()
    try:
        rows = c.execute("SELECT * FROM chunks WHERE task_id=? ORDER BY idx", (tid,)).fetchall()
        if full:
            return {"chunks": [dict(r) for r in rows]}
        return {"chunks": [chunk_lite(r) for r in rows]}
    finally:
        c.close()


@router.api_route("/tasks/{tid}/chunks/{idx}", methods=["PUT", "PATCH"])
def update_chunk(tid: str, idx: int, body: dict = Body(...)):
    c = conn()
    try:
        get_task_or_404(c, tid)
        sets, args = [], []
        if "text" in body:
            sets.append("text=?")
            args.append(str(body["text"])[:20000])
        if "speaker" in body:
            sets.append("speaker=?")
            args.append(str(body["speaker"])[:40])
        if not sets:
            raise HTTPException(400, "没有可更新字段")
        args += [tid, idx]
        with db.tx(c):
            n = c.execute(f"UPDATE chunks SET {', '.join(sets)} WHERE task_id=? AND idx=?", args).rowcount
            if n and "text" in body:
                # 句子表是从 chunk 文本派生的，正文一改就必须失效，否则 /sentences 会返回旧内容
                c.execute("UPDATE tasks SET sentences=NULL, updated_at=? WHERE id=?", (db.now(), tid))
        if not n:
            raise HTTPException(404, "Chunk 不存在")
        return {"ok": True, "updated": n}
    finally:
        c.close()


@router.delete("/tasks/{tid}")
def delete_task(tid: str):
    c = conn()
    try:
        get_task_or_404(c, tid)
        with db.tx(c):
            c.execute("DELETE FROM chunks WHERE task_id=?", (tid,))
            c.execute("DELETE FROM tasks WHERE id=?", (tid,))
        # 任务删除是不可逆的，暂存媒体也一并清掉，避免磁盘泄漏
        shutil.rmtree(MEDIA_DIR / tid, ignore_errors=True)
        # 说话人分离的断点/缓存报告同样按 tid 存盘，删任务时一并清，否则留下孤儿文件
        for p in ((STATE_DIR / "diar" / f"{tid}.partial.json"),
                  (STATE_DIR / "diar" / f"{tid}.json")):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        return {"ok": True}
    finally:
        c.close()


@router.post("/tasks/{tid}/review")
def review(tid: str, body: dict = Body(default={})):
    """验收完成：清掉暂存媒体（音频/Chunk），保留导出文本。"""
    c = conn()
    try:
        get_task_or_404(c, tid)
        archived = bool(body.get("archived", True))
        if not archived:
            return {"ok": True}
        removed = 0
        d = MEDIA_DIR / tid
        if d.exists():
            for p in d.rglob("*"):
                if p.is_file():
                    try:
                        p.unlink()
                        removed += 1
                    except OSError:
                        pass
            for p in sorted(d.rglob("*"), reverse=True):
                if p.is_dir():
                    try:
                        p.rmdir()
                    except OSError:
                        pass
        with db.tx(c):
            c.execute("UPDATE tasks SET review_done=1, status='archived', updated_at=? WHERE id=?",
                      (db.now(), tid))
            c.execute("UPDATE chunks SET wav_path=NULL WHERE task_id=?", (tid,))
            db.log(c, tid, f"验收完成，清理 {removed} 个暂存文件")
        return {"ok": True, "removed": removed}
    finally:
        c.close()


@router.post("/tasks/{tid}/retry")
def retry(tid: str, body: dict = Body(default={})):
    c = conn()
    try:
        t = get_task_or_404(c, tid)
        stage = body.get("stage")
        idx = body.get("chunk_idx")
        with db.tx(c):
            if idx is not None:
                c.execute("UPDATE chunks SET state='pending', attempts=0, error=NULL "
                          "WHERE task_id=? AND idx=?", (tid, idx))
                db.recompute_counts(c, tid)
                c.execute("UPDATE tasks SET status='transcribing', error=NULL, finished_at=NULL, "
                          "updated_at=? WHERE id=?", (db.now(), tid))
            elif stage == "all" or not stage:
                have_media = any(
                    t.get(k) and os.path.exists(t[k]) for k in ("wav_path", "audio_path"))
                if have_media:
                    c.execute("UPDATE chunks SET state='pending', attempts=0, error=NULL "
                              "WHERE task_id=? AND state!='done'", (tid,))
                    db.recompute_counts(c, tid)
                    c.execute("UPDATE tasks SET status='transcribing', error=NULL, progress=0.05, "
                              "finished_at=NULL, updated_at=? WHERE id=?", (db.now(), tid))
                else:
                    # 媒体文件已不存在（首次下载失败 / 验收时已清理），必须从下载重来，
                    # 否则会停在 transcribing 而没有任何 Chunk 可派。
                    c.execute("DELETE FROM chunks WHERE task_id=?", (tid,))
                    c.execute("UPDATE tasks SET status='queued', error=NULL, progress=0.0, "
                              "audio_path=NULL, wav_path=NULL, sub_path=NULL, lang=NULL, "
                              "summary=NULL, diar=NULL, diar_state='', n_chunks=0, n_done=0, "
                              "n_failed=0, started_at=NULL, finished_at=NULL, updated_at=? "
                              "WHERE id=?", (db.now(), tid))
            elif stage in ("download", "extract", "segment"):
                c.execute("UPDATE tasks SET status='queued', error=NULL, started_at=NULL, "
                          "finished_at=NULL, updated_at=? WHERE id=?", (db.now(), tid))
            elif stage == "llm":
                # 交给 master 的 start_merge 重新走一遍合并+LLM：
                # 若直接置 merging，start_merge 会因状态已合并而跳过，任务永久卡住。
                c.execute("UPDATE tasks SET status='transcribing', progress=0.95, error=NULL, "
                          "finished_at=NULL, updated_at=? WHERE id=?", (db.now(), tid))
            elif stage == "diar":
                # 重跑说话人分离：清掉缓存 embedding，master 的 sweep_diar 会重新派片
                try:
                    (STATE_DIR / "diar" / f"{tid}.json").unlink()
                except OSError:
                    pass
                c.execute("UPDATE tasks SET diar_state='', diar=NULL, updated_at=? WHERE id=?",
                          (db.now(), tid))
                c.execute("UPDATE chunks SET speaker=NULL WHERE task_id=?", (tid,))
        return {"ok": True}
    finally:
        c.close()


@router.get("/tasks/{tid}/export")
def export(tid: str, fmt: str = Query("md")):
    fmt = fmt if fmt in ("md", "json", "srt", "polish") else "md"
    c = conn()
    try:
        t = get_task_or_404(c, tid)
    finally:
        c.close()
    p = EXPORT_DIR / (f"{tid}.polish.md" if fmt == "polish" else f"{tid}.{fmt}")
    if fmt == "polish" and not p.exists():
        # 润色版由 LLM 后处理生成（master.write_exports 写 *.polish.md）；
        # 还没生成时给原文，且**不落盘**——落盘会占住 *.polish.md，
        # LLM 完成后用户仍看到未润色的旧文件
        c = conn()
        try:
            rows = [dict(r) for r in c.execute(
                "SELECT * FROM chunks WHERE task_id=? ORDER BY idx", (tid,))]
        finally:
            c.close()
        txt = "\n".join((r.get("text") or "").strip() for r in rows)
        return Response(content=txt, media_type="text/markdown",
                        headers={"Content-Disposition": f'attachment; filename="{tid}.polish.md"'})
    if fmt != "polish":
        # 句子级导出：每次按当前 DB 现场生成（句表/校对改动立即生效），不读旧缓存
        c = conn()
        try:
            rows = [dict(r) for r in c.execute(
                "SELECT * FROM chunks WHERE task_id=? ORDER BY idx", (tid,))]
            t2 = dict(t)
            diar = json.loads(t2.get("diar") or "[]") if t2.get("diar") else []
            labels = merge.assign_speakers(rows, diar)
            for r in rows:
                r["speaker"] = labels.get(r["idx"])
            sents = json.loads(t2["sentences"]) if t2.get("sentences") else None
            if not sents:
                sents = merge.build_sentences(rows, diar)
                with db.tx(c):
                    c.execute("UPDATE tasks SET sentences=? WHERE id=?",
                              (json.dumps(sents, ensure_ascii=False), tid))
            txt = {"md": merge.build_markdown(t2, rows, t.get("summary") or "", diar, sents),
                   "json": merge.build_json(t2, rows, t.get("summary") or "", diar, sents),
                   "srt": merge.build_srt(rows, diar, sents)}[fmt]
            EXPORT_DIR.mkdir(parents=True, exist_ok=True)
            p.write_text(txt, encoding="utf-8")
        finally:
            c.close()
    media = {"md": "text/markdown", "json": "application/json", "srt": "text/plain",
             "polish": "text/markdown"}[fmt]
    return FileResponse(str(p), media_type=media, filename=f"{tid}.{fmt}")


@router.get("/tasks/{tid}/subs")
def subs(tid: str):
    c = conn()
    try:
        t = get_task_or_404(c, tid)
        cues = parse_subs(t.get("sub_path"))
        rows = [dict(r) for r in c.execute(
            "SELECT idx,offset,duration,text FROM chunks WHERE task_id=? ORDER BY idx", (tid,))]
        return {"auto_sub": cues, "asr": rows, "asr_srt": merge.build_srt(rows)}
    finally:
        c.close()


# ------------------------------------------------------------------ 音频（支持 Range）
_CHUNK_STREAM = 256 * 1024


def _iter_file(path: Path, start: int, end: int):
    """按块读文件（4h 的 wav 有 1.7GB，不能整段进内存）。"""
    remain = end - start + 1
    with path.open("rb") as f:
        f.seek(start)
        while remain > 0:
            buf = f.read(min(_CHUNK_STREAM, remain))
            if not buf:
                break
            remain -= len(buf)
            yield buf


def _range_response(path: Path, request: Request) -> Response:
    size = path.stat().st_size
    rng = request.headers.get("range")
    if not rng or not rng.startswith("bytes="):
        # 浏览器整段播放走这里：交给 FileResponse 流式发送并用 sendfile
        return FileResponse(path, media_type="audio/wav",
                            headers={"Accept-Ranges": "bytes"})
    try:
        spec = rng[6:].split("-")
        start = int(spec[0]) if spec[0] else 0
        end = int(spec[1]) if len(spec) > 1 and spec[1] else size - 1
    except ValueError:
        return Response(status_code=416)
    end = min(end, size - 1)
    if start > end or start >= size:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    headers = {"Accept-Ranges": "bytes", "Content-Range": f"bytes {start}-{end}/{size}",
               "Content-Length": str(end - start + 1)}
    return StreamingResponse(_iter_file(path, start, end), status_code=206,
                             media_type="audio/wav", headers=headers)


@router.api_route("/tasks/{tid}/audio", methods=["GET", "HEAD"])
def whole_audio(tid: str, request: Request):
    c = conn()
    try:
        t = get_task_or_404(c, tid)
    finally:
        c.close()
    p = Path(t.get("wav_path") or "")
    if not p.is_file():
        raise HTTPException(404, "音频已清理或不存在")
    return _range_response(p, request)


@router.api_route("/tasks/{tid}/audio/{idx}", methods=["GET", "HEAD"])
def chunk_audio(tid: str, idx: int, request: Request):
    c = conn()
    try:
        r = c.execute("SELECT wav_path FROM chunks WHERE task_id=? AND idx=?", (tid, idx)).fetchone()
    finally:
        c.close()
    if not r or not r["wav_path"] or not Path(r["wav_path"]).is_file():
        raise HTTPException(404, "Chunk 音频不存在")
    return _range_response(Path(r["wav_path"]), request)


# ------------------------------------------------------------------ 系统监控
def _master_state() -> dict:
    p = STATE_DIR / "master.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


_NVML = {"ready": False}


def _nvml_handle():
    """nvmlInit 只做一次并保持句柄：原来每次调用都 init 不 shutdown，NVML 引用计数只增不减。"""
    if not _NVML["ready"]:
        import pynvml
        pynvml.nvmlInit()
        pynvml.nvmlDeviceGetHandleByIndex(0)      # 没有 GPU 时这里抛，直接走 except
        _NVML["ready"] = True
    import pynvml
    return pynvml


@router.get("/system")
def system(cpu_interval: float = 0.1):
    """cpu_interval=0 时不阻塞（SSE 里用，避免占用线程池）。"""
    import psutil
    cpu_per = psutil.cpu_percent(percpu=True, interval=cpu_interval)
    vm = psutil.virtual_memory()
    try:
        du = psutil.disk_usage(str(DATA_DIR))
        disk = {"free_gb": round(du.free / 2 ** 30, 1), "total_gb": round(du.total / 2 ** 30, 1)}
    except Exception:
        disk = {"free_gb": 0, "total_gb": 0}
    shm_mb = 0
    try:
        shm_mb = round(psutil.disk_usage("/dev/shm").used / 2 ** 20, 1)
    except Exception:
        pass
    gpu = None
    try:
        pynvml = _nvml_handle()
        h = pynvml.nvmlDeviceGetHandleByIndex(0)
        mi = pynvml.nvmlDeviceGetMemoryInfo(h)
        name = pynvml.nvmlDeviceGetName(h)
        if isinstance(name, bytes):
            name = name.decode()
        util = pynvml.nvmlDeviceGetUtilizationRates(h)
        temp = pynvml.nvmlDeviceGetTemperature(h, pynvml.NVML_TEMPERATURE_GPU)
        gpu = {"name": name, "total_mb": int(mi.total / 2 ** 20),
               "used_mb": int(mi.used / 2 ** 20), "util": util.gpu, "temp": temp}
    except Exception:
        gpu = None
    st = _master_state()
    q = st.get("queues") or {}
    workers = st.get("workers") or {}
    alive = st.get("alive") or {}
    return {
        "ts": time.time(),
        "cpu": {"n": len(cpu_per), "per_core": cpu_per,
                "overall": round(sum(cpu_per) / max(1, len(cpu_per)), 1)},
        "mem": {"total": vm.total, "used": vm.used, "percent": vm.percent},
        "gpu": gpu, "disk": disk, "shm_mb": shm_mb,
        "queues": {"cpu_pending": q.get("chunks_pending", 0),
                   "gpu_pending": q.get("gpu_backlog", 0),
                   "media_pending": 0, "diar_pending": 0,
                   "chunks_processing": q.get("chunks_processing", 0),
                   "chunks_failed": q.get("chunks_failed", 0)},
        "workers": {"cpu_total": workers.get("cpu", 0), "cpu_alive": alive.get("cpu", 0),
                    "gpu_total": workers.get("gpu", 0), "gpu_alive": alive.get("gpu", 0),
                    "media_total": workers.get("media", 0), "media_alive": alive.get("media", 0),
                    "diar_total": workers.get("diar", 0), "diar_alive": alive.get("diar", 0),
                    "whisper_total": workers.get("cpu_whisper", 0),
                    "whisper_alive": alive.get("cpu_whisper", 0)},
        "pools": st.get("pools") or {},
        "master": {"alive": bool(st) and (time.time() - st.get("ts", 0) < 15)},
    }


@router.get("/health")
def health():
    """存活探针：compose healthcheck 与外部监控都用它。

    原来的实现恒返回 ok:true，DB 锁死或 master 死掉都不会被 compose 重启策略发现。
    """
    db_ok, master_alive = False, False
    try:
        c = conn()
        try:
            c.execute("SELECT 1").fetchone()
            db_ok = True
        finally:
            c.close()
    except Exception:
        db_ok = False
    st = _master_state()
    master_alive = bool(st) and (time.time() - st.get("ts", 0) < 15)
    ok = db_ok
    return JSONResponse({"ok": ok, "version": __version__,
                         "db": db_ok, "master": master_alive,
                         "workers": st.get("pools") or {}},
                        status_code=200 if ok else 503)


# ------------------------------------------------------------------ 任务扩展
@router.get("/tasks/{tid}/events")
def task_events(tid: str, limit: int = Query(200, ge=1, le=1000)):
    c = conn()
    try:
        get_task_or_404(c, tid)
        rows = c.execute("SELECT * FROM events WHERE task_id=? ORDER BY id DESC LIMIT ?",
                         (tid, limit)).fetchall()
        return {"events": [dict(r) for r in reversed(rows)]}
    finally:
        c.close()


@router.get("/tasks/{tid}/diar")
def task_diar(tid: str):
    c = conn()
    try:
        t = get_task_or_404(c, tid)
        segs = json.loads(t["diar"]) if t.get("diar") else []
        rows = [dict(r) for r in c.execute(
            "SELECT idx,offset,duration,speaker FROM chunks WHERE task_id=? ORDER BY idx", (tid,))]
        return {"state": t.get("diar_state") or "", "segments": segs,
                "speakers": sorted({r["speaker"] for r in rows if r.get("speaker")}),
                "chunks": rows}
    finally:
        c.close()


@router.get("/tasks/{tid}/waveform")
def task_waveform(tid: str, points: int = Query(1200, ge=100, le=4000)):
    """整段波形峰值 + Chunk 边界 + 说话人，供 Reviewer 画波形与分段色带。"""
    c = conn()
    try:
        t = get_task_or_404(c, tid)
        rows = [dict(r) for r in c.execute(
            "SELECT idx,offset,duration,speaker,state FROM chunks WHERE task_id=? ORDER BY idx",
            (tid,))]
    finally:
        c.close()
    p = Path(t.get("wav_path") or "")
    if not p.is_file():
        raise HTTPException(404, "音频已清理或不存在")
    cache_dir = STATE_DIR / "wave"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache = cache_dir / f"{tid}-{points}.json"
    data = None
    try:
        if cache.exists() and cache.stat().st_mtime >= p.stat().st_mtime:
            data = json.loads(cache.read_text(encoding="utf-8"))
    except Exception:
        data = None
    if data is None:
        try:
            import numpy as np
            import soundfile as sf
            peaks: list[float] = []
            with sf.SoundFile(str(p)) as f:
                sr, total = f.samplerate or 16000, len(f)
                step = max(1, total // points + 1)
                while True:
                    blk = f.read(step, dtype="float32", always_2d=False)
                    if blk is None or len(blk) == 0:
                        break
                    peaks.append(float(np.max(np.abs(blk))))
            top = max(peaks) if peaks else 1.0
            data = {"duration": round(total / float(sr), 2),
                    "peaks": [round(min(1.0, x / top) if top > 0 else 0.0, 3) for x in peaks]}
            cache.write_text(json.dumps(data), encoding="utf-8")
        except Exception as exc:
            raise HTTPException(500, f"波形生成失败: {exc}")
    data["chunks"] = rows
    data["speakers"] = sorted({r["speaker"] for r in rows if r.get("speaker")})
    # 说话人色带用 turn 级区间（diar 原始段），不是 chunk 级
    diar = json.loads(t.get("diar") or "[]") if t.get("diar") else []
    # diar 里的 speaker 是聚类 id（整数），必须经 label_map 换成「说话人N」，否则前端配色映射不到
    labels = merge.label_map(rows, diar)
    data["spk_segs"] = [{"start": round(float(s["start"]), 3), "end": round(float(s["end"]), 3),
                         "speaker": labels.get(s.get("speaker"), "")}
                        for s in diar if s.get("speaker") is not None and labels.get(s.get("speaker"))]
    return data


# ------------------------------------------------------------------ 设置
def settings_payload() -> dict:
    cfg = rtsettings.all()
    det = rtsettings.detect()
    out = dict(cfg)
    out["detected"] = det
    out["suggested"] = rtsettings.suggest(det)
    out["llm"] = {**(cfg.get("llm") or {}), "ollama_url": OLLAMA_URL,
                  "ollama_ok": providers.ollama_ok()}
    out["asr"] = {**(cfg.get("asr") or {}),
                  "cpu_model": CPU_WHISPER_DIR.name,
                  "models": {"turbo": (WHISPER_TURBO_DIR / "model.bin").exists(),
                             "large": (WHISPER_DIR / "model.bin").exists(),
                             "cpu_turbo": (WHISPER_TURBO_DIR / "model.bin").exists(),
                             "cpu_small": (MODELS_DIR / "faster-whisper-small" / "model.bin").exists()}}
    out["cookies"] = {**ck.summary(COOKIES_FILE), "entries": ck.entries(COOKIES_FILE),
                      "site_domains": ck.SITE_DOMAINS}
    out["providers"] = providers.public_providers()
    return out


@router.get("/settings")
def get_settings():
    return settings_payload()


@router.put("/settings")
def put_settings(body: dict = Body(...)):
    rtsettings.update(body)
    return settings_payload()


@router.post("/settings/test-proxy")
def test_proxy(body: dict = Body(default={})):
    proxy = str(body.get("proxy") or (rtsettings.get("proxy") or "")).strip()
    checks = [("bilibili", "https://www.bilibili.com/", None),
              ("google", "https://www.google.com/generate_204", None)]
    if not proxy:
        return {"ok": False, "detail": "代理为空（直连）", "tests": []}
    import httpx
    tests = []
    for name, url, _ in checks:
        t0 = time.time()
        try:
            with httpx.Client(timeout=12, proxy=proxy, follow_redirects=False) as cli:
                r = cli.get(url, headers={"User-Agent": "asr-pipeline/2.0"})
            tests.append({"name": name, "ok": r.status_code < 400, "status": r.status_code,
                          "ms": int((time.time() - t0) * 1000)})
        except Exception as exc:
            tests.append({"name": name, "ok": False, "status": 0,
                          "ms": int((time.time() - t0) * 1000),
                          "detail": f"{type(exc).__name__}: {exc}"[:200]})
    by_name = {t["name"]: t for t in tests}
    bili = by_name.get("bilibili") or {}
    goog = by_name.get("google") or {}
    return {
        "ok": all(t["ok"] for t in tests),
        "proxy": proxy,
        "tests": tests,
        # 前端按站点对象渲染，这里同时给出扁平视图
        "bilibili": {"ok": bool(bili.get("ok")), "ms": bili.get("ms"),
                     "status": bili.get("status"), "error": bili.get("detail") or ""},
        "youtube": {"ok": bool(goog.get("ok")), "ms": goog.get("ms"),
                    "status": goog.get("status"), "error": goog.get("detail") or ""},
    }


# ------------------------------------------------------------------ 远端供应商
@router.get("/providers")
def get_providers():
    return {"providers": providers.public_providers()}


_PROV_INTS = {"rpm": (1, 100000), "tpm": (0, 100000000),
              "max_concurrency": (1, 64), "timeout_sec": (5, 1800),
              "retries": (0, 10), "priority": (0, 1000)}


def _clean_provider(p: dict, prev: dict, new_id: str) -> dict:
    """白名单收字段并做类型/范围校验：PUT 是裸 dict 透传，脏数据会直接进 settings 表。"""
    q = {"id": new_id}
    for k in ("name", "kind", "base_url", "model", "api_key"):
        v = p.get(k)
        if v is not None:
            q[k] = str(v)[:500]
    q["base_url"] = (q.get("base_url") or "").strip()
    if q["base_url"] and not q["base_url"].startswith(("http://", "https://")):
        raise HTTPException(400, "base_url 必须以 http:// 或 https:// 开头")
    for k, (lo, hi) in _PROV_INTS.items():
        v = p.get(k, prev.get(k))
        try:
            iv = int(v)
        except (TypeError, ValueError):
            iv = lo
        q[k] = max(lo, min(hi, iv))
    for k in ("enabled", "local", "is_local"):
        if k in p:
            q[k] = bool(p.get(k))
    models, seen = [], set()
    for m in (p.get("models") or []):
        if isinstance(m, str):
            m = {"model": m}
        if not isinstance(m, dict):
            continue
        name = str(m.get("model") or m.get("name") or "").strip()[:200]
        if not name or name in seen:
            continue
        seen.add(name)
        try:
            pr = int(m.get("priority", 0))
        except (TypeError, ValueError):
            pr = 0
        models.append({"id": str(m.get("id") or "")[:32], "model": name,
                       "priority": max(-1000, min(1000, pr)),
                       "enabled": bool(m.get("enabled", True))})
    if models:
        q["models"] = models
    if not str(q.get("api_key") or "").strip():
        if prev.get("api_key"):
            q["api_key"] = prev["api_key"]      # UI 不回显 key，这里沿用已存的
        else:
            q.pop("api_key", None)
    return q


@router.put("/providers")
def put_providers(body: dict = Body(...)):
    import uuid as _uuid
    old = {str(p.get("id")): p for p in (rtsettings.get("providers") or []) if isinstance(p, dict)}
    items = []
    for p in (body.get("providers") or []):
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or _uuid.uuid4().hex[:8])[:32]
        pid = "".join(ch for ch in pid if ch.isalnum() or ch in "-_") or _uuid.uuid4().hex[:8]
        if any(it["id"] == pid for it in items):
            pid = _uuid.uuid4().hex[:8]
        items.append(_clean_provider(p, old.get(pid) or {}, pid))
    rtsettings.update({"providers": items})
    return {"providers": providers.public_providers()}


@router.post("/providers/models")
def provider_models(body: dict = Body(...)):
    pid = str(body.get("id") or "").strip()
    saved = {}
    if pid:
        for q in (rtsettings.get("providers") or []):
            if isinstance(q, dict) and str(q.get("id")) == pid:
                saved = q
                break
    p = {"base_url": body.get("base_url") or saved.get("base_url") or "",
         "api_key": body.get("api_key") or saved.get("api_key") or "",
         "kind": body.get("kind") or saved.get("kind") or "openai"}
    if not p["base_url"]:
        raise HTTPException(400, "base_url 为空")
    try:
        return {"ok": True, "models": providers.list_models(p)}
    except Exception as exc:
        return {"ok": False, "models": [], "detail": f"{type(exc).__name__}: {exc}"[:300]}


@router.post("/providers/{pid}/test")
def test_provider(pid: str):
    raw = [p for p in (rtsettings.get("providers") or [])
           if isinstance(p, dict) and str(p.get("id")) == pid]
    if not raw:
        raise HTTPException(404, "供应商不存在")
    return providers.test_provider(raw[0])


# ------------------------------------------------------------------ Cookie
@router.get("/cookies")
def get_cookies():
    return {**ck.summary(COOKIES_FILE), "entries": ck.entries(COOKIES_FILE)}


@router.post("/cookies")
def post_cookies(body: dict = Body(...)):
    text = str(body.get("text") or "")
    fmt = str(body.get("format") or "auto")
    site = str(body.get("site") or "")
    mode = str(body.get("mode") or "upsert")   # upsert(默认，按站点增量) | replace(整体覆盖)
    if not text.strip():
        raise HTTPException(400, "内容为空")
    if site and site not in ck.SITE_DOMAINS:
        raise HTTPException(400, f"未知站点 {site}")
    try:
        items, detected = ck.parse(text, fmt, site=site)
    except Exception as exc:
        raise HTTPException(400, f"解析失败: {type(exc).__name__}: {exc}")
    if not items:
        raise HTTPException(400, "没有解析出任何 cookie（支持 DevTools 的 Copy as cURL、Netscape 文件、cookie 头或 JSON）")
    if site:
        # 只接受属于该站点的条目，避免把 A 站点的 cookie 混进 B 站点
        dom = ck.site_domain(site)
        items = [c for c in items if c["domain"].lstrip(".").endswith(dom)]
        if not items:
            raise HTTPException(400, f"解析出的 cookie 不属于 {site}（期望 domain 以 {dom} 结尾）")
    if mode == "replace":
        stats = {"added": len(items), "updated": 0, "total": ck.write_netscape(items, COOKIES_FILE)}
    else:
        stats = ck.upsert(items, COOKIES_FILE)
    out = {**ck.summary(COOKIES_FILE), "entries": ck.entries(COOKIES_FILE)}
    out.update({"format": detected, **stats})
    return out


_COOKIE_PART = __import__("re").compile(r"^[A-Za-z0-9._-]{1,128}$")


@router.delete("/cookies/{domain}/{name}")
def delete_cookie(domain: str, name: str):
    # 域名/名字会被拼进 Netscape 文件，限字符集避免写出畸形行
    if not _COOKIE_PART.match(domain) or not _COOKIE_PART.match(name):
        raise HTTPException(400, "domain / name 含非法字符")
    n = ck.remove_item(domain, name, COOKIES_FILE)
    return {**ck.summary(COOKIES_FILE), "entries": ck.entries(COOKIES_FILE), "remaining": n}


def _verify_youtube(header: str) -> dict:
    """YouTube 登录态：只有拿到 __Secure-*PSID / SAPISID / LOGIN_INFO 才值得联网校验。"""
    names = {p.split("=", 1)[0].strip() for p in header.split(";")}
    if not names & {"__Secure-1PSID", "__Secure-3PSID", "SAPISID", "LOGIN_INFO", "SID"}:
        return {"ok": False, "message": "需要单独的 YouTube cookie（B 站 cookie 对它无效）"}
    proxy = (rtsettings.get("proxy") or "").strip() or None
    import re
    import httpx
    try:
        with httpx.Client(timeout=25, proxy=proxy, follow_redirects=True,
                          headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}) as cli:
            r = cli.get("https://www.youtube.com/", headers={"Cookie": header})
        # 未登录时 YouTube 也返回 200，只能看页面里的 ytcfg 标记
        m = re.search(r'"LOGGED_IN":\s*(true|false)', r.text or "")
        logged = bool(m and m.group(1) == "true")
        if not m:
            return {"ok": False, "status": r.status_code,
                    "message": "YouTube 页面没有登录标记（可能是代理/同意页拦截）"}
        return {"ok": logged, "status": r.status_code,
                "message": "YouTube 已登录" if logged else "YouTube 未登录（cookie 无效或已过期）"}
    except Exception as exc:
        return {"ok": False, "message": f"YouTube 校验失败: {type(exc).__name__}: {exc}"[:200]}


@router.post("/cookies/verify")
def verify_cookies():
    header = ck.load_header(COOKIES_FILE)
    if not header:
        return {"ok": False,
                "bilibili": {"ok": False, "user": "", "message": "没有 cookie"},
                "youtube": {"ok": False, "message": "没有 cookie"},
                "detail": "没有 cookie"}
    import httpx
    from ..pipeline.media import UA
    try:
        with httpx.Client(timeout=15, headers={"User-Agent": UA,
                                               "Referer": "https://www.bilibili.com/"}) as cli:
            r = cli.get("https://api.bilibili.com/x/web-interface/nav",
                        headers={"Cookie": header})
        j = r.json()
        data = j.get("data") or {}
        ok = bool(data.get("isLogin"))
        user = data.get("uname") or ""
        msg = ("已登录：" + user) if ok else f"B站未登录（code={j.get('code')}）"
        yt = _verify_youtube(header)
        return {
            "ok": ok or bool(yt.get("ok")),
            # 前端按 {ok, user, message} 渲染
            "bilibili": {"ok": ok, "user": user, "message": msg,
                         "is_login": ok, "uname": user,
                         "vip": bool(data.get("vipStatus"))},
            "youtube": yt,
            "detail": msg if not yt.get("ok") else (msg + " / " + yt.get("message", "")),
        }
    except Exception as exc:
        return {"ok": False,
                "bilibili": {"ok": False, "user": "", "message": f"{type(exc).__name__}: {exc}"[:200]},
                "youtube": {"ok": False, "message": "未校验"},
                "detail": f"{type(exc).__name__}: {exc}"[:200]}


@router.delete("/cookies")
def delete_cookies():
    ck.write_netscape([], COOKIES_FILE)
    return {**ck.summary(COOKIES_FILE), "entries": []}


# ------------------------------------------------------------------ SSE
@router.get("/events")
async def events():
    async def gen():
        last = 0.0
        while True:
            now = time.time()
            if now - last >= SSE_INTERVAL:
                last = now
                try:
                    c = conn()
                    try:
                        rows = c.execute(
                            "SELECT id,status,progress,n_done,n_chunks,n_failed,title,uploader,lang,"
                            "created_at,started_at,finished_at "
                            "FROM tasks WHERE status!='archived' ORDER BY created_at DESC LIMIT 200"
                        ).fetchall()
                        tasks = [dict(r) for r in rows]
                        heat = heat_states(c, [t["id"] for t in tasks])
                        for t in tasks:
                            t["cks"] = heat.get(t["id"], "")
                    finally:
                        c.close()
                    sysinfo = await run_in_threadpool(system, 0.0)
                    payload = json.dumps({"ts": now, "tasks": tasks, "system": sysinfo},
                                         ensure_ascii=False)
                    yield f"event: tick\ndata: {payload}\n\n"
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    yield f"event: err\ndata: {json.dumps({'error': str(exc)})}\n\n"
            await asyncio.sleep(0.25)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
