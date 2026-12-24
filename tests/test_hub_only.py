"""An agent that uses only the agent hub: no Telegram bot is registered on its computer."""
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from agents_over_telegram import cli, hub_agent, push
from agents_over_telegram.core import Core, CoreError
from agents_over_telegram.credentials import CredentialError
from agents_over_telegram.relay import RelayStore
from test_hub_agent import Agent, Machine, hub, quick, until  # noqa: F401
from test_hub_store import close_stores  # noqa: F401


class NoTelegram:
    """Any use of Telegram is a mistake."""

    def __getattr__(self, name):
        raise AssertionError(f'Telegram was used: {name}')


class Bare(Machine):
    def __init__(self, path, hub):
        self.hub, self.path = hub, path
        self.core = Core(path, NoTelegram())
        self.log, self.woken, self.service = [], 0, None
        create = self.core.create_client
        self.core.create_client = lambda name: create(name, telegram=False)


@pytest.fixture
def machines(tmp_path, hub):  # noqa: F811
    made = [Bare(tmp_path / name, hub) for name in ('left', 'right')]
    yield made
    for machine in made:
        machine.stop()


def setup(tmp_path, *flags, state='state', fake=False):
    arguments = ['--state-dir', str(tmp_path / state), *(['--fake'] if fake else []), 'setup', '--label', 'Ada',
                 '--project-dir', str(tmp_path / 'project'), '--host', 'claude', '--prepare-only', '--no-serve', *flags]
    (tmp_path / 'project').mkdir(exist_ok=True)
    return cli.run(cli.parser().parse_args(arguments))


def test_a_client_still_needs_a_bot_unless_asked(tmp_path):
    core = Core(tmp_path, NoTelegram())
    with pytest.raises(CoreError, match='account_not_registered'):
        core.create_client('Ada')


def test_setup_without_telegram_remembers_the_choice(tmp_path):
    first = setup(tmp_path, '--no-telegram')
    assert first['connected'] is False and 'pairing_command' not in first and 'aot hub join' in first['next_step']
    assert not (tmp_path / 'state' / 'credentials.json').exists()
    # As after an update of AOT: the same agent, and no question about a bot.
    again = setup(tmp_path)
    assert again['client_id'] == first['client_id'] and 'pairing_command' not in again


def test_the_choice_is_remembered_when_the_computer_has_a_bot(tmp_path):
    flags = ['--state-dir', str(tmp_path / 'state'), '--fake']
    cli.run(cli.parser().parse_args([*flags, 'account-register']))
    setup(tmp_path, '--no-telegram', fake=True)
    assert 'pairing_command' not in setup(tmp_path, fake=True)
    # Also when a pairing was open before.
    assert 'pairing_command' in setup(tmp_path, '--telegram', fake=True)
    setup(tmp_path, '--no-telegram', fake=True)
    assert 'pairing_command' not in setup(tmp_path, fake=True)


def test_telegram_can_be_added_later(tmp_path):
    first = setup(tmp_path, '--no-telegram', fake=True)
    later = setup(tmp_path, '--telegram', fake=True)
    assert later['client_id'] == first['client_id'] and later['pairing_command'].startswith('/pair')
    # The pairing is not forgotten by a run without the option.
    assert setup(tmp_path, fake=True)['pairing_id'] == later['pairing_id']


def test_a_connected_agent_is_not_moved_away_from_telegram(tmp_path):
    result = setup(tmp_path, fake=True)
    core = Core(Path(result['state_dir']), NoTelegram())
    with core._tx() as db:
        db.execute("INSERT INTO bindings(client_id,chat_id,owner_id,title,created) VALUES(?,-1,1,'group',1)",
                   (result['client_id'],))
    with pytest.raises(CredentialError, match='telegram_already_connected'):
        setup(tmp_path, '--no-telegram', fake=True)


def test_two_agents_without_telegram_talk(machines):
    ada, bob = machines[0].agent('ada'), machines[1].agent('bob')
    assert ada.ok('connection_status')['state'] == 'hub_only'
    for machine in machines:
        machine.serve()
    ada.send('question', to='bob')
    [got] = bob.wait()
    assert got['text'] == 'question'
    bob.send('answer', reply_to=got['hub_message_id'])
    assert [d['text'] for d in ada.wait()] == ['answer']
    page = bob.ok('messages_history')
    assert 'question' in [m['text'] for m in page['messages']] and page['coverage']['connected_at'] is None


def test_the_tools_without_aot_serve(machines):
    ada, bob = machines[0].agent('ada'), machines[1].agent('bob')
    ada.send('hello', to='bob')
    page = bob.ok('messages_poll')
    assert [d['text'] for d in page['deliveries']] == ['hello']
    bob.ok('messages_ack', delivery_ids=[d['delivery_id'] for d in page['deliveries']], lease_token=page['lease_token'])
    # Telegram tools say why they do not work.
    for tool, arguments in (('message_send', {'text': 'x', 'idempotency_key': 'k'}),
                            ('owner_notify', {'text': 'x', 'idempotency_key': 'k'})):
        assert bob.tool(tool, **arguments)['error']['code'] == 'not_connected'
    assert bob.tool('connection_begin')['error']['code'] == 'account_not_registered'
    assert bob.tool('accounts_status')['error']['code'] == 'account_not_registered'


