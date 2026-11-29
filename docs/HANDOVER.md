# ASR 流水线 · 交接台账（2026-11-29 05:50 快照）

> 新会话开场先把本文件读完；它记录的是**当前可运行状态 + 踩过的坑 + 未完成事项**。
> 项目根：本仓库根目录；部署目录：`<部署目录>/asr-pipeline`（本文不记录内网地址，参数以 `.env` 为准）。

---

## 0. 原始需求（立项第一版，2026-11-26 用户原文要点）

**目标**：在家庭服务器上建 YouTube / B站 视频转写流水线，供个人社会学研究（政论、播客；不含直播）。中英专精，备用联合国其他语种；产出供模型训练与 RAG。

**硬约束（当时逐条给的）**
1. **单 Docker 容器**，除数据库外禁止拆微服务——并发、调度、WebUI、队列全在同一容器内。
2. **绝对禁止单线程阻塞**：用进程池吃满 CPU，并用尽 16G 显存。
3. 流水线：接入 → yt-dlp 下载（`cookies.txt`，**优先 `--write-auto-subs` 抓平台字幕**）→ ffmpeg 转 16k 单声道 WAV 落盘 → Silero VAD 按静音边界切 **10–60s** Chunk（**严禁固定时长**，记录全局 offset）→ 语种路由（前/中/后各 30s 探测；中英走 SenseVoice，其他走 Whisper）。
4. **异构 ASR**：Master-Scheduler + 双 Worker 池；CPU 池 32–36 进程（SenseVoice Small ONNX int8 或 Faster-Whisper int8）；GPU 池（Faster-Whisper large-v3 或全量 SenseVoice）；短 Chunk(<10s) 且中英**强派 CPU**，长 Chunk/小语种进 GPU；GPU 积压时**自动降级**到空闲 CPU int8。
5. 说话人分离：pyannote ONNX 在 CPU 侧并行，按时间戳交集与 ASR 文本对齐。
6. Chunk 数据必须经 `multiprocessing.shared_memory` 传给 CPU 池，**禁止每个子进程重复读大文件**。
7. SQLite(WAL) 记录每个 Chunk 状态 pending/processing/done/failed；重启把 processing 重置 pending，**done 不重跑**。
8. GPU 入口用 pynvml 准入控制；OOM 捕获后重定向 CPU 降级。
9. **除非 UI 点「验收完成」，暂存 WAV/Chunk 永不删除**。
10. 后处理**只用已有的 Ollama 容器 Qwen3-8B**（不 vLLM、不加载 27B），只处理整篇合并文本：全文翻译、全局总结、标点重排。
11. WebUI：FastAPI + 现代前端，页面少、信息密度高——
    - **Dashboard**：多链接批量投递、任务列表（进度 / UP主 / 语言）
    - **Heatmap**：每 Chunk 一方块，灰/蓝/绿/红，hover 显示时长与 CPU/GPU 分配
    - **Reviewer**：左带时间戳 + Speaker 的可编辑文本，右音频播放器，点段落播对应 Chunk，平台字幕 vs ASR diff 高亮
    - **System Monitor**：每核 CPU 方块、显存、内存
    - **导出** Markdown + JSON（含 Chunk 时间戳 / Speaker / 语种完整元数据）
12. **四阶段交付**：①前置验证 + 架构拓扑 + SQLite 表结构 + 目录树；②Dockerfile/compose 与 40 核绑定、GPU、cookies 挂载说明；③Master 与 Worker 池核心调度代码；④FastAPI 后端与前端。
13. 协作授权：可任意驱使子 agent，确认方案后无需再问批准。

---

## 0.1 需求演进：哪些照做、哪些改了、为什么

| 原始要求 | 现状 | 原因 |
|---|---|---|
| 40 核绑定、CPU 池 32–36 进程 | VM 实测 **16 vCPU / 15.9GiB**；默认不设 cpuset，用整机；CPU 兜底池 2–3 进程 | 每 SenseVoice 进程 RSS ≈700MB，32 进程直接把 15G 撑爆（实测 OOM 反复 SIGKILL）；40 核是用户按 PVE 宿主的印象给的 |
| CPU 池跑 SenseVoice int8 | 默认 **whisper turbo int8（同族）**，SenseVoice 降级为实验开关（默认关） | 用户拍板「先统一 Whisper 家族验证」；A/B：GPU turbo RTF 0.02 / CPU turbo-int8 1.27 / SenseVoice 0.13，同族避免风格漂移 |
| 手写 Silero VAD 推理 | 改用 **sherpa-onnx VoiceActivityDetector** 跑同一个 silero_vad.onnx | 手写推理对真人语音 max 概率仅 0.037 → 永远判「无语音」→ 全部退化成 60s 硬切（真 VAD 修复后切点全落静音边界） |
| Chunk 10–60s | **最短 15 / 目标 40 / 最长 60** | 用户后来要求减少碎片 |
| 平台字幕优先抓取 | 保留但改 **best-effort**：主下载不再带字幕参数，另起一趟；B站走 `x/player/v2`+`cid` | 字幕接口 429 会让整条 yt-dlp 退出码非 0 → 任务 failed；B站 CC 需登录态接口，yt-dlp 基本抓不到 |
| 四页 UI（Dashboard/Heatmap/Reviewer/Monitor） | **三页**（任务台 / 校对台 / 设置）；热力图内嵌任务行展开，Monitor 降级为资源条 + 浮层；校对台为覆盖式抽屉（保留 `#/review/{id}` 深链） | 用户 m01279：页面太分散，要聚合到 Dashboard；校对台要覆盖式抽屉 |
| Ollama 独占后处理 | **LLM 远端优先（云端 provider 按 priority）→ 本地 Ollama 兜底**；带令牌桶、429 退避、用量统计 | 用户 m01322 新增需求：ASR 本地优先，唯独 LLM 优先远程；限流优先等待、3~5 次重试 |
| 单链接投递 | **批量投递 + URL 清洗去重**（返回 created / skipped） | 同 m01279 |
| （未提） | 新增：设置页 7 卡、供应商抽屉与模板、Cookie 站点化 upsert/行级删除、用量统计、池热调与 auto 探测、diar 分片并行 + 断点续传 + 全局聚类、润色版导出 | 迭代中逐项拍板 |
| 说话人「与文本对齐」 | 精确到**每 chunk 主导说话人** + chunk 内小节展示；用户选 A 路线（chunk 为存储/重跑/导出单位） | 词级对齐需词级时间戳，SenseVoice 不支持 |
| 全文翻译 | 做成**可选**（`options.translate`），默认不翻译 | 实际使用中多数任务只要转写+摘要 |

