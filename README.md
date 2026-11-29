# ASR Pipeline — YouTube / B站 转写流水线（单容器）

个人社会学研究用的视频转写系统：投一个链接，得到带时间戳、说话人、语种标注的可校对文稿，
并导出 Markdown / JSON / SRT，供阅读、训练与 RAG 使用。

当前版本 **1.0.0**（见 [VERSION](VERSION)、[CHANGELOG.md](CHANGELOG.md)）。

**一句话架构**：一个 Docker 容器 = 1 个 uvicorn（API + 静态站）+ 1 个 master 调度器
+ N 个 worker 子进程（CPU / GPU / 媒体 / 说话人分离）+ 1 个 LLM 线程池，
全部状态落 SQLite(WAL)，音频 Chunk 走 shared_memory。

---

## 快速开始

前置：Docker Engine + Compose v2；GPU 推理需要 NVIDIA 驱动与 nvidia-container-toolkit。
纯 CPU 也能跑（`fast` 档 / CPU turbo），但默认 compose 已为容器申请 GPU。

```bash
cp .env.example .env
# 按 .env 内注释修改：
#   HOST_DATA / HOST_MODELS   宿主机数据、模型目录（建议写绝对路径）
#   WEB_BIND / WEB_PORT       监听地址与端口（默认 0.0.0.0:8300）
#   PROXY                     yt-dlp 代理，例如 http://host.docker.internal:7890
#   OLLAMA_URL                本地 Ollama 地址，默认 http://host.docker.internal:11434

bash scripts/fetch_models.sh ./models    # 拉全部模型，约 5.5GB，可重复执行
docker compose up -d --build             # 构建并启动
docker compose logs -f --tail=50
```

浏览器打开 `http://<WEB_BIND>:<WEB_PORT>`（默认 `http://127.0.0.1:8300`）。

- 必须在**仓库根目录**执行 `docker compose`：`./data`、`./models` 等相对路径以 compose 文件所在目录为基准。
- 构建阶段需要能访问 apt / PyPI；内网可先配 `APT_MIRROR`、`PIP_INDEX` 构建参数，必要时临时用 `docker build --network=host`。
- **API 没有鉴权**：`WEB_BIND` 默认 `0.0.0.0`，只应暴露在可信内网；公网访问请改成 `127.0.0.1`，或放在带认证的反向代理之后。

---

## 1. 拓扑

```mermaid
flowchart TB
  B[浏览器 WebUI] -->|HTTP/SSE| API[uvicorn :8300<br/>FastAPI + 静态前端]
  API -->|写任务/读状态| DB[(SQLite WAL<br/>tasks / chunks / events)]
  MASTER[master 调度器<br/>单线程事件循环] -->|轮询 pending| DB
  MASTER -->|写心跳 master.json| HB[(state/master.json)]
  API -->|读心跳| HB

  MASTER -->|mp.Queue| Q1[cpu 池<br/>SenseVoiceSmall int8 ×0<br/>实验档才启用]
  MASTER -->|mp.Queue| Q2[gpu 池<br/>FW large-v3-turbo ×1<br/>accurate 档懒加载 large-v3]
  MASTER -->|mp.Queue| Q3[cpu_whisper 池<br/>FW turbo int8 ×2]
  MASTER -->|mp.Queue| Q4[media 池<br/>yt-dlp/ffmpeg/VAD ×2]
  MASTER -->|mp.Queue| Q5[diar 池<br/>pyannote-3.0 ONNX ×4<br/>按 240s 分片]

  Q1 & Q2 & Q3 & Q4 & Q5 -->|results 队列| MASTER
  MASTER -->|整篇文本| LLM[(LLM 链：供应商 × 模型<br/>云端优先 / 本地 Ollama 垫底)]
  MASTER -->|md/json/srt| EXP[(/data/exports)]
  MASTER -->|pynvml 准入| GPU[[NVIDIA GPU<br/>显存准入]]
  SHM[(/dev/shm 2G)] -.-> Q1
  SHM -.-> Q2
```

### 进程与并发模型

