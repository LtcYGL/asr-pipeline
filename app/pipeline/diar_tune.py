"""离线调参：对缓存的 slab embedding 用不同阈值重聚类，打印说话人数与时长分布。

用法（容器内）：python -m app.pipeline.diar_tune <task_id> [阈值...] [--max N]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from ..config import DIAR_MAX_SPEAKERS, DIAR_MAX_SPEAKERS_HARD, DIAR_MIN_CLUSTER_SEC, STATE_DIR
from . import diarseg


def main(argv: list[str]) -> int:
    args = [a for a in argv if not a.startswith("--")]
    max_spk = DIAR_MAX_SPEAKERS
    for i, a in enumerate(argv):
        if a == "--max" and i + 1 < len(argv):
            max_spk = int(argv[i + 1])
    if not args:
        print(__doc__)
        return 1
    tid = args[0]
    thresholds = [float(x) for x in args[1:]] or [0.45, 0.5, 0.55, 0.6, 0.65, 0.7]
    path = Path(STATE_DIR) / "diar" / f"{tid}.json"
    reports = json.loads(path.read_text())
    total_sec = max((float(r.get("end") or 0) for r in reports), default=0.0)
    if max_spk == DIAR_MAX_SPEAKERS:
        max_spk = diarseg.speaker_cap(total_sec, DIAR_MAX_SPEAKERS, DIAR_MAX_SPEAKERS_HARD)
    print(f"{tid}: {len(reports)} slabs, {total_sec:.0f}s, max_speakers={max_spk}, "
          f"min_cluster_sec={DIAR_MIN_CLUSTER_SEC}")
    for t in thresholds:
        segs, n = diarseg.cluster(reports, threshold=t, max_speakers=max_spk,
                                  min_cluster_sec=DIAR_MIN_CLUSTER_SEC)
        dur: dict[int, float] = {}
        for s in segs:
            dur[s["speaker"]] = dur.get(s["speaker"], 0.0) + s["end"] - s["start"]
        top = sorted(dur.items(), key=lambda kv: -kv[1])[:8]
        print(f"  t={t:.2f}  speakers={n}  "
              + " ".join(f"{k}:{v:.0f}s" for k, v in top))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