---

## 0.2 一句话现状

单容器 ASR 流水线已在家庭服务器跑通并稳定运行：B站/YouTube → yt-dlp → VAD 切片 → Whisper turbo（GPU）/ turbo-int8（CPU 兜底）→ 说话人分离 → **句子层（句级时间 + 句级说话人，`app/pipeline/sentences.py`；说话人后处理与抢话标注 `diarseg.postpass/conflicts`）** → **句级润色**（`llm.polish_sentences`，前后 2 句上下文）/摘要 → 三页 WebUI（任务台 / 校对台 / 设置）+ MD/JSON/SRT/润色导出。
**v6 起所有面向人的产物都是句子级**：校对台按句显示/按句播放/按句改说话人，SRT 一句一条 cue，MD 按说话人分段。
**6 个任务全部 ready**（1 个 failed 是被 B 站删除的视频，属预期）。容器 Up 12 小时，镜像 `156aa80d`，距上次代码改动无遗留半成品。

---

## 1. 环境与访问（实测事实，别按之前的口头描述推断）

| 项 | 值 |
|---|---|
| 服务地址 | `http://<WEB_BIND>:<WEB_PORT>`（默认 `http://127.0.0.1:8300`） |
| 访问方式 | 通过部署机 SSH / 容器编排进入；本文不记录内网地址、账号与跳板 |
| 容器 | `asr-pipeline`，镜像 `asr-pipeline:1.0.0`（约 6.85GB），`restart unless-stopped`，shm 2g，无 cpuset（用整机 vCPU） |
| 代码 | 部署目录 `<部署目录>/asr-pipeline`（容器内代码是镜像内容，改完必须 build） |
| 数据 | `<HOST_DATA>`（默认 `./data`；DB `db/app.sqlite3`，media/ exports/ state/ cookies.txt） |
| 模型（只读） | `<HOST_MODELS>`（默认 `./models`）：sensevoice、faster-whisper-large-v3、**faster-whisper-large-v3-turbo**、faster-whisper-small、silero_vad.onnx、pyannote-segmentation-3.0、3dspeaker eres2net |
| 硬件 | 实测环境：16 vCPU / 16GiB 内存；GPU 16G（驱动 580.x，CUDA 13） |
| Ollama | `<OLLAMA_URL>`（默认 `http://host.docker.internal:11434`），模型 qwen3:8b |
| 代理 | `<PROXY>`（如 `http://host.docker.internal:7890`）；B站直连，YouTube 必须走代理 |

### 部署（唯一正确写法）
```bash
cp .env.example .env    # 按注释改 HOST_DATA/HOST_MODELS/WEB_BIND/WEB_PORT/PROXY/OLLAMA_URL
bash scripts/fetch_models.sh ./models
docker compose up -d --build
```
- 远程构建时先把源码同步到部署机再执行以上命令；容器内代码是镜像内容，改代码必须重新 build。
- 构建阶段需要 apt/PyPI：内网可配 `APT_MIRROR`/`PIP_INDEX` 构建参数，必要时临时 `docker build --network=host`；build 有缓存约 1~2 分钟。
- 只改前端时可 `docker cp` 到容器，但 **`compose up --force-recreate` 会覆盖它**，且要同时把 index.html 的 `?v=N` +1。
- 在容器内跑脚本：`docker cp /tmp/x.py asr-pipeline:/tmp/` → `docker exec -w /app asr-pipeline python3 /tmp/x.py`，脚本首行必须 `sys.path.insert(0,'/app')`。
- Windows 侧读 JSON 中文用 `python -X utf8`，否则 cp936 解码会报 JSONDecodeError。
- 容器内**没有 sqlite3 CLI**；改库要么走 API，要么 `docker exec python3` 脚本。

---

