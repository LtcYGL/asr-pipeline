import sys
from pathlib import Path

# 让 "import app.xxx" 在仓库根目录直接可用（CI 与本地 pytest 都不用先装包）
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
