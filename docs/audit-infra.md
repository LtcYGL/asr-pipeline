# 基础设施与文档审计 · ASR 流水线

范围：`Dockerfile`、`docker-compose.yml`、`entrypoint.sh`、`requirements.txt`、`.dockerignore`、`.gitignore`、`scripts/`、`deploy/`、`README.md`、`docs/*.md`。
方法：只读精读 + 交叉核对代码常量与 env 默认值，未修改任何文件、未构建镜像。
行号快照：`docker-compose.yml`（md5 `ca8b519e`，13:21:07）、`Dockerfile`（md5 `68b5daa4`，13:21:41）。审计期间这两个文件正被并发重写（已加 healthcheck、`.env.example`、`.gitignore`、`LICENSE`），下文按当前快照判；引用的行号如已漂移请以内容为准。

---

## P0 · 发布会阻塞（部署即坏 / 安全）

1. `docker-compose.yml:62`：`${WEB_BIND:-0.0.0.0}:8300` 把**无鉴权**的 API（`app/api/routes.py` 全套端点，可删任务、读导出、改 provider key、导 cookie）暴露到整台内网。改：默认 `127.0.0.1`，或在 `app/main.py` 加一个 `X-Token` 中间件（env 开关，未设则只允许回环）。
2. `scripts/fetch_models.sh:13,47-49`：只定义了 `WHISPER_REPO=Systran/faster-whisper-large-v3` 并只下它 5 个文件，**不下 `faster-whisper-large-v3-turbo` 与 `faster-whisper-small`**；而 `docker-compose.yml:44` 默认 `ASR_CPU_WHISPER_MODEL=faster-whisper-large-v3-turbo`、`:45` `ASR_GPU_MODEL=auto` 优先 turbo → 照 `README.md:213-214` 全新部署后 cpu_whisper 池指向不存在的目录、GPU 静默回退 large-v3。改：把 repo 列表做成数组（large-v3 / large-v3-turbo / small）循环下载。
3. `entrypoint.sh:35`：`pkill -KILL -f "app.pipeline.worker"` 打不中——`app/pipeline/master.py:171` 用 `mp.get_context("spawn")`，worker 子进程 cmdline 是 `multiprocessing.spawn_main`，不含该串；master 先被 TERM/KILL 后其 worker 成孤儿仍占 CPU/显存，下次启动双份抢 GPU。改：entrypoint 里 `set -m` 后用进程组信号（`kill -TERM -$MASTER_PID`），并给 compose 加 `init: true`。
4. `Dockerfile`（全文无 `USER`，第 44 行 ENTRYPOINT 直接起）：容器内 root 运行，且 `docker-compose.yml:64` 把 `${HOST_DATA:-./data}` 绑到 `/data`——master/uvicorn 在 `entrypoint.sh:7` 用 root 建 `db/media/exports/state` 与 `.sqlite3`，宿主机一侧变成 root 所有，`charon` 用户（`docs/HANDOVER.md:64-70` 记录）随后无法 scp/清理。改：Dockerfile 建 `app` 用户，entrypoint 首行按 `PUID/PGID`（默认 1000）`chown -R /data` 后 `exec gosu`。
5. `README.md:22-26,42-46,56-62`：架构图与池表写 `SenseVoiceSmall×6 / gpu large-v3 / cpu_whisper FW small / diar×3 按 120s`，与现行 compose 全面矛盾（`ASR_CPU_ENGINE=whisper`、`ASR_CPU_WORKERS=0`、`ASR_CPU_WHISPER_WORKERS=2`、turbo、`DIAR_WORKERS=4`、`DIAR_SLAB_SEC=240`）→ 读者按 README 估算容量必错。改：池表改为「compose 默认值 + 设置页/自动探测可覆盖」两列并对齐 compose。
6. `docs/REPORT.md:156-200`：内嵌整段**旧** compose（`image: 1.0`、`OLLAMA_URL=http://192.168.1.4:11434`、`ports: ["192.168.1.4:8300:8300"]`、绝对路径卷、`DIAR_WORKERS: 3`、`SLAB 120`、`0.45`、`MIN_CLUSTER 6`、无 healthcheck），与仓库里的 compose 冲突且直接可复制。改：删掉内嵌 YAML，改为「见 docker-compose.yml 与 .env.example」一句话。
7. `docs/REPORT.md:664`：`docker exec -it asr-pipeline sqlite3 /data/db/app.sqlite3` —— 镜像未装 sqlite3（`Dockerfile:14-15` 的包列表无它，`docs/HANDOVER.md:87` 也明说"容器内没有 sqlite3 CLI"）→ 该命令 100% 失败。改：改成宿主机 `sqlite3 /home/charon/homelab/data/asr-pipeline/db/app.sqlite3`。