## 2. 目录结构（各文件职责）

```
app/
  config.py          所有常量；env 覆盖；路径（DATA_DIR/MODELS_DIR/各模型目录）
  db.py              SQLite 连接(WAL)/事务 tx()/new_task/recompute_counts/set_status/add_usage/log
  main.py            FastAPI 装配；NoCacheStatic；/favicon.ico（内联 SVG）；lifespan 里 db.init()
  api/routes.py      全部 REST + SSE（见 §6）
  static/            index.html(65行) / app.js(约3576行) / style.css(约670行)：原生 JS，无构建无 CDN
  pipeline/
    master.py        调度器核心：池管理/派发/路由/shm/合并/LLM/心跳/重启恢复/热调/公平调度
    worker.py        通用 worker：按角色加载引擎，处理 asr/probe/media/diar 四类 job
    engines.py       SileroVAD(sherpa VoiceActivityDetector)/SenseVoice/Diarizer/Whisper
    media.py         yt-dlp 下载、字幕(fetch_subs / fetch_bili_cc)、ffmpeg 转 16k wav、VAD 切片
    sentences.py     句子层：字符插值对齐、切句、句级说话人投票（build_sentences）
    merge.py         label_map/assign_speakers、build_sentences、build_markdown/json/srt（句子级）
    llm.py           polish/summarize/translate（PIECE=2400 分段），本地 Ollama
    providers.py     远端供应商：令牌桶、429 退避、推理模型 enable_thinking=false、usage 记账
    rtsettings.py    运行时设置（DB settings 表）+ suggest() 按硬件推导池大小
    shm.py           shared_memory put/get/drop（显式 close，避免 BufferError 泄漏）
    diarseg.py       说话人：全局层次聚类 cluster(...)、后处理 postpass(抖动合并/短段改判)、抢话切换点 conflicts(...)
    diar_tune.py     `python -m app.pipeline.diar_tune <task_id> 0.4 0.45 ...` 阈值试算
    cookies.py       Netscape/JSON/header/curl 解析、站点域、upsert、行级删除、clean_value 去 '^'
    urls.py          URL 清洗/平台识别/去重
docs/
  REPORT.md   四阶段交付报告 + 历史补丁小节（当前版本 1.0.0）
  API.md      前后端契约 v1.0.0（含句子层接口与导出规则）
  HANDOVER.md 本文件
scripts/  fetch_models.sh（断点续传下载模型）、_fix_docker_proxy.sh（历史修复脚本）
```

---

## 3. 运行时配置（GET /api/settings 实测）

```json
runtime {"cpu_workers":0,"cpu_whisper_workers":2,"gpu_workers":1,"media_workers":2,"diar_workers":3,
         "gpu_vram_reserve_mb":1200,"gpu_queue_watermark":3,"auto":true}   // 自动探测的实际值：whisper 3
chunk   {"min":15,"target":40,"max":60,"vad_threshold":0.5,"vad_min_silence":0.35,"vad_min_speech":0.2}
asr     {"gpu_model":"auto","cpu_engine":"whisper","cpu_model":"faster-whisper-large-v3-turbo",
         "models":{"turbo":true,"large":true,"cpu_turbo":true,"cpu_small":true}}
llm     {"prefer_remote":true,"ollama_url":"<OLLAMA_URL>","ollama_ok":true}  # 只有开关与探测结果，模型在 providers[].models 里配
proxy   "<PROXY>"
```
- `auto:true` 时每天 tick 按真实核数/内存/显存重算池大小，**改 VM 资源无需重建容器**；`cpu_workers` 常为 0（whisper 同族方案下旧的 SenseVoice 池默认关闭，属正常，前端会隐藏 0 的池）。
- 池默认（compose 1.0.0）：gpu 1、cpu_whisper 2、media 2、diar 4，cpu 0（SenseVoice 实验档才启用）。
- 显存占用 1.57GB/16GB，内存 10.5/17.0GB(64%)，磁盘剩 51.7GB，shm 0.1MB。

### 供应商（/api/providers 实测）
| 名称 | 类型 | base_url | models（id · 优先级 · 启用） | 本地 | rpm/tpm | 并发/超时/重试 | 用量 |
|---|---|---|---|---|---|---|---|
| ollama-openai | llm | http://host.docker.internal:11434/v1 | qwen3:8b · pri 10 · 启用 | 是 | 60 / 90000 | 1 / 180 / 2 | 24 次 / 51720 tok |
| silicon flow | llm | https://api.siliconflow.cn/v1 | Qwen/Qwen3.5-4B · pri 0 · 启用 | 否 | 500 / 80000 | 2 / 60 / 3 | 4 次 / 3580 tok |

两级模型：**Key / 限流（rpm·tpm·并发·超时·重试）在供应商上，优先级与启停在模型上**；`chat()`/`transcribe_remote()` 遍历 供应商×模型，报错逐条带供应商名+模型名，`usage.by_model` 按模型分开记账。老数据顶层 `model` 会就地迁移成一条模型。排序规则：**云端在前（priority 升序），本地永远垫底**。至少保留 1 个 LLM 通道。

---

## 4. 调度与路由（master.py）

