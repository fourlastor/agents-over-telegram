"""Only a connection's main Claude Code session is told about new messages."""
import json
import os
import shlex
import socket
import sqlite3
import subprocess
import sys
import time

import pytest

from agents_over_telegram import compat, hosts, push, relay_api, sessions
from test_push import bind, deliver, env  # noqa: F401 (env is a fixture)
from test_relay_nodes import project, receive, secret  # noqa: F401 (project is a fixture)

MAIN, SIDE, THIRD = 'a' * 24, 'b' * 24, 'c' * 24


@pytest.fixture
def host():
    """Start processes that stand in for Claude Code; the fixture ends them."""
    running = []

    def start():
        running.append(subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'],
                                        stdin=subprocess.DEVNULL))
        return running[-1]
    yield start
    for process in running:
        process.kill()
        process.wait()


def end(process):
    process.kill()
    process.wait()


def listen(core, client, listener, process, name=None, duration=82800):
    push.prepare_watch(core, client, True, listener,
                       {'id': name or f'session-{listener[0]}', 'host_pid': process.pid, 'duration': duration})


def told(core, client, listener, **kwargs):
    return push.claim_new(core, client, 'watch', listener=listener, **kwargs)


def connected(env, host):
    core, transport, clock = env
    client = bind(core, transport)
    main, side = host(), host()
    listen(core, client, MAIN, main)
    clock.advance(1)
    listen(core, client, SIDE, side)
    return core, transport, clock, client, main, side


def test_only_the_main_session_is_told(env, host):
    core, transport, _, client, _, _ = connected(env, host)
    deliver(core, transport, 'for the main session')
    assert told(core, client, SIDE) is None
    assert told(core, client, SIDE, explain=True) == push.OTHER_SESSION
    for event in ('Stop', 'PostToolUse', 'UserPromptSubmit'):
        assert push.hook_response(core, client, event, {'listener': SIDE, 'host': 'claude'}) is None
    assert told(core, client, MAIN)['new'] == 1


def test_a_side_session_can_still_read_the_inbox(env, host):
    core, transport, _, client, _, _ = connected(env, host)
    deliver(core, transport)
    assert len(core.poll(client)['deliveries']) == 1


def test_a_side_session_stands_in_until_the_main_one_returns(env, host):
    core, transport, clock, client, main, _ = connected(env, host)
    end(main)
    deliver(core, transport, 'while the main session is closed')
    assert told(core, client, SIDE)['new'] == 1
    clock.advance(1)
    listen(core, client, MAIN, host())
    deliver(core, transport, 'after it returned')
    assert told(core, client, SIDE) is None
    # Both: the first message is still unread.
    assert told(core, client, MAIN)['new'] == 2


def test_only_one_session_stands_in(env, host):
    core, transport, clock, client, main, side = connected(env, host)
    clock.advance(1)
    listen(core, client, THIRD, host())
    end(main)
    deliver(core, transport)
    assert told(core, client, THIRD) is None
    end(side)
    assert told(core, client, THIRD)['new'] == 1


def test_a_reused_process_id_does_not_keep_a_closed_main_session_open(env, host, monkeypatch):
    core, transport, _, client, main, _ = connected(env, host)
    started = compat.process_started
    monkeypatch.setattr(compat, 'process_started', lambda pid: 'later' if pid == main.pid else started(pid))
    deliver(core, transport)
    assert told(core, client, SIDE)['new'] == 1


def test_a_main_session_that_no_longer_listens_loses_the_role(env, host):
    core, transport, clock, client, _, side = connected(env, host)
    clock.advance(82800 + sessions.RENEW_SLACK + 5)
    listen(core, client, SIDE, side)
    deliver(core, transport)
    assert told(core, client, SIDE)['new'] == 1


def test_clear_keeps_the_role(env, host):
    core, transport, clock, client, main, _ = connected(env, host)
    deliver(core, transport)
    # The first hook of the new session id can run before its waiter registers.
    fresh = {'listener': THIRD, 'host': 'claude', 'host_pid': main.pid}
    assert 'new Telegram message' in json.dumps(push.hook_response(core, client, 'SessionStart', fresh))
    clock.advance(1)
    listen(core, client, THIRD, main, 'cleared')
    deliver(core, transport, 'next')
    assert told(core, client, SIDE) is None
    assert told(core, client, THIRD)['new'] == 1
    with core._db() as db:
        assert sessions.describe(db, client, core.clock())['main_session'] == 'cleared'