## P1 · 真实故障 / 一致性

8. `.dockerignore:1-3`：`__pycache__/`、`*.pyc` 是**根锚定**模式（Docker 用 filepath.Match，不自动匹配任意深度）→ `app/__pycache__/*.pyc` 不被忽略，`Dockerfile:26` `COPY app /app/app` 会把 24 个 `.pyc`（cpython-312/313，容器是 3.10）一起打进镜像，并让每次改代码都失效 COPY 层缓存。改：写 `**/__pycache__/`、`**/*.pyc`，顺手补 `docs/`、`deploy/`、`*.md`、`.env*`。
9. `.dockerignore`（全文 7 行）：未忽略 `.env`/`.env.*` → 一旦有人 `cp .env.example .env` 填了代理口令，整个构建上下文（含远端 builder 缓存）都会带上它。改：加 `.env`、`.env.*`、`!\.env.example`。
10. `requirements.txt:11-27`：整表 pin 死但**无 hash/约束文件**，且 `ctranslate2` 由 `faster-whisper` 传递拉取未锁、`onnxruntime==1.20.1` 在全部代码里**没有直接 import**（只被 sherpa-onnx 用）→ 多一份 ~200MB wheel 且 CUDA provider 版本随 pip 解析漂移。改：用 `pip-compile` 生成带 hash 的锁文件，删掉显式 onnxruntime 行（或改为显式锁 `onnxruntime==1.20.1` 的用途注释）。
11. `requirements.txt:27`：`yt-dlp==2026.10.21` 把抓取器锁死在某个日期版本，YouTube/B 站改版后只能重建镜像才能修。改：单独一行不 pin（或 nightly 索引）并在 README 注明"升级只需重装该包"。
12. `Dockerfile:18-19`：`pip install -U pip setuptools wheel` 既未锁版本、又硬编码 `-i https://pypi.tuna.tsinghua.edu.cn/simple`，与第 21 行 `ARG PIP_INDEX` 重复且 `PIP_INDEX` 只作用于 requirements 层 → 两个 index 可能不一致、pip 版本随日期变。改：`pip install --upgrade 'pip==24.3.1' setuptools wheel -i ${PIP_INDEX}`，并把 `ARG PIP_INDEX` 移到第 11 行与 `APT_MIRROR` 同处。
13. `app/config.py:29`：`COOKIES_FILE` 默认 `"/secrets/cookies.txt"`，而 `docker-compose.yml:35` 与 `entrypoint.sh:11` 都落 `/data/cookies.txt`，`/secrets` 挂载已在 compose 里注释掉 → 不走 compose（`docker run`/裸机）时设置页导入 cookie 直接写不存在路径。改：默认改 `/data/cookies.txt`，`/secrets` 仅作为 entrypoint 的一次性导入源。
14. `app/config.py:33`：`CPU_WORKERS` 默认 `max(2, cpu-4)`，不随 `ASR_CPU_ENGINE=whisper` 归零；compose 显式给了 `ASR_CPU_WORKERS=0`，但 `docker run` / 测试直起会按 16 核起 12 个 ASR worker 把机器打满。改：默认值改为 `0`，由设置页"自动探测"决定。
15. `app/config.py:32`：`OLLAMA_URL` 默认 `"http://ollama:11434"` —— 全仓库没有名为 `ollama` 的服务/compose 服务（compose 用 `host.docker.internal`，旧版是内网 IP）→ 无 env 时润色垫底直连失败。改：默认 `http://host.docker.internal:11434` 并在注释说明可用 env 覆盖。
16. `docker-compose.yml:33`：`OLLAMA_MODEL` 已无代码消费（模型归 providers，见 `docs/REPORT.md:434`）→ 改它不生效，运维会误以为切换了润色模型。改：删除该 env 与 `.env.example:19` 对应行，或接回 `app/config.py` 的 provider 默认值。
17. `docker-compose.yml:70-75` 与 `Dockerfile:41-42` 各写一份 healthcheck（compose 覆盖 Dockerfile），两处 `start_period/interval` 需人工同步；且探针打的 `/api/health`（`app/api/routes.py:589`）恒返回 `{"ok": true}`，**不查 DB、不查 master 存活、不查模型目录** → 模型缺失或 master 已死后容器仍 healthy。改：只保留 Dockerfile 一份，并把探针换成 `/api/system` 后再校验 `master.alive`。
18. `docs/HANDOVER.md:116`：写 `docs/REPORT.md` "最新 v6"，实际已到 `?v=29`；`:99` 写 app.js≈3100 行、style.css≈620 行，实际 3576/670；`:67` 写镜像 `asr-pipeline:1.0`（`6.85GB`），compose 已是 `1.0.0`。改：这几处改成引用而非手写数字（或每次发版统一 grep 一遍）。
19. `README.md:219`：`docker compose up -d --build` 在该机**不可直接跑**——`docs/HANDOVER.md` 与 `docs/REPORT.md` 都写明必须 `docker build --network=host`，否则 apt/pip 在 build 阶段不通；README 还漏了 `cp .env.example .env`（compose 头部第 4 行有）。改：在 README 给一段"可整段复制"的命令块，含 `.env` 复制与 `--network=host` 说明。
20. `README.md:223,249,253` 与 `docs/HANDOVER.md:64-73,285-288`：保留 `192.168.1.4`、`ssh homelab`、`charon@`、`ssh pve-hq`（root 通道）、PVE `192.168.1.2`、`/home/charon` 绝对路径——开源/外发即等于交出内网拓扑与 root 跳板。改：公开发布的 README 用 `<host>`/`<user>` 占位，私有细节移入不同步的 ops 记录。