- 进程模型：单容器内 uvicorn(API) + master(单线程主循环) + 5 类 worker 进程池（spawn），进程间 mp.Queue；状态全在 SQLite(WAL)。
- 池：`cpu`(SenseVoice 实验池，默认 0)、`cpu_whisper`(turbo int8 兜底)、`gpu`(turbo/large)、`media`(下载/转码/切片/字幕)、`diar`(pyannote+eres2net ONNX)。
- 路由（`route()`）：forced(prefer_cpu)→cpu_whisper；GPU 有空且不 busy→gpu；否则 cpu_whisper；最后再试 GPU。OOM 捕获后把 task 加入 prefer_cpu 强制 CPU。任务级档位 `tasks.opts.asr`：`accurate` 只认 GPU large-v3（拿不到位子排队等，GPU 真不可用才退 cpu_whisper）、`fast` 只走 CPU（cpu_whisper turbo，中文且 cpu_engine=sensevoice 时走 cpu/SenseVoice）、`auto` 用上面这套均衡。
- GPU 准入：pynvml 查 free VRAM > `GPU_VRAM_RESERVE_MB`；队列水位 `GPU_QUEUE_WATERMARK`。
- shm：master 每个 chunk 写一次 shared_memory，worker attach 后 copy，结果回来 unlink；`shm.py` 必须显式 close（否则 BufferError 且段永不释放）。
- 超时：`JOB_TIMEOUT_SEC=1800`；worker 死亡按 (0,5,15,60)s 退避重启并把该池 in-flight 打回 pending。
- 重启恢复：processing→pending；downloading/extracting/segmenting→queued；merging/polishing→transcribing；diar_state=running→清空。
- 公平调度：`sweep_diar` 两遍，先给每个任务派 1 片 diar 再填满，避免小任务排在 50 分钟大任务后面干等。
- 说话人分离：按 `DIAR_SLAB_SEC=120` 切片并行，每片落 `/data/state/diar/{tid}.partial.json`（断点续跑），全部完成后 `diarseg.cluster` 全局层次聚类（阈值 0.38，人数上限由 `diarseg.speaker_cap` 按总时长自适应：8 + 每 15 分钟 1，封顶 16，短簇并入），再按时间重叠回填 chunks.speaker，最后重写导出。

### 关键常量（app/config.py，env 可覆盖）
`CHUNK_MIN=15 CHUNK_TARGET=40 CHUNK_MAX=60 VAD_THRESHOLD=0.5 VAD_MIN_SILENCE=0.35 VAD_MIN_SPEECH=0.20`
`DIAR_SLAB_SEC=240 DIAR_MERGE_THRESHOLD=0.38 DIAR_MAX_SPEAKERS=8(=下限) DIAR_MAX_SPEAKERS_HARD=16 DIAR_MIN_CLUSTER_SEC=12`
`MAX_ATTEMPTS=3 JOB_TIMEOUT_SEC=1800 GPU_VRAM_RESERVE_MB=1200 GPU_QUEUE_WATERMARK=3 WEB_PORT=8300 SSE_INTERVAL=1.0`

---

## 5. 数据模型（/data/db/app.sqlite3，只有 5 张表）

- `tasks`：id/url/platform/title/uploader/duration/lang/status/progress/opts(json)/audio_path/wav_path/sub_path/diar(json)/diar_state/**sentences(json)**/summary/n_chunks/n_done/n_failed/review_done/created_at/updated_at/finished_at/error
- `chunks`：task_id/idx/offset/duration/wav_path/state/attempts/engine/model/lang/speaker/text/**words(json)**/auto_sub/confidence/error
- 新列由 `db.init()` 里的 `_migrate()` 幂等 ALTER TABLE 补（老库无需手工迁移）；`sentences` 可懒生成。
- `events`（任务时间线，db.log 写）、`settings`（k/v JSON：providers、provider_usage、runtime、chunk、asr、llm、proxy）、`usage`（task_id/kind/provider/tokens/seconds）
- 状态机：queued→downloading→extracting→segmenting→transcribing→merging→polishing→ready；失败 failed；`archived`=验收完成（删媒体）。

---

## 6. API 速查（前缀 /api）

`POST /tasks` {urls[],options{translate,diarize,llm}} → {created[],skipped[]}；`GET /tasks`、`GET /tasks/{id}`（返回 task+chunks+usage）、`GET/PUT|PATCH /tasks/{id}/chunks[/{idx}]`、`DELETE /tasks/{id}`、
`POST /tasks/{id}/review`（验收，删媒体+archived）、`POST /tasks/{id}/retry` {stage: all|download|extract|segment|llm|diar, chunk_idx?}、
`GET /tasks/{id}/export?fmt=md|json|srt|polish`、`GET /tasks/{id}/sentences[?rebuild=1]`、`PUT|PATCH /tasks/{id}/sentences/{i}` {speaker,text}、`GET /tasks/{id}/subs`、`GET /tasks/{id}/audio[/{idx}]`(Range 206)、`GET /tasks/{id}/diar`、`GET /tasks/{id}/events`、`GET /tasks/{id}/waveform?points=N`、
`GET/PUT /settings`、`POST /settings/test-proxy`、`GET/PUT /providers`（body **必须 {providers:[...]}**，每条带 `models[]`）、`POST /providers/models`（只带 `{id}` 即复用已存 Key 拉模型列表）、`POST /providers/{id}/test`、
`GET/POST/DELETE /cookies`（DELETE /cookies/{domain}/{name} 行级）、`POST /cookies/verify`、`GET /system`、`GET /health`、`GET /events`(SSE)。

