"""跨 slab 说话人全局聚类：把每个 slab 的局部说话人聚合成全局身份。

被 master.finish_diar 与离线调参共用（同一份 reports 可以换阈值反复重聚类，不必重跑分离）。
"""
from __future__ import annotations

import numpy as np


def speaker_cap(total_sec: float, base: int, hard: int) -> int:
    """说话人数上限随时长放宽：每 15 分钟多给 1 个身份，最少 base、最多 hard。

    固定 8 对专题片够用，但长播客/访谈会出现十几个真实身份，硬顶 8 会把不同人并成一个人。
    """
    cap = base + int(max(0.0, float(total_sec)) // 900)
    return max(int(base), min(int(hard), cap))


def cluster(reports: list[dict], *, threshold: float, max_speakers: int,
            min_cluster_sec: float) -> tuple[list[dict], int]:
    """reports: [{"segments":[{start,end,speaker}], "emb":{local_id: vector}}]

    返回 (带绝对时间戳与全局 speaker id 的 segments, 说话人数)。
    """
    def unit(v):
        n = sum(x * x for x in v) ** 0.5 or 1.0
        return [x / n for x in v]

    sums: list[list[float]] = []
    weights: list[float] = []
    members: list[list[tuple[int, int]]] = []
    dim = 0
    for ri, rep in enumerate(reports):
        dur: dict[int, float] = {}
        for s in rep.get("segments") or []:
            k = int(s["speaker"])
            dur[k] = dur.get(k, 0.0) + max(0.0, float(s["end"]) - float(s["start"]))
        for key, vec in (rep.get("emb") or {}).items():
            k = int(key)
            w = max(0.2, dur.get(k, 0.0))  # 以该身份在本片的语音时长给质心加权
            v = unit(vec)
            if not dim:
                dim = len(v)
            if len(v) != dim:
                continue
            sums.append([x * w for x in v])
            weights.append(w)
            members.append([(ri, k)])
    if not sums:
        return [], 0

    S = np.asarray(sums, dtype=np.float64)
    W = np.asarray(weights, dtype=np.float64)

    def sims():
        C = S / W[:, None]
        M = C @ C.T
        np.fill_diagonal(M, -2.0)
        return M

    def merge_into(keep: int, drop: int) -> None:
        nonlocal S, W
        S[keep] += S[drop]
        W[keep] += W[drop]
        members[keep].extend(members[drop])
        mask = np.ones(len(W), dtype=bool)
        mask[drop] = False
        S = S[mask]
        W = W[mask]
        members[:] = [m for i, m in enumerate(members) if mask[i]]

    # 1) 过短的簇（一句话 / 掌声 / 噪声）并入最相似簇
    for _ in range(500):
        if len(W) <= 1:
            break
        i = int(np.argmin(W))
        if W[i] >= min_cluster_sec:
            break
        row = sims()[i]
        j = int(np.argmax(row))
        if row[j] <= -2.0:
            break
        keep = j - 1 if j > i else j
        merge_into(keep, i)

    # 2) 最相似的一对：余弦 >= 阈值就合并；簇数超过上限时无条件继续合并
    while len(W) > 1:
        M = sims()
        i, j = divmod(int(np.argmax(M)), M.shape[0])
        if M[i, j] < threshold and len(W) <= max_speakers:
            break
        merge_into(min(i, j), max(i, j))

    order = sorted(range(len(W)), key=lambda k: W[k], reverse=True)
    gid = {k: new for new, k in enumerate(order)}
    mapping: dict[tuple[int, int], int] = {}
    for k, mem in enumerate(members):
        for m in mem:
            mapping[m] = gid[k]

    segs: list[dict] = []
    for ri, rep in enumerate(reports):
        for s in rep.get("segments") or []:
            segs.append({"start": s["start"], "end": s["end"],
                         "speaker": mapping.get((ri, int(s["speaker"])), 0)})
    segs.sort(key=lambda x: x["start"])
    return segs, len(W)

def postpass(segs: list[dict], *, max_gap: float = 0.35, blip: float = 0.45,
             min_seg: float = 0.2) -> list[dict]:
    """diar 原始分段 -> 可用的 turn 序列（纯后处理，不重跑模型）。

    1) 同一说话人相邻且间隔 < max_gap 的 turn 合并 —— 句子层按 turn 投票，碎 turn 会投不出结果；
    2) 夹在同一个人的两句之间、短于 blip 的他人 turn 视为抖动，改判为两侧说话人；
    3) 去掉短于 min_seg 的孤立段。
    """
    ss = [{"start": float(s["start"]), "end": float(s["end"]), "speaker": int(s["speaker"])}
          for s in segs if float(s["end"]) > float(s["start"])]
    ss.sort(key=lambda x: x["start"])
    if not ss:
        return []

    def merge_same(rows: list[dict]) -> list[dict]:
        out: list[dict] = []
        for s in rows:
            if out and out[-1]["speaker"] == s["speaker"] and s["start"] - out[-1]["end"] <= max_gap:
                out[-1]["end"] = max(out[-1]["end"], s["end"])
                continue
            out.append(dict(s))
        return out

    rows = merge_same(ss)
    for _ in range(200):
        hit = False
        for i in range(1, len(rows) - 1):
            a, b, c = rows[i - 1], rows[i], rows[i + 1]
            if (b["end"] - b["start"] < blip and a["speaker"] == c["speaker"]
                    and b["speaker"] != a["speaker"]
                    and b["start"] - a["end"] <= max_gap
                    and c["start"] - b["end"] <= max_gap):
                b["speaker"] = a["speaker"]
                hit = True
                break
        if not hit:
            break
        rows = merge_same(rows)
    return [s for s in merge_same(rows) if s["end"] - s["start"] >= min_seg]


def conflicts(turns: list[dict], *, gap: float = 0.25) -> list[dict]:
    """疑似抢话的切换点：相邻 turn 间隔 < gap 且说话人不同。"""
    out: list[dict] = []
    for a, b in zip(turns, turns[1:]):
        if a["speaker"] == b["speaker"]:
            continue
        d = b["start"] - a["end"]
        if 0 <= d < gap:
            out.append({"t": round(b["start"], 3), "a": a["speaker"], "b": b["speaker"]})
    return out

