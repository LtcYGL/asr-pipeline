# ASR 视频转写流水线 · 交付报告（v2）

> 目标：家庭服务器上单容器跑完整流水线 —— YouTube / B 站视频 → 下载 → VAD 切片 → 异构 ASR → 说话人分离 → LLM 后处理 → 校对与导出。
> 本文档按你要的四个阶段组织，末尾附 v2 相对 v1 的变更清单、实测验收表与已知限制。

---

## 阶段一 · 环境验证 / 架构 / 表结构 / 目录

### 1.1 前置验证结果（实测，非推测）

| 项目 | 你给的预期 | 实测 | 结论 |
|---|---|---|---|
| PVE 宿主 | — | 2×E5-2673v4（80 线程）、31 GiB | 虚拟机 102 HomeLab 分配 **16 vCPU / 18 GiB** |
| VM 可见资源 | 40 核 | `os.cpu_count()=16`，可见内存 **15.9 GiB**，根分区 47 GiB 可用 | **不是 40 核**，所有池大小走 env/自动探测，换机器不用改代码 |
| GPU | 2080s 16G | RTX 2080 **SUPER** 16384 MiB，驱动 580.178.04，CUDA 13.0，空闲 122 MiB | 可用；nvidia-container-toolkit 1.20.1 已装 |
| Docker | 需可用 | 29.9.3 + compose v5.7.0，14 个容器在跑（ollama/redis/postgres/qdrant/comfyui/mihomo…） | 可用；曾有 dockerd 写死失效代理导致 pull 全 EOF，已修（见附录） |
| 网络 | YouTube 可通 | B 站直连 200；**YouTube/Google 直连 000**；mihomo 7890 的订阅节点 delay 测试全部报错 | **YouTube 是阻塞项**，代理做成可配置项（设置页可测） |
| Ollama | 有 Qwen3 8B/27B | `qwen3:8b`(5.2G, Q4_K_M) 与 `qwen3.8:27b`(13G) 都在；OLLAMA_NUM_PARALLEL=1 | 只用 **8B**，27B 会顶爆 15G 内存 |
| ffmpeg / yt-dlp | 宿主机需装 | 宿主机两者都没装 → **装在镜像里**（ffmpeg apt，yt-dlp pip） | 不需要改宿主 |
| cookies.txt | 已有 | 宿主机 4 层内**没有任何 cookie 文件** → 建了 `<宿主机 cookies 路径>`（占位） | 现在可在设置页直接粘贴导入，见 4.2 |

### 1.2 架构拓扑（单容器）

```mermaid
flowchart TB
  subgraph C["Docker 容器 asr-pipeline（mem_limit 11g, shm 2g，不绑 cpuset）"]
    API["uvicorn / FastAPI<br/>REST + SSE + 静态站"]
    M["master 调度器（单进程事件循环）<br/>路由 / 超时 / 监督 / 合并 / LLM 线程池 / 热调"]
    subgraph P["worker 进程池（mp.spawn, spawn 上下文）"]
      CPU["cpu ×4<br/>SenseVoice int8<br/>2 线程/进程"]
      GPU["gpu ×1<br/>faster-whisper large-v3 或 turbo<br/>CUDA int8_float16"]
      CW["cpu_whisper ×1<br/>faster-whisper small int8<br/>降级通道"]
      MED["media ×2<br/>yt-dlp + ffmpeg + Silero VAD"]
      DIAR["diar ×3<br/>pyannote-seg + 3dspeaker emb<br/>2 线程/进程"]
    end
    SHM[("/dev/shm<br/>Chunk 音频")]
    DB[("SQLite WAL<br/>/data/db/app.sqlite3")]
  end
  EXT1["B 站（直连可达）"]
  EXT2["YouTube（需可用代理）"]
  OLL["Ollama qwen3:8b<br/>OLLAMA_URL"]
  REM["远端 OpenAI 兼容供应商<br/>（LLM / ASR，可选）"]

  API -->|POST /api/tasks 写队列| DB
  M -->|轮询 tasks/chunks| DB
  API -->|读| DB
  M -->|jobs 队列| CPU & GPU & CW & MED & DIAR
  CPU & GPU & CW & MED & DIAR -->|results 队列| M
  M -->|写一次 chunk 音频| SHM
  SHM -->|attach + copy| CPU & GPU & CW
  MED --> EXT1 & EXT2
  M -->|整篇合并后 · 远程优先| REM
  M -->|远程全失败 → 本地兜底| OLL
  M -->|导出 md/json/srt/polish + 心跳| API
```

**为什么不是 Celery/Redis**：单容器红线。任务队列就是 SQLite 状态机，进程间用 `mp.Queue`，不需要额外中间件。

### 1.3 SQLite 表结构（WAL）

```sql
CREATE TABLE tasks (
  id TEXT PRIMARY KEY, url TEXT NOT NULL, platform TEXT, title TEXT, uploader TEXT,
  duration REAL, thumb TEXT, status TEXT NOT NULL DEFAULT 'queued',
  progress REAL DEFAULT 0, error TEXT, lang TEXT, lang_conf REAL,
  audio_path TEXT, wav_path TEXT, sub_path TEXT,
  diar TEXT,            -- 说话人分离结果 JSON：[{start,end,speaker}]
  diar_state TEXT,      -- '' | running | done | failed
  opts TEXT,            -- {"translate":..,"diarize":..,"llm":..}
  summary TEXT, n_chunks INTEGER DEFAULT 0, n_done INTEGER DEFAULT 0,
  n_failed INTEGER DEFAULT 0, media_tries INTEGER DEFAULT 0,
  review_done INTEGER DEFAULT 0, created_at REAL, updated_at REAL,
  started_at REAL, finished_at REAL
);

CREATE TABLE chunks (
  task_id TEXT NOT NULL, idx INTEGER NOT NULL,
  offset REAL NOT NULL, duration REAL NOT NULL,
  wav_path TEXT, state TEXT NOT NULL DEFAULT 'pending',  -- pending|processing|done|failed
  attempts INTEGER DEFAULT 0, error TEXT,
  engine TEXT, model TEXT, lang TEXT, speaker TEXT,
  text TEXT, auto_sub TEXT, confidence REAL,
  PRIMARY KEY (task_id, idx)
);

CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, ts REAL, level TEXT, msg TEXT);
CREATE TABLE settings (k TEXT PRIMARY KEY, v TEXT);   -- runtime/chunk/asr/llm/proxy/providers/cookie
CREATE TABLE usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, kind TEXT, provider TEXT,
  tokens INTEGER DEFAULT 0, seconds REAL DEFAULT 0, ts REAL
);
```

状态机：

```
queued → downloading → extracting → segmenting → transcribing → merging → polishing → ready → archived
                                                        ↑            ↑
        （失败/中断可从任一阶段重跑：retry stage=download|extract|segment|llm|diar|all）
diar 独立轨道：diar_state '' → running → done（异步回填，不阻塞出片）
```

### 1.4 项目目录树

```
asr-pipeline/
├── app/
│   ├── config.py              # 全部环境变量与默认值
│   ├── db.py                  # schema / WAL / tx / 状态机 / usage
│   ├── main.py                # FastAPI 装配、静态资源 no-cache
│   ├── api/routes.py          # 全部 REST + SSE
│   ├── pipeline/
│   │   ├── master.py          # 调度器：派发/路由/降级/监督/合并/热调/心跳
│   │   ├── worker.py          # worker 进程：asr/probe/media/diar
│   │   ├── engines.py         # SenseVoice / Whisper / Silero VAD / Diarizer
│   │   ├── media.py           # yt-dlp / ffmpeg / 字幕 / VAD 切片
│   │   ├── shm.py             # shared_memory 生命周期
│   │   ├── merge.py           # 说话人对齐、md/srt/json 生成
│   │   ├── diarseg.py         # 说话人全局层次聚类
│   │   ├── diar_tune.py       # 阈值扫描工具
│   │   ├── llm.py             # 润色/摘要/翻译（分段）
│   │   ├── providers.py       # 远端供应商链 + 令牌桶 + 重试 + 用量
│   │   ├── rtsettings.py      # 可热改设置 + 硬件探测/推荐
│   │   └── cookies.py         # cURL/JSON/header/Netscape 解析与写盘
│   └── static/                # index.html + app.js + style.css（原生 JS，无构建）
├── scripts/fetch_models.sh    # 模型下载（断点续传）
├── docs/{API.md,REPORT.md,img/*.png}
├── Dockerfile  docker-compose.yml  entrypoint.sh  requirements.txt  README.md
```

### 1.5 部署位置（服务器）

| 用途 | 路径（示例占位） |
|---|---|
| 代码 | `<部署目录>/asr-pipeline` |
| 数据（DB/媒体/导出/状态/缓存） | `<HOST_DATA>`（默认 `./data`） |
| 模型（只读挂载） | `<HOST_MODELS>`（默认 `./models`） |
| cookies 源文件（只读挂载） | `<宿主机 cookies 路径>`（可选） |
| 访问 | `http://<WEB_BIND>:<WEB_PORT>`（默认 `http://127.0.0.1:8300`） |

---

## 阶段二 · 容器化与资源绑定

### 2.1 Dockerfile 要点

- 基础镜像 `nvidia/cuda:12.6.3-cudnn-runtime-ubuntu22.04`（faster-whisper 需 cuDNN，不用 devel 省 3GB）。
- apt 走 `mirrors.aliyun.com`、pip 走清华源；装 `python3 python3-pip ffmpeg curl libgomp1 tzdata`。
- 依赖全走 ONNX / CTranslate2，**没有 torch**（镜像小、启动快）。
- `ENV OMP_NUM_THREADS=1`：多进程池下让 onnxruntime 自己开线程会互相踩。
- 构建必须 `docker build --network=host`（build 期间 apt/pip 走宿主网络）。

### 2.2 compose 关键段

部署参数、卷、端口、健康检查与全部 env 默认值，统一以根目录 `docker-compose.yml` 与 `.env.example` 为准；
本文不再复制 compose 片段（历史片段已与 1.0.0 脱节）。速查见 [README.md](../README.md) 的「快速开始」与「部署与配置」。