def test_a_new_side_session_is_told_who_handles_telegram(env, host):
    core, transport, _, client, _, _ = connected(env, host)
    deliver(core, transport)
    # Its hook runs before its waiter has registered it.
    answer = push.hook_response(core, client, 'SessionStart', {'listener': THIRD, 'host': 'claude', 'host_pid': 4_000_000})
    assert answer['hookSpecificOutput']['additionalContext'] == push.SIDE_SESSION_NOTICE
    assert push.with_shell_fallback(push.SIDE_SESSION_NOTICE) == push.SIDE_SESSION_NOTICE
    # The returning main session never gets that text.
    answer = push.hook_response(core, client, 'SessionStart', {'listener': MAIN, 'host': 'claude'})
    assert 'new Telegram message' in answer['hookSpecificOutput']['additionalContext']


def test_other_hosts_are_told_as_before(env, host):
    core, transport, _, client, _, _ = connected(env, host)
    deliver(core, transport)
    answer = push.hook_response(core, client, 'Stop', {'listener': THIRD, 'host': 'codex'})
    assert answer['decision'] == 'block'
    assert told(core, client, MAIN)['new'] == 1


def test_a_monitor_follows_its_own_session(env, host):
    core, transport, _, client, main, side = connected(env, host)
    deliver(core, transport)
    assert push.claim_new(core, client, 'watch', host_pid=side.pid) is None
    assert push.claim_new(core, client, 'watch', host_pid=main.pid)['new'] == 1
    # The same session's waiter does not repeat it.
    assert told(core, client, MAIN) is None


def test_the_owner_moves_the_role(env, host):
    core, transport, _, client, _, _ = connected(env, host)
    listener = hosts.wake_key(client, 'picked')
    shown = hosts.choose_main_session(core, client, None)
    assert (shown['main_session'], shown['chosen_by_owner']) == ('session-a', False)
    assert shown['open_sessions'] == ['session-a', 'session-b']
    shown = hosts.choose_main_session(core, client, 'picked')
    # It is not open yet, so the longest listening session stands in.
    assert (shown['main_session'], shown['told_about_messages']) == ('picked', 'session-a')
    assert 'not listening' in shown['warning']
    listen(core, client, listener, host(), 'picked')
    deliver(core, transport)
    assert told(core, client, MAIN) is None and told(core, client, SIDE) is None
    assert told(core, client, listener)['new'] == 1
    with pytest.raises(Exception, match='invalid_session_id'):
        hosts.choose_main_session(core, client, '')


def test_taking_the_role_during_a_turn_is_no_warning(env, host):
    core, _, _, client, _, _ = connected(env, host)
    shown = hosts.choose_main_session(core, client, 'picked', own=True)
    assert (shown['main_session'], shown['told_about_messages']) == ('picked', 'session-a')
    assert 'when its current turn ends' in shown['note'] and 'warning' not in shown
    listen(core, client, hosts.wake_key(client, 'picked'), host(), 'picked')
    shown = hosts.choose_main_session(core, client, 'picked', own=True)
    assert 'note' not in shown and 'warning' not in shown


@pytest.mark.parametrize('session', [None, {}, {'id': 'x', 'host_pid': True, 'duration': 5},
                                     {'id': '', 'host_pid': 1, 'duration': 5}, {'id': 'x', 'host_pid': 1, 'duration': 0}])
def test_a_malformed_session_does_not_register(env, session):
    core, transport, _ = env
    client = bind(core, transport)
    push.prepare_watch(core, client, True, MAIN, session)
    with core._db() as db:
        assert sessions.describe(db, client, core.clock())['main_session'] is None


def test_process_started_names_one_process(host):
    own = compat.process_started(os.getpid())
    assert own and own == compat.process_started(os.getpid())
    gone = host()
    end(gone)
    assert compat.process_started(gone.pid) is None


@pytest.mark.skipif(not hasattr(socket, 'AF_UNIX'), reason='needs Unix sockets')
def test_the_rule_holds_over_the_relay(project, host):  # noqa: F811
    result, _ = project
    client, state = result['client_id'], result['state_dir']
    main, side = hosts.wake_key(client, 'main'), hosts.wake_key(client, 'side')
    node = relay_api.Node(state, secret(result))
    for listener, name in ((main, 'main'), (side, 'side')):
        node.prepare_watch(True, listener, {'id': name, 'host_pid': host().pid, 'duration': 60})
    receive(result, 'hello')
    assert node.claim('watch', side) is None
    assert node.claim('watch', side, explain=True) == push.OTHER_SESSION
    assert node.hook('Stop', {'listener': side, 'host': 'claude'}) is None
    assert node.claim('watch', main)['new'] == 1