| 进程/线程 | 数量 | 职责 | 阻塞风险 |
|---|---|---|---|
| uvicorn | 1 | REST + SSE + 静态文件 | 无（全同步 SQLite，毫秒级） |
| master | 1 | 派发、状态机、超时、合并、心跳、监督子进程 | 单线程事件循环，纯 IO 非阻塞式轮询 |
| cpu 池 | 0（默认） | SenseVoiceSmall int8（中/英/粤/日/韩）；`ASR_CPU_ENGINE=sensevoice` 且 `ASR_CPU_WORKERS>0` 才起，属实验档 | 每进程独立，互不阻塞 |
| gpu 池 | 1 | Faster-Whisper **large-v3-turbo**（int8_float16, CUDA）；`accurate` 档懒加载 large-v3 | 与 CPU 池并行 |
| cpu_whisper 池 | 2 | Faster-Whisper **turbo** int8，GPU 积压 / OOM / 强制降级时的通道 | 单独进程，避免把权重复制进多个 CPU worker |
| media 池 | 2 | yt-dlp 下载、ffmpeg 转 16k 单声道、Silero VAD 切片 | 下载慢不挡推理 |
| diar 池 | 4 | pyannote-segmentation-3.0 + 3dspeaker eres2net（纯 ONNX），每进程 2 线程 | 按 240s 分片并行，出片后再回填标签 |

- 进程间只有 `mp.Queue`（jobs / results）与 `shared_memory`，没有 RPC、没有微服务。
- `spawn` 启动方式：CUDA / onnxruntime 不能 fork。
- master 每 0.2s 监督子进程，worker 崩了立刻重启，并把它的 in-flight 任务打回 `pending`。
- 池规模全部来自 env（`ASR_GPU_WORKERS` / `ASR_CPU_WHISPER_WORKERS` / `MEDIA_WORKERS` / `DIAR_WORKERS` / `ASR_CPU_WORKERS`），改 `.env` 即可。

### 引擎与档位

投递任务时可选 `fast` / `auto`（默认）/ `accurate`，存在 `tasks.opts.asr`：

| 档位 | 行为 |
|---|---|
| `fast` | 只走 CPU：默认 turbo int8；`ASR_CPU_ENGINE=sensevoice` 且语种为中/粤/未定时走 SenseVoice |
| `auto` | GPU 有空位且显存够就上 GPU turbo；GPU 忙 / 积压则走 cpu_whisper turbo |
| `accurate` | 只认 GPU large-v3；拿不到位子就排队等，GPU 整体不可用时才退 CPU turbo |

默认同族策略：中英与小语种都走 faster-whisper；`cpu` 池只在 SenseVoice 实验档参与。

### 动态路由（`Master.route`）

| 条件 | 目标 | 引擎 |
|---|---|---|
| 该 Chunk 曾 OOM / 被标记强制降级 | cpu_whisper | FW turbo int8（不再尝试 GPU） |
| 档位 `accurate` | gpu | FW large-v3（排队等位；GPU 不可用才降级） |
| 档位 `fast` | CPU only | FW turbo int8；SenseVoice 实验档按语种分流 |
| `auto`：GPU 有空位且显存充足 | gpu | FW turbo |
| `auto`：GPU 忙 / 队列积压超过 `GPU_QUEUE_WATERMARK` | cpu_whisper | FW turbo int8 |
| `auto`：GPU 事后空出、CPU 已排满 | gpu | FW turbo（再试一次） |

**CPU 永不闲着**：只要 cpu_whisper 池有空位，长 Chunk 也会被 CPU 接走；GPU 只在有空位时接长任务。

### 显存防爆（准入控制）

- 每次向 gpu 池派发前用 `pynvml` 读 `free`，小于 `GPU_VRAM_RESERVE_MB`（默认 1200MB）不派。
- GPU 队列积压超过 `GPU_QUEUE_WATERMARK`（默认 3）时，新 Chunk 优先向 CPU 降级。
- GPU worker 抛 CUDA OOM → 结果里带 `oom:true` → master 把该 Chunk 标回 `pending` 并加入
  `prefer_cpu` 集合，下次直接走 CPU 池；`attempts` 不因 OOM 累加，不会误判失败。