### 2.3 核绑定与线程预算

| 写法 | 语义 | 结论 |
|---|---|---|
| 不设（默认） | 容器可用 VM 全部核，PVE 加核后立即受益 | **v2 默认**，配合设置页"自动探测" |
| `cpuset: "0-15"` | 钉在指定逻辑核，缓存局部性好、抖动小 | 需要稳定延迟时用；换机器要改 |
| `cpus: 15.0` | 只是配额上限，进程可在任意核跑 | 想给别的容器留弹性时用 |

线程预算公式（实测校准）：

```
占用逻辑核 ≈ CPU_WHISPER_WORKERS × ASR_CPU_THREADS + DIAR_WORKERS × DIAR_THREADS + MEDIA_WORKERS
         = 3×2 + 3×2 + 2 = 14            ← v3 默认（whisper 兜底池）；SenseVoice 实验模式换成 CPU_WORKERS×THREADS
内存 ≈ CPU_WHISPER_WORKERS × 1.35GB + DIAR_WORKERS × 0.5GB + 基线 1.5GB ≈ 7GB（mem_limit 11g）
```

**40 核机器怎么配**：先算内存再算核。每个 SenseVoice worker ≈700MB，40 核若给 64GB 内存：`ASR_CPU_WORKERS=24, ASR_CPU_THREADS=2`（24）+ `DIAR_WORKERS=8, DIAR_THREADS=2`（8）+ media 4 = 36；内存不足就减 CPU worker，**核数不是瓶颈，内存才是**。设置页勾"自动探测"时这些值由 `rtsettings.suggest()` 按真实核数/内存/显存推导。

### 2.4 GPU / cookies 挂载

- GPU：compose `deploy.resources.reservations.devices`，宿主已装 nvidia-container-toolkit、daemon.json 有 nvidia runtime；容器内 pynvml 做准入。
- cookies：宿主文件只读挂入，入口脚本 `cp -f /secrets/cookies.txt /data/cookies.txt`（yt-dlp 会回写 jar，只读挂载直接 OSError）。**v2 起可直接在设置页粘贴导入**，写的就是 `/data/cookies.txt`，下一次 yt-dlp 调用即生效。

---

## 阶段三 · 调度器（核心）

### 3.1 派发循环

`master.py` 单线程事件循环，`TICK=0.2s`：`drain()` 收结果 → `check_timeouts()` → `supervise()` → `poll()` 轮询 DB → `reload_runtime()` 热调 → `heartbeat()` 写 `/data/state/master.json`。

- 每个角色一个 `mp.Queue`，一条共享 `results` 队列（spawn 上下文，避免 fork 继承 CUDA/ORT 状态）。
- **in-flight 用 uuid 做 key**：曾用 `(kind,task_id,idx,stage)` 元组，worker 回包少带 idx 就永远匹配不上 → in-flight 泄漏 → 池子"永远满"，diar 派到第 3 片永久停摆。改 uid 后彻底免疫字段不一致。
- 监督：5 分钟内死亡次数对应退避 `0/5/15/60s`，重启时把该池 in-flight 任务 requeue，不会重启风暴。

### 3.2 路由与降级（`master.route`）

| 条件 | 去向 |
|---|---|
| 任意语种、GPU 空闲且无积压 | gpu 池（faster-whisper turbo / large-v3，`ASR_GPU_MODEL=auto`） |
| GPU 积压超过水位 / 显存不足 / 抖动 | cpu_whisper 池（**同一个** whisper large-v3-turbo 的 int8） |
| GPU worker 抛 OOM | 该任务进 `prefer_cpu` 集合，attempts 不累加，重派 cpu_whisper |
| 引擎切到 SenseVoice（实验） | 中英走 cpu 池 SenseVoice int8（RTF 0.13），小语种仍 gpu/whisper |
| GPU worker 抛 OOM | 该任务进 `prefer_cpu` 集合，attempts 不累加，重派 CPU |
| 本地 ASR 抛错 | 依次试远端 `asr` 供应商（OpenAI 兼容 `/audio/transcriptions`），成功即计用量 |

### 3.3 共享内存（防内存爆炸）

master 读一次 chunk WAV → 写 `shared_memory` → worker attach 后 `copy` 到本地 → 回包 → master `unlink`。`shm.py` 的 put/get 用 `try/finally` + `del view` + `close()`：np.ndarray 导出的指针不释放就 close 会抛 `BufferError: cannot close exported pointers exist` 且段永不释放（v1 的头号内存泄漏）。

### 3.4 VAD 切片（v2 修复的重点）

- **v1 是假 VAD**：手写的 silero 推理对真人语音最大概率只有 0.037（v5 模型输入语义不对），`vad_segments` 永远返回空 → 回退"60 秒硬切"，所以早期任务 53 个 chunk 全是 60.0s、offset 首尾相接。
- **v2 改用 `sherpa_onnx.VoiceActivityDetector`**（同一 silero_vad.onnx，threshold 0.5 / min_silence 0.35 / min_speech 0.20）。
- 切片策略：`pack_chunks()` 只在**静音边界**断句，目标 40s、最长 60s、最短 15s；相邻短静音合并，绝不按固定时长切。
- 实测（5m27s 中文）：9 个 chunk，时长 36.6/35.5/35.0/37.4/38.8/38.5/38.6/37.0/18.7，offset 全部落在停顿处。
- 纯音乐/无语音：检测到 0 段语音时按上限硬切（避免空任务），这类内容本来就不适合 ASR。

### 3.4b 引擎统一（v3）：同一 Whisper 家族，CPU 只是慢一点

v2 是"异构"设计：GPU 用 Whisper large-v3、CPU 兜底用 SenseVoice。实测问题：两套模型对同一段的断句/用词风格不同，一个任务里混着两种引擎的文本，导出的语料前后不一致；SenseVoice 英文明显更弱，而用户素材大量是英文访谈。

离线 A/B（容器内，60s chunk，16 vCPU）：

| 引擎 | 加载 | 单块耗时 | RTF | 输出字数 |
|---|---|---|---|---|
| GPU turbo（ctranslate2 CUDA int8_float16） | 12.6s | 1.2s | 0.02 | 305 |
| CPU turbo（ctranslate2 int8） | 7.0s | 76.2s | **1.27** | 336 |
| CPU SenseVoice int8（sherpa onnx） | 3.4s | 8.1s | 0.13 | 111 |

结论与取舍：

- **默认同族**：GPU 与 CPU 兜底都用 `faster-whisper-large-v3-turbo`（同一 tokenizer、同一解码策略），CPU 只是 RTF 从 0.02 变 1.27。GPU 忙不过来才用 CPU，用户能接受"慢"，不能接受"风格漂移"。
- **CPU 池只开 2~3 路**（每进程 ~1.35GB，16 线程机器硬上限），不搞 32 个小进程——那是 SenseVoice 时代的算法。
- **SenseVoice 降级为可选开关**：设置页"识别引擎 → CPU 引擎"里可选，中文快 10 倍，适合"只要中文且 GPU 长期被占"的场景；默认关闭并在 UI 标注"实验"。
- 路由随之简化：语种不再决定去哪个池（whisper 全语种），只由 GPU 是否有空位决定。
- Qwen3-ASR 1.7B（2026 英文 WER 5.59，中文 AISHELL-2 CER 2.71）列为下一阶段"GPU 中文专用引擎"，需要 transformers/vLLM，ctranslate2 不支持，暂不引入。

### 3.4c 语种判定与平台字幕（v3 修复）

- **语种**：whisper 每块都自带语言检测，`on_asr` 在 `tasks.lang` 为空时直接用它回填（探测作业只作补充）；`poll()` 每 tick 还有一条兜底 SQL（从 `chunks.lang` 取第一条），老任务也会被补上。三路 probe 仍保留（前/中/后 30s），池子满时借 GPU 空位，不再被 ASR 饿死。
- **B 站 CC**：yt-dlp 取不到 B 站字幕。v3 改为 `fetch_bili_cc()`——用 SESSDATA 调 `x/player/v2` 拿 `subtitle_url`，再拉 JSON 转 VTT；`src.info.json` 里没有 `cid` 时先调 `x/web-interface/view` 补。字幕是 **best-effort**：失败只 warn，不影响下载/转码/识别。
- **实测**：4m19s B 站视频（BV11AyUz6E6h）自动抓到 CC，7/7 chunk 全部写入 `auto_sub`，Review 里每段出现差异点与行内 diff（差异率 164.2%——平台 CC 与 ASR 文本差异大时说明该 CC 是 UP 主自己的文案/机器字幕，仅作参考）。
- **YouTube 自动字幕**目前对本 IP 429（`字幕下载跳过`），拿到代理配额后会自动恢复；B 站视频带 CC 的比例本身不高，没有 CC 时 diff 界面零变化。

### 3.5 说话人分离：分片并行 + 全局聚类 + 异步回填

1. 任务出片后 `start_diar` 把音频按 `DIAR_SLAB_SEC=120` 切片，派给 3 个 diar worker 并行。
2. 每片只读该段（`soundfile` 按 start/end），输出片内 segments + 每个局部身份的归一化 embedding；实测 120s 片约 90~100s（2 线程最优：1 线程 289s、4 线程 122s）。
3. 全部片完成后 `finish_diar` 调 `diarseg.cluster()`：按语音时长加权成质心 → 短簇（<6s）并入最相似簇 → 反复合并最相似一对直到余弦 < `DIAR_MERGE_THRESHOLD(0.45)`；簇数超 `DIAR_MAX_SPEAKERS(8)` 时强制继续合并 → 按权重降序编号。
4. `apply_diar` 用 `merge.assign_speakers`（时间戳交集取最长）回填 `chunks.speaker`，重写导出，**不重跑 ASR/LLM**。
5. 每片 reports 缓存到 `/data/state/diar/{tid}.json`（约 2MB/50min），改阈值重聚类只要 **10 秒**（`python -m app.pipeline.diar_tune <tid> 0.4 0.45 0.5`）。
6. 想重跑分离：`POST /api/tasks/{id}/retry {"stage":"diar"}`（删缓存、清标签，sweep 自动补派）。
7. **分片级断点**：每完成一片就把 reports 追加写入 `{tid}.partial.json`，容器重启/重新部署后 `start_diar` 按已完成的 `[start,end]` 跳过，日志显示「说话人分离续跑: 已完成 N 段」。开发期 26 片的 50 分钟视频不必每次从头重算。
8. **分片级重试**：单片失败（典型是内存紧张时 libsndfile 打不开 wav 报 System error）不留下时间空洞——放回队列重试最多 2 次，仍失败才计入完成。