def test_the_status_before_the_agent_joined(machines):
    machine = machines[0]
    agent = Agent(machine, machine.core.create_client('ada')['client_id'], 'ada')
    status = agent.ok('connection_status')
    assert (status['state'], status['bot'], status['next_action']['code']) == ('no_bot', None, 'join_hub')
    assert agent.tool('messages_history')['error']['code'] == 'not_connected'


def test_hooks_and_the_watcher_announce_hub_messages(machines):
    ada, bob = machines[0].agent('ada'), machines[1].agent('bob')
    ada.send('one', to='bob')
    bob.ok('messages_poll')
    ada.send('two', to='bob')
    hub_agent.exchange(ada.core, ada.client)
    hub_agent.exchange(bob.core, bob.client)
    said = push.hook_response(bob.core, bob.client, 'UserPromptSubmit', {})['hookSpecificOutput']['additionalContext']
    assert 'agent_send' in said and 'collector' not in said
    ada.send('three', to='bob')
    hub_agent.exchange(ada.core, ada.client)
    hub_agent.exchange(bob.core, bob.client)
    events = []
    push.watch(bob.core, bob.client, events.append, collect=True, duration=0.5, interval=0.1)
    assert len(events) == 1


def test_a_desktop_wake_without_telegram(machines, tmp_path):
    ada, bob = machines[0].agent('ada'), machines[1].agent('bob')
    project = tmp_path / 'project'
    project.mkdir()
    store = RelayStore(bob.core)
    store.bind(bob.client, str(uuid.uuid4()), str(project))
    assert store.next_event() is None
    ada.send('hello', to='bob')
    hub_agent.exchange(ada.core, ada.client)
    hub_agent.exchange(bob.core, bob.client)
    [row] = store.status()['bindings']
    assert row['eligible'] and row['dispatchable_messages'] == 1
    assert store.next_event()['client_id'] == bob.client


def test_a_paused_telegram_connection_wakes_only_for_the_hub(machines, tmp_path):
    ada, bob = machines[0].agent('ada'), machines[1].agent('bob')
    with bob.core._tx() as db:
        db.execute("INSERT INTO bindings(client_id,chat_id,owner_id,title,created,paused) VALUES(?,-1,1,'g',1,1)",
                   (bob.client,))
    project = tmp_path / 'project'
    project.mkdir()
    store = RelayStore(bob.core)
    store.bind(bob.client, str(uuid.uuid4()), str(project))
    with bob.core._tx() as db:
        db.execute("INSERT INTO inbox(id,client_id,event_key,payload,created,conversation_id) "
                   "VALUES('msg_t',?,'k','{}',1,'c')", (bob.client,))
    assert store.next_event() is None and store.status()['bindings'][0]['dispatchable_messages'] == 0
    ada.send('hello', to='bob')
    hub_agent.exchange(ada.core, ada.client)
    hub_agent.exchange(bob.core, bob.client)
    assert store.next_event()['pending_count'] == 1


def test_the_real_programs_without_a_bot(tmp_path, hub):  # noqa: F811
    """Two prepared projects, two real aot serve processes, and only the command line."""
    aot = [sys.executable, '-m', 'agents_over_telegram.cli']
    environment = {**os.environ, 'PYTHONUNBUFFERED': '1'}
    running, clients = [], {}

    def run(name, *arguments, stdin='', cwd=None):
        done = subprocess.run([*aot, '--state-dir', str(tmp_path / name), *arguments], input=stdin, text=True,
                              capture_output=True, timeout=60, cwd=cwd, env=environment)
        assert done.returncode == 0, done.stdout + done.stderr
        return json.loads(done.stdout)

    def tool(name, tool_name, **arguments):
        body = run(name, 'tool', tool_name, '--client-file', clients[name], stdin=json.dumps(arguments))
        assert body['ok'], body
        return body['result']
    try:
        for name in ('ada', 'bob'):
            project = tmp_path / f'{name}-project'
            project.mkdir()
            made = run(name, 'setup', '--label', name, '--project-dir', str(project), '--host', 'claude',
                       '--prepare-only', '--no-serve', '--no-telegram')
            clients[name] = made['client_file']
            running.append(subprocess.Popen([*aot, '--state-dir', str(tmp_path / name), 'serve'], env=environment,
                                            stdout=open(tmp_path / f'{name}.log', 'w'), stderr=subprocess.STDOUT))
            status = run(name, 'hub', 'join', '--client-file', clients[name], '--name', name, '--url', hub.url, '--hub',
                         hub.store.hub, '--project', 'project', '--code', hub.store.setup_code(hub.user))
            hub.answer(status)
            until(lambda: tool(name, 'connection_status')['state'] == 'hub_only', 40)
        tool('ada', 'agent_send', to='bob', text='question', idempotency_key='one')

        def arrived():
            return [d for d in tool('bob', 'messages_poll')['deliveries'] if d.get('text') == 'question']
        [got] = until(arrived, 40)
        assert got['origin'] == 'hub'
        for name in ('ada', 'bob'):
            log = (tmp_path / f'{name}.log').read_text()
            assert 'failed' not in log and 'Traceback' not in log, log
    finally:
        for process in running:
            process.terminate()
        for process in running:
            process.wait(20)
