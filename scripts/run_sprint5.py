"""Sprint 5 入口。离线评测四个版本，不调用模型。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from eval.runner import main

if __name__ == "__main__":
    main()