> 为什么不是逐片贪心：v1 每个局部身份只与已有质心比一次，够不上就新建，52 分钟播客裂成 **113 个说话人**。全局聚类后收敛到 6~8 人。

### 3.6 合并与 LLM（远端优先）

- 合并：所有 chunk 到 `done|failed` 且无 pending 才触发；生成 `transcript.md/.json/.srt` 写入任务目录并复制到 `/data/exports/{id}.{md,json,srt}`。
- LLM 链（`providers.chat`）：`llm` 类供应商按 `priority` 依次试 → 全部失败回落本地 Ollama。每次调用前过令牌桶（rpm/tpm 滑动窗口，超限**就地等待**而非丢弃）；429 尊重 `Retry-After`、5xx/超时按 `retries` 指数退避；成功即累加 `providers.usage` 与 `usage` 表。
- 只处理整篇合并后的文本（润色 → 摘要 → 翻译），按 2400 字分段；单段失败保留原文，不会丢全文。
- 显存现实：只用 `qwen3:8b`；27B 不碰（13GB + KV 会打爆 15G 机器）。

### 3.7 容错与断点续传

| 场景 | 行为 |
|---|---|
| 容器重启 | `processing→pending`；`downloading/extracting/segmenting→queued`；`merging/polishing→transcribing`；`diar_state=running→''`；已 done 的 chunk 不重跑 |
| worker 被 OOM 杀 | 监督重启 + 该池 in-flight requeue；进程内 OOM 触发 prefer_cpu 降级 |
| 下载/转码/VAD 失败 | `media_tries` <3 回上一阶段重试，≥3 任务 `failed` |
| 任务卡住 | `JOB_TIMEOUT_SEC` 超时 requeue（attempts 不累加） |
| 暂存删除 | **只有** UI 点"验收完成"才清 media 目录、`wav_path=NULL`、转 `archived` |
| 分离中重启 | partial 断点续跑：已算完的分片不再重算；单分片异常自动重试 2 次 |
| 润色导出 | `GET /api/tasks/{id}/export?fmt=polish` 读 `exports/{id}.polish.md`（v2 曾找 `{id}.polish` → 永远 miss，回退把摘要当润色结果） |
| 部分重跑 | `retry` 支持 chunk_idx 或 `stage=download|extract|segment|llm|diar|all`（v1 的 `stage=llm` 会因状态已是 merging 而被跳过 → 任务永久卡住，v2 改为回到 transcribing 重新走合并） |

---

## 阶段四 · WebUI

### 4.1 后端（`app/api/routes.py`，契约见 `docs/API.md`）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/tasks` | 批量投递；服务端清洗追踪参数（spm_id_from/vd_source/si…）、去重，返回 `{created, skipped}` |
| GET | `/api/tasks`、`/api/tasks/{id}` | 列表 / 详情（含 chunks、usage） |
| GET/PUT/PATCH | `/api/tasks/{id}/chunks[/{idx}]` | 读 / 改文本与说话人（前端用 PATCH） |
| GET | `/api/tasks/{id}/events`、`/diar`、`/waveform?points=N` | 事件时间线、分离段、波形峰值（服务端计算并缓存） |
| GET | `/api/tasks/{id}/subs` | 平台字幕 vs ASR 对照 |
| POST | `/api/tasks/{id}/review`、`/retry` | 验收完成（清理+归档）、单块或单阶段重跑 |
| DELETE | `/api/tasks/{id}` | 删除任务与暂存 |
| GET | `/api/tasks/{id}/export?fmt=md|json|srt|polish` | 导出（缺文件现场生成） |
| GET/HEAD | `/api/tasks/{id}/audio[/{idx}]` | 整段 / 单块音频，支持 Range 206 |
| GET | `/api/system`、`/api/events` | 系统快照、SSE 每秒一帧 `{ts,tasks,system}` |
| GET/PUT | `/api/settings` | 资源/切片/引擎/LLM/代理；运行时参数**热调**，无需重启 |
| GET/PUT | `/api/providers`、`POST /api/providers/{id}/test` | 供应商管理（key 不回传、本地/云端标记、云端优先排序）与鉴权测试 |
| POST | `/api/providers/models` | 按 base_url + key 拉 `/v1/models`，前端把 model 输入框换成下拉 |
| GET/POST/DELETE | `/api/cookies`、`/api/cookies/{domain}/{name}`、`/api/cookies/verify` | 站点下拉 + **upsert**（同 domain+name 覆盖、新名追加）+ 行级删除 + 带登录态校验 |
| POST | `/api/settings/test-proxy` | 同时测 B 站与 YouTube 连通性 |

### 4.2 前端（原生 JS + 无构建，`/app/static`）

三页，信息密度优先：

| 页面 | 内容 |
|---|---|
| **Dashboard `#/`** | 顶部常驻资源条：每核竖条 + GPU 显存/利用率 + 内存 + 队列 + worker 存活（v3 显示 **Whisper** 池，SenseVoice 池为 0 时自动隐藏）；整条点击弹全屏监控浮层。投递卡片（批量链接、翻译目标、说话人、LLM）。任务表：平台/时长/语言/进度/状态/**耗时（finished−created，未完成显示"进行中 Xm"）**/操作；**展开行内嵌 chunk 热力图** + 元信息网格 + 用量 + 阶段时间线 + 导出/重跑/验收（v3 起行尾不再放"重跑"，避免误触） |
| **Review `#/review/{id}`** | **v3 改为覆盖式抽屉**（保留深链，Esc 关闭，任务台仍在下层）。左栏按 chunk 的段落：时间戳、说话人、引擎、置信度、**每段"↻ 重跑"**，contenteditable 失焦即存；发言人小节 chips：**悬停高亮波形区间、点击只播该区间**；有平台字幕时行尾细色点（差异率）+ 点击展开行内 diff。右栏：波形（整段峰值 + chunk 边界 + 说话人色带 + 播放头 + 悬停高亮）、播放器 + **播放时音柱动画**、上/下一段、循环、0.8~1.5×、**严格段内播放**、**润色结果面板（只读、复制/下载）**、导出 MD/JSON/SRT/润色版、验收卡片 |
| **Settings `#/settings`** | 7 张卡（v3）：①资源与调度（自动探测 + 各池大小 + 显存预留 + 队列水位）②切片（min/target/max/VAD 三参数）③识别引擎（GPU turbo/large + **CPU 引擎 whisper/sensevoice 单选**，缺模型置灰）④**LLM 通道**（合并了 v2 的"LLM 润色"与"远端供应商"：远程优先开关、本地 Ollama、供应商表格、模板下拉添加、行内用量分云端/本地、行点击开右侧抽屉改全部参数、可"拉取模型"变下拉、至少保留一条通道）⑤Cookie（站点下拉 + upsert 导入 + 已存条目表格 + 逐条删除 + 清空 + 两站点校验）⑥代理（输入 + 一键测 B 站/YouTube）⑦数据（占用、导出目录、归档数） |

数据流：`EventSource('/api/events')` 每秒一帧全量 `tasks+system` 增量 patch，4s 无帧判为断线；静态资源带 `Cache-Control: no-cache`（前端 `?v=N` 兜底）。

### 4.3 导出格式

- **Markdown**：标题 / 来源 / UP 主 / 时长 / 语言 / 摘要 / 正文（`[mm:ss] 说话人N 文本`）——给人读、给 RAG。
- **JSON**：`{version, task:{...}, chunks:[{idx,offset,duration,start,end,state,engine,model,lang,speaker,text,auto_sub,confidence}]}`——给训练，含完整时间戳与元数据。
- **SRT**：标准字幕，带说话人前缀。
- **润色版 MD**：LLM 重排标点后的阅读版（与原文分离，校对不会被模型改写污染）。

### 4.4 实测验收记录

