# ASR Pipeline HTTP API (v1.0.0)

> 当前版本 **v1.0.0**；变更记录见文末。自引入句子层（句级时间 + 说话人）起，导出与校对台都以句子为单位。

所有接口前缀 /api，JSON，时间单位秒，错误统一 {"error":"..."} + 4xx/5xx。
前端：原生 JS 单页，无构建无 CDN，深色高密度，三页：Dashboard / Review / Settings。

## 任务
- POST /api/tasks body {urls: string[], options?: {translate?: "zh"|"en"|null, diarize?: boolean, llm?: boolean, asr?: "auto"|"fast"|"accurate"}}
  `asr` 为任务级引擎档位：`auto`（默认，按池空闲自动均衡）/ `fast`（只用 CPU：whisper turbo int8，`cpu_engine=sensevoice` 时中文走 SenseVoice）/ `accurate`（争取 GPU large-v3，拿不到位子就在队列里等，实在不可用才退 CPU turbo）。
  -> {created: string[], skipped: [{url, reason}]}
  URL 服务端自动清洗（去 spm_id_from/vd_source/si/feature/share_source 等追踪参数，保留 p/t；
  支持 youtu.be、shorts、b23.tv 短链、带 _pN 的 B 站链接）；无法识别平台的保留原样。
- GET /api/tasks?limit=100 -> {tasks: Task[]}
- GET /api/tasks/{id} -> {task: Task, chunks: ChunkLite[], usage: Usage}
- GET /api/tasks/{id}/chunks?full=1 -> {chunks: Chunk[]}
- PUT|PATCH /api/tasks/{id}/chunks/{idx} body {text?, speaker?} -> {ok, updated}
  校对台保存用：text 截断 20000 字符、speaker 截断 40；两个字段都没给返回 400；chunk 不存在 404。
- GET /api/tasks/{id}/events?limit=50 -> {events: [{ts, level, msg}]}
- GET /api/tasks/{id}/diar -> {segments: [{start, end, speaker}]}   无分离结果时 []
- GET /api/tasks/{id}/sentences?rebuild=1 -> {sentences: Sentence[]}
  句表（句级时间 + 说话人）。老任务没落库时现场生成并写回 `tasks.sentences`，不重跑 ASR；
  `rebuild=1` 强制按当前 chunk/diar 重新生成（校对改动会被覆盖）。
- PUT|PATCH /api/tasks/{id}/sentences/{i} body {speaker?, text?} -> {ok, sentence}
  校对台改一句的说话人或文本：更新 `tasks.sentences`、立刻重写 transcript.md/json/srt 并同步到导出目录；
  句表还没生成时 409。
- POST /api/tasks/{id}/speakers/merge body {from: "说话人N", to: "说话人M"} -> {ok, merged, speakers: string[], sentences: Sentence[]}
  合并两个说话人身份：改写 tasks.diar 中该身份的聚类 id，重算 chunks.speaker、tasks.sentences 与导出文件；
  diar 未完成 409，任一身份不存在 404，from === to 400。合并后编号按语音时长重排，可能整体顺移，
  前端应以返回的 speakers / sentences[].speaker 为准刷新。
- GET /api/tasks/{id}/waveform?points=1200 -> {duration, peaks: [[min,max], ...], chunks: [{idx,start,end}],
     speakers: string[], spk_segs: [{start,end,speaker}]}   服务端从 audio16k.wav 计算并缓存；
     speakers 是去重后的说话人标签，spk_segs 是逐段时间轴（校对台画说话人条用）
- DELETE /api/tasks/{id}
- POST /api/tasks/{id}/review body {} -> 验收完成：删除媒体与 chunk wav，status=archived
- POST /api/tasks/{id}/retry body {stage?: "all"|"download"|"extract"|"segment"|"llm"|"diar", chunk_idx?: number}
- GET /api/tasks/{id}/export?fmt=md|json|srt|polish -> 文件下载
- GET|HEAD /api/tasks/{id}/audio/{idx} -> chunk wav（GET/HEAD 都支持，带 Range 返回 206）
- GET|HEAD /api/tasks/{id}/audio -> 整段 wav（同上）
- GET /api/tasks/{id}/subs -> {auto_sub: [{start,end,text}], asr_srt: string}