- 处理中的 Chunk 超过 `CHUNK_STUCK_SEC`（默认 900s）没有回报，master 会把它重置为 `pending`（卡死兜底）。

### 说话人分离：分片并行 + 异步回填

pyannote 的 segmentation 按 10s 窗 + 1s 滑移计算，开销 ≈ 音频长度 × 10，整段跑太慢。所以：

1. 出片阶段只做 ASR + 合并 + LLM，**不等分离** → 文稿先可用（ready）。
2. start_diar 把整段 WAV 按 `DIAR_SLAB_SEC`（默认 240s）切片，作为独立 job 灌给 4 个 diar worker。
3. 每个 slab 返回**绝对时间戳**分段 + 该 slab 内每个局部说话人的 embedding。
4. 全部 slab 回来后做**全局层次聚类**：
   - 噪声簇下限 = max(`DIAR_MIN_CLUSTER_SEC` 12s, min(150s, 语音总时长 × `DIAR_CLUSTER_FLOOR_RATIO` 1%))，低于它的簇并入最相似簇；
   - 反复合并余弦 ≥ `DIAR_MERGE_THRESHOLD`（默认 0.38）的最相似对；
   - 簇数仍超过上限时强制继续合并。人数上限 = min(`DIAR_MAX_SPEAKERS_HARD` 16, `DIAR_MAX_SPEAKERS` 8 + 每 15 分钟 1 人)。
5. apply_diar 把 speaker 写回 chunks 并重写导出——**不重跑 ASR / LLM**。
6. sweep_diar（每 tick）：凡 diar_state 为空且状态为 ready/polishing/transcribing 的任务都会补跑分离，
   容器重启打断的分离任务会自动续上（启动时把 diar_state='running' 清空）。

分离期间导出先给无 speaker 版本，完成后自动刷新；`diar_tune.py` 可离线用同一份 reports 反复试阈值，不必重跑分离。

---

## 2. SQLite 表结构（WAL）

```sql
CREATE TABLE tasks (
  id TEXT PRIMARY KEY,          -- 12 位 hex
  url TEXT NOT NULL, platform TEXT,
  title TEXT, uploader TEXT, duration REAL, thumb TEXT,
  status TEXT NOT NULL DEFAULT 'queued',
  progress REAL NOT NULL DEFAULT 0, error TEXT,
  lang TEXT, lang_conf REAL,
  audio_path TEXT,              -- 原始下载音频
  wav_path TEXT,                -- 16k 单声道 WAV（验收前永不删）
  sub_path TEXT,                -- 平台字幕（json3/vtt），用于 Diff 对照
  diar TEXT, diar_state TEXT,   -- 说话人分段 JSON / running|done|failed
  sentences TEXT,               -- 句表 JSON（句级时间+说话人），可懒生成
  opts TEXT NOT NULL DEFAULT '{}',  -- {translate,diarize,llm,asr}
  summary TEXT,
  created_at REAL NOT NULL, updated_at REAL NOT NULL,
  started_at REAL, finished_at REAL,
  review_done INTEGER NOT NULL DEFAULT 0,
  n_chunks INTEGER NOT NULL DEFAULT 0,
  n_done INTEGER NOT NULL DEFAULT 0,
  n_failed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE chunks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL, idx INTEGER NOT NULL,
  offset REAL NOT NULL, duration REAL NOT NULL,   -- 全局起点 / 时长（秒）
  wav_path TEXT,
  state TEXT NOT NULL DEFAULT 'pending',          -- pending|processing|done|failed
  attempts INTEGER NOT NULL DEFAULT 0,
  engine TEXT, model TEXT,                        -- cpu|gpu|cpu_whisper / 模型名
  lang TEXT, speaker TEXT, text TEXT,
  words TEXT,                                     -- 词级时间戳 JSON（相对本片起点），SenseVoice 为 NULL
  auto_sub TEXT,                                  -- 平台字幕按时间交集取到的参考文本
  confidence REAL, error TEXT,
  started_at REAL, finished_at REAL,
  UNIQUE(task_id, idx)
);

CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT, ts REAL, level TEXT, msg TEXT);   -- 只保留最近 5000 条

CREATE TABLE settings (k TEXT PRIMARY KEY, v TEXT);
```

