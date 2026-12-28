"""
project_planner.py
Markdownの要求仕様書から、実行可能な開発計画（タスク・依存関係・成果物・完了条件・検証コマンド）を作る。

  1. 要求IDと本文をPython側で抽出する
  2. 要求の本文（上限を超える場合は要約）と既存コードの一覧を渡し、AIにJSON形式の計画を作らせる
  3. 計画をPython側で検証する（ID重複・依存先・循環・要求の網羅・完了条件・検証方法・パスの安全性）
  4. 不備があれば、不備の一覧を返して作り直させる（最大 max_retries 回）

計画の「承認」は ProjectOrchestrator がユーザーに求める。
"""
from __future__ import annotations

import json
import os
import re
from collections import OrderedDict
from pathlib import Path
from typing import Callable, Optional

from agent_core import PROTECTED_DIRS, SKIP_DIRS, read_text_file
from client_profile import profile_of
from command_policy import BLOCKED_COMMANDS
from reply_parser import clean_text, extract_text_blocks

# 要求IDの既定パターン（例: REQ-001, Req-ANS-SYS-EVENT-4, FR-12, NFR_3, SWR-1.2 は SWR-1 として扱わない）
DEFAULT_REQ_PATTERN = r"\b(?:REQ|Req|req|FR|NFR|SR|SYS|UR|SWR|SRS|RQ)(?:[-_][A-Za-z0-9]+)*[-_]?\d+\b"
CODE_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".cs", ".go", ".rs", ".cpp", ".c", ".h"}
MAX_TASKS = 20
MAX_FILES = 200

PLAN_PROMPT = """あなたはソフトウェア開発の計画担当です。次の要求仕様書を満たすアプリを作るため、開発計画を作ってください。
【出力ルール】
- 説明文は書かず、JSONを1つだけ、コードブロック(```json)で返す。
- 形式: {{"project": "名前", "tasks": [{{"id": "T01", "title": "タスク名", "description": "何をするか(100字以内)", "requirements": ["要求ID"], "depends_on": ["T00"], "artifacts": ["作成・変更するファイルの相対パス"], "acceptance_criteria": ["検証可能な完了条件"], "verify": ["完了を確認するコマンド"]}}]}}
【計画のルール】
- タスクは1〜{max_tasks}個。小さな変更は無理に分けない。1タスクで作る・変えるファイルは3つ以内を目安にする。
- 既存のコードがあれば、その構成と書き方に合わせる。何もなければ、最初のタスクでフォルダ構成とテストの土台を作る。
- すべての要求IDを、少なくとも1つのタスクの requirements に含める。
- コード(.pyなど)を作るタスクは、必ずテストファイルも artifacts に含め、verify にテストコマンドを書く。
- verify はネットワーク接続なしで、作業フォルダから実行できるコマンドだけ。削除や外部通信は不可。
- acceptance_criteria は、要求のどの内容を、どの入力で確認するかが分かる文にする。
- 言語とテスト: {test_hint}
【作業フォルダ】{root_name}
{overview}
【要求仕様書】{req_file}
{index}"""

FIX_PROMPT = """計画に次の不備があります。すべて直したJSONを、コードブロック(```json)で1つだけ返してください。説明文は不要です。
{errors}"""

REVISE_PROMPT = """ユーザーから計画の修正依頼がありました。反映したJSONを、コードブロック(```json)で1つだけ返してください。
【修正依頼】{feedback}"""


class PlanError(Exception):
    pass


# ===================== 要求仕様書の解析 =====================

