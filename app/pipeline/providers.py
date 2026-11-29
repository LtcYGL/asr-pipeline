"""远端供应商（OpenAI-compatible）：供应商 × 模型两级，LLM/ASR 链按 provider×model 依次尝试。

数据结构（settings.providers JSON）：
  {id, kind: "llm"|"asr", name, base_url, api_key, rpm, tpm, max_concurrency,
   timeout_sec, retries, priority, enabled,
   models: [{id, model, priority, enabled}]}
- provider 只描述连接与限流（rpm/tpm 等仍是供应商级），models 是它下面挂的模型；
- 读到缺失 models 的旧 provider（顶层 model 字符串）时在内存里就地迁移成一条
  models 记录，顶层 model 随即删除；写回由 routes.py 的 PUT 负责。

设计要点：
- 每个 provider 一个 60s 滑动窗口令牌桶（rpm / tpm），超限就地等待而不是直接失败；
  429 尊重 Retry-After，5xx/超时按 retries 指数退避；最终失败才换下一个模型。
- kind 只做分类/展示：所有供应商（含旧的 "ollama-openai"）一律走 OpenAI 兼容接口
  /v1/chat/completions、/v1/audio/transcriptions、/v1/models，不再为 Ollama 单独走
  /api/chat；本地端点靠 is_local() 排在云端之后。
- LLM 链：provider × enabled model（云端优先；prefer_remote=False 时本地优先）。
- ASR 链：provider × enabled model（/v1/audio/transcriptions）。
- 每次成功调用写 usage 表（任务维度，展示名 "供应商名/模型名"）
  + settings.provider_usage（供应商维度，并分 by_model 记账）。
"""
from __future__ import annotations

import io
import json
import logging
import re
import threading
import time

import httpx

from .. import config as C
from .. import db
from . import rtsettings

log = logging.getLogger("providers")

# 会先输出大段 reasoning 的模型系列（润色/摘要不需要）
_REASONING = re.compile(r"qwen3|qwq|deepseek-r1|reason|thinking", re.I)

_lock = threading.Lock()
_buckets: dict[str, "Bucket"] = {}


class Bucket:
    def __init__(self) -> None:
        self.req: list[float] = []
        self.tok: list[tuple[float, int]] = []
        self.lock = threading.Lock()

    def reserve(self, p: dict, tokens: int, deadline: float = 120.0) -> bool:
        rpm = int(p.get("rpm") or 0)
        tpm = int(p.get("tpm") or 0)
        if rpm <= 0 and tpm <= 0:
            return True
        end = time.time() + deadline
        while True:
            now = time.time()
            with self.lock:
                self.req = [t for t in self.req if now - t < 60]
                self.tok = [(t, n) for t, n in self.tok if now - t < 60]
                used = sum(n for _, n in self.tok)
                if (rpm <= 0 or len(self.req) < rpm) and (tpm <= 0 or used + tokens <= tpm):
                    self.req.append(now)
                    self.tok.append((now, tokens))
                    return True
            if now > end:
                return False
            time.sleep(min(0.25, max(0.02, end - now)))   # 原来固定 sleep(1)，排队时反应慢一拍


def _bucket(pid: str) -> Bucket:
    with _lock:
        b = _buckets.get(pid)
        if b is None:
            b = _buckets[pid] = Bucket()
        return b


def _proxy():
    p = (rtsettings.get("proxy") or "").strip()
    return p or None


def _client(timeout: float) -> httpx.Client:
    return httpx.Client(timeout=timeout, proxy=_proxy(),
                        headers={"User-Agent": "asr-pipeline/2.0"})


def _headers(p: dict) -> dict:
    h = {"Content-Type": "application/json"}
    key = (p.get("api_key") or "").strip()
    if key:
        h["Authorization"] = "Bearer " + key
    return h


def _base(p: dict) -> str:
    return (p.get("base_url") or "").rstrip("/")


def _int(v, default: int = 0) -> int:
    try:
        return int(v)
    except Exception:
        return default


def _est_tokens(text: str, max_tokens: int = 0) -> int:
    """中文约 1 字 = 1 token，英文约 4 字符 = 1 token，粗估足够做限流。"""
    if not text:
        return max_tokens
    zh = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - zh
    return int(zh + other / 4) + max_tokens