### 句子层

chunk 只是**并行/重试单元**；用户看到的文本、时间、说话人、字幕都以句子为单位：

```
tasks.sentences = [{ i, start, end, speaker, ambiguous, candidates[{speaker,share}], text, chunk }]
```

- 切句：句末标点 + 说话人切换强制切 + 词间静音 >0.45s；短句并入、长句（>22s）在逗号处循环补切。
- 句级时间：优先用 chunk.words（whisper 原生词级时间戳）；没有则按字符权重插值并在说话人切换点吸附。
- 句级说话人：句区间与 diar turn 重叠投票，最佳/次佳 <1.6 判不确定（`?` + candidates），校对台可手改。
- 说话人编号按 diar 时间先后（先开口者 = 说话人1）；同一人的多个身份可在校对台合并。
- 导出：SRT 一句一条 cue（单行 ≤42 字符、CPS ≤20、跨说话人才加前缀），MD 按说话人分段，JSON 含 `sentences[]`。
- 说话人后处理：同人 <0.35s 间隔合并、夹在前后两句之间的 <0.45s 他人 turn 改判、<0.2s 孤立段清除。
- 疑似抢话：相邻 turn 间隔 <0.25s 且说话人不同时，句子标 `overlap`，校对台显示琥珀色「抢话」标签。
- 句级润色：`llm.polish_sentences` 按句 + 前后 2 句上下文润色，严格 JSON 数组、句序不变、失败保底原文；
  写 `transcript.polish.md`，句表仍存 ASR 原文。
- 老任务首次访问 `GET /api/tasks/{id}/sentences` 时现场生成并写回，不重跑 ASR。

### 状态机

```
tasks:   queued → downloading → extracting → segmenting → transcribing
                                                    ↓ 全部 chunk 终态
                 merging → (polishing) → ready / failed / archived
diar:    '' → running → done            （独立异步轨道，ready 后才回填 speaker）
chunks:  pending → processing → done
                    ↘ failed（attempts ≥ 3）→ 可 UI retry
```

**断点续传**：容器重启时 master 执行 `UPDATE chunks SET state='pending' WHERE state='processing'`
和 `UPDATE tasks SET status='queued' WHERE status IN ('downloading','extracting','segmenting')`，
`done` 的 Chunk 永不重跑；WAV / Chunk 文件在用户点「验收完成」前一律保留。

---

## 3. 目录树

```
asr-pipeline/
├── Dockerfile
├── docker-compose.yml         # 镜像 asr-pipeline:1.0.0，参数全部走 .env
├── .env.example               # 部署参数模板（复制为 .env）
├── entrypoint.sh              # master + uvicorn 双进程守护
├── requirements.txt
├── VERSION                    # 1.0.0
├── CHANGELOG.md
├── LICENSE
├── README.md
├── scripts/
│   └── fetch_models.sh        # 宿主机拉模型（hf-mirror 逐文件直取）
├── docs/
│   ├── API.md                 # 前后端契约
│   ├── HANDOVER.md            # 交接与实测记录
│   └── REPORT.md              # 交付报告
└── app/
    ├── main.py                # FastAPI 入口（静态站 + /api）
    ├── config.py              # 全部 env 配置、路径
    ├── db.py                  # SQLite schema / 事务 / 日志
    ├── api/routes.py          # REST + SSE + Range 音频 + 导出
    ├── static/{index.html,app.js,style.css}   # 无构建原生前端，三页
    └── pipeline/
        ├── master.py          # ★ 调度器：池监督、路由、准入、合并、心跳
        ├── worker.py          # worker 进程入口（cpu/gpu/cpu_whisper/media/diar）
        ├── engines.py         # SileroVAD / SenseVoice / Faster-Whisper / Diarizer / pack_chunks
        ├── media.py           # yt-dlp / ffmpeg / VAD 切片 / 平台字幕解析
        ├── merge.py           # 说话人对齐 + md/json/srt 生成
        ├── sentences.py       # 句子层：切句、句级时间/说话人、导出用句表
        ├── diarseg.py         # 说话人全局聚类 + 后处理 + 抢话切换点
        ├── diar_tune.py       # 离线调参：同一份 reports 换阈值重聚类
        ├── llm.py             # 供应商/Ollama：句级润色 / 摘要 / 翻译
        ├── providers.py       # ASR/LLM 供应商与模型注册、远端调用
        ├── rtsettings.py      # 运行期设置覆盖（env 默认值的动态层）
        ├── cookies.py         # cookie 分组、校验、落盘
        ├── urls.py            # 平台 URL 识别与规范化
        └── shm.py             # shared_memory 句柄 put/get/drop
```