| 用例 | 结果 |
|---|---|
| 3m32s 英文 MV（BV1GJ411x7h7） | 端到端 ~40s；lang=en；diar 回填说话人1×3 + 说话人2×1；导出三格式正常 |
| 18m57s 中文政论（BV1ngyZzoE8s） | 19 chunk；摘要 328 字质量正常；diar 10 片回填后全"说话人1"（单人演讲，符合预期） |
| 52m42s 3 人播客（BV1qByfz4EjN） | 53/53 chunk、0 failed；27 片并行分离；旧逐片贪心裂成 113 个身份 → 全局层次聚类后收敛（embedding 缓存可秒级重聚类调阈值） |
| 5m27s 中文探店（BV1C2y2zYEV8） | **VAD 修复验证**：9 chunk，时长 36.6~38.8s，offset 全在静音边界 |
| 50 分钟中文（BV1oa17zVEBa，口音） | 79/79 chunk done，0 failed；摘要 1228 字；润色+摘要走远端供应商链，`usage` 累加 **requests=6 / tokens=18814**，provider 侧用量同步 |
| 同上 · 说话人分离（重启后续跑 25 片） | `diar_state=done`，220 段聚成 **2 个说话人**（1809s / 1038s）；chunk 回填 说话人1×48 + 说话人2×27 + 未定×4 —— 49 分钟双人对谈正确二分 |
| Review 段内播放（CDP 实测） | 点第 3 段 → `currentTime` 跳到 76.46（= chunk offset）；设 114.9（> end−0.03）→ 下一次 timeupdate 暂停并回弹段首；波形非透明像素 26064 |
| Review 发言人小节 | 裁到 chunk 边界 + 同说话人相邻小节（段间静音 <1.2s）合并 + 丢 <2.5s 碎片 + 单人 chunk 显示“SPK01 全程” + 最多 8 个（其余 “+N”）；79 chunk 共 89 个 chip（合并前 268） |
| 自动探测（runtime.auto） | PUT 打开自动探测后 12s 内池子按硬件重算（cpu 4→5、diar 3→2，旧公式）；修分档后稳定 cpu 4 / diar 3，与 `GET /api/settings.suggested` 一致；容器不设 `cpuset`，加核即长 |
| 远端供应商 | PUT 创建（ollama `/v1`）→ test 返回 `{ok:true,latency_ms:84}`；真实润色走它并计用量；失败自动回落 Ollama |
| Cookie 导入 | 粘贴裸 Cookie 头 → `present:true, count:3, domains:[bilibili.com], has_sessdata:true`；假 cookie verify 返回 `ok:false, 未登录(code=-101)` |
| 运行时热调 | Settings 改 cpu_workers 4→5→4，日志 `热调 cpu: 4 -> 5`，`/api/system` 与 master.json 同步，无需重启 |
| 音频 Range | `GET /audio` 200（36MB）；`Range: bytes=0-1023` → 206 |
| **v3 引擎统一** | 容器内 A/B：GPU turbo RTF 0.02 / CPU turbo int8 1.27 / SenseVoice 0.13；默认 whisper 同族，`ASR_CPU_WORKERS=0`、`CPU_WHISPER_WORKERS=2~3`，/api/system workers `cpu 0 / whisper 3` 全 alive |
| **v3 B 站 CC** | BV11AyUz6E6h（4m19s）自动抓 CC → `sub_path=/data/media/.../src.bili.vtt`，7/7 chunk 写入 `auto_sub`；diff 点展开显示"差异率 164.2% + ASR / 平台字幕"对照 |
| **v3 语种回填** | 9e9c42658290（英文访谈，79 chunk）`tasks.lang` 由 whisper 检测回填为 `en`；`poll()` 兜底 SQL 把老任务也补齐 |
| **v3 三页 UI（CDP 实测）** | Settings `.set-card`=7，供应商行点击开抽屉（name/base_url/api_key/model + 拉取模型），Esc 关闭；Review `.rv-panel` 打开、7 段、音频时长 258.86s、chunk 重跑按钮 7 个；Dashboard 资源条 Whisper 3/3 |
| **v3 Cookie upsert** | 站点下拉 + 同 domain+name 覆盖，行级 DELETE 生效；verify 返回 `bilibili ok user=…`；早期误写入 youtube.com 的 25 条垃圾已清 |
| **v3 供应商模型拉取** | `POST /api/providers/models` 对本地 Ollama 返回 `{ok:true, models:[qwen3.8:27b, qwen3:8b]}` |
| 删除 / 验收 | DELETE → `{ok:true}` 后 404；review → media 清空、wav_path=NULL、archived |
| **v4 YouTube 全链路** | ac7cf5403f55（`dQw4w9WgXcQ`，3m33s，2026-11-28）：下载 → 4/4 chunk → **auto_sub 4/4**（`src.en-orig.json3`，52 条 cue）→ diar 24 段 → `status=ready`；SRT 导出正常 |

### 4.5 已知限制 / 待你处理

1. ~~YouTube 仍不通~~ **已恢复（2026-11-28 复测）**：mihomo 节点恢复，YouTube 首页 200/1.67s，yt-dlp 元数据+音频+自动字幕主轨全部可下；整篇 YouTube 任务已跑通（见 v4 补丁）。只有多语种翻译轨偶发 429，已用 `--ignore-errors` 容错。
2. **cookies.txt 现在是占位（需要你处理）**：B 站高码率/会员/"抢先看"（例如 BV14msS6DEHi）会失败。设置页粘贴一次 Cookie 头即可，下一次任务生效（无需重启）。
3. **只有 16 vCPU / 15.9 GiB**：不是 40 核。池大小走 env 或"自动探测"，换机器只改设置；**内存先算够**（每 SenseVoice worker ~700MB）。
4. **说话人标签是粗分**：单人演讲会全给"说话人1"（正确）；对话场景按时间重叠取最长，允许非绝对真值。`eres2net` 对同性别男声跨片余弦仅 0.40~0.45，所以默认阈值 0.45 + 上限 8 人；音乐/掌声/远场会落到小簇。
5. **Review 显示原始 ASR 文本**（供校对），LLM 润色版是独立导出，不改写原文。
6. **磁盘**：根分区只剩 ~47G，长视频（>3h）暂存要留意；可把 `/data` 换到 NFS。
7. **CPU 兜底是同族 turbo int8，但 RTF≈1.27**：一个 60s chunk 要 76s（SenseVoice 只要 8s）。GPU 长期占满时任务会明显变慢；要快就切"识别引擎 → sensevoice（中文加速）"，代价是风格与英文质量。
8. **平台字幕是 best-effort**：B 站 CC 需要登录态且只有部分视频有；YouTube 自动字幕主轨现在能下（json3，实测 52 条 cue），翻译轨偶发 429 不影响主轨。没有字幕时 diff 功能不出现，不影响转写。
9. **说话人只做"每块主导说话人"**：chunk 内更细的说话人切换只在校对台的小节里展示；不切分 chunk 本身（chunk 仍是存储/重跑/导出的单位）。

---

## 附：v3 相对 v2 的变更清单

1. **引擎统一**：GPU 与 CPU 兜底都是 `faster-whisper-large-v3-turbo`（同族同 tokenizer），SenseVoice 降为设置页可选的"中文加速（实验）"。
2. **池结构**：`ASR_CPU_WORKERS=0`、`ASR_CPU_WHISPER_WORKERS=2~3`；路由不再按语种分流，只按 GPU 空位/积压/显存决定。
3. **语种回填**：whisper 检测结果直接写 `tasks.lang`；`poll()` 兜底 SQL；probe 池满时借 GPU 空位。
4. **B 站 CC 抓取**：`fetch_bili_cc` 用 SESSDATA 调 `x/player/v2`，缺 cid 时补 `x/web-interface/view`；字幕失败不影响主流程。
5. **Cookie 管理重做**：站点下拉、upsert（同 domain+name 覆盖、新名追加）、行级删除、`^%^` 污染清理（Windows 复制 cURL 会把 `%2C` 转义成 `^%^2C`，v2 的 SESSDATA 就是这样坏的）。
6. **供应商**：本地/云端标记与排序（云端优先、本地垫底）、`POST /api/providers/models` 拉模型、用量分云端/本地。
7. **前端三页改版**：Dashboard 去行尾重跑、修"耗时"列；Review 改抽屉、加润色面板/每段重跑/chip↔波形联动/音柱动画；Settings 8 卡合并为 7 卡（LLM 通道 + 识别引擎 CPU 引擎单选）。
8. **公平调度**：diar 先给每个任务一片再填满，避免小任务排在大任务后面。
9. **导出兜底**：`/export` 缺文件按 DB 现场生成，补齐晚到的 auto_sub/speaker。

## 附：v4 补丁（2026-11-28）

1. **供应商数字字段提交修复（sNumE）**：设置页供应商抽屉里的数字输入用 `data-e` 存值、`sNum` 用 `data-f`；v3 把抽屉字段错挂成 `data-f`，改完保存不生效（读回旧值）。现在抽屉统一 `sNumE`，任务台/切片卡仍用 `data-f`。
2. **推理模型关思考链**：`providers.py` 对命中 `qwen3|qwq|deepseek-r1|reason|thinking` 的模型自动加 `enable_thinking=false`，对方返回 400/422 且报错里提到该字段时自动退回不带该字段重试。实测同一 chunk 202.9s → 23.0s。
3. **说话人分离断点续传**：diar 每处理完一片就把中间状态写 `/data/state/diar/{tid}.partial.json`（已算 embedding + 已聚类分段），master 重启或 diar worker 被热调杀掉后，sweep 从 partial 接着跑，不从头重算；任务完成后 partial 删除。
4. **YouTube 字幕 429 容错**（本次新增）：`_fetch_subs` 请求轨道顺序改为 `en,en-orig,zh-Hans,zh-CN,zh,en-US` 并加 `--ignore-errors`。旧逻辑第一条翻译轨 429 就让 yt-dlp 非零退出、已下好的 en 也丢弃；现在单轨失败继续下其余轨，只要落了任一字幕文件就算成功（日志从"跳过"变"部分成功"）。实测该视频拿到 `src.en-orig.json3` 52 条 cue。

## 附：v5 补丁（2026-11-28 · 8 项整改）