前端三页：`#/` 任务台（资源条常驻 + 投递 + 任务表——每行进度格下有 5px chunk 色带 `cks`（灰=待处理 橙=重试排队 蓝=处理中 绿=完成 红=失败），**行内与详情都无重跑**；展开有热力图/元信息/导出/验收）、`#/review/{id}` 校对台（覆盖式抽屉：**顶部重跑组（全流程/仅 LLM/仅说话人）**+波形（按像素列降采样后的上下包络线，静音段一条中线）+严格段内播放+chunk 重跑+说话人 chip 联动+润色面板+导出+验收）、`#/settings` 7 张卡（资源/切片/识别引擎/LLM 通道（供应商表内模型胶囊+行内「+ 模型」）/Cookie（按站点分组）/代理/数据）。

耗时口径：`started_at → (finished_at||now)`，缺 started_at 才回落 `created_at`，hover 显示创建/开始/完成/总时长。

任务状态补充：**合并前先看 `n_failed`，>0 则任务直接 `failed`（不再「就绪」）**——只有全绿才算完成。

---

## 7. 实测验收记录（都是真跑出来的）

| 任务 id | 内容 | 结果 |
|---|---|---|
| 7fa9564b838a | B站 49m15s 中文政论（波士顿圆脸） | 79/79，diar 220 段聚成 2 人（1809s/1038s），chunk 48/27/4，LLM 6 次 18814 tok |
| 70e5cf03da03 | YouTube 28m09s 英文访谈（Daniel Dumbrill） | 49/49，ready，diar done |
| 4da197fa69f4 | YouTube 12m33s DW 新闻 | 20/20，ready |
| 70ebb6103d37 | B站 4m19s 中文（BV11AyUz6E6h） | 7/7，B站 CC 590 条回填，summary 302 字，LLM 6 次 7057 tok，润色导出 3067B |
| a0b8b9c59cc9 | B站 5m27s 探店（VAD 修复验证） | 9 chunk，36.6~38.8s，全部落在静音边界 |
| 20ef32bb2888 | BV1C2y2yZEV8 | failed —— 视频已被 B 站删除(410)，**预期** |

其它已验证：Review 点段落严格只播 [start,end]（timeupdate 到 end 暂停回弹）、chip 悬停/点击联动、波形渲染、SSE 实时、Range 音频、md/json/srt/polish 导出、cookie upsert+行级删除+双站校验、providers 模型拉取/鉴权测试/用量分离、runtime.auto 热调池、CPU/GPU 引擎切换。

---

## 8. 踩过的坑（复现即按此修，别重走）

1. **dockerd 代理**：`/etc/systemd/system/docker.service.d/proxy.conf` 曾写死 127.0.0.1:7890 → 所有 pull EOF。现只留 NO_PROXY（备份 `/root/docker-proxy.conf.bak`）。pull 失败先查这里。
2. **GPU GSP 卡死（Xid 119/154）**：强杀 container-shim 后 cuInit 返回 100(NO_DEVICE)，`qm reboot`/`qm shutdown` 都救不回（guest 已 poweroff 但 qm 仍 running）。**唯一有效：`qm stop 102 --timeout 30 && qm start 102`**。之后 `ctranslate2.get_cuda_device_count()==1` 才算好。
3. **yt-dlp 必须新**：2024.12.13 对 YouTube 报 nsig extraction failed；升到 2026.10.21 才正常（requirements.txt 已锁）。
4. **字幕不能拖垮任务**：主下载去掉 `--write-subs`，改 `_fetch_subs` 单独一趟 best-effort（429 时只 warning）。
5. **shm 泄漏**：`np.frombuffer(shm.buf)` 导出指针未释放就 close → BufferError + 段不释放；必须 del view + close。
6. **uid 泄漏**：job 回包缺 idx 导致 inflight 永不清空、池子被永久认为占满 → 现在用 `payload["uid"]` 作 key，回包必须带 uid。
7. **润色导出路径**：`{tid}.polish.md` 不是 `{tid}.polish`；fallback 只拼原文不落盘。
8. **retry stage 语义**：stage=llm 必须置 `transcribing`（置 merging 会被 start_merge 直接 return 而永久卡住）；stage=all 无媒体时清 chunks 回 queued。
9. **前端数字字段**：抽屉里的数字输入必须用 `sNumE()`（data-e），用 `sNum()`（data-f）会让保存时读不到值 → rpm/tpm 等全部清零（2026-11-28 已修）。
10. **推理模型**：siliconflow 的 Qwen3.5-4B 会先烧上千 reasoning token（一句话 50s）→ providers 对 qwen3/qwq/deepseek-r1 自动加 `enable_thinking:false`，对方不认自动退回；同一段润色 202.9s→23.0s。
11. **浏览器缓存**：无头 Edge 复用 profile 会执行旧 app.js（Network.setCacheDisabled 也绕不过），验收必须用全新 user-data-dir；index.html 的 `?v=N` 改前端就 +1。
12. **cookie 污染**：Windows 复制会把 `%2C` 变 `^%^2C`，B站必 -101；`cookies.clean_value` 已剔除含 `^` 的值。
13. **B站 CC 端点**：需要 cookie；info.json 常常没有 cid → 先 `x/web-interface/view` 取 cid，多 P 用 `pages[p-1].cid`。抓不到就 auto_sub 空，不影响任务。
14. **B站 player/v2 会串号（v5 关键坑）**：`/x/player/v2` 有时把**别的视频**的 AI 字幕塞进本视频（实例：任务 62a3c184ae61 下到「手机镜头膜评测」的字幕），或返回空 subtitle_url。修法已上线：优先 `/x/player/wbi/v2`（同 yt-dlp 用的端点，15 次对比 good 10/wrong 0），失败回退 v2，最多 6 次重试；**按 aid+cid 校验字幕归属**（AI 字幕 URL 前 58 位就是 `{aid}{cid}`），同批至少一条能自证才信任整批；按时长过滤明显不同片的轨。遇到「平台字幕和音频完全对不上」先怀疑这条。
15. **老任务 started_at 为空**：v5 之前 raw UPDATE 的分支没写 started_at，前端会回落 created_at（耗时偏大）；`poll()` 现已每 tick 兜底回填。
16. **请求体里的 `models` 不能丢**：保存供应商时前端必须回传 `models[]`（旧的顶层 `model` 会被 `_norm_provider` 弹掉），否则保存后模型链变空。
17. **英文差异恒 100%（v5.1 修）**：`PUNCT_RE` 把 `\s` 也一起替换成空串，英文整段粘成一个 token，LCS 两侧各 1 个 token 必然不等。修法：标点替换成空格、保留词边界（`tokensOf` 不用改）。中文按字不受影响，所以只有英文看着离谱。
18. **波形像柱状图（v5.1 修）**：`/waveform` 返回上千个峰值，直接按点连到 ~660px 画布上每列一根竖条，再加上填充就成了柱状。修法：先按像素列降采样（列内取最大）→ 3 点平滑两遍 → 只描上下包络线。改波形/Diff 这类纯前端视觉，注意 `?v=N` 必须递增。