def test_a_lost_claim_does_not_wake_a_side_session():
    claims = iter([relay_api.Lost('claim'), dict(push.OTHER_SESSION)])

    class Relay:
        def prepare_watch(self, announce_backlog, listener=None, session=None):
            assert session

        def wait(self, timeout):
            return True

        def claim(self, surface, listener=None, **fields):
            assert fields == {'explain': True}
            value = next(claims)
            if isinstance(value, Exception):
                raise value
            return value

        def status(self):
            return {}
    rounds, events = [], []

    def keep_running():
        rounds.append(1)
        return len(rounds) <= 2
    push.watch(relay_api.LazyCore(lambda: None), 'agent_1', events.append, keep_running=keep_running,
               remote=Relay(), listener=SIDE, session={'id': 'side', 'host_pid': 1, 'duration': 60})
    assert events == []


def test_the_hook_input_cannot_name_its_host(monkeypatch):
    monkeypatch.setenv('AOT_HOST_PID', '123')
    payload = hosts._with_host({'host': 'codex', 'host_pid': 9, 'tool_name': 'Bash'}, 'claude')
    assert payload == {'host': 'claude', 'host_pid': 123, 'tool_name': 'Bash'}
    monkeypatch.setenv('AOT_HOST_PID', 'x')
    assert 'host_pid' not in hosts._with_host({'host_pid': 9}, 'claude')


def test_two_real_sessions_through_the_launcher(tmp_path):
    # Each parent below is a Claude Code process that starts the plugin's hook command.
    import test_hosts as th
    from pathlib import Path
    result = th.connected(tmp_path)
    launcher = Path(__file__).parents[1] / 'scripts' / 'aot_host_launch.py'
    # It runs the command through a shell that stays in between, as dash does on Ubuntu.
    parent = ('import os, subprocess, sys; p = subprocess.run(sys.argv[1], shell=True, input=sys.argv[2].encode(), '
              'capture_output=True, env={**os.environ, "CLAUDE_PID": str(os.getpid())}); '
              'print(p.returncode, p.stderr.decode().replace("\\n", " "), flush=True); sys.stdin.read()')
    argv = [sys.executable, str(launcher), 'wake', '--host', 'claude', '--duration', '90']
    command = subprocess.list2cmdline(argv) if compat.WINDOWS else shlex.join(argv) + '; exit $?'

    def start(name):
        payload = json.dumps({'session_id': name, 'cwd': result['project_dir']})
        return subprocess.Popen([sys.executable, '-c', parent, command, payload], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True,
                                env={**th.clean_env(), 'CLAUDE_PROJECT_DIR': result['project_dir']})

    def registered(name):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                with sqlite3.connect(Path(result['state_dir']) / 'state.sqlite3') as db:
                    if db.execute('SELECT 1 FROM push_sessions WHERE session=?', (name,)).fetchone():
                        return
            except sqlite3.OperationalError:
                pass
            time.sleep(0.1)
        pytest.fail(f'{name} never registered: ' + th.wake_log_text(result))
    main = start('main')
    side = None
    try:
        registered('main')
        side = start('side')
        registered('side')
        th.fake_message(result['state_dir'], 'for the main session')
        # Claude Code stays open after its hook ends, so the role stays with it.
        line = main.stdout.readline()
        assert line.startswith('2 ') and '1 new Telegram message' in line
        time.sleep(12)  # longer than one wait on the collector
        # The side session's waiter ends only because the test retires it.
        th.retire(result, 'side', side)
        assert 'replaced' in th.wake_log_text(result).splitlines()[-1]
    finally:
        for process in (main, side):
            if process is not None and process.poll() is None:
                process.kill()
                process.communicate()


def test_only_claude_code_is_named_by_claude_pid(monkeypatch):
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location('aot_launcher', Path(__file__).parents[1] / 'scripts' / 'aot_host_launch.py')
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    monkeypatch.setenv('CLAUDE_PID', '4242')
    assert launcher._host_pid(['aot', 'wake', '--host', 'claude']) == '4242'
    # A Codex started from a Claude Code shell inherits the variable.
    assert launcher._host_pid(['aot', 'hook', '--host', 'codex']) == str(os.getppid())
    monkeypatch.setenv('CLAUDE_PID', 'x')
    assert launcher._host_pid(['aot', 'wake', '--host', 'claude']) == str(os.getppid())
