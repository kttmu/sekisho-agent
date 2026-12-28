"""プロジェクトの決まり（.sekisho/rules.md）。ユーザーが「今後も適用する」とした指摘だけを保存する（WR-08）。"""
from __future__ import annotations

import time
from pathlib import Path

RULES_FILE = Path(".sekisho") / "rules.md"
HEADER = "# プロジェクトの決まり\n\n次の作業でもAIに伝える内容です。直接編集できます（新しいものを下に書く）。\n\n"


class ProjectRules:
    def __init__(self, root):
        self.path = Path(root) / RULES_FILE
        self.omitted = 0  # 直前の load で省略した行数

    def _lines(self) -> list:
        try:
            text = self.path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            return []
        body = text.replace(HEADER, "", 1)
        return [x.rstrip() for x in body.split("\n") if x.strip()]

    def load(self, max_chars: int = 2000) -> str:
        """上限を超える場合は、下にある新しいものを優先する"""
        kept, used = [], 0
        lines = self._lines()
        for line in reversed(lines):
            if used + len(line) + 1 > max_chars:
                break
            kept.append(line)
            used += len(line) + 1
        self.omitted = len(lines) - len(kept)
        return "\n".join(reversed(kept))

    def add(self, rule: str) -> bool:
        rule = " ".join(rule.split())
        if not rule or any(x.endswith(" " + rule) for x in self._lines()):
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        old = self.path.read_text(encoding="utf-8-sig") if self.path.exists() else HEADER
        if not old.endswith("\n"):
            old += "\n"
        self.path.write_text(f"{old}- ({time.strftime('%Y-%m-%d')}) {rule}\n", encoding="utf-8")
        return True