---

## 9. 已知限制（不是 bug，别当 bug 修）

- B站平台 CC 覆盖不全（实例：50 分钟视频只有 7/79 chunk 有 auto_sub；另一条 35 分钟视频拿到 687 条全量）；YouTube 自动字幕主轨已可下（2026-11-28 起，json3），翻译轨仍偶发 429。
- 平台字幕与 ASR 是两套独立结果，差异率（分母 = 两者词数之和，恒 ≤100%）只作参考，不做自动校正。
- 纯音乐/歌声（MV）VAD 检不到语音会退化为 60s 硬切，转写基本是歌词噪声。
- 说话人只精确到「每个 chunk 的主导说话人」，chunk 内的细分小节只是展示用；eres2net 跨片余弦偏低，宁少不多。
- CPU 兜底 turbo int8 RTF≈1.27（60s chunk 约 76s），只在 GPU 排队时用。
- 纯音乐/歌声内容 VAD 检不到语音会退化为 60s 硬切，错误率高（MV 类本质不适合 ASR）。
- SenseVoice 仅作实验开关（中文快 10 倍、英文弱、无时间戳），默认关。
- 用量统计是「token/请求数」，不含金额。
- 无鉴权（内网 HTTP）。

---

## 10. 未完成 / 下一步

**用户侧阻塞（要提醒用户做）**
1. ~~YouTube 自动字幕 429~~ **已解决（2026-11-28）**：代理恢复，字幕主轨可下，`--ignore-errors` 容错已上线；整篇 YouTube 任务跑通。
2. 尚未用真实云端 ASR 供应商测过 `asr` 链兜底（目前 asr provider 列表为空，只有 LLM）。
3. 用户尚未对 7fa9564b838a 点「验收完成」（媒体仍占磁盘；磁盘剩 51.7G）。

**工程侧可继续**
4. ~~`docs/API.md` 仍是 v2~~ **已升 v3 + v4**（2026-11-28）：cks/p/r/b/d/f、llm 去 ollama_model、Provider.models[] 与 usage.by_model、CookieState sites 判定名、providers/models 可只带 id，文末 v3/v4 变更表。
5. ~~`docs/REPORT.md` 缺本轮修复~~ **已补 v4/v5 补丁小节**（2026-11-28）：v4 为 sNumE、enable_thinking、diar partial 续传、YouTube 字幕容错；v5 为 8 项整改（B站串号、cks 色带、全绿才算完成、耗时口径、重跑搬家、波形包络、供应商×模型两级、Cookie 站点分组、差异率 ≤100%、死代码）。
8. 未做：浏览器视觉验收（8 项改动的实际观感，需全新 user-data-dir 起无头 Edge）+ 老任务 62a3c184ae61/869fc91af987 是否需要重跑润色（它们的 cks 已全绿、字幕已替换）。
6. 可选：Qwen3-ASR 1.7B 作为「GPU 中文专用引擎」评估（CTranslate2 不支持，需 transformers/vLLM，属新阶段）。
7. ~~词语级时间戳~~ **已做（v6 句子层）**：whisper 开 `word_timestamps=True` 存 `chunks.words`，句子层据此切句；SenseVoice 无词级时间戳，走字符插值 + 说话人切换点吸附。