1. **B 站平台字幕串号（关键 bug）**：根因不在缓存也不在 `info['id']`，而是 `/x/player/v2` 的响应会**串号**——把别的视频的 AI 字幕塞进本视频的 `subtitles`，或返回空 `subtitle_url`；旧代码直接取 `subtitles[0]` 写盘。铁证：任务 62a3c184ae61（BV14sbj6wE5u / cid 41611757864，35m19s）下到的字幕 URL 内嵌 aid/cid 属另一条"手机镜头膜评测"视频。同批 15 次对比：`/x/player/v2` good 2 / wrong 3 / empty 5，`/x/player/wbi/v2`（yt-dlp 用的那个）good 10 / wrong 0 / empty 0。修法：`media.py` 优先 wbi 端点、失败回退 v2，最多 6 次重试；**按 aid+cid 校验字幕归属**（AI 字幕 URL 前 58 位就是 `{aid}{cid}`），同批至少一条能自证才信任整批；多 P 按分 P 号取 `pages[p-1].cid`（yt-dlp 的 info 不带 cid，旧回退永远取 P1）；按时长过滤明显不同片的轨。实测该任务拿到 **687 条 ai-zh**（首条"这里是404号档案馆"，末条 35:16"我们下个故事见"），与 ASR 文本吻合；旧 `src.bili.vtt` 只有 102 条错文案。
2. **任务台 chunk 色带**：`/api/tasks` 与 `/api/events` 的每个任务附 `cks`（按 idx 的状态串 p/r/b/d/f），前端在进度格下方画一条 5px 细带——**切片一完成就出现**，待处理灰 / 重试排队橙 / 处理中蓝 / 完成绿 / 失败红，不用先展开详情。`/api/tasks/{id}/chunks` 的热力图图例同步补"重试"。
3. **全绿才算完成**：旧逻辑"done+failed 覆盖全部 chunk 就合并"，有分片最终失败的任务也会变成 `ready`，色带里一条红点也被"就绪"盖住。现在合并前先看 `n_failed`：>0 则任务直接 `failed`（error 形如 "3/54 个分片最终失败"），可整条重跑或在 drills 里逐片重跑。
4. **耗时口径**：`db.set_status` 进入运行态时 `started_at=COALESCE(started_at,now)`、同时清 `finished_at`；`poll()` 每 tick 再补一条兜底 SQL（raw UPDATE 的 downloading/merging/polishing 分支没经过 set_status）。前端耗时 = `started_at → (finished_at||now)`，缺 started_at 才回落 created_at，hover 给出创建/开始/完成/总时长——不再是"按刷新时刻算"。
5. **重跑入口搬家**：任务台行尾与详情里不再有重跑；校对台顶部加重跑组（全流程 / 仅 LLM / 仅说话人），带二次确认与 busy 态（`retryFromDrawer`）。
6. **校对台波形**（v5.1 再修）：原按列 `fillRect` 的柱状图先改成「上下包络 + 竖向渐变填充」，但上千个采样点直接连到几百像素宽的画布上等于每列一根竖条，看上去仍是柱状图。v5.1 改为**按画布像素列降采样取包络（`cols = min(round(W), n)`，列内取最大值）→ 3 点平滑两遍 → 只描上下包络线、不填充**；静音门限 2% 归零，安静段就是一条中线，只有人声才起伏；选中区间/悬停/chunk 边界/说话人色带不变。
7. **供应商 × 模型两级**：`Provider.models[]`（id/model/priority/enabled），Key、限流（rpm/tpm/并发/超时/重试）在供应商上，**优先级与启停在模型上**；`chat()`/`transcribe_remote()` 遍历 供应商×模型，报错逐条带供应商名+模型名；`usage` 增 `by_model`。设置页供应商表把模型渲染成胶囊，行内"+ 模型"直接开抽屉加模型（`POST /api/providers/models` 只带 provider id，复用已存 Key）。老数据顶层 `model` 就地迁移成一条模型。
8. **Cookie 按站点分组**：`cookies.summary()` 的 `sites` 只认各站登录 cookie 名（bilibili: SESSDATA；youtube: __Secure-1PSID/__Secure-3PSID/SAPISID/LOGIN_INFO），删掉 `has_sessdata/has_youtube` 兜底——之前只粘了 B 站却显示"YouTube 已登录"就是这个兜底。前端条目按 Bilibili / YouTube / 其他站点分组，每组显示条数与状态，可"清空本站"。
9. **差异率口径**（v5.1 再修）：分母从 `max(la,lb)` 改为 `la+lb`，差异率恒 ≤100%（旧口径会出现 164.2%、140.5%）。但 v5 仍有两个错：① `PUNCT_RE` 里含 `\s` 且替换成空串 → 英文整段粘成**一个** token，两侧各 1 个 token 永远不相等，**英文差异恒 100%**（DW 12m33s 任务 20 段全是 100.0%）；② 中文按字比较不受影响，所以只有英文看起来离谱。v5.1 改为「标点替换成空格、保留词边界」，`tokensOf` 不变（英文按词、中文按字）；同一批实测 100% → 12.9% / 1.8%（首两段）。
10. **死代码清理**：删 `ollama_chat()`、`chat()` 里无条件回落 Ollama 的分支（现由 provider 链的本地供应商兜底）、临时 `GET /chunks/heat`、前端的 `retryTask`/`has_sessdata` 兜底、`C.OLLAMA_MODEL`/`llm.ollama_model`（模型已归 providers）。

实测（2026-11-28 05:2x，build + compose up 后）：
- `/api/tasks` 返回 `cks`；62a3c184ae61（54 片）与 869fc91af987（20 片）全绿。
- `/api/settings`：两个供应商迁移成 `models=[(qwen3:8b,pri 10),(Qwen/Qwen3.5-4B,pri 0)]`；`cookies.sites={bilibili:true, youtube:false}`（15 条，其中 8 条 B 站 + 7 条 YouTube 普通 cookie）。
- 容器内跑 `fetch_bili_cc`：687 条 ai-zh、末条 35:16 < 视频 2118.57s，日志走 wbi 端点一次成功。
- 差异率回归（任务 4cae9247f2e5，DW 12m33s，20 段英文）：旧口径 20/20 段 100.0%，新口径首两段 12.9% / 1.8%，全片均值约 11%。中文任务按字比较的数值前后不变（只修英文词边界）。

## 附：v6 句子层（2026-11-29）

目标（用户口径）：chunk 仍是最佳切片单位，但**输出与校对都是句子级**——句级时间、句级说话人、句级字幕。

1. **分层**：chunk 退化为纯 ASR 并行/重试单元；句子层负责切句、句级时间、句级说话人；导出层负责 SRT 行/字符/CPS 规则。每层可独立替换，换 ASR 引擎只换 adapter。
2. **ASR 契约**：`ASRResult={text,lang,lang_prob,words:[{w,s,e}]|null,engine,model,device}`。Whisper 用 `word_timestamps=True` 出原生词级时间戳（faster-whisper 内部 DTW，不是 CTC 对齐），SenseVoice 为 `null`。
3. **对齐**：有词时间戳直接用；没有则按字符权重插值（拉丁字母 max(1,len/3)、CJK 1.0、标点 0.3），并在 diar 说话人切换点 ±0.4s 内吸附到最近的词边界。
4. **分句器**（`app/pipeline/sentences.py`）：句末标点（。！？!?；;…，英文 `. ` 后接大写/结尾且非 Mr./Dr./U.S./i.e./No. 等缩写）+ 说话人切换强制切 + 词间静音 >0.45s 允许切；<1.0s 或 <6 字的短句并入相邻句；>22s 的长句循环在逗号/分号处补切（两边各 ≥3.5s，取最接近时间中点的候选），无标点时按时间中点强切。
5. **句级说话人**：句区间与 diar turn 重叠投票，最佳/次佳 <1.6 判 `speaker:"?"` + `ambiguous:true` + `candidates` 占比；说话人编号改为**按 diar 时间先后**（谁先开口是「说话人1」），修掉旧版按 chunk 主导顺序编号导致先开口者被标成「说话人2」的错。
6. **导出**：`transcript.json` version 2（`sentences[]`，保留 `chunks[]`）；`transcript.md` 按说话人分段、段头 `**[mm:ss] 说话人N**`；`transcript.srt` 一句一条 cue，整句跨说话人才加 `说话人N: ` 前缀，单行 ≤42 字符、CPS ≤20、单 cue ≤7s，超长按标点折两行。
7. **导出不再命中缓存**：非 polish 版每次都按当前 DB 现场重建（缺句表则现场生成并落库），校对台改一句立刻反映到下载文件；`PUT|PATCH /api/tasks/{id}/sentences/{i}` 改完同步重写三份导出。
8. **校对台**：chunk 卡片内渲染句子行（说话人 chip + contenteditable 句子 + 起始时间），点整行播该句并在波形高亮，点 chip 就地选人，不确定时琥珀色 + 候选占比；chunk 头单人显示说话人、多人显示「多说话人」；删掉旧的「发言小节 SPK01 全程」。
9. **老任务零成本升级**：句子表可懒生成（`GET /sentences` 现场按 chunks+diar 生成并写回），不重跑 ASR。

实测（2026-11-29，build + compose up 后）：
- 任务 fc2dbca164f4（B站中文 35m19s / 54 片）：164 句，最长 21.8s，全部「说话人1」，ambiguous 0；SRT 356 条 cue、单行最长 39 字符、13 条时长 8.5–9.9s（稀疏文本被插值拉长，属可接受）。
- 任务 625bad6e01f0（YouTube 英文 12m33s / 20 片）：114 句、最长 19.2s、4 句 ambiguous；SRT 177 条 cue、单行 ≤42 字符、CPS 全部 ≤20。
- 英文断句回归：`They should be in school.` / `But these students in Germany are choosing to cut class…` 正确切开；缩写 Mr./U.S. 不误断。

## 附：v7 句级润色 + 说话人后处理（2026-11-29）

v6 把输出搬到句子级之后，v7 解决两件事：**润色要对轴**（润色后的文本仍能对上句子的时间与说话人）、**复杂插话要有说法**（快速抢话不再被粗糙 turn 边界吞掉）。

1. **句级润色**（`llm.polish_sentences`）：按字符预算（1200）切窗口，每个窗口把目标句编号列出、前后各 2 句作为只读上下文，要求严格输出 JSON 数组、句数与顺序不变；解析失败退化为去编号逐行（长度必须等于目标句数），再失败则该窗口保底原文并计入 `bad`。
2. **润色落盘**：`transcript.polish.md` 与导出副本 `{tid}.polish.md` 按句输出（中文带 `[mm:ss] 说话人N` 段头）；润色文本供摘要/翻译，**句子表仍存 ASR 原文**——校对对象不变，时间戳不动。
3. **说话人后处理**（`diarseg.postpass`）：同人相邻且间隔 <0.35s 合并；夹在同一人前后两句之间、短于 0.45s 的他人 turn 改判为该人；短于 0.2s 的孤立段清除。`finish_diar` 在全局聚类之后调用，日志输出「后处理 raw -> N 段」。
4. **抢话标注**（`diarseg.conflicts` + 句子层）：相邻 diar turn 间隔 <0.25s 且说话人不同即一个切换点；句子区间含切换点（距句首/句尾 >0.05s）时标 `overlap:true`，校对台显示琥珀色「抢话」标签。不声称谁盖谁，只提示「这句跨了两个人的紧邻切换」。
5. **不确定句可读化**：`candidates` 的说话人由内部 id 映射为「说话人N」，校对台对 ambiguous 句显示 top 候选 + `?`，点 chip 可改。
6. **任务台视觉**：进度列去掉逐片分色带（4h/497 片时会把行撑爆），只留进度条 + `完成/总数`；chunk 热力图里已完成方块按说话人着色（`spkColor` 调色板，与校对台 chip 一致），灰 待处理 / 蓝 处理中 / 红 失败，图下方列出说话人色例，悬停提示带 idx·时间·时长·说话人。

