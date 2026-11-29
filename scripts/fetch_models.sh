#!/usr/bin/env bash
# 下载 ASR 流水线所需的全部模型到宿主机目录（默认 ./models，对应 compose 的 HOST_MODELS）。
# GitHub releases 的整包 tar 会 SSL EOF 卡死；改成 hf-mirror 逐文件直取 + curl -C - 断点续传。
# 可重复执行：已存在且非空的文件直接跳过。
set -uo pipefail

DEST="${1:-./models}"
mkdir -p "$DEST"
cd "$DEST" || exit 1

HF="${HF_ENDPOINT:-https://hf-mirror.com}"
GH="${GH_ENDPOINT:-https://github.com}"
SV_REPO="$HF/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main"
SEG_REPO="$HF/csukuangfj/sherpa-onnx-pyannote-segmentation-3-0/resolve/main"

# faster-whisper（CTranslate2 格式），三个仓库的文件列表不同：
#   large-v3 / turbo 有 vocabulary.json + preprocessor_config.json；small 只有 vocabulary.txt。
#   turbo 的上游仓库在 mobiuslabsgmbh（Systran 没有 faster-whisper-large-v3-turbo）。
WHISPER_LARGE_REPO="$HF/Systran/faster-whisper-large-v3/resolve/main"
WHISPER_TURBO_REPO="$HF/mobiuslabsgmbh/faster-whisper-large-v3-turbo/resolve/main"
WHISPER_SMALL_REPO="$HF/Systran/faster-whisper-small/resolve/main"

fetch() {  # url dest
  local url="$1" out="$2" i=1 rc=0
  if [ -s "$out" ]; then echo "[skip] $out ($(du -h "$out" | cut -f1))"; return 0; fi
  while [ $i -le 15 ]; do
    echo "[get ] $out  try=$i"
    curl -fL -C - --retry 3 --retry-delay 2 --connect-timeout 25 \
         --speed-limit 4096 --speed-time 60 --max-time 7200 \
         -o "$out.part" "$url"
    rc=$?
    if [ $rc -eq 0 ]; then mv "$out.part" "$out"; echo "[ ok] $out ($(du -h "$out" | cut -f1))"; return 0; fi
    if [ $rc -eq 33 ] || [ $rc -eq 22 ]; then echo "[err] $url rc=$rc"; return 1; fi
    echo "[ret ] rc=$rc resume in 3s"; sleep 3; i=$((i+1))
  done
  echo "[FAIL] $out"; return 1
}

fetch_whisper() {  # 目录 仓库 文件列表...
  local dir="$1" repo="$2" f; shift 2
  mkdir -p "$dir"
  for f in "$@"; do
    fetch "$repo/$f" "$dir/$f" || echo "[skip-after-error] $dir/$f"
  done
}

mkdir -p sensevoice pyannote-segmentation-3.0

fetch "$GH/snakers4/silero-vad/raw/master/src/silero_vad/data/silero_vad.onnx" silero_vad.onnx

# SenseVoiceSmall int8（中英日韩粤）+ tokens
fetch "$SV_REPO/model.int8.onnx" sensevoice/model.int8.onnx
fetch "$SV_REPO/tokens.txt"     sensevoice/tokens.txt

# pyannote segmentation-3.0
fetch "$SEG_REPO/model.onnx" pyannote-segmentation-3.0/model.onnx

# 3D-Speaker eres2net 说话人向量（GitHub 39MB，可直取）
fetch "$GH/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx" \
      3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx

# faster-whisper large-v3（accurate 档）
fetch_whisper faster-whisper-large-v3 "$WHISPER_LARGE_REPO" \
  model.bin config.json tokenizer.json vocabulary.json preprocessor_config.json

# faster-whisper large-v3-turbo（GPU 默认 / CPU int8 默认）
fetch_whisper faster-whisper-large-v3-turbo "$WHISPER_TURBO_REPO" \
  model.bin config.json tokenizer.json vocabulary.json preprocessor_config.json

# faster-whisper small（turbo 缺失时的 CPU 兜底）
fetch_whisper faster-whisper-small "$WHISPER_SMALL_REPO" \
  model.bin config.json tokenizer.json vocabulary.txt

echo "== 目录"
du -sh "$DEST"/* 2>/dev/null || true
echo "模型就绪: $DEST"