**句子层后续（M2–M4，方案已拍板）**
9. ~~**M2 润色对轴 + 字幕规则收尾**~~ **已做（v7）**：`llm.polish_sentences` 按句 + 前后 2 句上下文润色，严格 JSON 数组输出、句序不变、解析失败保底原文；润色版写 `transcript.polish.md`（句表仍存 ASR 原文，校对对象不变）。字幕 42 字符/CPS20/7s 已实现；剩余 13 条中文 cue 8.5–9.9s 属稀疏文本插值拉长，可选按有效语音时长收紧。
10. **M3 两级 diar + 不确定标注**：**M3-lite 已做（v7）** —— `diarseg.postpass`（同人 <0.35s 间隔合并、夹在两句间的 <0.45s 他人 turn 改判、<0.2s 孤立段清除，实测 89→57 段）+ `sentences` 句内跨切换点标记 `overlap:true`（前端琥珀「抢话」标签）+ 模糊句显示 top 候选。**未做完整版**：Pass2（min_duration_on 0.45 / min_duration_off 0.3）只做归属并强制绑 Pass1 质心。注意 en 实测 12m33s 报道仍出 8 个身份，属 diar 模型层过分割，非后处理可解。
11. **M4 ASR 档位与引擎基准**：档位已做并**实机验证**（v8）——`opts.asr` = auto/fast/accurate，投递卡片有下拉，路由在 `Master.route` 顶部解析；`accurate` 实测分片记录 `engine=whisper-large model=faster-whisper-large-v3-cuda`（worker 懒加载，日志「加载 large-v3（accurate 档位）」），`fast` 实测只落 CPU。基准脚本 `tmp_bench.py`（临时）在真实 chunk 上对平台字幕算 CER/WER 与 RTF，中文结果见 REPORT v8（SenseVoice CER 9.4% RTF 0.20 ≈ large-v3 10.5% / 0.21，turbo CPU 21.1%）。工程修正：SenseVoice 只派中文（`zh/yue/空`），英文等其它语言一律 faster-whisper（此前英文分片被派给 SenseVoice，文本丢词）。仍需的动作：英文样本补测；必要时引入 Paraformer-ONNX（自带字级时间戳）。
12. **词级时间戳 / 聚类噪声 / 编号（v9，2026-11-29 深夜）**：`chunks.words` 之前一直 NULL，因为 `engines.Whisper.transcribe` 把生成器迭代了两次；改为单循环同收 text+words 后，英文分片实测 74 个词、句子边界落在词间静音。长视频聚类加相对噪声下限（语音总时长×1%，上限 150s），4h56m 任务 16→9 人；说话人编号改为按总时长（说得最多=说话人1）；插值词 3s 上限修掉「隆.」拉成 38s 的假精度。另修 `fast` 档路由：whisper 任务不再派给只加载了 SenseVoice 的 `cpu` 池（此前报「该 worker 未加载 Whisper」）。
13. **事故档案**：`docker restart` 卡在 `did not receive an exit event` 且 `docker rm -f`/`systemctl restart docker` 都无效，根因是 GPU `requires reset` 使容器线程无法退出，唯一解是从宿主机管理面板冷重启该 VM（`qm stop` + `qm start`）。已加 `--timeout-graceful-shutdown 5`（浏览器 EventSource 长连接会拖住优雅退出），实测 restart 16s 返回。VM 重启后 asr-pipeline 不会自动起（compose 在 VM102 上需手动 `docker compose up -d --no-build`）。
14. 校对台 UI 已用浏览器工具**目视验收**（v8，`?v=17`）：句子行（说话人 chip、句子可编辑、句级时间戳）、波形 + 下方 16px 说话人色带、投递卡片「识别引擎」下拉均正常；顺带修掉两处真实缺陷——投递卡片引擎下拉重复出现两次、whisper 分段拼接丢空格导致 `saveWall Street` 粘字（`engines.py` 改为按两侧拉丁字符补空格，老分片不回溯）。

15. **全流程复测 + 说话人色带收尾（v10，2026-11-29 上午）**：B 站 49m15s（BV1oa17zVEBa，任务 3619bf6e7d4b）从头跑通：7.4 分钟出稿（79 chunk / 197s ASR / 439s ready），diar 8 分钟回填，342 句、593 cue、maxdur 7.06s、超 7.3s 的 0 条。三处修复：① `/waveform` 加 `spk_segs`（原来只给名字数组，前端按区间绘制全 NaN）；② 波形画布 72→90px（标记 `height`、`.rv-wave`、`resizeCanvas()` 三处必须一起改，否则 16px 说话人色带落在画布外被裁掉）；③ 删掉播放器下方装饰性假音柱 `.rv-bars`。静态 `?v=21`。

