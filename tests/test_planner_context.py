"""計画に渡す情報（WR-09）"""
import json

import pytest

from agent_core import AutoApprover, Tools
from client_profile import PROFILES
from copilot_adapter import ScriptedClient
from project_orchestrator import ProjectOrchestrator
from project_planner import (ProjectPlanner, build_requirements, describe_project, detect_test_hint,
                             normalize_plan, parse_requirements, validate_plan)

TASK = {"id": "T01", "title": "t", "requirements": ["REQ-1"], "depends_on": [], "artifacts": ["a.md"],
        "acceptance_criteria": ["c"], "verify": []}


def test_existing_code_is_described(tmp_path):
    """WR-09-01"""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/calc.py").write_text("class Calc:\n    def add(self):\n        pass\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/x.js").write_text("")
    text = describe_project(tmp_path, 1800)
    assert "pkg/calc.py" in text and "Calc.add" in text and "node_modules" not in text


@pytest.mark.parametrize("budget", [300, 1800])
def test_description_fits_the_budget(tmp_path, budget):
    for i in range(300):
        (tmp_path / f"module_{i}.py").write_text(f"def function_{i}():\n    pass\n")
    text = describe_project(tmp_path, budget)
    assert len(text) <= budget and "以下省略" in text


def test_requirements_are_complete_when_they_fit():
    """WR-09-02"""
    reqs = parse_requirements("## REQ-1 長い要求\n" + "あ" * 1500 + "終端")
    text, shown, cut = build_requirements(reqs, 3500)
    assert "終端" in text and shown == ["REQ-1"] and cut == []


def test_shortened_requirements_are_reported(tmp_path):
    """WR-09-02: 省略した要求は、計画の承認画面に示す"""
    text, shown, cut = build_requirements({"REQ-1": "あ" * 5000, "REQ-2": "短い"}, 3500)
    assert len(text) <= 3500 and shown == ["REQ-1", "REQ-2"] and cut == ["REQ-1"]

    class Approver(AutoApprover):
        def approve_plan(self, plan_file, summary):
            self.summary = summary
            return False, ""
    (tmp_path / "req.md").write_text("## REQ-1 x\n" + "あ" * 5000, encoding="utf-8")
    approver = Approver()
    client = ScriptedClient(["```json\n" + json.dumps({"tasks": [TASK]}) + "\n```"])
    ProjectOrchestrator(client, Tools(tmp_path, approver)).start("req.md")
    assert "本文を省略して計画した要求" in approver.summary and "REQ-1" in approver.summary


def test_single_task_plan_is_allowed(tmp_path):
    """WR-09-03"""
    (tmp_path / "req.md").write_text("## REQ-1 x\ny", encoding="utf-8")
    client = ScriptedClient(["```json\n" + json.dumps({"tasks": [TASK]}) + "\n```"])
    planner = ProjectPlanner(client, tmp_path)
    plan, _ = planner.create_plan(tmp_path / "req.md", planner.read_requirements(tmp_path / "req.md"))
    assert len(plan["tasks"]) == 1 and "タスクは1〜" in client.prompts[0]
    assert validate_plan(normalize_plan({"tasks": [TASK]}), ["REQ-1"], tmp_path) == []


@pytest.mark.parametrize("name, text, expected", [
    ("package.json", '{"scripts": {"test": "vitest"}}', "npm test（vitest）"), ("package.json", "broken", "npm test"),
    ("Cargo.toml", "", "cargo test"), ("go.mod", "", "go test"), ("App.csproj", "", "dotnet test"),
    ("pyproject.toml", "", "pytest"), ("main.py", "", "pytest")])
def test_language_detection(tmp_path, name, text, expected):
    """WR-09-04"""
    (tmp_path / name).write_text(text)
    hint = detect_test_hint(tmp_path)
    assert expected in hint and ("pytest" in hint) == (expected == "pytest")


def test_unknown_language_is_not_assumed(tmp_path):
    """WR-09-04"""
    assert "pytest" not in detect_test_hint(tmp_path)


@pytest.mark.parametrize("mode", ["copilot", "claude"])
def test_plan_prompt_fits_the_send_limit(tmp_path, mode):
    """WR-02-05"""
    for i in range(300):
        (tmp_path / f"module_{i}.py").write_text(f"def function_{i}():\n    pass\n")
    (tmp_path / "req.md").write_text("".join(f"## REQ-{i} x\n{'あ' * 700}\n" for i in range(60)), encoding="utf-8")
    client = ScriptedClient(["だめ"] * 5)
    client.profile = PROFILES[mode]
    planner = ProjectPlanner(client, tmp_path)
    with pytest.raises(Exception):
        planner.create_plan(tmp_path / "req.md", planner.read_requirements(tmp_path / "req.md"), "直して", {"tasks": [TASK]})
    assert len(client.prompts[0]) <= client.profile.send_chars