Task {
  id, url, platform, title, uploader, duration, thumb,
  status, progress, error,
  lang, lang_conf, created_at, updated_at, started_at, finished_at,
  review_done, opts, n_chunks, n_done, n_failed, summary, diar_state
}
status ∈ queued|downloading|extracting|segmenting|transcribing|merging|polishing|ready|failed|archived
ChunkLite { idx, offset, duration, state, engine, model, lang, speaker, text_preview, has_auto_sub }
Chunk { idx, offset, duration, state, engine, model, lang, speaker, text, words, auto_sub, attempts, error, confidence }
  words: [{w, s, e}] | null —— 词级时间戳（相对本 chunk 起点）；whisper 有，SenseVoice 为 null（句子层按字符插值）
Sentence { i, start, end, speaker, ambiguous, overlap, candidates: [{speaker, share}], text, chunk }
  speaker: "说话人N" | "?"（ambiguous 时）; overlap: 句内是否跨越两个紧邻的不同说话人（疑似抢话）
Usage { llm_tokens, llm_requests, asr_remote_sec, asr_remote_requests, fallbacks }

## 实时
- GET /api/events (SSE) event: tick  data: {ts, tasks: TaskLite[], system: System}
  TaskLite { id, title, uploader, platform, duration, lang, status, progress, error,
             n_chunks, n_done, n_failed, created_at, started_at, finished_at, review_done, diar_state,
             cks }   # cks: chunk 状态串，p 待处理 / r 重试排队 / b 处理中 / d 完成 / f 失败（按 idx 顺序）
  每秒一帧；断线自动重连；前端 4s 内没帧视为断线。

## 系统
- GET /api/system -> System
System {
  ts, cpu: {n, per_core: number[], overall},
  mem: {total, used, percent},
  gpu: {name, total_mb, used_mb, util, temp} | null,
  disk: {free_gb, total_gb},
  queues: {cpu_pending, gpu_pending, media_pending, diar_pending, chunks_processing, chunks_failed},
  workers: {cpu_total, cpu_alive, whisper_total, whisper_alive, gpu_total, gpu_alive, media_total, media_alive, diar_total, diar_alive},
  # cpu_* 是 SenseVoice 实验池（whisper 引擎下为 0，前端不要显示）；whisper_* 才是 CPU 兜底池
  pools: {cpu, gpu, cpu_whisper, media, diar},   # 热调后的实际池大小
  master: {alive},                              # master 心跳（/data/state/master.json）
  shm_mb
}
- GET /api/health -> {ok:true}

## 设置
- GET /api/settings -> Settings
Settings {
  runtime: {cpu_workers, cpu_whisper_workers, gpu_workers, media_workers, diar_workers,
            gpu_vram_reserve_mb, gpu_queue_watermark, auto: boolean},
  detected: {cores, mem_gb, vram_mb},
  chunk: {min, target, max, vad_threshold, vad_min_silence, vad_min_speech},
  asr: {gpu_model: "auto"|"turbo"|"large", cpu_engine: "whisper"|"sensevoice",
        cpu_model: string, models: {turbo, large, cpu_turbo, cpu_small}},
  llm: {prefer_remote: boolean, ollama_url, ollama_ok: bool},   # 模型本身在 providers[].models 里配
  proxy: string,
  cookies: CookieState（见下）,
  providers: Provider[]
}
Provider {
  id, kind: "llm"|"asr", name, base_url,
  models: [{id, model, priority, enabled}],    # 两级：Key/限流在供应商上，优先级在模型上
  api_key_set: bool, local: bool（base_url 是 localhost/内网即 true，UI 打“本地”标签，排序靠后）,
  rpm, tpm, max_concurrency, timeout_sec, retries, priority, enabled,
  usage: {requests, tokens, asr_sec, by_model: {模型名: {requests, tokens, asr_sec}}}
}
老数据迁移：顶层 model 会就地展开成 models=[{id:"{pid}-m0", model, priority, enabled:true}]，接口不再返回顶层 model。
CookieState {
  present, bytes, domains: string[], count, sites: {bilibili: bool, youtube: bool},
  site_domains: {bilibili, youtube}, updated_at,
  entries: [{domain, name, path, expires, value_len, value_preview}]
}
sites 只按各站点的登录 cookie 名判定（bilibili: SESSDATA；youtube: __Secure-1PSID/__Secure-3PSID/SAPISID/LOGIN_INFO），
不再有 has_sessdata / has_youtube 兜底；entries 是全量的，前端按站点分组展示（GET /api/cookies?site= 可按站点过滤）。
- PUT /api/settings body 任意子集 {runtime?, chunk?, asr?, llm?, proxy?, ...}
  -> 直接返回完整 Settings（与 GET /api/settings 同构），前端不用再拉一次。
  runtime 是热调的（master 下个 tick 增删 worker）；asr.gpu_model 改动会重启 gpu worker。
