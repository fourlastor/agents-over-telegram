"""Agents use the relay for hooks, inbox claims, tool calls and startup, and open the database only without one."""
import argparse
import json
import socket
from pathlib import Path

import pytest

from agents_over_telegram import cli, hosts, mcp_server, push, relay_api
from agents_over_telegram.core import Core, CoreError
from agents_over_telegram.transport import make_transport
from test_hosts import connected, receive

pytestmark = pytest.mark.skipif(not hasattr(socket, 'AF_UNIX'), reason='needs Unix sockets')


@pytest.fixture
def project(tmp_path, monkeypatch):
    result = connected(tmp_path)
    state = Path(result['state_dir'])
    core = Core(state, make_transport(state, fake=True), recover_sends=False)
    relay = relay_api.Relay(core, state)
    relay.start()
    yield result, relay
    relay.stop()


def no_local_database(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError('an agent opened the database although a relay answers')
    monkeypatch.setattr(hosts, 'Core', refuse, raising=False)
    monkeypatch.setattr('agents_over_telegram.core.Core.__init__', refuse)


def secret(result):
    return json.loads(Path(result['client_file']).read_text(encoding='utf-8'))['client_secret']


def test_a_hook_is_answered_by_the_relay(project, monkeypatch):
    result, relay = project
    receive(result, 'hello from the group')
    no_local_database(monkeypatch)
    args = argparse.Namespace(host='claude', project_dir=result['project_dir'], collect_interval=0)
    answer = hosts.hook_answer(args, json.dumps({'hook_event_name': 'UserPromptSubmit', 'prompt': 'private'}))
    assert '1 new Telegram message' in answer['hookSpecificOutput']['additionalContext']


def test_only_the_fields_the_hook_needs_reach_the_relay(project, monkeypatch):
    result, relay = project
    seen = []
    original = relay._node_op
    monkeypatch.setattr(relay, '_node_op', lambda op, client_id, request: seen.append(request) or
                        original(op, client_id, request))
    hosts._relayed_hook(Path(result['state_dir']), Path(result['client_file']), 'PostToolUse',
                        {'tool_name': 'Bash', 'tool_input': {'command': 'cat secrets'}, 'prompt': 'private'})
    assert seen[0]['payload'] == {'tool_name': 'Bash'}


def test_a_waiter_claims_through_the_relay(project, monkeypatch):
    result, relay = project
    receive(result, 'hello')
    node = relay_api.Node(result['state_dir'], secret(result))
    opened = []
    core = relay_api.LazyCore(lambda: opened.append(1))
    events = []
    rounds = [0]

    def keep_running():
        rounds[0] += 1
        return rounds[0] <= 2
    push.watch(core, json.loads(Path(result['client_file']).read_text(encoding='utf-8'))['client_id'],
               events.append, collect=True, duration=0, keep_running=keep_running, remote=node)
    assert [e['type'] for e in events] == ['telegram_messages'] and opened == []


def test_a_relay_that_predates_an_operation_counts_as_unavailable(project, monkeypatch):
    result, relay = project
    monkeypatch.setattr(relay, '_node_op', lambda op, client_id, request: {
        'protocol': relay_api.PROTOCOL, 'ok': False, 'error': 'bad_request'})
    with pytest.raises(relay_api.Unavailable):
        relay_api.Node(result['state_dir'], secret(result)).claim('watch')


def test_a_revoked_client_hears_it_from_the_relay(project):
    result, relay = project
    from agents_over_telegram.core import CoreError
    with pytest.raises(CoreError) as error:
        relay_api.Node(result['state_dir'], 'not-the-secret').claim('watch')
    assert error.value.code == 'authentication_failed'


def test_aot_tool_never_opens_the_database_with_a_relay(project, monkeypatch):
    result, relay = project
    no_local_database(monkeypatch)
    monkeypatch.chdir(result['project_dir'])
    monkeypatch.setattr(cli, '_tool_arguments', lambda: {})
    body = cli.run(cli.parser().parse_args(['--state-dir', result['state_dir'], '--fake', 'tool', 'connection_status',
                                            '--client-file', result['client_file']]))
    assert body['ok'] is True


def test_the_mcp_server_starts_without_opening_the_database(project, monkeypatch):
    result, relay = project
    no_local_database(monkeypatch)
    created = []
    monkeypatch.setattr(mcp_server, 'create_server', lambda core, client_id, client_file, forward=None, uses_hub=None:
                        created.append((core, client_id)) or object())

    async def capture(server):
        pass
    monkeypatch.setattr(mcp_server, '_run_stdio', capture)
    mcp_server.serve(result['state_dir'], result['client_file'], transport=object())
    core, client_id = created[0]
    assert core.opened is False and client_id == result['client_id']


def test_without_a_relay_agents_still_work_locally(tmp_path):
    result = connected(tmp_path)
    receive(result, 'hello')
    args = argparse.Namespace(host='claude', project_dir=result['project_dir'], collect_interval=0)
    answer = hosts.hook_answer(args, json.dumps({'hook_event_name': 'UserPromptSubmit'}))
    assert '1 new Telegram message' in answer['hookSpecificOutput']['additionalContext']


def test_a_lost_claim_is_announced_not_claimed_again(project, monkeypatch):
    result, relay = project
    receive(result, 'hello')
    node = relay_api.Node(result['state_dir'], secret(result))
    # The relay claims, then the answer is lost on the way back.
    original = relay._node_op

    def claim_then_lose(op, client_id, request):
        original(op, client_id, request)
        return None
    monkeypatch.setattr(relay, '_node_op', claim_then_lose)
    opened = []
    core = relay_api.LazyCore(lambda: opened.append(1))
    events, rounds = [], [0]

    def keep_running():
        rounds[0] += 1
        return rounds[0] <= 1
    monkeypatch.setattr(node, 'prepare_watch', lambda announce_backlog, listener=None: None)
    push.watch(core, result['client_id'], events.append, collect=True, duration=0, keep_running=keep_running,
               remote=node)
    assert events == [push.LOST_CLAIM_EVENT] and opened == []


def test_a_lost_hook_answer_is_not_redone_locally(project, monkeypatch):
    result, relay = project
    monkeypatch.setattr(relay_api, '_request', lambda state, request, timeout: None)
    no_local_database(monkeypatch)
    assert hosts._relayed_hook(Path(result['state_dir']), Path(result['client_file']), 'UserPromptSubmit', {}) is None


def test_hooks_and_claims_give_up_quickly():
    assert relay_api.NODE_TIMEOUT <= 5


def test_waits_have_their_own_slots(project):
    result, relay = project
    for _ in range(relay_api.MAX_ACTIVE):
        relay.active.acquire()
    try:
        # Calls are busy, but a wait still gets through.
        assert relay_api.Waiter(result['state_dir'], secret(result))(0.1) is True
    finally:
        for _ in range(relay_api.MAX_ACTIVE):
            relay.active.release()


def test_a_lost_setup_answer_keeps_the_waiter_running(project, monkeypatch):
    result, relay = project
    node = relay_api.Node(result['state_dir'], secret(result))

    def lost(announce_backlog, listener=None):
        raise relay_api.Lost('watch_prepare')
    monkeypatch.setattr(node, 'prepare_watch', lost)
    state = Path(result['state_dir'])
    core = relay_api.LazyCore(lambda: Core(state, make_transport(state, fake=True), recover_sends=False))
    rounds = [0]

    def keep_running():
        rounds[0] += 1
        return rounds[0] <= 1
    outcome = push.watch(core, result['client_id'], lambda e: None, collect=False, duration=0,
                         keep_running=keep_running, remote=node)
    assert outcome['reason'] == 'parent_exited'


def test_the_lost_claim_notice_is_sent_once_until_a_claim_succeeds(project, monkeypatch):
    result, relay = project
    node = relay_api.Node(result['state_dir'], secret(result))
    monkeypatch.setattr(node, 'prepare_watch', lambda announce_backlog, listener=None: None)
    monkeypatch.setattr(node, 'wait', lambda timeout: True)
    outcomes = iter(['lost', 'lost', None, 'lost'])

    def claim(surface, listener=None):
        outcome = next(outcomes)
        if outcome == 'lost':
            raise relay_api.Lost('claim')
        return outcome
    monkeypatch.setattr(node, 'claim', claim)
    monkeypatch.setattr(node, 'status', lambda: {'pending_messages': 1})
    events, rounds = [], [0]

    def keep_running():
        rounds[0] += 1
        return rounds[0] <= 4
    push.watch(relay_api.LazyCore(lambda: None), result['client_id'], events.append, duration=0,
               keep_running=keep_running, remote=node)
    assert events == [push.LOST_CLAIM_EVENT, push.LOST_CLAIM_EVENT]


def test_a_lost_claim_wakes_nobody_when_nothing_is_pending(project, monkeypatch):
    # A slow relay loses claim answers. Each new waiter used to announce at
    # once, so every turn end woke the agent again for nothing.
    result, relay = project
    node = relay_api.Node(result['state_dir'], secret(result))
    monkeypatch.setattr(node, 'prepare_watch', lambda announce_backlog, listener=None: None)
    monkeypatch.setattr(node, 'wait', lambda timeout: True)

    def lost(surface, listener=None):
        raise relay_api.Lost('claim')
    monkeypatch.setattr(node, 'claim', lost)
    answers = iter([relay_api.Unavailable('no_relay'), 'no_answer', {'pending_messages': 0},
                    {'pending_messages': 2}])
    asked = []

    def status():
        asked.append(1)
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        if answer == 'no_answer':
            raise CoreError('relay_no_answer')
        return answer
    monkeypatch.setattr(node, 'status', status)
    events, rounds = [], [0]

    def keep_running():
        rounds[0] += 1
        return rounds[0] <= 4
    push.watch(relay_api.LazyCore(lambda: None), result['client_id'], events.append, duration=0,
               keep_running=keep_running, remote=node)
    # Unanswered checks are retried; an answer of 0 wakes nobody; the next
    # lost claim with work waiting does.
    assert len(asked) == 4
    assert events == [push.LOST_CLAIM_EVENT]


def test_sessions_that_share_a_connection_each_get_a_relayed_notice(project):
    result, relay = project
    receive(result, 'hello')
    node = relay_api.Node(result['state_dir'], secret(result))
    side = hosts.wake_key(result['client_id'], 'side-session')
    main = hosts.wake_key(result['client_id'], 'main-session')
    node.prepare_watch(True, side)
    assert node.claim('watch', side)['new'] == 1
    assert node.claim('watch', side) is None
    assert node.claim('watch', main)['new'] == 1


def test_a_hook_names_its_own_session_and_never_the_host_input_s():
    payload = hosts._with_listener({'session_id': 'abc', 'listener': 'f' * 24, 'tool_name': 'Bash'}, 'agent_1', 'abc')
    assert payload['listener'] == hosts.wake_key('agent_1', 'abc') and payload['tool_name'] == 'Bash'
    assert 'listener' not in hosts._with_listener({'listener': 'f' * 24}, 'agent_1', None)