### 数据路径（宿主机 → 容器）

```
<HOST_DATA>/            → /data（可写）
  db/app.sqlite3
  media/<task_id>/{src.*,audio16k.wav,chunks/00000.wav}
  exports/<id>.{md,json,srt,polish.md}
  state/master.json
  cookies.txt
<HOST_MODELS>/          → /models（只读）
  由 scripts/fetch_models.sh 落盘：sensevoice/、pyannote-segmentation-3.0/、
  faster-whisper-large-v3/、faster-whisper-large-v3-turbo/、faster-whisper-small/、
  silero_vad.onnx、3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx
<宿主机 cookies 文件>   → /secrets/cookies.txt（可选，只读；首次启动复制到 /data）
```

模型体积：脚本全量约 **5.5GB**（large-v3 ≈3.1GB、turbo ≈1.6GB、small ≈0.5GB、其余 ≈0.3GB）。
实际部署可只保留用得上的：默认 GPU/CPU 都走 turbo 时 large-v3 仅 `accurate` 档需要，
small 只是 turbo 缺失时的 CPU 兜底。

---

## 4. 部署与配置

### compose 事实（README 与 docker-compose.yml 保持一致）

| 项 | 值 |
|---|---|
| 镜像 | `asr-pipeline:1.0.0` |
| 容器名 | `${CONTAINER_NAME:-asr-pipeline}` |
| 端口 | `${WEB_BIND:-0.0.0.0}:${WEB_PORT:-8300}:8300` |
| 数据卷 | `${HOST_DATA:-./data}:/data` |
| 模型卷 | `${HOST_MODELS:-./models}:/models:ro` |
| 主机名解析 | `extra_hosts: host.docker.internal:host-gateway` |
| 健康检查 | `curl -fsS http://127.0.0.1:8300/api/health`（30s 间隔 / 3 次 / 90s 启动宽限） |
| 网络 | 不声明外部网络，只用默认 bridge，无外部网络依赖 |
| 资源 | `shm_size: 2gb`、`mem_limit: ${MEM_LIMIT:-11g}`、GPU 预留 1 张、日志 json-file 20MB×3 |

部署顺序固定为：`cp .env.example .env` → 按注释改 `HOST_DATA` / `HOST_MODELS` / `WEB_BIND` / `WEB_PORT` / `PROXY` / `OLLAMA_URL`
→ `bash scripts/fetch_models.sh ./models` → `docker compose up -d --build`。

### .env 变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `HOST_DATA` | `./data` | 宿主机数据目录 → `/data` |
| `HOST_MODELS` | `./models` | 宿主机模型目录 → `/models:ro` |
| `WEB_BIND` | `0.0.0.0` | 宿主机监听地址 |
| `WEB_PORT` | `8300` | 宿主机端口 |
| `CONTAINER_NAME` | `asr-pipeline` | 容器名 |
| `MEM_LIMIT` | `11g` | 容器内存上限 |
| `PROXY` | 空 | yt-dlp 使用的 HTTP 代理 |
| `OLLAMA_URL` | `http://host.docker.internal:11434` | 本地 Ollama |
| `OLLAMA_MODEL` | `qwen3:8b` | 本地兜底模型 |

### 引擎、切片与说话人参数

