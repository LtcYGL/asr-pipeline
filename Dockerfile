# ASR 流水线：单容器，内含 uvicorn + master 调度器 + 全部 worker 进程池
FROM nvidia/cuda:12.6.3-cudnn-runtime-ubuntu22.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LANG=C.UTF-8 \
    TZ=Asia/Shanghai

# 国内镜像源（apt / pip），构建时可被 build-arg 覆盖
ARG APT_MIRROR=mirrors.aliyun.com
RUN sed -i "s@//.*archive.ubuntu.com@//${APT_MIRROR}@g; s@//.*security.ubuntu.com@//${APT_MIRROR}@g" /etc/apt/sources.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
      python3 python3-pip python3-dev ffmpeg curl ca-certificates tzdata libgomp1 \
 && rm -rf /var/lib/apt/lists/* \
 && ln -sf /usr/bin/python3 /usr/local/bin/python \
 && python -m pip install --no-cache-dir -U pip setuptools wheel \
      -i https://pypi.tuna.tsinghua.edu.cn/simple

ARG PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple
WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN python -m pip install --no-cache-dir -r /app/requirements.txt -i ${PIP_INDEX}

COPY app /app/app
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh && mkdir -p /data /models

ENV DATA_DIR=/data \
    MODELS_DIR=/models \
    WEB_PORT=8300 \
    HF_HUB_DISABLE_TELEMETRY=1 \
    TOKENIZERS_PARALLELISM=false \
    OMP_NUM_THREADS=1

EXPOSE 8300
VOLUME ["/data", "/models"]

# 存活探针：API 起来并且静态站可访问才算健康（compose 里也配了一份，可被覆盖）
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
  CMD curl -fsS http://127.0.0.1:${WEB_PORT:-8300}/api/health >/dev/null || exit 1

ENTRYPOINT ["/app/entrypoint.sh"]