- PUT /api/providers body {providers: Provider[]} -> {providers: Provider[]}
  api_key 字段：不传=保留原值，传 ""=清除，传新值=覆盖。响应永远不回传 api_key。
  推理模型（model 命中 qwen3/qwq/deepseek-r1/reason/thinking）自动在请求体加 enable_thinking=false：
  Ollama 会把思考链塞进 content，实测同一 chunk 202.9s → 23.0s。
  排序：LLM 链先云端（按 priority），本地端点（Ollama 等）排最后兜底。
- POST /api/providers/models body {id?, base_url?, api_key?, kind?} -> {ok, models: string[], detail?}
  body 带 id 时用已存的 base_url/api_key（加模型不必重填 Key）；base_url 与已存值都为空才 400。
  走 OpenAI 兼容 GET {base_url}/v1/models（base_url 已含 /v1 则不重复加），给 UI 的 model 下拉用。
- POST /api/providers/{id}/test -> {ok, latency_ms, detail}
- POST /api/settings/test-proxy body {proxy?: string} -> {ok, bilibili: {ok, ms}, youtube: {ok, ms, error?}, tests: []}
  实测探 bilibili.com 与 google.com/generate_204（后者代表 YouTube 连通性）；扁平 bilibili/youtube 与数组 tests[] 同时给。

## Cookie
- GET /api/cookies -> CookieState
- POST /api/cookies body {text, format?:"auto"|"curl"|"json"|"netscape"|"header",
    site?:"bilibili"|"youtube", mode?:"upsert"|"replace"}
  -> CookieState + {count, format, added, updated, total}
  服务端解析：curl 命令（含 -H 'cookie: ...' 或 -b）、浏览器 JSON 导出、Netscape cookies.txt、
  裸 Cookie 头。**site 选中时**裸头/cURL 一律归到该站点 domain，且只接受该 domain 的条目；
  JSON/Netscape 保留自带 domain。默认 upsert：同 (domain, path, name) 覆盖、新名追加；
  mode=replace 才整体覆盖。写 /data/cookies.txt（chmod 600），yt-dlp 下一次调用即生效（无需重启）。
- POST /api/cookies/verify -> {ok, bilibili:{ok,user,message}, youtube:{ok,message}}
  B 站调 nav 接口；YouTube 拉首页看页面里的 "LOGGED_IN":true（未登录也返回 200，不能只看状态码），走设置里的代理。
- DELETE /api/cookies/{domain}/{name} -> CookieState + {remaining}   行级删除
- DELETE /api/cookies -> CookieState（空）                          清空全部

## 前端页面要求
### Dashboard（#/）
1) 顶部资源条常驻：每核一个竖条（16 条，颜色按占用）、GPU 显存条+利用率、内存条、四个队列数字、
   worker 存活/总数；整条可点击 → 全屏监控浮层（同资源条但放大 + 磁盘/shm + 更新时间），Esc 关闭。
2) 投递卡片：textarea（每行一个链接，粘贴完整地址栏即可），选项：翻译目标（不翻译/中文/英文）、
   说话人分离、LLM 润色；提交按钮；提交后 toast。
3) 任务表：列 = 标题+UP主+id / 平台 / 时长 / 语言 / 进度 / 状态胶囊 / 耗时 / 操作（详情、校对、删除）。
   进度格 = 进度条 + n_done/n_chunks + **chunk 状态细条（cks）**：切片一完成就出现，按状态上色
   （待处理 #38445a / 重试排队 #a97a2a / 处理中蓝 / 完成绿 / 失败红），全绿才算完成。
   耗时 = started_at → finished_at（未完成则到当前），缺 started_at 才回落 created_at，格式 mm:ss / h:mm:ss，
   hover 显示 创建/开始/完成/总时长。**任务台不放重跑**（重跑在校对台）。点击行展开详情：
   - chunk 热力图（每块 14x14，pending 灰 / 重试排队橙 / processing 蓝脉冲 / done 绿 / failed 红；hover 显示
     idx、offset、时长、engine/model、错误），块点击进 Review 对应段；
   - 元信息网格（平台、UP主、时长、语言、chunk 数、创建/完成时间、diar 状态）；
   - 阶段时间线（queued→downloading→extracting→segmenting→transcribing→merging→polishing→ready，
     已过/当前/未到三态）；
   - 操作：导出 MD/JSON/SRT/润色版、重跑全流程/仅 LLM/仅说话人、验收完成（删除媒体）。
