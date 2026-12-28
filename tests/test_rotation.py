from pathlib import Path
from tempfile import TemporaryDirectory
from agent_core import Agent, Tools, AutoApprover
from reply_parser import parse_reply
from copilot_adapter import ScriptedClient
from task_manager import TaskManager

def test_new_chat_takes_over_the_checkpoint():
    """WR-02-04: 形式の誤りでチャットを切り替えても、確定済みの作業を引き継ぐ"""
    with TemporaryDirectory() as d:
        root=Path(d)
        tm=TaskManager(root)
        tm.init_plan({'project':'test','tasks':[{'id':'T01','title':'implement','artifacts':['app/a.py'],'requirements':[],'depends_on':[],'acceptance_criteria':['exists'],'verify':[]}]},'requirements.md',{})
        tm.start('T01')
        client=ScriptedClient(['[[ACTION list_files]]','[[ACTION write_file]]\npath: app/a.py\n```python\nx = 1\n```',*['[[ACTION list_files]]\n[[DONE]]']*3,'[[DONE]]\ncomplete'])
        a=Agent(client,Tools(root,AutoApprover()),max_steps=8)
        def checkpoint(op, name, params, result):
            if op == "summary":
                return tm.resume_summary("T01")
            tm.record_action("T01", name, params, result)
        answer=a.run_task('Implement app/a.py',checkpoint=checkpoint)
        assert a.last_outcome=='done'
        assert client.new_chats==2
        assert (root/'app/a.py').read_text()=='x = 1\n'
        assert '【確定済みの実行結果】' in client.prompts[5]
        assert 'app/a.py: 存在' in client.prompts[5]
        assert len(TaskManager.load(root).get('T01')['action_journal'])==2

def test_bad_response_is_not_applied():
    with TemporaryDirectory() as d:
        client=ScriptedClient(['[[ACTION write_file]]\npath: a.py\n```python\nx=1\n```\n[[ACTION write_file]]\npath: a.py\n```python\nx=2\n```'])
        a=Agent(client,Tools(Path(d),AutoApprover()),max_steps=5)
        a.run_task('Make a.py')
        assert client.new_chats==1  # WR-02-03/04: 実行せず、同じチャットで訂正を求める
        assert not (Path(d)/'a.py').exists()

def test_single_valid_action():
    ev=parse_reply('[[ACTION write_file]]\npath: a.py\n```python\nx=1\n```')
    assert ev['kind']=='action' and ev['blocks']==['x=1']