def is_local(p: dict) -> bool:
    """本地/家庭内网端点（Ollama、LM Studio、llama.cpp）——排云端之后，UI 打“本地”标签。"""
    if (p.get("kind") or "").lower().startswith("ollama"):
        return True
    try:
        from urllib.parse import urlparse
        host = (urlparse(_base(p)).hostname or "").lower()
    except Exception:
        return False
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1", "host.docker.internal"):
        return True
    if host.startswith(("192.168.", "10.", "169.254.")):
        return True
    if host.startswith("172."):
        try:
            second = int(host.split(".")[1])
            return 16 <= second <= 31
        except Exception:
            return False
    return False


# ------------------------------------------------------------------ 数据迁移
def _models_of(p: dict, pid: str) -> list[dict]:
    """解析 provider 的模型列表；老数据（顶层 model）就地迁移成一条模型。"""
    raw = p.get("models")
    out: list[dict] = []
    if isinstance(raw, list) and raw:
        for i, m in enumerate(raw):
            if not isinstance(m, dict):
                continue
            name = str(m.get("model") or "").strip()
            if not name:
                continue
            out.append({
                "id": str(m.get("id") or f"{pid}-m{i}"),
                "model": name,
                "priority": _int(m.get("priority"), 100),
                "enabled": bool(m.get("enabled", True)),
            })
        return out
    legacy = str(p.get("model") or "").strip()
    if legacy:
        out.append({
            "id": f"{pid}-m0",
            "model": legacy,
            "priority": _int(p.get("priority"), 100),
            "enabled": True,
        })
    return out


def _norm_provider(p: dict, idx: int = 0) -> dict:
    """单个 provider 的内存视图：顶层 model 迁移后删除，models 补齐字段。"""
    pid = str(p.get("id") or f"p{idx}")
    q = dict(p)
    q["id"] = pid
    q.pop("model", None)
    q.setdefault("kind", "llm")
    q.setdefault("name", pid)
    q["models"] = _models_of(p, pid)
    return q


def _providers() -> list[dict]:
    items = rtsettings.get("providers") or []
    if not isinstance(items, list):
        return []
    out = []
    for i, p in enumerate(items):
        if isinstance(p, dict):
            out.append(_norm_provider(p, i))
    return out


def _sort_key(p: dict, local_first: bool = False):
    local = is_local(p)
    return (0 if local else 1) if local_first else (1 if local else 0), \
        _int(p.get("priority"), 100), p.get("name") or ""


# ------------------------------------------------------------------ 查询
def _kind_of(p: dict) -> str:
    """kind 只做分类：含 asr 的归 ASR，其余（含旧 "ollama-openai" 等）一律按 LLM。"""
    return "asr" if "asr" in str(p.get("kind") or "").lower() else "llm"


def list_models(p: dict) -> list[str]:
    """拉 /v1/models，给 UI 的 model 下拉用。"""
    base = _base(p)
    if base and not base.endswith("/v1"):
        base = base + "/v1"
    with _client(20) as cli:
        r = cli.get(base + "/models", headers=_headers(p))
    r.raise_for_status()
    data = r.json()
    items = data.get("data") if isinstance(data, dict) else data
    out = []
    for it in items or []:
        if isinstance(it, dict):
            mid = it.get("id") or it.get("name")
            if mid:
                out.append(str(mid))
        elif isinstance(it, str):
            out.append(it)
    return sorted(set(out))


def list_providers(kind: str | None = None) -> list[dict]:
    """enabled 的 provider（各带只解析 enabled 模型的 models），云端优先、本地兜底。

    provider 内模型按 (priority, model) 排序；没有任何 enabled 模型的 provider 跳过。
    """
    out = []
    for p in _providers():
        if not p.get("enabled", True):
            continue
        if kind and _kind_of(p) != kind:
            continue
        models = [dict(m) for m in p["models"] if m["enabled"]]
        if not models:
            continue
        models.sort(key=lambda m: (_int(m.get("priority"), 100), m.get("model") or ""))
        q = dict(p)
        q["models"] = models
        out.append(q)
    return sorted(out, key=_sort_key)


def public_providers() -> list[dict]:
    """给 UI：全部 provider（含 disabled），key 抹成 api_key_set，带 local/usage。"""
    usage = _usage_map()
    out = []
    for p in _providers():
        q = dict(p)
        q["local"] = is_local(p)
        q["api_key_set"] = bool((q.pop("api_key", "") or "").strip())
        u = usage.get(str(q.get("id"))) or {}
        bm = u.get("by_model")
        q["usage"] = {
            "requests": _int(u.get("requests"), 0),
            "tokens": _int(u.get("tokens"), 0),
            "asr_sec": round(float(u.get("asr_sec") or 0), 2),
            "by_model": bm if isinstance(bm, dict) else {},
        }
        out.append(q)
    return out


