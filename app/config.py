"""集中配置：全部来自环境变量，容器内外同一套。"""
import os
from pathlib import Path


def _int(key: str, default: int) -> int:
    try:
        return int(os.getenv(key, str(default)))
    except ValueError:
        return default


def _bool(key: str, default: bool) -> bool:
    v = os.getenv(key)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
MODELS_DIR = Path(os.getenv("MODELS_DIR", "/models"))
DB_PATH = DATA_DIR / "db" / "app.sqlite3"
MEDIA_DIR = DATA_DIR / "media"
EXPORT_DIR = DATA_DIR / "exports"
STATE_DIR = DATA_DIR / "state"

# 网络
PROXY = os.getenv("PROXY", "")                      # 例 http://host:7890
COOKIES_FILE = os.getenv("COOKIES_FILE", str(DATA_DIR / "cookies.txt"))
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://ollama:11434")
# 可选鉴权：设了就要求请求带 X-API-Token；局域网自用可不设
API_TOKEN = os.getenv("ASR_API_TOKEN", "").strip()

# 并发拓扑（按真实 vCPU 调，不写死）
# CPU 池引擎：whisper（默认，中英与小语种同一条链）| sensevoice（中文加速实验开关）
# 注意它必须比 CPU_WORKERS 先算：whisper 模式下 CPU 池和 cpu_whisper 池功能重叠，
# 裸跑（不设 env）时默认不起 CPU 池，否则一台 16 核机器会凭空多出 12 个进程。
CPU_ENGINE = (os.getenv("ASR_CPU_ENGINE", "whisper") or "whisper").strip().lower()
if CPU_ENGINE not in ("whisper", "sensevoice"):
    CPU_ENGINE = "whisper"
_cpu_default = 0 if CPU_ENGINE == "whisper" else max(2, (os.cpu_count() or 8) - 4)
CPU_WORKERS = _int("ASR_CPU_WORKERS", _cpu_default)
CPU_WHISPER_WORKERS = _int("ASR_CPU_WHISPER_WORKERS", 1)   # int8 Whisper 落 CPU 的降级池
GPU_WORKERS = _int("ASR_GPU_WORKERS", 1)
MEDIA_WORKERS = _int("MEDIA_WORKERS", 2)
DIAR_WORKERS = _int("DIAR_WORKERS", 2)
DIAR_THREADS = _int("DIAR_THREADS", 4)            # 每个分离 worker 的 onnxruntime 线程数
CPU_THREADS = _int("ASR_CPU_THREADS", 2)          # 每个 CPU worker 的 onnxruntime 线程数
GPU_VRAM_RESERVE_MB = _int("GPU_VRAM_RESERVE_MB", 1200)
GPU_QUEUE_WATERMARK = _int("GPU_QUEUE_WATERMARK", 3)  # 积压超过它就开始向 CPU 降级

# 切片
# 说话人分离：分片并行（整段单进程约 1x 实时，长视频太慢）
DIAR_SLAB_SEC = float(os.getenv("DIAR_SLAB_SEC", "240"))  # 单 slab 时长：越长聚类碎片越少；断点续跑按每任务首次的 slab 尺寸
# 实测（4h 视频 37 片 / 4440s）：同人跨片质心相似度 p75=0.43、p90=0.73，不同人 p50≈0.22；
# 0.45 正好落在同人分布里，会把一个人裂成两个身份（12 分钟短片曾顶到 8 人上限）。
DIAR_MERGE_THRESHOLD = float(os.getenv("DIAR_MERGE_THRESHOLD", "0.38"))  # 全局层次聚类的余弦阈值
DIAR_MAX_SPEAKERS = _int("DIAR_MAX_SPEAKERS", 8)  # 说话人数下限（时长越长上限越高，见 diarseg.speaker_cap）
DIAR_MAX_SPEAKERS_HARD = _int("DIAR_MAX_SPEAKERS_HARD", 16)  # 硬上限，防止极长视频聚出几十个身份
DIAR_MIN_CLUSTER_SEC = float(os.getenv("DIAR_MIN_CLUSTER_SEC", "12"))  # 总时长低于它的簇视为噪声，并入最相似簇
# 绝对下限对长视频不够：4h56m 任务（语音约 16600s）用 12s 名额，聚出 16 个身份，
# 其中 11 个只有 12~124s、散落在片尾配乐/掌声处（实测）。这里再按语音总时长给一个相对下限。
DIAR_CLUSTER_FLOOR_RATIO = float(os.getenv("DIAR_CLUSTER_FLOOR_RATIO", "0.01"))
DIAR_CLUSTER_FLOOR_MAX = float(os.getenv("DIAR_CLUSTER_FLOOR_MAX", "150"))

