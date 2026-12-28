"""モードごとの文字数の上限（WR-02-05）。値は初期値で、ここだけを変えれば調整できる。"""
from __future__ import annotations

from dataclasses import dataclass, replace


@dataclass(frozen=True)
class ClientProfile:
    result_chars: int = 2500     # 操作結果1件
    send_chars: int = 7200       # 1回の送信
    context_chars: int = 4000    # 索引から添える量
    plan_chars: int = 3500       # 計画に渡す要求
    overview_chars: int = 1800   # 計画に渡す既存ファイルとシンボルの一覧
    task_chars: int = 3800       # 開発タスクの指示
    prefetch_chars: int = 3000   # 開発タスクに添える既存ファイル

    def with_result_chars(self, n: int) -> "ClientProfile":
        """ユーザーが maxChars を指定した場合。1回の送信の上限は変えない（5.3節）"""
        return replace(self, result_chars=n)


PROFILES = {
    "copilot": ClientProfile(),  # 入力上限が公表されていないため、従来の量から増やさない
    "claude": ClientProfile(result_chars=20000, send_chars=60000, context_chars=12000, plan_chars=30000,
                            overview_chars=15000, task_chars=20000, prefetch_chars=16000),
}


def profile_of(client) -> ClientProfile:
    return getattr(client, "profile", None) or PROFILES["copilot"]