def parse_requirements(text: str, pattern: Optional[str] = None) -> "OrderedDict[str, str]":
    """要求IDごとの本文を返す。IDが見つからない場合は見出し(##/###)を要求として扱う（H-01, H-02...）"""
    text = text.replace("\r\n", "\n")
    lines = text.split("\n")
    rx = re.compile(pattern or DEFAULT_REQ_PATTERN)
    anchors = []  # (行番号, ID, 見出しレベル or 0)
    seen = set()
    for i, line in enumerate(lines):
        s = line.strip()
        m = rx.search(s)
        if not m:
            continue
        rid = m.group(0)
        if rid in seen:
            continue
        head = re.match(r"^(#{1,6})\s", s)
        is_def = (bool(head)
                  or s.startswith("|")
                  or re.match(r"^([-*+]|\d+[.)])?\s*\**\[?" + re.escape(rid), s) is not None)
        if not is_def:
            continue
        seen.add(rid)
        anchors.append((i, rid, len(head.group(1)) if head else 0))

    reqs: "OrderedDict[str, str]" = OrderedDict()
    if anchors:
        for k, (i, rid, level) in enumerate(anchors):
            if lines[i].strip().startswith("|"):
                body = [lines[i]]
            else:
                end = anchors[k + 1][0] if k + 1 < len(anchors) else len(lines)
                body = [lines[i]]
                for j in range(i + 1, end):
                    h = re.match(r"^(#{1,6})\s", lines[j].strip())
                    if h and (level == 0 or len(h.group(1)) <= level):
                        break
                    body.append(lines[j])
            reqs[rid] = _squeeze("\n".join(body))
        return reqs

    # IDが無い: 見出しを要求として扱う
    n = 0
    cur_id, cur = None, []
    for line in lines:
        if re.match(r"^#{2,3}\s", line.strip()):
            if cur_id:
                reqs[cur_id] = _squeeze("\n".join(cur))
            n += 1
            cur_id, cur = f"H-{n:02d}", [line]
        elif cur_id:
            cur.append(line)
    if cur_id:
        reqs[cur_id] = _squeeze("\n".join(cur))
    return reqs


def _squeeze(s: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", s.strip())


def summarize(rid: str, body: str, width: int = 140) -> str:
    one = re.sub(r"[#|*`>]", " ", body)
    one = re.sub(r"\s+", " ", one).strip()
    one = one.replace(rid, "", 1).strip(" :：-")
    return one[:width]


def build_index(reqs: dict, budget: int = 3500):
    """要求一覧（ID: 要約）を予算内で作る。(本文, 載せたID一覧)"""
    out, used, shown = [], 0, []
    for rid, body in reqs.items():
        line = f"- {rid}: {summarize(rid, body)}"
        if used + len(line) > budget:
            out.append(f"...(残り{len(reqs) - len(shown)}件は文字数上限のため省略)")
            break
        out.append(line)
        used += len(line) + 1
        shown.append(rid)
    return "\n".join(out), shown


def build_requirements(reqs: dict, budget: int):
    """計画に渡す要求。(本文, 載せたID一覧, 本文を省略したID一覧)。
    全文が予算に収まれば省略しない。収まらなければ、1件あたりの文字数を均等に割り当てる（WR-09-02）"""
    full = "\n".join(f"[{rid}] {body}" for rid, body in reqs.items())
    if len(full) <= budget:
        return full, list(reqs), []
    share = budget // max(len(reqs), 1) - 30
    if share < 140:
        text, shown = build_index(reqs, budget)
        return text, shown, [r for r in shown if len(summarize(r, reqs[r], 10 ** 6)) > 140]
    cut = [rid for rid, body in reqs.items() if len(body) > share]
    text = "\n".join(f"[{rid}] {body if len(body) <= share else body[:share] + '…(省略)'}" for rid, body in reqs.items())
    return text, list(reqs), cut


# ===================== 既存コードの把握 =====================

def _project_files(root: Path):
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith("."))
        for fn in sorted(fns):
            if not fn.startswith("."):
                yield (Path(dp) / fn).relative_to(root).as_posix()


