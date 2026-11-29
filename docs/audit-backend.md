# 后端审计 · ASR 流水线（app/config.py / db.py / api/routes.py / pipeline/* / 入口）

范围：`app/config.py`、`app/db.py`、`app/api/routes.py`、`app/pipeline/*.py`、`app/main.py`。
方法：全文件精读 + 交叉验证调用点，未修改任何代码，也未运行转写/推理。
SQL 注入：全部 `?/:name` 参数化（仅 `IN (?..)` 占位符、SET 字段白名单、PRAGMA 常量表名使用 f-string），**未发现注入**，故不单列。

---

## P0 · 会导致数据错误 / 任务卡死

1. `app/api/routes.py:280-300`、`app/api/routes.py:361-411`：`update_chunk` 改 `chunk.text`、`retry` 重跑 chunk 后**不失效 `tasks.sentences`**，而 `/sentences`（routes.py:447-451）只在句表为空时才重建 → 编辑/重试后句表与导出长期是旧文本。改：所有改动 chunk 文本的写路径统一 `UPDATE tasks SET sentences=NULL`。
2. `app/pipeline/master.py:736-751` 与 `:891`：派发时 `attempts=attempts+1`，失败回调又 `att = attempts+1` → 每次失败计 2 次，`MAX_ATTEMPTS=3` 实际约 1.5 次即判失败。改：只在失败回调计次，派发时不动 attempts。
3. `app/pipeline/master.py:739-753`：`if att >= MAX_ATTEMPTS and not oom` —— OOM 时该分支永不成立，而下方 `oom and not prefer_cpu` 只兜一次 CPU 重试，CPU 池再 OOM 则**无限重试同一 chunk，任务永不结束**。改：对 oom 单独计数并设硬上限（≥2 直接判失败）。
4. `app/pipeline/master.py:774-800`（poll 的卡死重置）：仅按 `started_at` 超时把 `processing → pending`，`inflight` 里的旧 job 不撤销、迟到结果仍被接受 → 同一 chunk 双跑双写。改：加 generation/lease 代号，重置时递增，回调校验不符即丢弃。
5. `app/pipeline/master.py:417-427`：worker 无 `uid` 时按 `(kind, task_id)` 取**第一个** inflight 匹配 → probe/asr 结果可能落到同任务的另一个 idx 上。改：删除该 fallback，`uid` 缺失直接丢弃并告警。
6. `app/pipeline/master.py:826-836`、`:379-401`、`:1157-1176`：media 任务超时或进程重启 requeue 时，`status='downloading'` 分支**什么都不做**，而 requeue 对非 asr/diar 直接 `return` → 下载中断后任务永远停在 downloading，只有重启进程由 `_init_db`（master.py:220-221）才救回。改：让 `downloading` 与 `queued` 走同一派发分支，并让 requeue 覆盖 media。
7. `app/pipeline/master.py:1061`（`dict(t)` 旧快照 → `do_llm`）：`start_merge` 时 diar 可能未完成 → 润色版无说话人标签；之后 `apply_diar`（master.py:687-709）只重写 `transcript.md`，`*.polish.md` 永久缺标签。改：润色等 `diar_state` 终态再启动，或在 `apply_diar` 里同步重写润色版。
8. `app/pipeline/master.py:1140-1147`：`do_llm` 外层 `except Exception` 后仍 `set_status('ready')`，LLM 全挂也显示成功、无错误标记（异常吞掉）。改：失败时写 `llm_error` 并在前端可见。
9. `app/pipeline/master.py:888-894`：每个 pending chunk 都 `shm.read_wav_float(path)` **整段读盘**，每 0.5s tick 最多 200 个 → 4h 音频一次 tick 读上百 MB，主循环周期性阻塞。改：每 tick 只读队列头部 N 个（≈池容量）。

## P1 · 并发、资源与性能

