"""aot approve-hooks against a small stand-in for ``codex app-server``."""
import json
import shutil
import subprocess
import sys

import pytest

from agents_over_telegram import codex_approve
from agents_over_telegram.codex_trust import PLUGIN_ID
from agents_over_telegram.credentials import CredentialError

FAKE = r'''
import json, sys
path = sys.argv[1]
print('Welcome to this computer')
for line in sys.stdin:
    message = json.loads(line)
    if 'id' not in message:
        continue
    state = json.load(open(path))
    state['calls'].append(message['method'])
    result = {}
    if message['method'] in state.get('unknown', []):
        print(json.dumps({'id': message['id'], 'error': {'code': -32601, 'message': 'x'}}), flush=True)
        continue
    if message['method'] == 'hooks/list':
        result = {'data': [{'cwd': '/', 'hooks': [
            {**hook, 'trustStatus': 'trusted' if state['trusted'].get(hook['key']) == hook['currentHash'] else 'untrusted'}
            for hook in state['hooks']]}]}
    if message['method'] == 'config/batchWrite':
        if not state.get('forgets'):
            for edit in message['params']['edits']:
                assert edit['keyPath'] == 'hooks.state' and edit['mergeStrategy'] == 'upsert'
                state['trusted'].update({key: value['trusted_hash'] for key, value in edit['value'].items()})
    json.dump(state, open(path, 'w'))
    print(json.dumps({'method': 'some/notice', 'params': {}}))
    print(json.dumps({'id': message['id'], 'result': result}), flush=True)
'''


def hook(event='stop', content='b', plugin=PLUGIN_ID, command='python3 launch.py'):
    return {'key': f'{plugin}:codex/hooks.json:{event}:0:0', 'eventName': event, 'command': command, 'source': 'plugin',
            'pluginId': plugin, 'currentHash': 'sha256:' + 'a' * 64 + '/sha256:' + content * 64}


@pytest.fixture
def computers(tmp_path):
    class Computers:
        def add(self, name, hooks=None, **more):
            (tmp_path / str(name)).write_text(json.dumps({
                'hooks': [hook(), hook('session_start')] if hooks is None else hooks,
                'trusted': {}, 'calls': [], **more}), encoding='utf-8')

        def state(self, name):
            return json.loads((tmp_path / str(name)).read_text(encoding='utf-8'))

        def run(self, *hosts, answer='yes'):
            self.asked = []

            def ask(text):
                self.asked.append(text)
                return answer

            def command(host):
                if not (tmp_path / str(host)).exists():
                    raise codex_approve.Problem('Codex is not installed, or not on PATH')
                return [sys.executable, '-c', FAKE, str(tmp_path / str(host))]
            return codex_approve.run(list(hosts), command=command, ask=ask, terminal=True)
    return Computers()


def test_one_answer_approves_the_hooks_on_every_computer(computers, capsys):
    other = hook(plugin='other@market')
    computers.add(None, [hook(), hook('session_start'), other])
    computers.add('studio')
    computers.run('studio', 'studio')
    out = capsys.readouterr().out
    assert len(computers.asked) == 1 and 'This computer, studio' in computers.asked[0]
    assert out.count('stop: python3 launch.py') == 1 and 'the same on all of them' in out
    for name in (None, 'studio'):
        assert computers.state(name)['trusted'] == {item['key']: item['currentHash'] for item in (hook(), hook('session_start'))}
    computers.run('studio')
    assert computers.asked == [] and capsys.readouterr().out.count('already approved') == 2


def test_different_plugin_files_are_shown_separately(computers, capsys):
    computers.add(None)
    computers.add('old', [hook(content='c')])
    computers.run('old')
    assert 'not the same hooks or plugin files' in capsys.readouterr().out
    assert computers.state('old')['trusted'] == {hook()['key']: hook(content='c')['currentHash']}


@pytest.mark.parametrize('answer', ['no', '', 'y'])
def test_nothing_is_written_without_a_yes(computers, answer):
    computers.add(None)
    with pytest.raises(CredentialError, match='approval_not_given'):
        computers.run(answer=answer)
    assert 'config/batchWrite' not in computers.state(None)['calls']