def describe_project(root: Path, budget: int, denied=lambda p: False) -> str:
    """既存のファイル一覧（最大200件）と主なシンボル（WR-09-01）"""
    from context_index import ContextIndex
    files = []
    for f in _project_files(root):
        files.append(f)
        if len(files) > MAX_FILES:
            break
    if not files:
        return "既存のファイル: なし"
    index = ContextIndex(root)
    index.refresh(f for f in files[:MAX_FILES] if f.endswith(".py") and not denied(f))
    symbols = [f"{path}: {', '.join(s.qualified_name for s in found)}"
               for path, (_, _, found) in sorted(index.files.items()) if found]

    def fit(title: str, rows: list, sep: str, room: int) -> str:
        out, used = [], len(title) + 12
        for row in rows:
            if used + len(row) + len(sep) > room:
                break
            out.append(row)
            used += len(row) + len(sep)
        if not out:
            return ""
        return title + sep.join(out) + ("" if len(out) == len(rows) else f"{sep}…(以下省略)")

    listing = fit("既存のファイル: ", files, ", ", budget if not symbols else budget * 3 // 5)
    detail = fit("主なクラス・関数:\n", symbols, "\n", budget - len(listing))
    return "\n".join(x for x in (listing, detail) if x)


def detect_test_hint(root: Path) -> str:
    """開発言語とテスト方法を、設定ファイルと拡張子から推定する（WR-09-04）"""
    root = Path(root)
    hints = []
    if (root / "package.json").is_file():
        try:
            script = json.loads(read_text_file(root / "package.json")[0]).get("scripts", {}).get("test", "")
        except (ValueError, OSError, AttributeError):
            script = ""
        hints.append("JavaScript / TypeScript。テストは npm test" + (f"（{script}）" if script else ""))
    if (root / "Cargo.toml").is_file():
        hints.append("Rust。テストは cargo test")
    if (root / "go.mod").is_file():
        hints.append("Go。テストは go test ./...")
    if any(root.glob("*.sln")) or any(root.glob("*.csproj")):
        hints.append("C#。テストは dotnet test")
    if (root / "pom.xml").is_file():
        hints.append("Java。テストは mvn test")
    if (any((root / f).is_file() for f in ("pyproject.toml", "setup.py", "requirements.txt", "pytest.ini"))
            or any(f.endswith(".py") for _, f in zip(range(MAX_FILES), _project_files(root)))):
        hints.append("Python。テストは python -m pytest -q tests/test_xxx.py")
    return " / ".join(hints) or "既存コードからは判断できない。要求に合う言語と、その標準的なテスト方法を選ぶ"


# ===================== 計画JSONの取り出しと検証 =====================

def extract_plan_json(answer: str, dom_blocks: Optional[list] = None) -> dict:
    candidates = list(dom_blocks or []) + extract_text_blocks(answer)
    a = clean_text(answer)
    if "{" in a:
        candidates.append(a[a.find("{"): a.rfind("}") + 1])
    last_err = "JSONが見つかりません"
    for c in candidates:
        c = c.strip()
        if c.lower().startswith("json\n"):
            c = c[5:]
        try:
            obj = json.loads(c)
        except json.JSONDecodeError as e:
            last_err = f"JSONの構文エラー: {e.msg}（{e.lineno}行目）"
            continue
        if isinstance(obj, list):
            obj = {"tasks": obj}
        if isinstance(obj, dict) and isinstance(obj.get("tasks"), list):
            return obj
        last_err = "tasks の配列がありません"
    raise PlanError(last_err)


def _as_list(v) -> list:
    if v is None:
        return []
    if isinstance(v, str):
        return [v] if v.strip() else []
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    return [str(v)]


def _norm_path(a: str) -> str:
    a = a.strip().strip("`").replace("\\", "/")
    while a.startswith("./"):
        a = a[2:]
    return a


def normalize_plan(plan: dict) -> dict:
    tasks = []
    for t in plan.get("tasks", []):
        if not isinstance(t, dict):
            continue
        tasks.append({
            "id": str(t.get("id", "")).strip(),
            "title": str(t.get("title", "")).strip(),
            "description": str(t.get("description", "")).strip(),
            "requirements": _as_list(t.get("requirements") or t.get("requirement_ids")),
            "depends_on": _as_list(t.get("depends_on")),
            "artifacts": [_norm_path(a) for a in _as_list(t.get("artifacts"))],
            "acceptance_criteria": _as_list(t.get("acceptance_criteria")),
            "verify": _as_list(t.get("verify")),
        })
    return {"project": str(plan.get("project", "")).strip(), "tasks": tasks}


def validate_plan(plan: dict, req_ids: list, root: Path) -> list:
    """不備の一覧を返す（空なら合格）"""
    errs = []
    tasks = plan["tasks"]
    if not tasks:
        return ["tasks が空です"]
    if len(tasks) > MAX_TASKS:
        errs.append(f"タスクが{len(tasks)}個あります。{MAX_TASKS}個以内にまとめてください")
    ids = [t["id"] for t in tasks]
    dup = sorted({i for i in ids if ids.count(i) > 1})
    if dup:
        errs.append(f"タスクIDが重複しています: {', '.join(dup)}")
    idset = set(ids)
    req_set = set(req_ids)
    root = Path(root).resolve()
    for t in tasks:
        tid = t["id"] or "(IDなし)"
        if not t["id"]:
            errs.append("id が空のタスクがあります")
        if not t["title"]:
            errs.append(f"{tid}: title が空です")
        for d in t["depends_on"]:
            if d not in idset:
                errs.append(f"{tid}: depends_on の {d} は存在しません")
            if d == t["id"]:
                errs.append(f"{tid}: 自分自身に依存しています")
        unknown = [r for r in t["requirements"] if req_set and r not in req_set]
        if unknown:
            errs.append(f"{tid}: 要求仕様書にない要求IDがあります: {', '.join(unknown)}")
        if not t["artifacts"]:
            errs.append(f"{tid}: artifacts（成果物）がありません")
        for a in t["artifacts"]:
            p = (root / a).resolve()
            if Path(a).is_absolute() or (p != root and root not in p.parents):
                errs.append(f"{tid}: artifacts は作業フォルダ内の相対パスにしてください: {a}")
            elif set(p.relative_to(root).parts) & PROTECTED_DIRS:
                errs.append(f"{tid}: 書き込み禁止の場所です: {a}")
        if not t["acceptance_criteria"]:
            errs.append(f"{tid}: acceptance_criteria（完了条件）がありません")
        has_code = any(Path(a).suffix.lower() in CODE_EXT for a in t["artifacts"])
        if has_code and not t["verify"]:
            errs.append(f"{tid}: コードを作るタスクには verify（テストコマンド）が必要です")
        for c in t["verify"]:
            if BLOCKED_COMMANDS.search(c):
                errs.append(f"{tid}: verify に実行できないコマンドがあります: {c}")
    # 循環依存
    graph = {t["id"]: t["depends_on"] for t in tasks}
    state: dict = {}

    def dfs(n, stack):
        state[n] = 1
        for d in graph.get(n, []):
            if d not in graph:
                continue
            if state.get(d) == 1:
                errs.append(f"循環依存があります: {' → '.join(stack + [n, d])}")
                return
            if state.get(d) is None:
                dfs(d, stack + [n])
        state[n] = 2

    for n in graph:
        if state.get(n) is None:
            dfs(n, [])
    # 要求の網羅
    covered = {r for t in tasks for r in t["requirements"]}
    missing = [r for r in req_ids if r not in covered]
    if missing:
        errs.append(f"どのタスクにも含まれていない要求IDがあります: {', '.join(missing)}")
    return errs


def topo_sort(tasks: list) -> list:
    """依存関係の順に並べる（元の順序をなるべく保つ）"""
    done, out = set(), []
    remaining = list(tasks)
    while remaining:
        progressed = False
        for t in list(remaining):
            if set(t["depends_on"]) <= done:
                out.append(t)
                done.add(t["id"])
                remaining.remove(t)
                progressed = True
        if not progressed:
            out.extend(remaining)
            break
    return out


# ===================== 計画の表示用Markdown =====================

def render_plan_markdown(plan: dict, uncovered: Optional[list] = None, approval_of=lambda cmd: "実行のたびに承認") -> str:
    """approval_of: 検証コマンドの承認の扱いを返す関数（WR-07-04）"""
    L = [f"# 開発計画: {plan.get('project', '')}", "",
         f"- 要求仕様書: `{plan.get('requirements_file', '')}`",
         f"- タスク数: {len(plan['tasks'])}", ""]
    if uncovered:
        L += [f"> 注意: 文字数上限のため、次の要求は計画の対象外です: {', '.join(uncovered)}", ""]
    L += ["| ID | タスク | 要求 | 依存 | 状態 |", "|---|---|---|---|---|"]
    for t in plan["tasks"]:
        L.append(f"| {t['id']} | {t['title']} | {', '.join(t.get('requirement_ids', []))} | "
                 f"{', '.join(t['depends_on']) or '-'} | {t['status']} |")
    for t in plan["tasks"]:
        L += ["", f"## {t['id']} {t['title']}", ""]
        if t.get("description"):
            L += [t["description"], ""]
        L += ["**成果物**", *[f"- `{a}`" for a in t["artifacts"]], "",
              "**完了条件**", *[f"- {c}" for c in t["acceptance_criteria"]], "",
              "**検証コマンド**",
              *([f"- `{c}`（{approval_of(c)}）" for c in t["verify"]] or ["- なし（成果物の存在・構文のみ確認）"])]
    L += ["", "## 要求とタスクの対応", "", "| 要求ID | タスク |", "|---|---|"]
    for rid in plan.get("requirements", {}):
        ts = [t["id"] for t in plan["tasks"] if rid in t.get("requirement_ids", [])]
        L.append(f"| {rid} | {', '.join(ts) or '（未対応）'} |")
    return "\n".join(L) + "\n"


# ===================== ProjectPlanner =====================

class ProjectPlanner:
    def __init__(self, client, root: Path, emit: Callable[..., None] = lambda *a, **k: None,
                 max_retries: int = 2, index_budget: Optional[int] = None, req_pattern: Optional[str] = None):
        self.client = client
        self.root = Path(root).resolve()
        self.emit = emit
        self.max_retries = max_retries
        self.profile = profile_of(client)
        self.index_budget = index_budget or self.profile.plan_chars
        self.truncated: list = []  # 直前の計画で、本文を省略した要求ID
        self.req_pattern = req_pattern
        self.denied = lambda path: False  # 内容を読み取らせないファイルか（WR-13-03）

    def read_requirements(self, req_path: Path):
        text, _, _ = read_text_file(req_path)
        reqs = parse_requirements(text, self.req_pattern)
        if not reqs:
            raise PlanError("要求仕様書から要求を抽出できませんでした（要求IDか ## 見出しが必要です）")
        return reqs

    def _ask(self, prompt: str, new_chat: bool):
        answer, blocks = self.client.ask_blocks(prompt, new_chat=new_chat)
        return answer, blocks

    def create_plan(self, req_path: Path, reqs: dict, feedback: str = "", previous: Optional[dict] = None):
        """(正規化済み計画, 計画対象の要求ID一覧) を返す。失敗時は PlanError"""
        index, shown, self.truncated = build_requirements(reqs, self.index_budget)
        rel = str(Path(req_path).resolve().relative_to(self.root)).replace("\\", "/") \
            if self.root in Path(req_path).resolve().parents else Path(req_path).name
        tail = ""
        if previous is not None and feedback:
            tail = ("\n【前回の計画】\n```json\n"
                    + json.dumps(previous, ensure_ascii=False)[:max(3000, self.profile.overview_chars)] + "\n```\n"
                    + REVISE_PROMPT.format(feedback=feedback))

        def build(overview: str) -> str:
            return PLAN_PROMPT.format(max_tasks=MAX_TASKS, root_name=self.root.name, overview=overview,
                                      test_hint=detect_test_hint(self.root), req_file=rel, index=index) + tail

        room = self.profile.send_chars - len(build(""))
        prompt = build(describe_project(self.root, min(self.profile.overview_chars, room), self.denied) if room > 100 else "")
        new_chat = True
        last_errors: list = []
        for attempt in range(self.max_retries + 1):
            self.emit("status", text=f"開発計画を作成しています（{attempt + 1}回目）…")
            answer, blocks = self._ask(prompt, new_chat)
            new_chat = False
            try:
                plan = normalize_plan(extract_plan_json(answer, blocks))
            except PlanError as e:
                last_errors = [str(e)]
                prompt = FIX_PROMPT.format(errors=f"- {e}")
                continue
            errs = validate_plan(plan, shown, self.root)
            if not errs:
                plan["tasks"] = topo_sort(plan["tasks"])
                return plan, shown
            last_errors = errs
            prompt = FIX_PROMPT.format(errors="\n".join(f"- {x}" for x in errs[:20]))
        raise PlanError("妥当な計画を作れませんでした:\n" + "\n".join(f"- {x}" for x in last_errors[:20]))