4) 无任务时显示空状态提示。

### Review（#/review/{id}）
- 顶部：返回、标题、平台徽章、时长、语言、说话人状态、进度。
- 左栏段落列表（按 chunk，时间戳 + 说话人 chip + engine 标签 + 置信度）：
  * 文本 contenteditable，失焦保存（PATCH /api/tasks/{id}/chunks/{idx} body {text}）；
  * chunk 内部渲染**句子行**（GET /api/tasks/{id}/sentences）：每行 = 说话人 chip + 句子（contenteditable，失焦 PATCH 到
    /sentences/{i}）+ 起始时间；点整行播放该句区间并在波形高亮，hover 高亮行；
    点说话人 chip 就地换成下拉选人（PATCH speaker），改完立刻重写导出；
    说话人不确定时 chip 变琥珀色、行内底色偏黄、悬停显示候选占比；
    句内只有一个人时 chunk 头显示该说话人，多个时显示「多说话人」徽标；
    没有句表（还没转写完）时退回整段文本 + 原「发言人小节」视图；
  * 有平台字幕时：行尾一个细色点（差异色：绿<10% / 黄<30% / 红≥30%），hover 显示差异率，
    点击展开行内 diff（删去标点/空白/全半角统一后逐词比较，增删用颜色标记）；
  * 无平台字幕时：不显示任何差异元素（零界面变化）；
  * 当前播放段落高亮，播放时自动滚入视野。
- 顶部工具条含「重跑」组：全流程 / 仅 LLM（用现有转写文本重新润色）/ 仅说话人（重跑分离，文本不动），
  二次确认后 POST /api/tasks/{id}/retry。
- 右侧 sticky：
  * 波形 canvas（宽自适应、高 72）：整段音频峰值包络（低于 3% 静音门限，安静处就是一条中线，有声才起伏），
    chunk 边界竖线，说话人色带（底部 6px），
    播放头；点击波形 seek 到该位置（若在别 chunk 则先选中该 chunk）；
  * 播放器：播放/暂停、上/下一段、循环本段、倍速 0.8/1.0/1.2/1.5；
  * **严格段内播放**：选中的 chunk 播放从 offset 开始，到 offset+duration 自动暂停并回弹到段首；
  * 整段音频直链（a[download]）与导出按钮 MD/JSON/SRT/润色版；
  * 验收卡片：状态、chunks、语言、验收按钮（二次确认后删除媒体）。

### Settings（#/settings）
卡片式单列（最大 1100px），每卡片有保存按钮，保存后 toast：
1. 资源与调度：自动探测开关（开启时各池显示推导值并只读）、cpu_workers、cpu_whisper_workers、
   gpu_workers、media_workers、diar_workers、显存预留 MB、GPU 队列水位；说明"热调，无需重启"。
2. 切片：chunk min/target/max、VAD 阈值/最短静音/最短语音；说明下一任务生效。
3. 识别引擎：GPU 模型下拉（turbo/large，不可用的置灰并提示缺模型）、CPU 引擎只读说明。
4. LLM：只保留远程优先开关；Ollama 地址以 hint 展示（本机 Ollama 就是下面列表里的一个供应商，模型在行内配）。
5. 供应商 / 模型两级：表格（类别、名称、base_url、模型胶囊、key 状态、rpm、tpm、并发、优先级、启用、测试、删除、
   「+ 模型」）+ 新增表单；**Key 与限流在供应商上，优先级/启停在模型上**，加模型不必重填 Key；
   抽屉里逐行编辑模型（启用、名称、优先级、删除），可「拉取模型」（POST /api/providers/models 带 provider id）。
6. Cookie：文本域导入（cURL / Cookie 头 / JSON / Netscape）+ 格式与站点选择 + 校验 + 清空全部；
   条目**按站点分组**（Bilibili / YouTube / 其他站点），每组显示条数与登录状态，并可「清空本站」。
