"""让单独运行任意 `python -m unittest tests.xxx` 都能直接导入 `cardmine`。"""

import sys
from pathlib import Path

_APP_DIR = str(Path(__file__).resolve().parents[1] / "app")
if _APP_DIR not in sys.path:
    sys.path.insert(0, _APP_DIR)
