"""
send_log.py
AIに送った内容の記録（WR-18）。.sekisho/sends.jsonl に、1回の送信につき1行を追記する。

  - 本文、検出した値、検出した値のハッシュは残さない。残すのは、送信文全体のハッシュ、ファイルと行、検出の種類・件数・選択
  - 各行に直前の行のハッシュを含めるため、途中の書き換えと削除が分かる
    （末尾の削除と、全体を作り直す改ざんは検出できない）

  py send_log.py verify --root <作業フォルダ>
  py send_log.py export --root <作業フォルダ> --out sends.csv [--since 2026-12-01] [--until 2026-12-31] [--file 名前の一部]
"""
from __future__ import annotations

import argparse
import csv
import getpass
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

START = "0" * 64
CHOICES = {"mask": "伏せた", "keep": "そのまま送った"}


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class SendLog:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / ".sekisho" / "sends.jsonl"
        self._tail = (0, START)  # (ファイルの大きさ, 最後の行のハッシュ)

    def append(self, to: str, text: str, files: Iterable[dict], findings: Iterable[dict]) -> None:
        """書き込めなければ例外を送出する。呼び出し側は送信しない（WR-18-04）"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "ab+") as f:
            size = f.seek(0, 2)
            if size != self._tail[0]:
                f.seek(0)
                data = f.read()
                self._tail = (size, _digest(data.rstrip(b"\n").rsplit(b"\n", 1)[-1]) if data.strip() else START)
                if data and not data.endswith(b"\n"):  # 前回の書き込みが途中で切れている。検証で分かるように、行は残す
                    size += f.write(b"\n")
            line = json.dumps({
                "at": datetime.now().astimezone().isoformat(timespec="seconds"), "user": getpass.getuser(),
                "root": str(self.root), "to": to, "chars": len(text), "sha256": _digest(text.encode("utf-8", "surrogatepass")),
                "files": list(files), "findings": list(findings), "prev": self._tail[1]}, ensure_ascii=False).encode("utf-8")
            f.write(line + b"\n")
            f.flush()
        self._tail = (size + len(line) + 1, _digest(line))

    def _lines(self) -> list:
        return self.path.read_bytes().split(b"\n")[:-1] if self.path.exists() else []

    def verify(self) -> tuple:
        """(件数, 問題の一覧)。問題がなければ一覧は空"""
        lines, problems, prev = self._lines(), [], START
        if self.path.exists() and not self.path.read_bytes().endswith(b"\n") and self.path.stat().st_size:
            problems.append("最後の行が途中で切れています")
        for i, line in enumerate(lines, 1):
            try:
                if json.loads(line)["prev"] != prev:
                    problems.append(f"{i}行目: 直前の記録とつながりません（直前の行が書き換え、削除、または追加されています）")
            except (ValueError, KeyError, TypeError):
                problems.append(f"{i}行目: 記録として読めません")
            prev = _digest(line)
        return len(lines), problems

    def export(self, out, since: str = "", until: str = "", file: str = "") -> int:
        """CSV に出力し、件数を返す。since / until は日付（YYYY-MM-DD、両端を含む）"""
        rows = []
        for line in self._lines():
            try:
                r = json.loads(line)
                day = r["at"][:10]
                files = "; ".join(f"{x['path']}:{x['lines']}" for x in r["files"])
                if (since and day < since) or (until and day > until) or file.lower() not in files.lower():
                    continue
                found = "; ".join(f"{x['kind']} {x['count']}件（{CHOICES.get(x['choice'], x['choice'])}）" for x in r["findings"])
                rows.append([r["at"], r["user"], r["root"], r["to"], r["chars"], files, found, r["sha256"]])
            except (ValueError, KeyError, TypeError):
                rows.append(["読めない記録（「検証」で確認してください）"] + [""] * 7)
        with open(out, "w", encoding="utf-8-sig", newline="") as f:  # Excel で文字化けしないよう BOM を付ける
            w = csv.writer(f)
            w.writerow(["日時", "利用者", "作業フォルダ", "送信先", "文字数", "ファイルと行", "検出項目", "送信文のSHA-256"])
            # 表計算ソフトが式として扱わないようにする
            w.writerows([["'" + v if isinstance(v, str) and v[:1] in "=+-@\t" and v else v for v in r] for r in rows])
        return len(rows)


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=("verify", "export"))
    ap.add_argument("--root", default=".")
    ap.add_argument("--out", default="sends.csv")
    ap.add_argument("--since", default="")
    ap.add_argument("--until", default="")
    ap.add_argument("--file", default="")
    a = ap.parse_args(argv)
    log = SendLog(Path(a.root).resolve())
    if a.action == "export":
        print(f"{log.export(a.out, a.since, a.until, a.file)}件を出力しました: {a.out}")
        return 0
    n, problems = log.verify()
    print("\n".join(problems) or (f"記録{n}件のつながりを確認しました。途中の書き換えと削除はありません" if n else "送信の記録はまだありません"))
    return 1 if problems else 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