| 变量 | 默认 | 说明 |
|---|---|---|
| `ASR_CPU_ENGINE` | `whisper` | cpu 池引擎；`sensevoice` 为实验档 |
| `ASR_CPU_WORKERS` | `0` | cpu 池进程数；0 = 不启用（SenseVoice 实验时才调大） |
| `ASR_CPU_THREADS` | `2` | 每个 cpu worker 的 onnxruntime 线程数 |
| `ASR_GPU_WORKERS` | `1` | GPU worker 数 |
| `ASR_CPU_WHISPER_WORKERS` | `2` | cpu_whisper 池进程数 |
| `ASR_CPU_WHISPER_MODEL` | `faster-whisper-large-v3-turbo` | CPU 模型目录名；缺 turbo 时自动退 small |
| `ASR_GPU_MODEL` | `auto` | `auto` 优先 turbo；`accurate` 档用 large-v3 |
| `MEDIA_WORKERS` | `2` | 下载/切片进程数 |
| `DIAR_WORKERS` | `4` | 分离进程数 |
| `DIAR_THREADS` | `2` | 每个分离进程的线程数 |
| `DIAR_SLAB_SEC` | `240` | 分离分片时长（秒） |
| `DIAR_MERGE_THRESHOLD` | `0.38` | 全局聚类余弦阈值 |
| `DIAR_MAX_SPEAKERS` | `8` | 人数下限（每 15 分钟 +1，硬上限见下） |
| `DIAR_MAX_SPEAKERS_HARD` | `16` | 人数硬上限 |
| `DIAR_MIN_CLUSTER_SEC` | `12` | 噪声簇绝对下限 |
| `DIAR_CLUSTER_FLOOR_RATIO` | `0.01` | 噪声簇再取语音时长 1%（上限 150s） |
| `CHUNK_MIN` / `CHUNK_TARGET` / `CHUNK_MAX` | `15` / `40` / `60` | 切片时长（秒） |
| `CHUNK_STUCK_SEC` | `900` | 处理中超时重置 |
| `GPU_VRAM_RESERVE_MB` | `1200` | 派发前保留的显存 |
| `GPU_QUEUE_WATERMARK` | `3` | GPU 积压水位，超过开始向 CPU 降级 |

这些值都可在设置页的运行期设置里覆盖（`rtsettings`），env 只是默认。

### 绑核：cpuset 还是 cpus？

- `cpuset: "0-15"`：**绑核**，进程只能跑在 0-15 号核；16 vCPU 机器写 `0-15`。
  40 核机器写 `0-39`，`ASR_CPU_WORKERS × ASR_CPU_THREADS ≈ 核数 - 4`，即 `18 × 2 = 36`（留 4 核给 API/master/media/diar）。
- `cpus: 15.0`：**配额**，不绑定具体核，调度器仍可能迁移。两者二选一，绑核延迟更稳，推荐 `cpuset`。
- 默认 `whisper` 方案下 cpu 池为 0，上述公式只在 SenseVoice 实验档开启 cpu 池时生效；
  cpu_whisper（2 进程）与 diar（4 进程 × 2 线程）需要另行留核。

### GPU

compose 已声明：

```yaml
deploy:
  resources:
    reservations:
      devices: [{ driver: nvidia, count: 1, capabilities: [gpu] }]
```

需要宿主机已装 NVIDIA 驱动与 nvidia-container-toolkit。显存越宽裕越好；`accurate` 档的 large-v3 比 turbo 更吃显存。

### cookies

B站/YouTube 限制需登录态。三种方式任选：

1. 设置页直接上传（按站点分组，落盘到 `<HOST_DATA>/cookies.txt`）；
2. 手动放一份 Netscape 格式 cookies 到 `<HOST_DATA>/cookies.txt`（文件 >120 字节才会被使用）；
3. 只读挂载到 `/secrets/cookies.txt`，entrypoint 首次启动时复制到 `/data`。

改完 `docker compose restart` 生效。

### 代理

YouTube 通常需要代理：在 `.env` 里设 `PROXY=http://host.docker.internal:7890`（换成宿主机可达的代理地址）。
B站一般可直连；平台字幕是 best-effort，偶发 429 不影响转写。

---

## 5. 运维要点