10. `app/api/routes.py:914-945`：SSE 的 async generator 里直接调同步 `system()`（routes.py:534-586），其中 `psutil.cpu_percent(interval=0.1)` 阻塞事件循环 100ms/次 → 该 worker 上所有请求被拖慢。改：`run_in_threadpool` 或后台采样线程产出快照。
11. `app/api/routes.py:551`：每次 `system()` 都 `pynvml.nvmlInit()` 且**从不 `nvmlShutdown()`** → 句柄/引用计数累积。改：进程内只 init 一次，或 finally shutdown。
12. `app/api/routes.py:479-496`：`_range_response` 无 `Range` 头时 `path.read_bytes()`（routes.py:483）整文件进内存（4h wav ≈1.7GB）→ OOM。改：无 Range 用 `FileResponse`，有 Range 用流式写出。
13. `app/pipeline/media.py:134-138`：`segment` 把整段 wav 读成 float32（4h ≈0.9GB），media 池 2 进程 → 峰值近 2GB。改：用 `sf.SoundFile.seek` 按 30-60s 窗口增量读。
14. `app/pipeline/master.py:646-708`、`:1034-1072`、`:1074-1102`：`finish_diar`/`start_merge`/`write_exports` 在**单线程主循环**里同步做 numpy 聚类、句子构建、JSON 序列化与大文件写 → 全池派发停摆数秒。改：搬到线程池执行，完成后切状态。
15. `app/pipeline/providers.py:52-70`：`Bucket.reserve` 用 `time.sleep(1)` 轮询令牌，最长阻塞调用线程 120s，而 `llm_pool` 只有 2 线程（master.py:184）→ 一个限流 provider 可拖死全部润色。改：用 `Condition` 精确等待下一时隙。
16. `app/pipeline/master.py:333-338`、`:345-353`：`reload_runtime`/`restart_role` `terminate()` 后不 `join()` 即 spawn → 短暂双占显存/CPU，inflight 还会被重排到未起来的池。改：`terminate(); p.join(timeout=5)` 后再 spawn。
17. `app/pipeline/master.py:492`：`probe_buf` 在任务完成/删除后不清理（dict 无限增长），`diar_parts` 在任务被删时同样残留。改：任务终态/删除时主动 pop。
18. `app/api/routes.py:96-111`：`create_tasks` 每个链接 3 次独立连接（去重查询、`db.new_task`、`db.log`），去重只靠内存集合、`tasks.url` 无 UNIQUE → 并发请求可插重复任务。改：单连接单事务 + `UNIQUE(url)` 索引。
19. `app/api/routes.py:210-262`：`merge_speakers` 用 3 个独立事务分别改 diar/chunks/sentences，中途异常留下半合并状态，且不写 `db.log`。改：合并为一个 `with db.tx(conn)` 并补审计日志。
20. `app/api/routes.py:304-322`、`:326-357`：`delete_task` 先删库再 `rmtree`；`review` 先删文件再改库 —— 任一失败即"文件没了/状态没变"；也不通知 master 取消 inflight，正在跑的 worker 会把文件写回来。改：先置 `deleting`、通知 master 取消、最后删文件。
21. `app/api/routes.py:415-462`：`export` 每次请求现场重建全部导出并写同一路径，并发无锁。改：任务完成时生成，请求直接 `FileResponse` 下发产物。
22. `app/db.py:107-114`：`log()` 每次插入都 `DELETE ... WHERE id < (SELECT MAX(id)-5000)`，且 `events` 无 `task_id` 索引（db.py:36-41）→ 写放大；`task_events`（routes.py:597-601）全表排序。改：定时/触发式清理 + `events(task_id, id)` 索引。
23. `app/pipeline/sentences.py:132-165`、`:262-265`：`_cut_points` 对每个候选做 `words[a:i+1]` 切片（O(n²) 拷贝），每个 chunk 又重算 `conflicts(turns)` → O(chunks×turns)，长视频句子构建到秒/十秒级。改：滑动窗口复用下标，`conflicts` 按边界预计算一次。
24. `app/pipeline/rtsettings.py:75-105`、`:181-197`：`suggest()` 内调 `all()`/`detect()`，而 master 每 2s `reload_runtime → suggest`（master.py:299-310）反复 `pynvmlInit`；`all()` 还把缓存 dict 引用交给调用方（可被就地改）。改：detect 结果分钟级缓存，`all()` 返回深拷贝。
25. `app/pipeline/worker.py:214-228`：`do_diar` 分段读分支可能返回 `None`/`[]`，226 行 `samples.ndim` 直接抛 `AttributeError`，错误信息误导。改：读后判空并 `raise ValueError("empty audio")`。
26. `app/pipeline/media.py:84-90`：`download` 成功后按 `sorted()` 取第一个 `src.*` 音频，重试/重跑可能命中上次残留文件。改：下载前清 `src.*`，或用本次 yt-dlp 返回路径。

