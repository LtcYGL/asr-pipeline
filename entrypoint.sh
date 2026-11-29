#!/usr/bin/env bash
set -euo pipefail

DATA_DIR="${DATA_DIR:-/data}"
mkdir -p "$DATA_DIR/db" "$DATA_DIR/media" "$DATA_DIR/exports" "$DATA_DIR/state"

# cookies.txt 以只读方式挂进 /secrets；yt-dlp 会回写 cookie jar，所以复制一份到可写的 /data
# 只有 /data 里还没有可用 cookie（缺失或只有 Netscape 占位头）时才用 /secrets 覆盖，
# 否则会冲掉 WebUI 里上传的 cookie。
CJ="$DATA_DIR/cookies.txt"
if [ -s /secrets/cookies.txt ] && { [ ! -f "$CJ" ] || [ "$(stat -c %s "$CJ" 2>/dev/null || echo 0)" -lt 120 ]; }; then
  cp -f /secrets/cookies.txt "$CJ" 2>/dev/null || true
fi
[ -f "$CJ" ] && chmod 600 "$CJ" 2>/dev/null || true

# 强杀全部推理子进程。worker 既可能是 fork 出的 app.pipeline.worker，
# 也可能是 multiprocessing spawn 出的子进程（cmdline 为
# "python -c from multiprocessing.spawn import spawn_main; ..."），两种都要覆盖，
# 否则卡在推理/显存分配的子进程会让 docker stop 等不到退出事件。
kill_workers() {
  pkill -KILL -f "app.pipeline.worker" 2>/dev/null || true
  pkill -KILL -f "multiprocessing.spawn" 2>/dev/null || true
  pkill -KILL -f "multiprocessing.spawn_main" 2>/dev/null || true
}

# master 先起（它负责所有推理进程池），API 同时起。master 死了就整体退出，交给 compose 重启。
python -m app.pipeline.master &
MASTER_PID=$!

# --timeout-graceful-shutdown：浏览器 EventSource 长连接会把优雅退出拖死（曾导致 docker restart 卡在
# "did not receive an exit event"），强制 5s 后断开。
python -m uvicorn app.main:app --host 0.0.0.0 --port "${WEB_PORT:-8300}" --workers 1 --no-access-log \
  --timeout-graceful-shutdown 5 &
API_PID=$!

# 优雅退出：发 TERM → 最多等 15s → 强杀全部子进程
stop() {
  kill -TERM "$MASTER_PID" "$API_PID" 2>/dev/null || true
  for _ in $(seq 1 30); do
    if ! kill -0 "$MASTER_PID" 2>/dev/null && ! kill -0 "$API_PID" 2>/dev/null; then break; fi
    sleep 0.5
  done
  kill -KILL "$MASTER_PID" "$API_PID" 2>/dev/null || true
  kill_workers
  exit 0
}
trap stop SIGTERM SIGINT

while true; do
  if ! kill -0 $MASTER_PID 2>/dev/null; then
    echo "master 退出，停止容器" >&2
    kill -TERM $API_PID 2>/dev/null || true
    wait $API_PID 2>/dev/null || true
    kill_workers
    exit 1
  fi
  if ! kill -0 $API_PID 2>/dev/null; then
    echo "api 退出，停止容器" >&2
    kill -TERM $MASTER_PID 2>/dev/null || true
    wait $MASTER_PID 2>/dev/null || true
    kill_workers
    exit 1
  fi
  sleep 2
done