7. 代理：输入框 + 测试按钮（同时测 B 站与 YouTube）。
8. 数据：/data 占用、导出目录路径、已归档任务数（只读展示）。

## 配色
背景 #0b0e14；面板 #121722；面板2 #0f1420；边 #1b2433；文字 #c9d4e5；次文字 #7c8ba1；
强调 #7dd3fc；成功 #22c55e；警告 #f59e0b；错误 #ef4444；处理中 #3b82f6；待处理 #4b5563。
字体 system-ui；数字用 ui-monospace。

## v3 变更
1. 新增 `PUT|PATCH /api/tasks/{id}/chunks/{idx}`（校对台就地改文本/说话人），v2 只在页面要求里提过没写进接口表。
2. 音频接口补 HEAD 与 206 语义，浏览器 `<audio>` 预检不再 405。
3. `/api/system` 增 `chunks_processing/chunks_failed`、`pools`、`master.alive`。
4. `PUT /api/settings` 改为回传完整 Settings（v2 文档写的 `{ok, applied, restart_workers}` 与实际不符）。
5. 供应商：`kind:"asr"` 与 `kind:"llm"` 两个池；推理模型自动 `enable_thinking=false`；`usage` 记 requests/tokens/asr_sec。
6. 设置页新增 CPU 引擎单选（whisper/sensevoice）、供应商抽屉（数字字段 `sNumE`，提交走 `data-e`）。
7. Cookie 导入加站点下拉 + upsert/行级删除（v2 只有整体覆盖）。

## v4 变更
1. 任务表与 `/api/events` 的每个任务多一个 `cks`（chunk 状态串）与 `started_at/finished_at`：
   任务台的进度细条不再依赖展开详情才拉 chunks；耗时按 开始→完成 计，不再随前端刷新漂移。
2. 供应商改为**供应商 × 模型**两级：`Provider.models[]`；顶层 `model` 只在老数据迁移时出现。
   `usage` 增 `by_model`；`POST /api/providers/models` 可只带 `id`。
3. `llm` 设置去掉 `ollama_model`（模型在 providers 里配），只留 `prefer_remote`；
   `ollama_url/ollama_ok` 仍是 GET 的展示字段。
4. Cookie：`sites` 只认各站点登录 cookie 名（删掉 `has_sessdata/has_youtube` 兜底），
   `entries` 全量返回、前端按站点分组；`DELETE /api/cookies/{domain}/{name}` 用于行级/按站点清理。
5. 完成判定收紧：所有 chunk 处理完且**失败数为 0** 才合并出片；有分片最终失败时任务直接
   `failed`（error 形如 "3/54 个分片最终失败"），可用 retry（stage=all）或校对台逐片重跑。

## v5 变更（句子层）
1. **chunk 退化为纯 ASR 并行/重试单元**，时间、说话人、句子、字幕行各由专用层负责：
   导出（md/json/srt）与校对台显示都以句子为单位，chunk 只用于调度与重跑。
2. 新增 `GET /api/tasks/{id}/sentences`、`PUT|PATCH /api/tasks/{id}/sentences/{i}`；
   句表存于 `tasks.sentences`，老任务首次访问时现场生成（不重跑 ASR）。
3. `Chunk.words`：whisper 走原生词级时间戳（DTW），SenseVoice 为 null，句子层按字符权重插值 +
   在 diar 说话人切换点吸附。换引擎只换 adapter，下游不变。
4. 分句：句末标点（。！？!?；;… 与英文 `. ` 后接大写，排除 Mr./Dr./U.S./i.e. 等缩写）+
   说话人切换强制切 + 词间静音 >0.45s 允许切；短句（<1.0s 或 <6 字）并入相邻句，
   超长句（>22s）循环在逗号处补切。
5. 句级说话人：句子区间与 diar turn 重叠投票；最佳/次佳 <1.6 时 `speaker:"?"`、
   `ambiguous:true`、`candidates` 带占比，校对台琥珀色提示可手改。
6. 说话人编号按 diar 时间先后（谁先开口谁是「说话人1」），不再按 chunk 主导顺序。
7. 导出：`transcript.json` 升 version 2（含 `sentences[]`，保留 `chunks[]`）；
   `transcript.md` 按说话人分段；`transcript.srt` 一句一条 cue（整句跨说话人才加前缀），
   单行 ≤42 字符、CPS ≤20、单 cue ≤7s，过长按标点折两行。