## P2 · 安全

27. `app/main.py:29`（`include_router`）+ `app/api/routes.py:704`、`:751`：**所有 API 无任何鉴权**，同网段任意客户端可改 ASR/LLM 配置、覆盖 provider 与 api_key、删任务、删 cookie。改：加 `Depends` token 或反代 basic auth。
28. `app/api/routes.py:751-769`：`put_providers` 用 `dict(p)` 原样落库，任意字段透传（可伪造 `usage`/`local`，`rpm="abc"` 之后 `int()` 崩溃）。改：pydantic `Provider` 模型校验白名单字段。
29. `app/db.py` settings 表：provider `api_key` 明文存 SQLite，`/api/settings` 仅做掩码。改：文件 0600 + 落盘加密，或改为只读环境变量注入。
30. `app/pipeline/urls.py:61-80`：`canonicalize` 不过滤 host，任意 `http(s)` URL 都会进 `db.new_task` 被 yt-dlp 从服务器侧抓取 → SSRF 探测内网/元数据接口。改：域名白名单或内网地址黑名单。
31. `app/api/routes.py:96`（`urlmod.canonicalize`）→ `app/pipeline/urls.py:83-93`：`_resolve_b23` 做同步 `httpx` 请求，单个 b23 链接可卡住请求线程。改：整体 `run_in_threadpool` 并设 3-5s 超时。
32. `app/api/routes.py:839-842`：DELETE cookie 的 `{domain}`/`{name}` 只做行匹配不做格式校验，可传含 `\n\t` 的值污染 Netscape 行。改：正则校验字符集。
33. 限流缺失：`app/api/routes.py:76-111` 无请求体大小限制、无并发任务上限，`raw[:50]` 还是静默截断 URL。改：显式 413 + `MAX_ACTIVE_TASKS` 限流。
（正面：`media.py:26-31` 列表参数无 shell，无命令注入；`cookies.py:177-180` cookie 文件 0600；路径统一由 `task_dir()` 拼接，未见路径穿越。）

## P3 · 死代码 / 一致性 / 可维护性

