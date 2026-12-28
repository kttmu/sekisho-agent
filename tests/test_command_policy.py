"""承認区分の抜け道がないことの確認（WR-07-01, WR-07-03, WR-12-02）。計画に書かれていても、自動では実行しない"""
import pytest

from command_policy import CommandClass, classify

RUNS_WITHOUT_ASKING = (CommandClass.AUTO, CommandClass.PLAN_APPROVED)


@pytest.mark.parametrize("command", [
    "pytest -q && rm output/result.txt", "pytest -q; rm output/result.txt", "pytest -q | sh",
    "pytest -q > output/result.txt", "pytest -q\nrm output/result.txt", "echo `rm output/result.txt`",
    "echo $(rm output/result.txt)", 'pytest -q "unterminated', "python -c 'import os; os.remove(\"x\")'",
    "bash -c 'rm output/result.txt'", "powershell Remove-Item output/result.txt"])
def test_shell_syntax_never_runs_without_asking(tmp_path, command):
    assert classify(command, tmp_path, {command}) not in RUNS_WITHOUT_ASKING


@pytest.mark.parametrize("command", [
    "rm output/result.txt", "rm -rf output", "rmdir output", "erase output/result.txt",
    "pip3 install pytest", "pnpm add react", "uv pip install requests", "conda install numpy"])
def test_delete_and_install_never_run_without_asking(tmp_path, command):
    assert classify(command, tmp_path, {command}) not in RUNS_WITHOUT_ASKING


@pytest.mark.parametrize("command", [
    "rm ../outside.txt", "pip install /tmp/package.whl", "cat /etc/passwd", "cat output/../../secret.txt",
    "cat ~/secret.txt", "cat $HOME/secret.txt", "cat %USERPROFILE%/secret.txt", "pytest -q /tmp/test.py"])
def test_outside_is_denied(tmp_path, command):
    assert classify(command, tmp_path, {command}) is CommandClass.DENY
