# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 的组织方式，
版本号遵循语义化版本（SemVer）。

## [1.0.0] - 2026-11-29

首个对外发布版本。汇总 1.0.0 的能力边界：

- **句子层**：chunk 仅作为并行/重试单元；面向用户的文本、时间、说话人、字幕统一以句子为单位，
  句子表可懒生成，句级编辑/重跑直接重写导出，不重跑 ASR。
- **说话人两级**：分片并行做说话人分离，跨片全局层次聚类得到整篇身份；句子层按时间重叠归属说话人，
  不确定句带候选与 `?`，校对台可手改，并支持把同一人的多个身份合并。
- **引擎档位**：投递时可选 `fast` / `auto` / `accurate`；GPU 默认 turbo，`accurate` 才懒加载 large-v3，
  CPU 走 turbo int8，`fast` 只走 CPU，OOM 后自动降级并记住该 Chunk。
- **ASR 供应商**：设置页按「供应商 × 模型」管理远端 ASR/LLM 通道，支持模型列表拉取与连通性测试。
- **校对台窗口化与身份合并**：chunk/句子按窗口渲染，长文稿不卡；支持说话人身份合并、逐句改派并重写导出。
- **字幕规则**：SRT 一句一条 cue，单行 ≤42 字符、CPS ≤20、跨说话人才加前缀；MD 按说话人分段；JSON 含完整 `sentences[]`。
- **远端 ASR 兜底**：GPU 不可用或长时间排队时可切远端 ASR，失败自动回退本地引擎。
- **部署参数化**：镜像/容器名、数据与模型目录、监听地址与端口、代理、Ollama 地址全部走 `.env` / compose 变量；
  `scripts/fetch_models.sh` 可重复执行并补齐 turbo/small 模型；健康检查、日志轮转与 GPU 预留成为默认配置。

[1.0.0]: https://example.invalid/asr-pipeline/releases/tag/v1.0.0