34. `app/db.py:63`：`connect(readonly: bool = False)` 参数**完全未使用**，调用方以为开了只读。改：实现 `PRAGMA query_only=ON` 或删除参数。
35. `app/db.py:74`：`PRAGMA foreign_keys=ON` 但 schema 无任何 `FOREIGN KEY`，`delete_task` 只能手工删两表。改：加 `REFERENCES tasks(id) ON DELETE CASCADE` 并依赖它。
36. `app/db.py:83-92`：`tx()` 无嵌套检测，`BEGIN IMMEDIATE` 嵌套会抛 `cannot start a transaction within a transaction`；`db.set_status` 在 tx 内外混用。改：用事务深度标记，统一"只由最外层开事务"。
37. `app/db.py:163-176`：`add_usage` 每次调用新建连接（LLM 每请求一次）。改：复用长连接或合并批量写。
38. 死代码：`app/config.py:13` `_bool()`、`app/config.py:71` `WEB_PORT`、`app/main.py:15` `DATA_DIR as _D`、`app/api/routes.py:12` `JSONResponse`、`app/pipeline/media.py:8` `shutil` 与 `:13` `numpy as np`、`app/pipeline/engines.py:32` `SileroVAD.segments()`、`db.rows()`、`cookies.entries(site=…)` 的 site 参数 —— 均无调用/引用。
39. `app/config.py:68` `JOB_TIMEOUT_SEC=1800` 与 `app/pipeline/media.py:31` 的 `timeout=7200` 冲突：master 1800s 判超时，而下载进程还会再跑 1.5h。改：以 `JOB_TIMEOUT_SEC` 为唯一来源派生。
40. `app/config.py:107-113`、`app/db.py:5-8`：`mkdir` 在 **import 时**执行（副作用），只读文件系统上 import 即失败。改：移到 lifespan / 启动函数。
41. `app/pipeline/engines.py:164-173` + `app/pipeline/worker.py:159`：CUDA 初始化失败**静默降级 CPU**，落库仍写 `"engine": "gpu" if self.role=="gpu"`（`self.device` 就在手边不用）→ 数据撒谎。改：`engine = "gpu" if self.device=="cuda" else "cpu"` 并 warning。
42. `app/pipeline/engines.py:172`、`:176`、`app/pipeline/worker.py:63-65`：CPU 线程数硬编码 4/2，忽略 `config.CPU_THREADS`。改：统一从 config 读。
43. `app/pipeline/worker.py:55-62`：GPU worker 无条件常驻 SenseVoice，仅用于 `do_probe`，而 `route()`（master.py:943-988）只把 sensevoice 派给 cpu 池 → 白占约 0.7GB。改：探测交给 cpu 池，GPU 侧按需加载。
44. `app/pipeline/master.py:175`（`inflight: dict[tuple, Job]` 与 `Job.key` 返回 `str`/可能 `None` 不符）、`:269`（`(0,5,15,60)[min(len(deaths)-1, 3)]` 靠负索引兜底）。改：修正注解与 `key` 返回类型，退避改显式分支。
45. 重复代码：句表/导出写入三份（`routes.py:157-161`、`:243-258`、`master.py:1074-1102`）；`providers.py:315-365` 与 `:398-435` 的 429 退避几乎相同；`rtsettings.py:203-230` `chunk_params` 六段 get+default。改：抽 `build_and_write_exports()`、`retry_call()`、`_get_int(key, default)`。
46. `app/api/routes.py:57-61`（`chunk_lite`）：`d.pop("error", None) if d.get("state") != "failed" else None` 是三元当语句用的表达式语句，可读性差。改：写成显式 if/else。
47. `app/api/routes.py:116-124`：`/api/tasks` 用 `SELECT *` 回传 `sentences`/`diar` 全字段，`chunk_lite`（57-61）还保留 `chunks.words` → 列表响应可达 MB 级。改：只 SELECT 列表所需列，chunks 只回 idx/state/preview。
48. `app/pipeline/sentences.py:297` 反向 import `merge`（潜在循环依赖），且 `merge.py:99` 的 `if (spk or True)` 恒真、else 分支为死逻辑。改：`label_map` 下沉到独立模块，删掉 `or True`。
49. `app/pipeline/cookies.py:255-263`：`load_header` 每次调用都读盘解析，`media.py:364` 等按 chunk 调用 → 重复 IO。改：按 mtime 缓存解析结果。

## 现代化（仅列确有价值的）

50. 所有写接口（`routes.py:76`、`:704`、`:751`）用裸 dict 收发，建议换 pydantic 模型 + `response_model`，顺带解决第 28/47 条。
51. `app/pipeline/master.py:774-800` 的轮询/睡眠式调度可改 `asyncio` 单循环 + `run_in_executor`，但迁移成本高，建议下一步重构时再做。
52. 仓库无 `pyproject`/mypy 配置：只对 `pipeline/*` 开 `mypy --ignore-missing-imports`，第 44 条那类注解谎言会被直接抓出来。

---

**最值得先修的 5 件事**
1. chunk 改动后不失效 `tasks.sentences`（routes.py:280-300/361-411）+ attempts 双计（master.py:736-751）——用户可见的数据错误，改动小、收益最大。
2. OOM 无限重试（master.py:739-753）与下载超时后卡在 `downloading`（master.py:826-836/379-401）——任务永远不结束，先把状态机兜住。
3. SSE 里同步 `system()` 阻塞事件循环（routes.py:914-945/534）与 `_range_response` 整文件读内存（routes.py:479-496）——现成的 OOM/延迟炸弹。
4. 全站无鉴权（main.py:29）+ provider 字段无校验 + api_key 明文落盘（routes.py:751、db settings）——局域网内即可改配置、取密钥。
5. `canonicalize` 不限 host 的 SSRF（urls.py:61-80）与 cookie domain 未校验（routes.py:839-842）——外网可达时的实际攻击面。