def test_a_computer_with_a_problem_does_not_stop_the_others(computers, capsys):
    computers.add('good')
    computers.add('old', unknown=['hooks/list'])
    computers.add('empty', [])
    computers.add('forgets', forgets=True)
    with pytest.raises(CredentialError, match='hooks_not_approved_everywhere'):
        computers.run('good', 'old', 'empty', 'forgets', 'gone')
    out = capsys.readouterr().out
    assert 'good: approved.' in out and 'old: this version of Codex' in out and 'empty: the Codex plugin' in out
    assert 'forgets: Codex did not keep' in out and 'gone: Codex is not installed' in out
    # Codex is missing here too, but this computer was not asked for by name.
    computers.add('good')
    computers.run('good')


@pytest.mark.parametrize('command', [None, '', '  ', 'python3\x1b[2J', 'python3\nrm x', 'python3 \u202e', 'x' * 2001, 7])
@pytest.mark.parametrize('trusted', [False, True])
def test_a_command_that_cannot_be_shown_exactly_is_not_approved(computers, capsys, command, trusted):
    other = hook('session_start', command=command)
    computers.add(None, [hook(), other], trusted={other['key']: other['currentHash']} if trusted else {})
    with pytest.raises(CredentialError, match='hooks_not_approved_everywhere'):
        computers.run()
    out = capsys.readouterr().out
    assert computers.asked == [] and 'Use /hooks in Codex' in out and '\x1b' not in out
    assert 'config/batchWrite' not in computers.state(None)['calls']


def test_a_long_command_is_shown_to_its_end(computers, capsys):
    computers.add(None, [hook(command='python3 ' + 'x' * 1900 + ' ; the end')])
    computers.run()
    assert 'x ; the end' in capsys.readouterr().out


def test_a_hash_without_the_plugin_files_is_refused(computers, capsys):
    computers.add(None, [{**hook(), 'currentHash': 'sha256:' + 'a' * 64}])
    with pytest.raises(CredentialError, match='hooks_not_approved_everywhere'):
        computers.run()
    assert computers.asked == [] and 'is too old' in capsys.readouterr().out


def test_every_command_is_shown_when_only_the_commands_differ(computers, capsys):
    computers.add(None)
    computers.add('same')
    computers.add('other', [hook(command='sh other.sh'), hook('session_start')])
    computers.run('same', 'other')
    out = capsys.readouterr().out
    assert 'On This computer, same:' in out and 'On other:' in out and 'stop: sh other.sh' in out
    assert 'files are the same on all of them' in out and 'not the same hooks' not in out


def test_hosts_and_terminal_are_checked():
    for host in ('-oProxyCommand=x', '', 'a b', 'a;b'):
        with pytest.raises(CredentialError, match='invalid_host'):
            codex_approve.run([host], terminal=True)
    with pytest.raises(CredentialError, match='private_terminal_required'):
        codex_approve.run([], terminal=False)
    assert codex_approve._command('toni@bepi')[-3:-1] == ['--', 'toni@bepi']


@pytest.mark.skipif(sys.platform == 'win32', reason='The other computer needs a POSIX shell')
@pytest.mark.parametrize('shell', ['sh', 'bash', 'zsh', 'fish'])
def test_codex_is_found_from_every_login_shell(tmp_path, shell):
    program = shutil.which(shell)
    if program is None:
        pytest.skip(f'{shell} is not installed')
    folder = tmp_path / '.nvm/versions/node/v24/bin'
    folder.mkdir(parents=True)
    (folder / 'codex').write_text('#!/bin/sh\necho "found $1"\n', encoding='utf-8')
    (folder / 'codex').chmod(0o755)
    result = subprocess.run([program, '-c', codex_approve._REMOTE.replace('/opt/homebrew/bin /usr/local/bin ', '')],
                            env={'HOME': str(tmp_path), 'PATH': '/usr/bin:/bin'}, capture_output=True, text=True, timeout=20)
    assert result.stdout == 'found app-server\n', result.stderr
