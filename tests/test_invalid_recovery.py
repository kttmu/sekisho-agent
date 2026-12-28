from pathlib import Path
from tempfile import TemporaryDirectory
from agent_core import Agent, AutoApprover, Tools
from reply_parser import parse_reply
from task_manager import TaskManager
from copilot_adapter import ScriptedClient

# 読み取り2件は WR-02-01 で受け付けるようになった
TWO_READS = '[[ACTION read_file]] path: app/scenario_management.py start: 1 end: 143[[ACTION read_file]] path: app/scenario_management.py start: 58 end: 143'

BAD = '[[ACTION list_files]]\n[[DONE]]'

def test_invalid_multi_action():
    assert parse_reply(TWO_READS)['kind'] == 'invalid'
    assert parse_reply('[[ACTION read_file]]\npath: a.py')['kind'] == 'action'

def test_new_chat_and_continue_after_invalid():
    with TemporaryDirectory() as d:
        root=Path(d)
        (root/'app').mkdir()
        (root/'app'/'scenario_management.py').write_text('x=1\n')
        client=ScriptedClient([BAD]*3+['[[ACTION read_file]]\npath: app/scenario_management.py','[[DONE]]\n完了'])
        agent=Agent(client, Tools(root,AutoApprover()),max_steps=6)
        answer=agent.run_task('確認して', max_recoveries=2)
        assert agent.last_outcome == 'done'
        assert client.new_chats == 2
        assert '作業中のタスク' in client.prompts[3]  # WR-02-04: 3回目の誤りで切り替え

def test_checkpoint_is_saved():
    with TemporaryDirectory() as d:
        tm=TaskManager(Path(d))
        tm.init_plan({'project':'test','tasks':[{'id':'T01','title':'check','artifacts':['app/x.py'],'requirements':[],'depends_on':[],'acceptance_criteria':['exists'],'verify':[]}]},'requirements.md',{})
        tm.record_action('T01','read_file',{'path':'app/x.py'},'エラー: ファイルがありません')
        assert 'read_file app/x.py' in TaskManager.load(Path(d)).resume_summary('T01')

def test_limit_recovery():
    with TemporaryDirectory() as d:
        c=ScriptedClient([BAD]*9)  # WR-02-04: 3回ごとに切り替え、2回まで
        a=Agent(c,Tools(Path(d),AutoApprover()),max_steps=20)
        a.run_task('確認して',max_recoveries=2)
        assert a.last_outcome == 'invalid'
        assert c.new_chats == 3