| 场景 | 操作 |
|---|---|
| 单个 Chunk 重跑 | `POST /api/tasks/{id}/retry {"chunk_idx": N}`，或校对台里点该段「重跑」 |
| 整篇重跑 | `POST /api/tasks/{id}/retry {"stage":"all"}`（只重跑非 done 的）；前端入口在校对台顶部重跑组（全流程 / 仅 LLM / 仅说话人） |
| 验收完成 | `POST /api/tasks/{id}/review {"archived":true}` → 删除 media 下全部音频，保留 exports |
| 导出 | `GET /api/tasks/{id}/export?fmt=md\|json\|srt\|polish`（句子级；polish = LLM 标点重排版全文；非 polish 每次按当前 DB 现场重建） |
| 句子层 | `GET /api/tasks/{id}/sentences[?rebuild=1]` 看/重建句表；`PUT\|PATCH /api/tasks/{id}/sentences/{i}` {speaker,text} 改一句并同步重写导出 |
| 合并说话人 | `POST /api/tasks/{id}/speakers/merge` {"from":"说话人2","to":"说话人1"}（校对台身份合并走同一接口） |
| 补跑说话人分离 | 把 tasks.diar_state 置空即可，master 下一 tick 自动补跑（sweep_diar） |
| 看实时 | `GET /api/events`（SSE，1s 一帧全量轻量快照） |
| 看系统 | `GET /api/system`（每核 CPU / 显存 / 内存 / 队列 / worker 存活） |
| 看日志 | `docker compose logs -f`；master 心跳在 `/data/state/master.json`（含各池 alive/inflight） |

### 前端要点（三页）

- **任务台**：进度列只有进度条 + `完成/总数`；展开详情的 chunk 热力图里，已完成方块按说话人着色
  （下方列出说话人色例），灰=待处理 / 蓝=处理中 / 红=失败，悬停看 idx·时间·时长·说话人；
  耗时为 `started_at → finished_at`。全绿才算完成——有分片最终失败时任务直接 failed。
- **校对台**：句子级窗口化渲染（长文稿不卡），说话人 chip + 可编辑句子 + 起始时间；
  点整行播该句并在波形高亮，点 chip 就地改说话人（改完立刻重写 md/json/srt）；
  不确定时琥珀色 + 候选占比；顶部重跑组（全流程 / 仅 LLM / 仅说话人）；
  波形按画布像素列降采样后描上下包络线，下方有 16px 说话人色带；「平台字幕」只来自本任务的 `src.bili.vtt`；
  差异率为「去标点、保留词边界」后逐词比较（英文按词、中文按字），分母取两侧词数之和。
- **设置页**：LLM/ASR 通道是供应商 × 模型两级 —— Key / 限流（rpm·tpm·并发·超时·重试）配在供应商上，
  优先级与启停配在模型上，行内「+ 模型」加模型不用重填 Key；Cookie 按站点分组（Bilibili / YouTube / 其他），
  「已登录」只认各站登录 cookie（B站 SESSDATA，YouTube `__Secure-1PSID` 等）。
- 改前端记得递增 `index.html` 里的 `app.js?v=N` 与 `style.css?v=N`，避免浏览器吃缓存。

---

## 6. License / 第三方组件

本项目以 **MIT License** 发布，见 [LICENSE](LICENSE)（Copyright (c) 2026 LtcYGL）。

模型权重不随仓库/镜像分发，由 `scripts/fetch_models.sh` 从上游下载，遵循各自许可证：

| 组件 | 用途 | 许可证（以上游仓库为准） |
|---|---|---|
| OpenAI Whisper / Systran faster-whisper 权重 | ASR（large-v3、turbo、small） | MIT |
| SenseVoiceSmall（sherpa-onnx 转换） | 中文/粤语等 CPU ASR（实验档） | Apache-2.0 |
| pyannote segmentation-3.0 | 说话人分离 | MIT |
| 3D-Speaker eres2net | 说话人向量 | Apache-2.0 |
| Silero VAD | 语音活动检测 | MIT |

程序依赖：

- **yt-dlp**：上游以 Unlicense 发布；其可选组件/第三方构建可能带 GPL 代码，分发时需按对应许可证处理。
- **FFmpeg**：Debian 包，按编译选项为 LGPL/GPL；再分发镜像时需附带相应许可证与源码获取方式。
- 其余 Python 依赖见 [requirements.txt](requirements.txt)，许可证以各包元数据为准。

对外分发镜像或转写结果前，请自行复核上游模型卡的许可条款（尤其商用与署名要求）。