8. 导出不再命中缓存：非 polish 版每次都按当前 DB 现场生成，改句后立刻反映到下载文件。

## v5.1 变更（v7 句级润色与说话人后处理）
1. `Sentence` 增 `overlap: bool`：句子区间内跨越两个紧邻（<0.25s 间隔）的不同说话人 turn，用于标「疑似抢话」。
2. `candidates[].speaker` 改为「说话人N」标签（原为内部 id），与 `speaker` 同一套编号。
3. 润色改为句级：`transcript.polish.md` 按句输出，时间与说话人沿用句表，句子表本身仍存 ASR 原文。
4. 说话人分离结果全局做后处理（同人短间隔合并、夹缝短 turn 改判、孤立碎段清除），段数会少于原始 diar 输出。

## v5.2 变更（引擎档位 + 长视频吞吐 + 校对台色带）
1. `POST /api/tasks` 的 `options.asr`（`auto|fast|accurate`，缺省/非法值按 `auto`）：
   `accurate` 只争 GPU 跑 large-v3（worker 懒加载 `faster-whisper-large-v3`，拿不到 GPU 才退 CPU turbo）；
   `fast` 只走 CPU（中文 SenseVoice、非中文 turbo int8），适合先出稿后校对；`auto` 维持原均衡调度。
2. 分片记录新增 `words`（whisper 词级时间戳 JSON，可为 null）；`Chunk.engine` 出现新值 `whisper-large`。
3. SenseVoice 只用于中文（`zh/yue/空`）；英文与其它语言一律 faster-whisper，避免英文丢词。
4. 说话人分离：`DIAR_SLAB_SEC` 默认 240（按任务首次 slab 尺寸续跑，改配置不会让在跑任务从头重来），
   聚类阈值 0.38、`DIAR_MIN_CLUSTER_SEC` 12、身份上限 `min(16, 8 + 每15分钟1个)`。
5. whisper 分段文本拼接不再直接 `join`：两侧都是拉丁字母数字时补一个空格，修掉 `saveWall Street` 这类粘字。

## v5.3 变更（词级时间戳 / 聚类噪声下限 / 说话人编号）
1. `chunks.words` 现在真的会有值：`engines.Whisper.transcribe` 原来把生成器迭代两次（第二次为空），词级时间戳永远落不了库；改为单循环同收 text+words。`GET /api/tasks/{id}/sentences` 之后可以按词间静音断句。
2. 说话人身份：新增相对下限 `floor = max(DIAR_MIN_CLUSTER_SEC, min(DIAR_CLUSTER_FLOOR_MAX, 语音总时长×DIAR_CLUSTER_FLOOR_RATIO))`（默认 1%、上限 150s），长视频里零碎的配乐/掌声身份会被并入最相似簇（4h56m 任务实测 16 → 9 人）。
3. 说话人编号改为**按总语音时长排序**（说话人1 = 说得最多的人），不再按首次开口时间。
4. 插值词时长上限 `WORD_MAX_SEC=3.0`：稀疏文本不再把一句铺成 30~40s，句子在最后一个真词处收尾。
5. `fast` 档的路由修正：whisper 任务只派给真正加载了 whisper 的池（`cpu_whisper`）；`cpu` 池在 `cpu_engine=sensevoice` 时只接 SenseVoice 任务。


## v5.5 变更（校对台重排 + 字幕辅助润色）

1. `POST /api/tasks/{tid}/retry` 的 `stage=llm` 会用平台字幕重跑句级润色；字幕来源 `tasks.sub_path` -> `/data/media/<tid>/src.*`（`.json3/.vtt/.srt`），无任务级字幕时退化到 `chunks.auto_sub`。
2. 润色输入新增句子级字幕参考：每句 `[start-2s, end+2s]` 内的 cue 聚合、截断 1000 字；`llm.polish_sentences(texts, refs=...)` 在 prompt 中作为「[字幕参考]」行，只用于纠错与专名，不改断句与句数。
3. `sentences[]` 字段与 `GET/PUT /api/tasks/{tid}/sentences` 语义未变，导出契约不变。
4. 前端 `?v=22`：任务台「分离中」状态、设置页 Cookie 按站点汇总、LLM 供应方与模型两层、校对台播放器置顶与右栏顺序调整。