## P2 · 文档漂移 / 体积 / 易踩坑

21. `README.md:79`：`DIAR_SLAB_SEC（120s）`、`:81` `DIAR_MERGE_THRESHOLD(0.45)`、`:81` 附近 `DIAR_MAX_SPEAKERS(8)` 与 compose `:49`=240、`:50`=0.38 不符。改：README 里所有常量只写"见 `.env.example`"，不复制数值。
22. `README.md:228`：`"40 核机器 → 把 ASR_CPU_WORKERS 提到 32~34"` 与紧接着的公式 `workers×threads ≈ 核数-4` 自相矛盾（32×2=64 ≫ 36）。改：改成 `18`（40-4=36，36/2）并说明这是过载系数。
23. `README.md:189`："四视图"——前端实际只有任务/校对/设置 3 个导航视图（`app/static/index.html`）。改：改"三个视图"。
24. `README.md:199-207`：目录树里 `diarseg.py` 缩进错位跑到兄弟层级，且缺 `sentences.py`、`providers.py`、`rtsettings.py`、`cookies.py`、`urls.py`、`diar_tune.py`、`docs/HANDOVER.md`、`docs/REPORT.md`、`LICENSE`、`.env.example`。改：用 `tree -L 2 -I __pycache__` 重新生成并对齐。
25. `README.md:274`："前端要点（v5）"，而前端已 `?v=29`；`docs/API.md:1` 标题仍 "(v5)"；`docs/REPORT.md:543`=`?v=21`、`:567`=`?v=22`。改：版本号只在 `app/static/index.html` 与单一 `VERSION` 文件出现，文档只写"当前版本见 /api/system"。
26. `docs/API.md`（288 行）：未收录 `POST /api/speakers/merge`（只在末尾变更记录提到）、`POST /api/settings/test-proxy`、`GET/POST/DELETE /api/cookies`、`POST /api/cookies/verify`。改：按 `app/api/routes.py` 的 `@r.` 列表重生成端点表。
27. `README.md:214`："模型总量约 5GB"，但 `scripts/fetch_models.sh` 只下 large-v3（≈3GB）→ 数字与脚本行为都不符；HANDOVER 记镜像 6.85GB。改：分别给"脚本实际下载量"与"完整模型集（含 turbo/small）"两个数字。
28. `deploy/`（空目录，0 字节）：README/REPORT 多次引用"deploy 下的历史产物"，实际什么都没有，`docs/HANDOVER.md` 也写"可忽略"。改：删目录，或放 `deploy/systemd/`、`deploy/compose.override.example.yml` 两个真文件。
29. `docker-compose.yml:30`：`WEB_PORT: "8300"` 写死容器内端口，而 `:62` 的宿主侧用 `${WEB_PORT:-8300}` → 用户把 `WEB_PORT=9000` 后只改宿主映射（能跑），但 `.env.example:10` 未说明"仅宿主端口、容器内恒 8300"。改：在 `.env.example` 该行补注释，或容器侧也用变量并同步 `EXPOSE`。
30. `docker-compose.yml:64-65`：`${HOST_DATA:-./data}` 是相对路径——在不同 cwd 执行 `docker compose` 会在别处静默建一套空库/空模型，前端显示 0 任务且无报错。改：`.env.example` 里 `HOST_DATA/HOST_MODELS` 默认给绝对路径示例，并在 README 加一句"必须在仓库根目录执行"。
31. `.env.example:1-42`：只覆盖 compose 透传的 26 个变量，遗漏 `app/config.py` 里同样可调的 `DIAR_CLUSTER_FLOOR_RATIO(0.01)`、`DIAR_CLUSTER_FLOOR_MAX(150)`、`VAD_THRESHOLD(0.5)`、`VAD_MIN_SILENCE_SEC(0.35)`、`VAD_MIN_SPEECH_SEC(0.2)`、`MAX_ATTEMPTS(3)`、`JOB_TIMEOUT_SEC(1800)`、`SSE_INTERVAL(1.0)`、`COOKIES_FILE`；compose `:27` 的 `TZ` 也不在其中。改：补一节"高级/调试变量（默认值即可用）"。
32. `app/pipeline/worker.py:71`：`DIAR_THREADS` 绕过 `app/config.py` 直接 `os.getenv("DIAR_THREADS","4")`，与 compose/`.env.example`/`README` 的 2 不一致——只在 compose 里生效，裸跑时 4；`worker.py:47,49` 同样直接读 `ASR_CPU_ENGINE`。改：统一走 `config.py` 读一次，别在 worker 里二次解释 env。
33. `docker-compose.yml:51` 与 `app/config.py` 同名注释：`DIAR_MAX_SPEAKERS` 注释写"人数下限"，实现是**上限**（`app/pipeline/diar.py` 用它 clamp 聚类数）。改：注释改"人数上限（硬上限见 HARD）"。
34. `Dockerfile:38`：`VOLUME ["/data","/models"]` 与 compose 的 bind mount 并存——`docker run` 忘记挂载时会建匿名卷，用户重建容器后"数据全没了"。改：删 VOLUME（compose 已显式挂载），或在 README 明确"必须挂载"。
35. `docker-compose.yml`（无 `init:`、无 `security_opt`、无 `read_only`）：PID 1 是 bash，worker 被 KILL 后残留僵尸与子进程；`/models:ro` 已好，但 `/app` 未只读。改：加 `init: true`、`security_opt: [no-new-privileges:true]`。
36. `scripts/_fix_docker_proxy.sh`（全文 30 行）：一次性历史脚本，写 `/etc/systemd/system/docker.service.d/proxy.conf` 后 `systemctl restart docker`，内含内网代理地址；留在`scripts/` 会被误当运维工具执行（restart docker 会停掉全部容器）。改：删除或移到 `docs/` 作为附录并加 `# 危险：重启 docker` 头注释。
37. `scripts/fetch_models.sh:51`：`rm -f .wtest` 无任何意义（全文没创建过它）；`:5` `DEST` 默认 `/mnt/truenas/homelab/asr-pipeline/models` 是环境专用路径。改：删掉该行；`DEST` 无参数时报错退出而非默认内网路径。

