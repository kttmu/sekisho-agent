from pathlib import Path
from tempfile import TemporaryDirectory
import pytest
from agent_core import AutoApprover, Tools, ToolError
from project_orchestrator import ProjectOrchestrator
from copilot_adapter import ScriptedClient

def test_prefetch_and_optimistic_edit_safety():
    with TemporaryDirectory() as d:
        root=Path(d); (root/'app').mkdir()
        f=root/'app'/'core.py'; f.write_text('x = 1\n')
        tools=Tools(root,AutoApprover())
        orch=ProjectOrchestrator(ScriptedClient([]),tools)
        text=orch._prefetch_context({'artifacts':['app/core.py']})
        assert 'x = 1' in text
        assert tools.write_file({'path':'app/core.py'},['x = 2']).startswith('書き込み完了')
        f.write_text('x = 3\n')
        with pytest.raises(ToolError):
            tools.write_file({'path':'app/core.py'},['x = 4'])

def test_invalid_mixed_actions_are_rejected():
    from reply_parser import parse_reply
    r='[[ACTION write_file]]\npath: a.py\n```python\nx=1\n```\n[[ACTION run_command]]\n```powershell\npython -m pytest -q\n```'
    assert parse_reply(r)['kind']=='invalid'
