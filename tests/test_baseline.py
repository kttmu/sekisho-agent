"""T01: pytest実行基盤のオフライン・ベースラインテスト。"""

import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent
PYTHON_DIR = ROOT / "python"

EXPECTED_MODULES = (
    "server.py",
    "agent_core.py",
    "copilot_adapter.py",
    "project_orchestrator.py",
    "project_planner.py",
    "task_manager.py",
    "task_verifier.py",
)


def test_python_version():
    assert sys.version_info >= (3, 11)


def test_project_structure():
    assert (ROOT / "extension.js").is_file()
    assert (ROOT / "package.json").is_file()
    assert (ROOT / "tests").is_dir()
    assert PYTHON_DIR.is_dir()


@pytest.mark.parametrize("filename", EXPECTED_MODULES)
def test_python_module_exists(filename):
    assert (PYTHON_DIR / filename).is_file()


def test_python_import_path():
    assert str(PYTHON_DIR) in sys.path


def test_pytest_collection_configuration(pytestconfig):
    assert pytestconfig.getini("testpaths") == ["tests"]
    assert "test_*.py" in pytestconfig.getini("python_files")


def test_offline_baseline():
    """外部通信やブラウザ起動を伴わない基本動作確認。"""
    from task_verifier import failure_signature

    assert callable(failure_signature)