## 安全与 .gitignore 现状（已修 / 仍缺）

- 仓库内**无** cookie 文件、无 API key、无密码；`.gitignore` 已覆盖 `data/ exports/ models/ *.sqlite3* cookies.txt .env .env.*` 并 `!.env.example`，`__pycache__` 也在内（git 侧语义正确，Docker 侧靠 `.dockerignore`，见第 8 条）。
- 仍缺：`.git` 尚未初始化（`git rev-parse` 报 "not a git repository"）→ 当前没有任何提交历史可回滚，`.gitignore` 只是一份"就绪待提交"的文件；`docs/img/`（1.8MB 13 张 png）会随仓库一起进去，是否入库需明确。
- 内网信息可见面：`README.md:223,249,253`、`docs/HANDOVER.md:64-73,285-288`、`docs/REPORT.md:168,191-195`、`app/config.py:28`（注释里的 IP）、`app/static/app.js:2790`（`http://192.168.1.4:11434/v1` 直接随静态包发给浏览器）、`scripts/fetch_models.sh:2,5`、`scripts/_fix_docker_proxy.sh:7`。compose 已无内网 IP（好）。

## 发布就绪度

- 版本号有 **5 套**且互不引用：compose 镜像 tag `1.0.0`、`app/main.py:27` `version="1.0"`、README/HANDOVER/API.md 的 `v5`/`v6`、前端 `?v=29`。缺 `VERSION` 文件与 `docker build --build-arg VERSION=$(cat VERSION)`。
- 缺 `CHANGELOG.md`（REPORT.md 里的变更记录是设计日志，不是发布记录）；缺 `tests/`；缺 CI（可选，但至少需要一个"requirements 可装 + `python -c 'import app.main'`"的 job）。
- `LICENSE`（MIT，`Copyright (c) 2026 LtcYGL`）已加，但 `README.md` 无 License 段、`Dockerfile`/`docs` 未提及；第三方模型（SenseVoice/pyannote/3dspeaker 的权重许可）与 yt-dlp 的 GPL 义务未在 README 声明。
- `deploy/` 空、`.env.example` 与 `docker-compose.yml` 已就位、`restart: unless-stopped` 与 `healthcheck` 已就位——这几项不再是缺口。

## 发布会阻塞项（必须全清才可对外）

1. `docker-compose.yml:62` 0.0.0.0 暴露无鉴权 API（第 1 条）。
2. `scripts/fetch_models.sh:13,47-49` 不下 turbo/small，默认配置起不来（第 2 条）。
3. `entrypoint.sh:35` 杀不掉 spawn worker + compose 无 `init:`（第 3、35 条）。
4. root 运行 + `/data` 归属 root 导致宿主机不可读写（第 4 条）。
5. README 池表/阈值与 compose 矛盾（第 5、21 条）、REPORT 内嵌旧 compose（第 6 条）、`docker exec sqlite3` 必失败（第 7 条）。
6. `.dockerignore` 漏 `**/__pycache__` 与 `.env`（第 8、9 条）。
7. 版本号无单一来源 + 无 CHANGELOG/VERSION + 无 git 仓库（"发布就绪度"节）。
8. 待发布文档仍含内网 IP / SSH / root 跳板（第 20 条）。