# 卡死兜底：chunk 处于 processing 超过这个秒数（容器重启把在飞任务打死、worker 消失）就重置回 pending
CHUNK_STUCK_SEC = float(os.getenv("CHUNK_STUCK_SEC", "900"))

CHUNK_MIN = float(os.getenv("CHUNK_MIN_SEC", "15"))
CHUNK_TARGET = float(os.getenv("CHUNK_TARGET_SEC", "40"))
CHUNK_MAX = float(os.getenv("CHUNK_MAX_SEC", "60"))
VAD_MIN_SILENCE = float(os.getenv("VAD_MIN_SILENCE_SEC", "0.35"))
VAD_MIN_SPEECH = float(os.getenv("VAD_MIN_SPEECH_SEC", "0.20"))
VAD_THRESHOLD = float(os.getenv("VAD_THRESHOLD", "0.5"))

# 重试与超时
MAX_ATTEMPTS = _int("MAX_ATTEMPTS", 3)
JOB_TIMEOUT_SEC = _int("JOB_TIMEOUT_SEC", 1800)

# Web
WEB_PORT = _int("WEB_PORT", 8300)
SSE_INTERVAL = float(os.getenv("SSE_INTERVAL", "1.0"))

SENSEVOICE_DIR = MODELS_DIR / "sensevoice"
VAD_MODEL = MODELS_DIR / "silero_vad.onnx"
DIAR_SEG_MODEL = MODELS_DIR / "pyannote-segmentation-3.0" / "model.onnx"
DIAR_EMB_MODEL = MODELS_DIR / "3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx"
WHISPER_DIR = MODELS_DIR / "faster-whisper-large-v3"
# large-v3-turbo：809M 参数、~1.6GB 显存、质量接近 v3 而速度快 4~6 倍，GPU 默认优先用它
WHISPER_TURBO_DIR = MODELS_DIR / "faster-whisper-large-v3-turbo"
ASR_GPU_MODEL = os.getenv("ASR_GPU_MODEL", "auto")


def gpu_model_dir(name: str | None = None) -> Path:
    """auto: 有 turbo 就用 turbo，否则 large-v3。"""
    name = name or ASR_GPU_MODEL
    if name in ("turbo", "auto", ""):
        if (WHISPER_TURBO_DIR / "model.bin").exists():
            return WHISPER_TURBO_DIR
        return WHISPER_DIR
    if name in ("large", "large-v3"):
        return WHISPER_DIR
    return MODELS_DIR / name
# CPU 兜底池：默认与 GPU 同族同 tokenizer（turbo），保证基线一致；
# 内存/速度吃紧时可换 faster-whisper-small（精度略低）或 large-v3（内存吃不住）。
_cpu_model_name = os.getenv("ASR_CPU_WHISPER_MODEL", "").strip()
if not _cpu_model_name:
    _cpu_model_name = ("faster-whisper-large-v3-turbo"
                       if (WHISPER_TURBO_DIR / "model.bin").exists()
                       else "faster-whisper-small")
CPU_WHISPER_DIR = MODELS_DIR / _cpu_model_name

for d in (DATA_DIR, DB_PATH.parent, MEDIA_DIR, EXPORT_DIR, STATE_DIR):
    d.mkdir(parents=True, exist_ok=True)


def task_dir(task_id: str) -> Path:
    p = MEDIA_DIR / task_id
    p.mkdir(parents=True, exist_ok=True)
    return p


def chunk_path(task_id: str, idx: int) -> Path:
    return task_dir(task_id) / "chunks" / f"{idx:05d}.wav"