## v5.4 变更（波形说话人色带 / 字幕时长兜底）
1. `GET /api/tasks/{id}/waveform` 增加 `spk_segs: [{start, end, speaker}]`（diar 的 turn 级区间，`speaker` 已由聚类 id 映射为「说话人N」，无 diar 时为空数组）。原来的 `speakers` 只是去重后的名字数组，前端拿它按区间绘制会得到 NaN。
2. 校对台波形画布高度 72 → 90px（标记 `height`、`.rv-wave`、`resizeCanvas()` 三处必须一致），下方 16px 是说话人色带，按 `spkColor(说话人N)` 取 12 色盘中的固定色。
3. `merge._sub_cues` 增加时长兜底：切分后任何 cue 仍超过 `CUE_MAX_SEC*1.02`（约 7.14s）且不少于 2 字，就继续按字数均分（最多 3 轮）；`_split_text` 最小块宽从 `len//6` 放宽到 `len//3`。
4. 播放器下方装饰性假音柱 `.rv-bars` 已删除（易与波形/说话人条混淆）。

## v5.6 变更（字幕换行预算 / 供应方确定即保存）
1. `merge._sub_cues(s, budget=CUE_MAX)` 支持传换行预算；`build_srt` 对带「说话人N: 」前缀的 cue 传 `budget = max(24, min(CUE_MAX - len(prefix), 2 * limit))`（`limit = LINE_MAX - len(prefix)`）。
2. 修复：块文本超过 `2*line_max` 时 `_wrap_lines` 的 `lo > hi`，折行落空 → 出现 43–45 字符行与第三行字幕。复测 DW 190 cue、49m 任务 594 cue，maxline 42、无 3 行。
3. 前端 `?v=23`：供应方编辑器的「确定」直接 `PUT /api/providers` 落盘（原来只改本地数组、必须再点卡片保存，刷新即丢配置）；「添加供应方」但未保存的行在取消时丢弃；删除供应方也立即落盘，失败回滚。

## v5.7 变更（ASR 供应商可用）
1. 供应商 `kind` 含 `asr` 才进 ASR 链（`providers.list_providers("asr")`，走 `/v1/audio/transcriptions`），其余一律按 LLM。以前设置页只能加 LLM 供应商，加到 LLM 供应商下的 ASR 模型永远不会被 ASR 调用。
2. 设置页 `?v=25`：卡片 04 改名「LLM / ASR 通道」，表格同时列出两类供应商（类型显示「ASR 供应商」）；「添加供应方」新增 `SiliconFlow ASR` 与通用 `ASR（OpenAI 兼容）` 两个模板，`addProvider` 保留模板的 `kind`。
3. 修复：`load()` 原来把 `kind==='asr'` 的供应商从表格里过滤掉、`providerPayload()` 只用旧的 `model` 字段回传，任何一次保存都会把 ASR 供应商的 `models` 清空；现在统一进 `plist`、按 `models[]` 提交，保存后实测模型仍在。
4. 实测（SiliconFlow，20s 片段）：XingChenASR-V3.2-Ultra 3.2–3.5s、Qwen3-ASR-1.7B 0.8s，中文/英文都可用；远端 ASR 仅作本地 ASR 失败时的兜底（`worker.do_asr` 的 except 分支）。

## v5.8 变更（说话人身份合并 + 校对台窗口化）
1. 新增 POST /api/tasks/{tid}/speakers/merge，body {"from":"说话人7","to":"说话人1"}；实现为改写 tasks.diar 中该身份的聚类 id，然后重算 chunks.speaker、tasks.sentences 与 /data/exports/{tid}.{md,json,srt}。返回 {ok, merged, speakers, sentences}。需要 diar 已完成（否则 409）、两个身份都存在（否则 404）、from 不等于 to（否则 400）。
2. 说话人编号按总语音时长排序（label_map），合并后编号可能整体顺移；调用方应以返回的 speakers 与 sentences[].speaker 为准刷新界面。
3. 前端 ?v=29：校对台验收面板「合并身份」入口；段落列表改为窗口化渲染（每批 40 段 + 「加载更多」按钮 + 滚动自动加载），大任务首屏只渲染 40 段。
4. 合并对话框 z-index 必须高于 .rv-drawer（70），现为 200。