实测（2026-11-29，两次 build + compose up）：
- 任务 625bad6e01f0（YouTube 英文 12m33s）：润色 114 句、0 个窗口保底、8 次供应商调用、105 句带句末标点；重跑 diar 后 89 段 → 后处理 57 段，114 句里 overlap 6 句、ambiguous 4 句。
- 说话人分布：说话人1（旁白）444s/39 段，其余 7 人 7–60s——DW 报道里确实有多个受访者，但 8 个身份仍偏多，属 diar 模型层过分割（`DIAR_MAX_SPEAKERS=8` 已封顶）。
- 任务 fc2dbca164f4（B站中文 35m19s）：润色 164 句同样成功，中文润色版按说话人分段。

未做（v8 候选）：两级 diar 的 Pass2（细粒度分段强制绑 Pass1 质心）、ASR 档位 fast/accurate/auto 与 CER/WER·RTF 基准表。
## 附：v8 长视频吞吐 + 引擎档位 + 校对台可读性（2026-11-29）

这一轮解决三件事：**4 小时视频的 diar 不再排一晚上**、**投递时能选快/准**、**校对台一眼看出谁在说**。

### 1. 说话人分离吞吐与过分割（P0/P1）

- slab 从 120s 提到 **240s**，worker 3 → **4**；更重要的是 slab 尺寸按任务**首次**的值存在 `{tid}.partial.json`，改配置不会把在跑的长任务打回起点（实测：重启后从 slab 3840-3960 续跑，未回 0）。
- 实测 297min / 497 chunk 的长任务：diar 149 片，单片约 113s（含下载+推理+embedding）。
- 用该任务 37 片（4440s）的 embedding 做了阈值实验：
  - 同人跨片余弦分位 p75=0.431 / p90=0.731 —— 原阈值 **0.45 正落在同人分布里**，会把一个人裂成两个身份；
  - 阈值扫描（min_cluster_sec=6）：0.35→6 人、0.45→8、0.55→12、0.60→16、0.70→22；
  - 指标：0.45/6/8 → 8 人 / 380 段 / 切换 1.24 次每分钟；0.45/12/8 → **6 人 / 375 段 / 1.16**；0.38/12 与 0.45/12 完全一致；0.32/12 → 5 人（把 5.7% 的真实身份并掉）；0.50/12 → 7 人（多出 1.2% 噪声身份）。
  - 结论：**去掉假身份的主力是 `DIAR_MIN_CLUSTER_SEC`（6→12）**，阈值取 **0.38**（对同人 p75=0.43 更安全）。turn 粒度约 10.8s 由分割模型决定，聚类调参改不了它。
- 人数上限改为**按时长自适应**：`diarseg.speaker_cap(total, 8, 16)` = 8 + 每 15 分钟 1 人，封顶 16（长访谈不再被 8 人上限挤爆）。
- 新常量：`DIAR_SLAB_SEC=240 DIAR_MERGE_THRESHOLD=0.38 DIAR_MAX_SPEAKERS=8(下限) DIAR_MAX_SPEAKERS_HARD=16 DIAR_MIN_CLUSTER_SEC=12`；删掉从未被引用的 `DIAR_WAIT_SEC`。

### 2. 校对台：波形说话人色带（P2）

- 波形画布 72px → 90px：上 74px 是包络线，下 16px 是**说话人色带**；色块够宽（>30px）直接写「说话人N」，没有 diar 数据时写「暂无说话人数据」。
- 任务台每行的逐片色带删除（4h 任务 497 片会把一行挤爆），只留进度条；展开详情的热力图里已完成方块按说话人着色并带色例。

### 3. 引擎档位 + 基准（M4 前半）

- `POST /api/tasks` 的 `options.asr`：`auto`（默认）/ `fast`（只走 CPU：turbo int8；中文且 `cpu_engine=sensevoice` 时走 SenseVoice）/ `accurate`（只认 GPU large-v3，拿不到位子排队等，GPU 真不可用才退 CPU）。投递卡片新增「识别引擎」下拉。
- 基准（同一任务 3 个真实 chunk，93s 音频，对照 B 站平台字幕算中文 CER；测试时 4 个 diar worker 正在跑，CPU 数据偏悲观）：

| 引擎 | 设备 | CER | RTF | 备注 |
|---|---|---|---|---|
| SenseVoice-small int8 | CPU | **9.4%** | 0.20 | 无词级时间戳，句级时间靠插值 |
| faster-whisper large-v3 int8_float16 | GPU | 10.5% | 0.21 | 有原生词级时间戳（句子层首选） |
| faster-whisper turbo int8 | CPU | 21.1% | 5.61（争抢时） | 历史上空闲时 RTF≈1.27；个别 45s chunk 掉到 43.7% 错误率 |

结论：**中文上 SenseVoice 与 large-v3 的 CER 相当**（9.4% vs 10.5%），但 SenseVoice 没有词级时间戳、英文明显弱，所以默认仍走 large-v3；`fast` 档位给「只要稿子、要快」的场景。下一步：等机器空闲时重跑 CPU RTF（当前被 diar 抢占），并补英文样本。
**实机验证（同日）**：把英文任务的分片逐个重跑，`accurate` 那一片记录为 `engine=whisper-large model=faster-whisper-large-v3-cuda`，日志出现「加载 large-v3（accurate 档位）」——说明懒加载与路由都生效；`fast` 那一片落在 CPU。验证时发现英文分片被派给 SenseVoice（文本丢词、串行），顺手收紧为 **SenseVoice 只用于 `zh/yue/空`**，其余语言一律 faster-whisper。

**顺带修的两处真缺陷**（浏览器目视校对台时发现）：投递卡片的「识别引擎」下拉重复渲染了两次；whisper 的 `segment.text` 不保证带前导空格，`"".join(...)` 会拼出 `saveWall Street`、`aroundNow` 这类粘字——改为两侧都是拉丁字母数字时补空格（中文不加）。老分片不回溯，重跑才享修复。
**英文 GPU 速度对照**（同一支 3m33s 英文 MV 的 3 个 chunk、153s 音频，机器同时跑着 diar）：large-v3 RTF 0.109（加载 68s）、turbo RTF 0.028（加载 30s）——**GPU 上 turbo 快约 4 倍**。但这份样本的「参考答案」是平台自动字幕里的歌词 + `[Music]`，分片还对不齐（chunk 3 参考是“Heat. Heat. Heat.”），两边 WER 都在 57–64%，**不能用来比英文准确率**；英文准确率需要一段正常英文讲话样本再测，已记入 HANDOVER 待办。

---

## 附：v9 词级时间戳 + 聚类噪声下限 + 说话人编号（2026-11-29 深夜）

用 4h56m 长任务（79776722b056，497 chunk / 149 个 diar slab）做实测，逐个定位并修掉四个真缺陷：

1. **词级时间戳一直没落库（chunks.words 全 NULL）**。根因：`engines.Whisper.transcribe` 里 `segments` 是生成器，先迭代一遍拼 text、再迭代一遍收词，第二次拿到空序列，于是 `words=None` 静默退化。改为一个循环里同时收 text 与 words。修复后同一个英文分片得到 74 个词、`{"w":"We're","s":18.12,"e":18.96}` 这样的真实时间，句子边界直接落在词间静音上（不再是按字符比例插值）。
2. **长视频聚类出 16 个身份、其中 11 个只有 12~124s**。原来只用绝对下限 `DIAR_MIN_CLUSTER_SEC=12`；新增相对下限 `floor = max(12, min(150, 语音总时长 × 1%))`（`DIAR_CLUSTER_FLOOR_RATIO/MAX`）。同一份缓存 embedding 重聚类：16 → **9 人**，主导者 11739s、次位 2188s，片尾配乐处的碎身份被并掉。
3. **说话人编号按「谁先开口」排**，片头一句 3 秒插话的人占掉「说话人2」，主讲对方成了「说话人3」。改为 **按总语音时长排**（说得最多的是说话人1）。
4. **稀疏文本把一句话拉到 30~40s**：文本很稀的片段（配乐/噪声只识别出「隆.」）按字符比例插值会铺满整个 chunk。插值单词加 3s 上限（`WORD_MAX_SEC`），句子在最后一个真词处收尾，长句上限回到 22s 以内。

顺带修的路由 bug：`fast` 档在 `cpu_engine=sensevoice` 时把英文分片派给 `cpu` 池，而该池加载的是 SenseVoice，报「该 worker 未加载 Whisper」——现在 whisper 任务只派给真正加载了 whisper 的池（`cpu_whisper`），`cpu` 仅在非 sensevoice 模式下可用。

**事故复盘（同日）**：一次 `docker restart` 卡在 `did not receive an exit event`，`docker rm -f` 与重启 dockerd 都无效；根因是 GPU 卡死（`nvidia-smi` 报 `GPU requires reset`）导致容器内线程无法退出。唯一解是电源循环 VM102（`qm stop/start`）。防护：uvicorn 加 `--timeout-graceful-shutdown 5`（浏览器 EventSource 长连接会拖住优雅退出），实测 `docker restart` 恢复为 16s 返回。

验收（实测）：重建镜像 5 次、`docker restart` 16s 回归；重聚类 9 人；1570 句全部带说话人（说话人1 1028 句），最长句 18.7s；英文分片 `words` 74 词、句子边界落在词间静音；`accurate` 档记录 `whisper-large`。

---

## 附：v10 全流程复测 + 校对台说话人色带（2026-11-29）

用 B 站 49m15s 视频（BV1oa17zVEBa，任务 3619bf6e7d4b）从头跑了一遍完整流水线，并修掉肉眼可见的三处缺陷。

