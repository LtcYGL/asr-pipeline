"""音频 Chunk 的共享内存传递：调度器写一次，worker 直接 attach，不落盘重读。

注意：np.ndarray(buffer=shm.buf) 会导出一个指针，在 ndarray 还被引用时
调用 shm.close() 会抛 BufferError: cannot close exported pointers exist，
并且段永远不会被释放（内存泄漏）。所以这里所有视图都显式 del + close。
"""
import uuid

import numpy as np
from multiprocessing import shared_memory


def put(samples: np.ndarray) -> dict:
    """把 float32 单声道样本放进共享内存，返回句柄。写入端写完立刻 close（段仍存在）。"""
    arr = np.ascontiguousarray(samples, dtype=np.float32)
    shm = shared_memory.SharedMemory(create=True, size=max(4, arr.nbytes),
                                     name=f"asr_{uuid.uuid4().hex[:12]}")
    try:
        view = np.ndarray(arr.shape, dtype=np.float32, buffer=shm.buf)
        view[:] = arr
        del view                      # 先释放导出的指针
    finally:
        shm.close()                   # 段在 unlink 前一直存在
    return {"name": shm.name, "n": int(arr.size)}


def get(handle: dict) -> np.ndarray:
    shm = shared_memory.SharedMemory(name=handle["name"], create=False)
    try:
        view = np.frombuffer(shm.buf, dtype=np.float32)[: int(handle["n"])]
        out = view.copy()
        del view
    finally:
        shm.close()
    return out


def drop(handle: dict) -> None:
    if not handle:
        return
    shm = None
    try:
        shm = shared_memory.SharedMemory(name=handle["name"], create=False)
        shm.unlink()
    except (FileNotFoundError, OSError):
        pass
    finally:
        if shm is not None:
            try:
                shm.close()
            except BufferError:
                pass


def read_wav_float(path: str, sr: int = 16000) -> np.ndarray:
    import soundfile as sf
    data, file_sr = sf.read(path, dtype="float32", always_2d=False)
    if data.ndim > 1:
        data = data.mean(axis=1)
    if file_sr != sr:
        raise ValueError(f"采样率不是 {sr}: {path} -> {file_sr}")
    return np.ascontiguousarray(data, dtype=np.float32)
