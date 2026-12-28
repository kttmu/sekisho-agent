"""pytest共通設定。外部サービスへの接続は行わない。"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHON_DIR = ROOT / "python"

if str(PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PYTHON_DIR))

# 利用者の copilot_debug.log に書き込まない（WR-01-07）。copilot_client を読み込む前に設定する
os.environ["COPILOT_CLIENT_LOG"] = str(Path(tempfile.gettempdir()) / "sekisho_test.log")
os.environ.pop("COPILOT_CLIENT_MODE", None)