def _usage_map() -> dict:
    c = db.connect()
    try:
        row = c.execute("SELECT v FROM settings WHERE k='provider_usage'").fetchone()
    finally:
        c.close()
    try:
        return json.loads(row["v"]) if row else {}
    except Exception:
        return {}


def _accrue(u: dict, tokens: int, asr_sec: float) -> None:
    u["requests"] = int(u.get("requests", 0)) + 1
    u["tokens"] = int(u.get("tokens", 0)) + int(tokens)
    u["asr_sec"] = round(float(u.get("asr_sec", 0)) + float(asr_sec), 2)


def bump(pid: str, *, tokens: int = 0, asr_sec: float = 0.0,
         model: str | None = None) -> None:
    """供应商级计数必记，model（模型 id）给了就同时记 by_model。"""
    c = db.connect()
    try:
        with db.tx(c):
            row = c.execute("SELECT v FROM settings WHERE k='provider_usage'").fetchone()
            try:
                data = json.loads(row["v"]) if row else {}
            except Exception:
                data = {}
            u = data.setdefault(pid, {"requests": 0, "tokens": 0, "asr_sec": 0})
            _accrue(u, tokens, asr_sec)
            if model:
                bm = u.get("by_model")
                if not isinstance(bm, dict):
                    bm = u["by_model"] = {}
                mu = bm.setdefault(str(model), {"requests": 0, "tokens": 0, "asr_sec": 0})
                _accrue(mu, tokens, asr_sec)
            c.execute("INSERT INTO settings(k, v) VALUES('provider_usage', ?) "
                      "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                      (json.dumps(data, ensure_ascii=False),))
    finally:
        c.close()


# ------------------------------------------------------------------ LLM
def _remote_chat(p: dict, messages: list[dict], *, temperature: float,
                 max_tokens: int, task_id: str | None, model: str,
                 model_id: str | None = None, timeout: float | None = None) -> str:
    text_all = "".join(m.get("content") or "" for m in messages)
    tokens = _est_tokens(text_all, max_tokens)
    if not _bucket(str(p.get("id"))).reserve(p, tokens):
        raise RuntimeError(f"{p.get('name')}/{model} 限流等待超时"
                           f"（rpm={p.get('rpm')} tpm={p.get('tpm')}）")
    payload = {"model": model, "messages": messages,
               "temperature": temperature, "max_tokens": max_tokens, "stream": False}
    # 推理型模型（Qwen3 系等）默认会先烧上千 reasoning token，润色这种任务纯浪费：
    # SiliconFlow 支持 enable_thinking=false，先带上；对方不认就自动退回不带。
    no_think = bool(_REASONING.search(str(model or "")))
    if no_think:
        payload["enable_thinking"] = False
    retries = max(1, _int(p.get("retries"), 3))
    last = None
    for attempt in range(retries):
        try:
            with _client(timeout or float(p.get("timeout_sec") or 600)) as cli:
                r = cli.post(_base(p) + "/chat/completions", json=payload, headers=_headers(p))
            if no_think and r.status_code in (400, 422) and "enable_thinking" in (r.text or ""):
                log.info("%s 不支持 enable_thinking，改为默认思考模式", p.get("name"))
                no_think = False
                payload.pop("enable_thinking", None)
                with _client(timeout or float(p.get("timeout_sec") or 600)) as cli:
                    r = cli.post(_base(p) + "/chat/completions", json=payload, headers=_headers(p))
            if r.status_code == 429:
                wait = float(r.headers.get("retry-after") or 0) or min(60.0, 2 ** attempt * 3)
                log.warning("%s/%s 429，等待 %.0fs 后重试", p.get("name"), model, wait)
                time.sleep(wait)
                last = "HTTP 429"
                continue
            if r.status_code >= 500:
                raise httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
            if r.status_code >= 400:
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
            data = r.json()
            msg = (data.get("choices") or [{}])[0].get("message") or {}
            out = (msg.get("content") or "").strip()
            used = int((data.get("usage") or {}).get("total_tokens") or tokens)
            bump(str(p.get("id")), tokens=used, model=model_id)
            if task_id:
                db.add_usage(task_id, "llm", f"{p.get('name') or 'remote'}/{model}", tokens=used)
            return out
        except Exception as exc:
            last = f"{type(exc).__name__}: {exc}"
            log.warning("%s/%s 调用失败（第 %s 次）: %s", p.get("name"), model, attempt + 1, exc)
            if attempt + 1 < retries:
                time.sleep(min(20.0, 1.5 ** attempt * 2))
    raise RuntimeError(str(last or "未知错误"))


def chat(messages: list[dict], *, task_id: str | None = None, temperature: float = 0.2,
         max_tokens: int = 2048, prefer_remote: bool | None = None) -> str:
    """按 provider×model 依次尝试；prefer_remote=False 时本地 provider 先试。"""
    cfg = rtsettings.get("llm") or {}
    prefer = cfg.get("prefer_remote", True) if prefer_remote is None else prefer_remote
    provs = list_providers("llm")
    if not prefer:
        provs = sorted(provs, key=lambda p: _sort_key(p, local_first=True))
    errors: list[str] = []
    for p in provs:
        for m in p["models"]:
            try:
                return _remote_chat(p, messages, temperature=temperature,
                                    max_tokens=max_tokens, task_id=task_id,
                                    model=m["model"], model_id=str(m.get("id") or ""))
            except Exception as exc:
                errors.append(f"{p.get('name') or p.get('id')}/{m['model']}: {exc}")
    raise RuntimeError("所有 LLM 通道失败 → "
                       + (" | ".join(errors) or "未配置可用模型")[:800])


def ollama_ok() -> bool:
    try:
        with _client(5) as cli:
            return cli.get(C.OLLAMA_URL.rstrip("/") + "/api/tags").status_code == 200
    except Exception:
        return False


# ------------------------------------------------------------------ ASR
def _remote_asr(p: dict, samples, language: str | None, task_id: str | None,
                model: str, model_id: str | None = None) -> str:
    import numpy as np
    import soundfile as sf
    buf = io.BytesIO()
    sf.write(buf, np.asarray(samples, dtype=np.float32), 16000, format="WAV", subtype="PCM_16")
    audio = buf.getvalue()
    sec = len(samples) / 16000.0
    if not _bucket(str(p.get("id"))).reserve(p, 0):
        raise RuntimeError(f"{p.get('name')}/{model} 限流等待超时")
    files = {"file": ("chunk.wav", audio, "audio/wav")}
    data = {"model": model or "whisper-1", "response_format": "json"}
    if language:
        data["language"] = language
    retries = max(1, _int(p.get("retries"), 3))
    last = None
    for attempt in range(retries):
        try:
            with _client(float(p.get("timeout_sec") or 600)) as cli:
                r = cli.post(_base(p) + "/audio/transcriptions", data=data, files=files,
                             headers={k: v for k, v in _headers(p).items() if k != "Content-Type"})
            if r.status_code == 429:
                wait = float(r.headers.get("retry-after") or 0) or min(60.0, 2 ** attempt * 3)
                time.sleep(wait)
                last = "HTTP 429"
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
            text = (r.json().get("text") or "").strip()
            bump(str(p.get("id")), asr_sec=sec, model=model_id)
            if task_id:
                db.add_usage(task_id, "asr", f"{p.get('name') or 'remote'}/{model}", seconds=sec)
            return text
        except Exception as exc:
            last = f"{type(exc).__name__}: {exc}"
            if attempt + 1 < retries:
                time.sleep(min(20.0, 1.5 ** attempt * 2))
    raise RuntimeError(str(last or "未知错误"))


def transcribe_remote(samples, language: str | None = None,
                      task_id: str | None = None) -> tuple[str, str]:
    """按 provider×model 依次尝试 ASR，返回 (text, "供应商名/模型名")。"""
    errors = []
    for p in list_providers("asr"):
        for m in p["models"]:
            shown = f"{p.get('name') or 'remote'}/{m['model']}"
            try:
                return _remote_asr(p, samples, language, task_id,
                                   model=m["model"],
                                   model_id=str(m.get("id") or "")), shown
            except Exception as exc:
                errors.append(f"{shown}: {exc}")
    raise RuntimeError("远端 ASR 不可用: "
                       + (" | ".join(errors) or "未配置供应商")[:500])


# ------------------------------------------------------------------ 连通性
def test_provider(p: dict) -> dict:
    t0 = time.time()
    try:
        with _client(20) as cli:
            r = cli.get(_base(p) + "/models", headers=_headers(p))
        ms = int((time.time() - t0) * 1000)
        if r.status_code in (200, 401, 403):
            detail = "鉴权正常" if r.status_code == 200 else f"接口可达（HTTP {r.status_code}，key 可能无效）"
            return {"ok": r.status_code == 200, "latency_ms": ms, "detail": detail}
        return {"ok": False, "latency_ms": ms, "detail": f"HTTP {r.status_code}: {r.text[:200]}"}
    except Exception as exc:
        return {"ok": False, "latency_ms": int((time.time() - t0) * 1000),
                "detail": f"{type(exc).__name__}: {exc}"}