- **全流程耗时**：投递→切片 15s，ASR 79 chunk 197s，句级润色到 ready 439s（约 7.4 分钟出稿）；diar 13 片（240s/片，4 worker）另约 8 分钟，完成后回填说话人并重写 md/json/srt。产物：342 句（最长 21.7s）、说话人1 239 句 / 说话人2 102 句 / 不确定 1 句、SRT 592 cue、maxdur 7.06s、超 7.3s 的 0 条、最长行 42 字符。
- **字幕时长兜底**：`_sub_cues` 按字数分时长后，任何 cue 超过 `CUE_MAX_SEC*1.02` 且至少 2 字就再切（最多 3 轮），4h56m 老任务重算后 3210 cue/170 条超 7s → 3355 cue/0 条超 7s、最长 7.14s。`_split_text` 的最小块宽由 `len//6` 放宽到 `len//3`，6 字短句也能均分。
- **说话人配色**：`spkColor` 由字符串哈希（'说话人1' 与 '说话人7' 撞色）改为按编号取 12 色盘，`?` 固定灰。
- **波形说话人色带**（P2 收尾，两个真 bug）：① `/api/tasks/{tid}/waveform` 的 `speakers` 只有名字数组，前端按 `s.start/s.end` 取区间 → 全 NaN，新增 `spk_segs`（turn 级 start/end/speaker）；② canvas 高度写死 72px（标记 `height="72"`、CSS `.rv-wave`、`resizeCanvas()` 三处都是 72），而绘制按 H=90/WAVE_H=74 画，色带正好落在画布外被裁掉 —— 三处统一到 90px。同时删掉播放器下方那排装饰性假音柱（`.rv-bars`，容易被当成波形/说话人条误读）。
- 静态资源版本 `?v=21`。

## 附：v11 英文引擎基准 + 字幕两行溢出（2026-11-29）

**英文引擎基准**（任务 d85d9de09d8d = DW "Germany is rearming"，取 chunk 0/5/12，37.2s/40.3s/27.6s，参考=平台自动字幕，WER 去标点小写按词）：

| 引擎 | 设备 | chunk0 | chunk5 | chunk12 | 均值 | RTF |
|---|---|---|---|---|---|---|
| large-v3 int8_float16 | CPU | 5.3% | 9.2% | 14.5% | **9.7%** | 1.90 / 2.44 / 1.74 |
| large-v3 int8_float16 | GPU | — | — | — | — | 0.12–0.17（生产实测，不含加载） |
| turbo int8 | CPU | 20.0% | 9.2% | 14.5% | 14.6% | 1.30 / 1.26 / 0.99 |
| SenseVoice-small int8 | CPU | 14.7% | 14.2% | 23.2% | 17.4% | 0.13 / 0.11 / 0.09 |

结论：**英文 large-v3 最准，且 GPU 上比 CPU 快一个数量级**；SenseVoice 英文 14–23% 且抖动大，只适合中文兜底；turbo 在 CPU 上最慢且不稳。生产默认保持 `accurate`→large-v3 GPU、`fast`→CPU whisper，SenseVoice 只服务中文。
（对照：中文样本上 SenseVoice CER 9.4% ≈ large-v3 10.5%。）

**diar 噪声下限不能上调**（敏感性实测，复用 embedding 缓存重聚类）：DW 街采 647s 语音，floor ratio 0.01→7 人 / 0.03→5 / 0.04→4 / 0.08→3；但 49m 视频 2786s 语音在 0.03 及以上会**并成 1 人**，把真实的次要说话人（1006s）吃掉。故 `DIAR_CLUSTER_FLOOR_RATIO` 保持 0.01。

**字幕两行溢出（真 bug，已修）**：带「说话人N: 」前缀的 cue 曾出现 43–45 字符行与 3 行。根因是 `build_srt` 只按第一行宽度扣前缀（`limit = LINE_MAX - len(prefix)`），但 `_sub_cues` 仍按 `CUE_MAX=84` 切；当一块文本超过 `2*line_max` 时 `_wrap_lines` 的 `lo > hi`，循环不执行、余下部分直接漏出。修法：`_sub_cues(s, budget)` 支持预算，`build_srt` 传 `budget = max(24, min(CUE_MAX - len(prefix), 2 * limit))`。复测：DW 190 cue / maxline 42 / 无 3 行；49m 任务 594 cue / maxline 42 / maxdur 7.06。

---

## 附：v13 校对台重排 + 字幕辅助润色（2026-11-29 11:15）

用户反馈六项整改的落地结果。前端为静态改动（`?v=22`），润色为 Python 改动（镜像 `aa83d8df...`）。

### 1. 任务台状态不再抢跑
`taskPhase(t)`：`status === 'ready'` 但 `diar_state` 仍是 `running/queued` 时显示「分离中」（蓝），否则走 `statusOf`。行、头部计数、验收面板统一用它 —— 说话人没跑完时既不算「就绪」，chunk 热力图也不会提前着色。

### 2. 设置页 Cookie 按站点汇总
不再逐条列 cookie，每站点一行：`Bilibili · 7 条 · 过期 2029-08-23 · 已登录 · 清空本站`，其他站点合并一行；导入表单（站点下拉 + 导入 + 校验 + 清空全部）保留。

### 3. LLM 通道：供应方与模型分两层
「+ 添加供应方」只写供应方，不再播种模型；模型由行内「+ 模型」添加，输入框 `list="pmSavedModels"` 可从所有已保存模型里下拉选。

### 4. 校对台重排
播放器（波形 + 控制条 + 音频）并入左侧标题区 `.rv-head` 并 `position: sticky; top: 0`，下方 chunk 滚动时标题与播放器常驻；右侧顺序改为「验收 → 润色 → 提示」，润色默认展开、限高 46vh 内部滚动；底部装饰条 `.rv-bars` 已删除。

### 5. 字幕辅助润色（只纠错，不改断句）
`master._sentence_refs()` 为每句取 `[start-2s, end+2s]` 的平台字幕 cue，聚合截断 1000 字，作为「[字幕参考]」附在该句下方；`llm.polish_sentences(..., refs=)` 在有参考的窗口里明确约束：参考只用于纠同音错字与专有名词，不得改变断句、句数、增删内容，也不得为参考行单独输出句子。

断句**以 ASR 为准**：平台字幕会为补句做错位填充（用户给的实例是 ASR 句「So we're on our way to Santa Hamina in Ireland...」对应字幕开头多出「personal music responsibility and key to protecting their democracy [music]」），所以字幕只作纠错来源。

三轮实测迭代：
1. 首轮 4/21 窗口失败——模型把相邻两句合并（应 12 条只回 11 条）。加粗「必须逐句一一对应，正好 N 个元素」并在失败时用更严格指令重问 → 2/21。
2. 仍失败则退回**不带参考**的盲猜润色（`plain_prompt()`），而不是留原文 → 0/21。
3. 模型偏保守不改专名（仍写 Santa Hamina），prompt 增补「专名以参考字幕为准，明显更准确的写法必须采用」→ 输出「Santahamina in Finland」；同时 `_clean_item()` 去掉模型带上的「3. 」编号与包裹引号。

最终实测（`d85d9de09d8d`，DW 12m33s 英文）：112 句全部带参考，0–1 个窗口保底，专名已纠正。

### 6. 英文基准补测（chunk 12，27.6s，参考=平台自动字幕 62 词）

| 引擎 | WER | RTF(CPU，含加载) |
| --- | --- | --- |
| large-v3 int8 | 4.8% | 1.517 |
| turbo int8 | 4.8% | 0.922 |
| SenseVoice | 14.5% | 0.090 |

三片统一口径的均值：large-v3 6.4% / turbo 11.3% / SenseVoice 14.5%（v11 表里的 9.7/14.6/17.4 是另一轮参考去噪口径，结论一致）。英文仍以 faster-whisper 为准，large-v3 精度档、turbo 速度档；SenseVoice 只用于中文。

### 7. 已知残留
- 偶发 1 个窗口三连失败（条数不符），此时保留 ASR 原文，不影响其它窗口。
- `apply_diar` 只重写 md/json/srt，不重生 `polish.md`，润色版段头可能过期。

---

## 附：v2 相对 v1 的变更清单

1. **VAD 真修**：手写 silero → `sherpa_onnx.VoiceActivityDetector`；`pack_chunks` 按静音边界、目标 40s（10/15/40/60 可调）。早期"全是 60s 硬切"的根因就在这里。
2. **切片参数**：`CHUNK_MIN_SEC 15`、`CHUNK_TARGET_SEC 40`、`CHUNK_MAX_SEC 60`。
3. **说话人聚类重写**：`diarseg.py` 全局层次聚类 + 阈值 0.45 + 上限 8 + 短簇合并；embedding 缓存 + `diar_tune` 扫描工具；`retry stage=diar`。
4. **GPU 模型可选**：`ASR_GPU_MODEL=auto|turbo|large`，turbo（809M，约 1.6GB 显存）质量接近 large-v3 且快 4~6 倍（大显存机器首选 large）。
5. **远端供应商链**：`providers.py`（令牌桶 + 429/5xx 退避 + 多供应商顺序 + 本地兜底）、`usage` 表、设置页供应商表与测试。ASR 也是"本地优先，远端兜底"。
6. **运行时热调 + 自动探测**：`reload_runtime` 按设置增删 worker（已实测）；`rtsettings.suggest()` 按真实核数/内存/显存推导；compose 默认不再绑 `cpuset`。
7. **三页 WebUI**：Dashboard（资源条常驻 + 行内热力图 + 时间线）/ Review（波形 + 严格段内播放 + 发言人小节）/ Settings（8 卡）。旧的独立 Heatmap / Monitor 页合并进 Dashboard 与浮层。
8. **波形**：后端 `/waveform` 提供峰值 + chunk 边界 + 说话人色带；前端兼容标量/成对两种峰值形状。
9. **Cookie 管理**：`cookies.py` 解析 cURL/JSON/header/Netscape 并热写 `/data/cookies.txt`，带校验。
10. **URL 清洗与去重**：投递时去追踪参数、规范化短链、`{created, skipped}` 返回。
11. **静态资源 no-cache**：`NoCacheStatic` + `?v=N`，避免无头浏览器/普通浏览器吃到旧 app.js（这个坑排查了很久）。
12. **修好的两个死锁**：`retry stage=llm` 置 merging 导致 `start_merge` 跳过（改回 transcribing）；启动恢复补上 `polishing → transcribing`。