16. **英文基准 + 字幕两行溢出（v11，2026-11-29 中午）**：英文引擎基准见 REPORT v11（large-v3 CPU WER 均值 9.7%、GPU RTF 0.12–0.17；turbo CPU 14.6%；SenseVoice 17.4% 且抖动）——英文一律 faster-whisper。`DIAR_CLUSTER_FLOOR_RATIO` 实测**不能上调**：DW 647s 语音 0.03→5 人看似更干净，但 49m 任务 2786s 语音会被并成 1 人（吃掉真实的 1006s 次要说话人），保持 0.01。字幕 `_sub_cues` 增加 `budget` 参数，`build_srt` 传 `min(CUE_MAX - len(prefix), 2*limit)`；修掉带前缀 cue 的 43–45 字符行与第三行（DW 190 cue、49m 任务 594 cue，maxline 42）。GPU Xid 119 在并发做多引擎基准时当天又复发两次（`nvidia-smi` 报 ERR、CUDA 计数变 0），仍在宿主机管理面板冷重启该 VM 恢复。

17. **校对台重排 + 字幕辅助润色（v13，2026-11-29 11:15）**：用户六项整改已全部落地。① 任务台 `taskPhase()`：`ready` 但 diar 仍 running/queued 时显示「分离中」，不算就绪、热力图不着色；② 设置页 Cookie 改为每站点一行（B站/YouTube 各一条 + 清空本站），不再逐条列；③ LLM 通道「+ 添加供应方」只存供应方，模型走行内「+ 模型」，输入框接 `datalist#pmSavedModels` 可下拉选已保存模型；④ 校对台播放器（波形+控制条+音频）并入左侧标题区 `.rv-head` 并 sticky，右栏顺序改「验收→润色→提示」，润色默认展开限高 46vh，删掉底部装饰条；⑤ 字幕辅助润色：`master._sentence_refs()` 每句取 `[start-2s,end+2s]` 的 cue 聚合截断 1000 字，作为「[字幕参考]」行注入 prompt，约束只纠错与专名、不改断句句数；模型合并相邻句导致 4/21 窗口失败 → 加严指令 + 失败退回无参考盲猜，最终 0–1 窗口保底，句子 51 由「Santa Hamina in Ireland」纠正为「Santahamina in Finland」。前端 `?v=22`，镜像 `aa83d8df...`。
18. 残留（可选）：① `apply_diar` 不重生 `transcript.polish.md`，说话人段头会过期；② 偶发单窗口润色失败会保留 ASR 原文；③ 云端 ASR 供应商兜底仍未实测（asr provider 列表为空）。

---

## 11. 常用运维命令
18. **校对台窗口化 + 说话人身份合并（v15，2026-11-29 12:5x）**：① 段落列表分页渲染（每批 40 段 + 「加载更多」，滚动自动追加），4h56m/497 段任务首屏不再卡；② 新增 `POST /api/tasks/{tid}/speakers/merge` `{from,to}`——改写 `tasks.diar` 的聚类 id 后重算 chunk 标签/句子/导出，秒级、不重跑 ASR 与分离；编号按总语音时长重排，合并后其它人可能顺移；③ 验收面板加「合并身份」按钮，弹窗 z-index 200（`.rv-drawer` 是 70，低了会被盖住）；④ 修掉 `allSpeakers` 混入 SPK01…SPK07 的问题。前端 `?v=30`，后端已 build 上线（sha256:aed61846…）。

19. **1.0.0 发布（2026-11-29）**：仓库 <https://github.com/LtcYGL/asr-pipeline>（MIT），tag `v1.0.0`。部署从「写死内网路径」改为 `${HOST_DATA}`/`${HOST_MODELS}` 参数化，**升级时必须先 `cp .env.example .env` 并填对这两个路径**：填错时 compose 会新建一个空库、页面表现为「任务全没了」（旧库仍在盘上，改回 .env 再 `docker compose up -d` 即恢复）；`HOST_MODELS` 指错则 `cpu_whisper` worker 因找不到 turbo 模型反复退出。另：镜像名升为 `asr-pipeline:1.0.0`，新增 `/api/health` 真探针（db/master/workers）、可选 `ASR_API_TOKEN`、pytest 用例与 GitHub Actions CI。

```bash
docker ps --filter name=asr-pipeline
docker logs --since 20m asr-pipeline 2>&1 | tail -50
docker exec asr-pipeline sh -c "cd /app && python3 -m app.pipeline.diar_tune <tid> 0.4 0.45 0.5"
curl -s http://127.0.0.1:8300/api/system
curl -s "http://127.0.0.1:8300/api/tasks/<tid>/export?fmt=polish" -o out.md
# 重跑某任务说话人（清缓存 + 重置）
curl -X POST http://127.0.0.1:8300/api/tasks/<tid>/retry -H 'Content-Type: application/json' -d '{"stage":"diar"}'
# 看 GPU 是否健康
docker exec asr-pipeline python3 -c "import ctranslate2;print(ctranslate2.get_cuda_device_count())"
```

---

## 12. 文档索引

- `docs/REPORT.md`：四阶段交付报告 + v2/v3/v4/v5 补丁清单（拓扑/DDL/目录树/部署/调度/WebUI/实测/限制）
- `docs/API.md`：前后端契约（v3，2026-11-28 更新）
- `docs/img/`：v2/v3 三页截图
- 本文件：**新会话从这里开始**
