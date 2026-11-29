"""SQLite（WAL）状态机。每个进程/线程各开各的连接。"""
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from typing import Any, Iterable

from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  url TEXT NOT NULL,
  platform TEXT,
  title TEXT, uploader TEXT, duration REAL, thumb TEXT,
  status TEXT NOT NULL DEFAULT 'queued',
  progress REAL NOT NULL DEFAULT 0,
  error TEXT,
  lang TEXT, lang_conf REAL,
  audio_path TEXT, wav_path TEXT, sub_path TEXT,
  diar TEXT, diar_state TEXT,
  opts TEXT NOT NULL DEFAULT '{}',
  summary TEXT, sentences TEXT,
  polish TEXT,                -- 润色后的句子表（diar 迟到时据此重写 *.polish.md）
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  started_at REAL, finished_at REAL,
  review_done INTEGER NOT NULL DEFAULT 0,
  n_chunks INTEGER NOT NULL DEFAULT 0,
  n_done INTEGER NOT NULL DEFAULT 0,
  n_failed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS chunks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  idx INTEGER NOT NULL,
  offset REAL NOT NULL,
  duration REAL NOT NULL,
  wav_path TEXT,
  state TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  engine TEXT, model TEXT,
  lang TEXT, speaker TEXT, text TEXT, auto_sub TEXT, confidence REAL,
  words TEXT,
  error TEXT, started_at REAL, finished_at REAL,
  UNIQUE(task_id, idx)
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT, ts REAL, level TEXT, msg TEXT
);
CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT, kind TEXT, provider TEXT,
  tokens INTEGER NOT NULL DEFAULT 0, seconds REAL NOT NULL DEFAULT 0, ts REAL
);
CREATE INDEX IF NOT EXISTS ix_chunks_task_state ON chunks(task_id, state);
CREATE INDEX IF NOT EXISTS ix_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS ix_events_task ON events(task_id, id);
"""


def connect(readonly: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None,
                           check_same_thread=False)
    conn.row_factory = sqlite3.Row
    if readonly:
        # 只读打开：写语句会直接抛 sqlite3.OperationalError，防止调用方误写
        conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init() -> None:
    conn = connect()
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.close()


# 后加的列：老库没有 ALTER 历史，这里按 PRAGMA 补齐（幂等）
_NEW_COLUMNS = {"chunks": {"words": "TEXT"},
                "tasks": {"sentences": "TEXT", "polish": "TEXT"}}


def _migrate(conn: sqlite3.Connection) -> None:
    for table, cols in _NEW_COLUMNS.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, typ in cols.items():
            if name not in have:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")
                except sqlite3.OperationalError:
                    pass


@contextmanager
def tx(conn: sqlite3.Connection):
    """事务上下文；允许嵌套——内层直接复用外层事务，不会抛 "transaction within a transaction"。"""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def now() -> float:
    return time.time()


_LOG_TRIM_EVERY = 200
_log_writes = 0


def log(conn: sqlite3.Connection, task_id: str | None, msg: str, level: str = "info") -> None:
    conn.execute("INSERT INTO events(task_id, ts, level, msg) VALUES(?,?,?,?)",
                 (task_id, now(), level, msg[:2000]))
    # 每 200 条才裁剪一次：原来每条都跑一遍带 MAX(id) 的 DELETE，长任务写放大明显
    global _log_writes
    _log_writes += 1
    if _log_writes % _LOG_TRIM_EVERY == 0:
        conn.execute("DELETE FROM events WHERE id < (SELECT MAX(id) - 5000 FROM events)")


def new_task(url: str, opts: dict, conn: sqlite3.Connection | None = None) -> str:
    """建任务。传 conn 时复用调用方连接与事务（批量投递少开 N 个连接）。"""
    tid = uuid.uuid4().hex[:12]
    platform = "bilibili" if "bilibili.com" in url or "b23.tv" in url else (
        "youtube" if "youtube.com" in url or "youtu.be" in url else "other")
    t = now()
    own = conn is None
    if conn is None:
        conn = connect()
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO tasks(id,url,platform,status,opts,created_at,updated_at) "
                "VALUES(?,?,?,'queued',?,?,?)",
                (tid, url, platform, json.dumps(opts, ensure_ascii=False), t, t))
    finally:
        if own:
            conn.close()
    return tid


def recompute_counts(conn: sqlite3.Connection, task_id: str) -> None:
    row = conn.execute(
        "SELECT COUNT(*) n, SUM(state='done') d, SUM(state='failed') f "
        "FROM chunks WHERE task_id=?", (task_id,)).fetchone()
    conn.execute("UPDATE tasks SET n_chunks=?, n_done=?, n_failed=?, updated_at=? WHERE id=?",
                 (row["n"] or 0, row["d"] or 0, row["f"] or 0, now(), task_id))


RUNNING_STATES = ("downloading", "extracting", "segmenting", "transcribing", "merging", "polishing")


def set_status(conn: sqlite3.Connection, task_id: str, status: str, progress: float | None = None,
               error: str | None = None) -> None:
    sets = ["status=?", "updated_at=?"]
    args: list[Any] = [status, now()]
    if progress is not None:
        sets.append("progress=?")
        args.append(round(progress, 4))
    if error is not None:
        sets.append("error=?")
        args.append(error[:2000])
    if status in RUNNING_STATES:
        # 处理耗时从真正开始干活算起，且重新进入运行态时清掉上一次的完成时间
        sets.append("started_at=COALESCE(started_at,?)")
        args.append(now())
        sets.append("finished_at=NULL")
    elif status == "queued":
        # 回到排队态 = 从零重跑，耗时口径也归零
        sets.append("started_at=NULL")
        sets.append("finished_at=NULL")
    if status in ("ready", "failed", "archived"):
        sets.append("finished_at=?")
        args.append(now())
    args.append(task_id)
    conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id=?", args)


def task(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()


def rows(conn: sqlite3.Connection, sql: str, args: Iterable = ()) -> list[sqlite3.Row]:
    return conn.execute(sql, tuple(args)).fetchall()


def add_usage(task_id: str | None, kind: str, provider: str,
              tokens: int = 0, seconds: float = 0.0) -> None:
    """记录一次远端调用，供任务详情里的用量统计与 Settings 汇总。"""
    conn = connect()
    try:
        with tx(conn):
            conn.execute("INSERT INTO usage(task_id, kind, provider, tokens, seconds, ts) "
                         "VALUES(?,?,?,?,?,?)",
                         (task_id, kind, provider, int(tokens), float(seconds), now()))
    finally:
        conn.close()


def usage_of(conn: sqlite3.Connection, task_id: str) -> dict:
    row = conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN kind='llm' THEN tokens END),0) llm_tokens,"
        " COALESCE(SUM(CASE WHEN kind='llm' THEN 1 END),0) llm_requests,"
        " COALESCE(SUM(CASE WHEN kind='asr' THEN seconds END),0) asr_remote_sec,"
        " COALESCE(SUM(CASE WHEN kind='asr' THEN 1 END),0) asr_remote_requests"
        " FROM usage WHERE task_id=?", (task_id,)).fetchone()
    return {"llm_tokens": int(row["llm_tokens"] or 0),
            "llm_requests": int(row["llm_requests"] or 0),
            "asr_remote_sec": round(float(row["asr_remote_sec"] or 0), 1),
            "asr_remote_requests": int(row["asr_remote_requests"] or 0)}