---

## 附：v13 补记（设置页供应方「确定即保存」，2026-11-29）

- 问题：设置页 LLM 通道里编辑供应方的模型后点「确定」，只改了内存里的数组，必须再点卡片 04 的「保存」才落盘；用户改完刷新就丢，表现为「配置模型似乎有些问题」。
- 修复（`app/static/app.js`）：`#pdOk` 直接 `PUT /api/providers`，成功 toast「供应方与模型已保存」并重载；`addProvider` 打 `_new` 标记，取消时丢弃未保存的空行；`delProvider` 也立即落盘，失败回滚；行内「+ 模型」自动滚到模型区。前端 `?v=23`。
- 验证：Chromium 实测点「确定」后对话框关闭并提示已保存；添加后取消行数 2→3→2；`GET /api/settings` 的 `providers` 仍为 2 条（ollama-openai `qwen3:8b`、silicon flow `Qwen/Qwen3.5-4B`），测试 PUT 未清空配置。

## 附：v14 补记（远端 ASR 兜底打通，2026-11-29）

- 现象：用户在设置页把 `XingChenAGI/XingChenASR-V3.2-Ultra`、`Qwen/Qwen3-ASR-1.7B` 加到 silicon flow 供应商的模型列表里，问能不能用。
- 结论：两个模型在 SiliconFlow `/v1/audio/transcriptions` 上都能用（20s 片段：XingChen 3.2–3.5s、Qwen3-ASR 0.8s，中英文均可）；但它们当时挂在 `kind=llm` 的供应商下，而 ASR 链只读 `kind` 含 `asr` 的供应商，所以永远不会被调用，反而会进 LLM 润色链。
- 修复：① 把两个模型拆到新供应商 `silicon flow ASR`（`kind=asr`，复用同一 Key）；② 设置页卡片 04 改为「LLM / ASR 通道」并新增两个 ASR 模板；③ 修掉保存时把 ASR 供应商 `models` 清空的旧逻辑。前端 `?v=25`。
- 验证：`providers.transcribe_remote` 实测走通（provider 记为 `silicon flow ASR/XingChenAGI/XingChenASR-V3.2-Ultra`）；设置页保存后三个供应商与模型均保持；兜底路径仍是「本地 ASR 失败才用远端」。

## 附：v15 校对台窗口化 + 说话人身份合并（2026-11-29）

- 窗口化渲染：校对台原来一次性 innerHTML 全部 chunk（4h56m 任务 497 段），首屏卡顿且内存占用高。改为每批 40 段，底部「加载更多（还有 N 段）」按钮，滚动到距底 700px 内自动追加；实测 79 段任务首屏 40 段、滚到底 79 段后按钮消失，20 段任务一次全出。
- 说话人身份合并（新接口）：POST /api/tasks/{tid}/speakers/merge，body {from:'说话人7', to:'说话人1'}。实现是**改写 tasks.diar 里的聚类 id**（把 from 的段改成 to 的 id），随后按现有流程重算 chunk 标签、句子表、md/json/srt 与导出文件——不重跑 ASR、不重跑分离推理，秒级完成。
- 编号语义：说话人编号每次按「总语音时长」重排（说得最多的是说话人1），所以合并之后其它人的编号可能顺移，这是预期行为；前端 spkColor 按编号取 12 色盘固定色，编号变了颜色也随之一致变化。
- 前端 ?v=29：验收面板「说话人」行新增「合并身份」按钮，弹出对话框选「把 X 并入 Y」，合并成功后自动刷新段落、句子、波形色带与验收面板；对话框 z-index 200（高于抽屉的 70，否则被抽屉盖住看不见）。
- 实测：DW 任务 7 个身份 → 合并「说话人7」到「说话人6」后剩 6 个身份、112 句不变、导出重写成功；测试前已备份 diar，验证后原样恢复（59 段 / 7 个身份）。
- 同时修掉：allSpeakers 之前把 diar 原始整数 id 经 speakerLabel 变成 SPK01…SPK07 混进下拉，现改为只从 chunk/句子的「说话人N」标签收集并按编号排序。

## 附：日常运维

```bash
# 部署/更新（改代码必须 build；只改 compose/env 用 up -d 即可）
cd <部署目录>/asr-pipeline
docker compose up -d --build   # 构建参数 APT_MIRROR/PIP_INDEX 走 .env，必要时加 --network=host 构建

# 日志
docker logs -f --tail 200 asr-pipeline

# 改阈值重聚类（不重跑分离，秒级）
docker exec -w /app asr-pipeline python3 -m app.pipeline.diar_tune <task_id> 0.4 0.45 0.5

# 数据库
# 容器内没有 sqlite3 CLI，用 python3 直接读（示例：最近 10 个任务）
docker exec -it asr-pipeline python3 -c "import sqlite3; c=sqlite3.connect('/data/db/app.sqlite3'); [print(r) for r in c.execute('SELECT id,status,n_done,n_chunks FROM tasks ORDER BY created_at DESC LIMIT 10')]"
```

> 坑：`docker cp` 只改容器可写层，`docker compose up -d` 重建容器就会丢；改后端代码一律走 build。
> dockerd 曾把 `HTTP_PROXY=http://127.0.0.1:7890` 写死在 `/etc/systemd/system/docker.service.d/proxy.conf`，代理节点失效时所有 pull 都 EOF；已清空为只留 NO_PROXY。

---

## 附：v16 1.0.0 全量审计与发布（2026-11-29）

从 v15 之后做了一次端到端审计（三份审计报告见 `docs/audit-backend.md` / `audit-frontend.md` / `audit-infra.md`），按 P0→P2 修复后发布 1.0.0：<https://github.com/LtcYGL/asr-pipeline>（MIT，tag `v1.0.0`）。

### 修掉的真问题（摘要）

| 类别 | 问题 | 处理 |
| --- | --- | --- |
| 数据一致性 | 改 chunk 文本后 `tasks.sentences` 不失效，原文与校对台/导出长期错位 | 文本变更即置空句子表，按需重建 |
| 调度 | 派发与失败回调双计 `attempts`；OOM 时重试判定永不成立→无限重试 | 只在失败回调计数；OOM 单独计数，超过 2 次转失败并可切远端 |
| 调度 | 卡死重置不撤销旧 job，同 chunk 双跑双写；uid 缺失时按 (kind,task_id) 猜 inflight 会写错 idx | 重置时撤销 inflight；uid 缺失直接丢弃结果并告警 |
| 调度 | media 超时/requeue 后 `downloading` 分支空转，任务永久卡住 | 超时把 status 退回 queued/extracting/segmenting |
| 性能 | 无 Range 的音频请求 `read_bytes()` 整段读入内存（4h wav≈1.7GB） | 改 `FileResponse` + 256KB 分块流式输出 |
| 性能 | SSE 里同步调 `nvidia-smi`（阻塞事件循环）且每次 `nvmlInit` 不释放 | `run_in_threadpool` + NVML 只初始化一次 |
| 并发 | 派发循环每个 pending chunk 都读整段 wav，一个 tick 最多 200 个 | 只按空闲槽位派发，且限制批量 |
| 一致性 | 说话人合并要写三张表却分三个事务 | 合并为单事务，失败整体回滚 |
| 安全 | 全站无鉴权；`put_providers` 裸 dict 透传；URL 不限 host（可 SSRF 内网） | 可选 `ASR_API_TOKEN`；供应方字段白名单且沿用已存 key；URL 平台白名单（`ASR_ALLOW_ANY_URL` 可放开） |
| 健壮性 | 字幕折行在文本 > 2×行宽时产出 88 字超长行 | 贪心折行，找不到标点就硬切，保证每行 ≤42 字 |
| 正确性 | diar 晚于润色完成时 `*.polish.md` 永远写「说话人不确定」 | diar 回填后按句子起始时间对齐最终标签重写润色版 |
| 前端 | 深链校对台不随 SSE 更新、Cookie 站点行无事件、新 chunk 不插 DOM、句子 title 未转义、说话人下拉把显示名写回、展开行被周期重拉、`confirmModal` 任意 Enter 即确认 | 逐项修复（详见 `docs/audit-frontend.md` 勾选状态），前端 `?v=30` |
| 工程 | 无测试、无 CI、无版本号、compose 写死内网路径、Dockerfile 无健康检查 | 新增 `tests/`（10 例）+ GitHub Actions；`__version__=1.0.0`；compose 全参数化；HEALTHCHECK |

### 1.0.0 上线验证（实机）

- `GET /api/health` → `{"ok":true,"version":"1.0.0","db":true,"master":true,"workers":{"cpu":4,"gpu":1,"cpu_whisper":1,"media":2,"diar":4}}`。
- 新投 3m33s 英文 MV（`1d5658d87589`）：0:50 出稿、4/4 chunk、diar 1 片 126s、润色落库、`polish.md` 段头为「说话人1」；SRT 31 条 cue、maxline 41、maxdur 6.83s、超 7.3s 为 0。
- 既有 12m33s 与 49m15s 任务重算导出：190 cue / maxline 42 / maxdur 5.92s、594 cue / maxline 42 / maxdur 7.06s，均无溢出。
- 前端三页目视（`?v=30`）：任务台状态与进度、校对台（波形 + 16px 说话人色带 + 句子行 + 验收 + 润色）、设置页（资源调度 / 切片 / 引擎 / LLM·ASR 通道 3 条供应商）均正常，控制台无报错。

### 已知残留（1.0.0 不打补丁的）

1. 纯音乐/演唱段落 diar 不覆盖，句子会显示「说话人不确定」（separation 模型对歌唱段 VAD 不放行）；可手动逐句改派。
2. 同一段 213s 音频两次 diar 得到 8 段 / 30 段，最终聚类都是 1 人，但 turn 数量不稳定（模型侧非确定性），不影响最终说话人标签。
3. 单窗口润色失败仍可能保留 ASR 原文（有盲猜重试，不是零失败）。
4. 全站鉴权是可选开关而非默认开启；对公网暴露前必须设置 `ASR_API_TOKEN` 并放在反向代理后面。
