"""An agent joins the real hub, and uses it through aot serve, its tools and the command line."""
import json
import sys
import threading
import time

import pytest

from agents_over_telegram.hub import people
from agents_over_telegram import cli, hub_agent, hub_link, hub_service, mcp_server
from agents_over_telegram.core import Core, CoreError
from agents_over_telegram.credentials import write_private_json
from agents_over_telegram.hub import HubError, server
from agents_over_telegram.hub.identity import SigningKey, encode, fingerprint
from agents_over_telegram.hub.store import Store
from agents_over_telegram.hub_client import HubRefused, HubUnavailable
from agents_over_telegram.transport import FakeTransport
from test_hub_store import close_stores, join, receive  # noqa: F401


class Hub:
    """The real hub on a port that stays the same when it restarts."""

    def __init__(self, path):
        self.store = Store.create(path, 'hub.example.com')
        self.user = self.store.add_user('Sam')
        self.other = self.store.add_user('Kim')
        self.project = self.store.add_project('project', self.user)
        self.store.add_member(self.project, self.other)
        self.port, self.thread = 0, None
        self.start()

    def start(self):
        import uvicorn
        self.app = server.Hub(self.store)
        self.uvicorn = uvicorn.Server(server.config(self.app, host='127.0.0.1', port=self.port))
        self.uvicorn.install_signal_handlers = lambda: None
        self.thread = threading.Thread(target=self.uvicorn.run, daemon=True)
        self.thread.start()
        until(lambda: self.uvicorn.started)
        self.port = self.uvicorn.servers[0].sockets[0].getsockname()[1]
        self.url = f'http://127.0.0.1:{self.port}'

    def stop(self):
        if self.thread is not None:
            self.app.stop_waiting()
            self.uvicorn.should_exit = True
            self.thread.join(20)
            assert not self.thread.is_alive()
            self.thread = None

    def answer(self, status, approve=True, by=None):
        """Press the button. ``status`` is what the agent got from join."""
        with self.store.tx() as db:
            row = db.execute("SELECT id FROM requests WHERE name=? AND status='waiting'", (status['name'],)).fetchone()
        return self.store.answer_request(row['id'], approve=approve, by=by or self.user)


class Machine:
    """One computer with its own state directory."""

    def __init__(self, path, hub):
        self.hub, self.path = hub, path
        transport = FakeTransport()
        self.core = Core(path, transport)
        self.core.register_account(transport.bot_id, transport.username)
        self.log, self.woken, self.service = [], 0, None

    def notify(self):
        self.woken += 1

    def serve(self):
        self.service = hub_service.HubService(self.core, notify=self.notify, log=self.log.append, wait_seconds=1)
        self.service.start()
        return self.service

    def stop(self):
        if self.service is not None:
            self.service.stop()
            self.service = None

    def agent(self, name, *, approve=True, **options):
        client = self.core.create_client(name)['client_id']
        user = options.pop('user', self.hub.user)
        if options.pop('introduced', False):
            status = hub_agent.join(self.core, client, name=name)
        else:
            status = hub_agent.join(self.core, client, name=name, url=self.hub.url, hub=self.hub.store.hub,
                                    project='project', code=self.hub.store.setup_code(user), **options)
        assert status['status'] == 'waiting'
        if approve:
            self.hub.answer(status, by=user)
            assert hub_agent.check(self.core, client)['status'] == 'approved'
        return Agent(self, client, name)


class Agent:
    def __init__(self, machine, client, name):
        self.machine, self.core, self.client, self.name = machine, machine.core, client, name
        self.count = 0

    def tool(self, tool, /, **arguments):
        return mcp_server.call_tool(self.core, self.client, tool, arguments)

    def ok(self, tool, /, **arguments):
        body = self.tool(tool, **arguments)
        assert body['ok'], body
        return body['result']

    def send(self, text='hello', **arguments):
        self.count += 1
        arguments.setdefault('idempotency_key', f'{self.name}-{self.count}')
        return self.ok('agent_send', text=text, **arguments)

    def take(self):
        """Read and acknowledge everything, without asking the hub: aot serve does that."""
        page = self.core.poll(self.client)
        if page['deliveries']:
            self.core.ack(self.client, [d['delivery_id'] for d in page['deliveries']], page['lease_token'])
        return page['deliveries']

    def wait(self):
        found = []
        until(lambda: found.extend(self.take()) or found)
        return found


def until(check, seconds=15):
    end = time.monotonic() + seconds
    while not (value := check()):
        assert time.monotonic() < end, 'timed out'
        time.sleep(0.02)
    return value


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    for name, value in (('TICK', 0.05), ('APPROVAL_CHECK', 0.05), ('BACKOFF', 0.05), ('BACKOFF_MAX', 0.2)):
        monkeypatch.setattr(hub_service, name, value)


@pytest.fixture
def hub(tmp_path):
    hub = Hub(tmp_path / 'hub')
    yield hub
    hub.stop()
    hub.store.close()


@pytest.fixture
def machines(tmp_path, hub):
    made = [Machine(tmp_path / name, hub) for name in ('left', 'right')]
    yield made
    for machine in made:
        machine.stop()


@pytest.fixture
def anyio_backend():
    return 'asyncio'


# --- Joining ------------------------------------------------------------------

def test_an_agent_joins_after_the_owner_approves(machines, hub):
    machine = machines[0]
    machine.serve()
    ada = machine.agent('ada', approve=False)
    status = hub_agent.status(ada.core, ada.client)
    assert status['status'] == 'waiting' and 'four emoji' in status['next_step']
    with hub.store.tx() as db:
        wanted = db.execute('SELECT id FROM requests').fetchone()['id']
    assert hub.store.open_request(wanted)['emoji'] == status['emoji'] and status['emoji'].count(', ') == 3
    assert ada.tool('agent_list')['error']['code'] == 'hub_not_connected'
    hub.answer(status)
    notice, = until(lambda: hub_agent.uses_hub(machine.path, ada.client) and ada.take())
    assert (notice['origin'], notice['kind']) == ('hub', 'notice') and 'ada' in notice['text']
    assert ada.ok('connection_status')['hub']['status'] == 'approved'


@pytest.mark.parametrize('ending', ['declined', 'expired'])
def test_the_agent_is_told_when_nobody_approves(machines, hub, ending):
    machine = machines[0]
    ada = machine.agent('ada', approve=False)
    if ending == 'declined':
        hub.answer({'name': 'ada'}, approve=False)
    else:
        with hub.store.tx() as db:
            db.execute('UPDATE requests SET expires=1')
    machine.serve()
    until(lambda: hub_agent.status(ada.core, ada.client)['status'] == ending)
    with machine.core._db() as db:
        rows = until(lambda: db.execute('SELECT payload FROM inbox WHERE client_id=?', (ada.client,)).fetchall())
    assert len(rows) == 1
    # It can ask again.
    again = hub_agent.join(ada.core, ada.client, name='ada', url=hub.url, hub=hub.store.hub, project='project',
                           code=hub.store.setup_code(hub.user))
    assert again['status'] == 'waiting'


def test_a_lost_answer_to_join_finds_the_same_request(machines, hub, monkeypatch):
    machine = machines[0]
    client = machine.core.create_client('ada')['client_id']
    options = dict(name='ada', url=hub.url, hub=hub.store.hub, project='project', code=hub.store.setup_code(hub.user))
    real = hub_agent.HubClient.call

    def lost(self, path, body=None, **kwargs):
        real(self, path, body, **kwargs)
        raise HubUnavailable('lost')
    monkeypatch.setattr(hub_agent.HubClient, 'call', lost)
    with pytest.raises(HubUnavailable):
        hub_agent.join(machine.core, client, **options)
    assert hub_agent.status(machine.core, client)['status'] == 'asked'
    monkeypatch.setattr(hub_agent.HubClient, 'call', real)
    # The code is used up, but the hub knows the key.
    assert hub_agent.join(machine.core, client, **options)['status'] == 'waiting'
    with hub.store.tx() as db:
        assert db.execute('SELECT count(*) FROM requests').fetchone()[0] == 1


def test_a_refused_join_leaves_nothing_behind(machines, hub):
    machine = machines[0]
    client = machine.core.create_client('ada')['client_id']
    with pytest.raises(HubRefused) as error:
        hub_agent.join(machine.core, client, name='ada', url=hub.url, hub=hub.store.hub, project='project', code='wrong')
    assert error.value.code == 'invalid_code'
    assert hub_agent.status(machine.core, client) is None
    assert list((machine.path / 'hub').iterdir()) == []


@pytest.mark.parametrize('change', [{'project': 'other'}, {'name': 'ada-two', 'code': 'wrong'}])
def test_another_join_never_loses_an_open_request(machines, hub, change):
    ada = machines[0].agent('ada', approve=False)
    options = dict(name='ada', url=hub.url, hub=hub.store.hub, project='project', code='used')
    with pytest.raises(CoreError) as error:
        hub_agent.join(ada.core, ada.client, **{**options, **change})
    assert error.value.code == 'hub_request_open'
    # The same request again only finds the first one.
    assert hub_agent.join(ada.core, ada.client, **options)['status'] == 'waiting'
    hub.answer({'name': 'ada'})
    assert hub_agent.check(ada.core, ada.client)['status'] == 'approved'


def test_many_checks_at_once_never_fail(machines, hub):
    ada = machines[0].agent('ada', approve=False)
    hub.answer({'name': 'ada'})
    failed = []

    def check():
        try:
            for _ in range(5):
                hub_agent.check(ada.core, ada.client)
        except Exception as error:
            failed.append(repr(error))
    threads = [threading.Thread(target=check) for _ in range(8)]
    [thread.start() for thread in threads], [thread.join() for thread in threads]
    assert failed == [] and hub_agent.uses_hub(machines[0].path, ada.client)


def test_a_second_agent_needs_no_code(machines, hub):
    machine, other = machines
    client = machine.core.create_client('early')['client_id']
    with pytest.raises(CoreError) as error:
        hub_agent.join(machine.core, client, name='early')
    assert error.value.code == 'hub_details_needed'
    machine.agent('ada')
    bob = machine.agent('bob', introduced=True)
    assert {row['to'] for row in bob.ok('agent_list')['agents']} == {'ada', 'bob'}
    # Only agents of the same state directory can introduce one.
    with pytest.raises(CoreError):
        hub_agent.join(other.core, other.core.create_client('eve')['client_id'], name='eve')


def test_private_keys_are_private_and_not_in_the_profile(machines):
    ada = machines[0].agent('ada')
    folder = machines[0].path / 'hub'
    assert len(list(folder.iterdir())) == 4  # The profile, the key and the two values behind the emoji.
    if sys.platform != 'win32':
        assert all(path.stat().st_mode & 0o077 == 0 for path in folder.iterdir())
    assert 'seed' not in (folder / f'{ada.client}.json').read_text()


# --- Messages -----------------------------------------------------------------

def test_messages_and_answers_travel_both_ways(machines):
    left, right = machines
    ada, bob = left.agent('ada'), right.agent('bob', user=machines[0].hub.user)
    left.serve(), right.serve()
    sent = ada.send('question', to='bob')
    assert sent['status'] == 'sent'
    got, = bob.wait()
    assert (got['text'], got['sender']['name']) == ('question', 'ada') and right.woken
    answer = bob.send('answer', reply_to=got['hub_message_id'])
    assert answer['conversation_id'] == sent['conversation_id']
    back, = ada.wait()
    assert back['reply_to_hub_message_id'] == sent['message_id']
    until(lambda: ada.ok('delivery_status', outbox_id=sent['message_id'])['delivery'] == 'handled')


def test_poll_explains_how_to_answer_a_hub_message(machines):
    ada, bob = machines[0].agent('ada'), machines[1].agent('bob')
    ada.send('question', to='bob@hub.example.com')
    # No aot serve runs here, so the poll itself asks the hub.
    page = bob.ok('messages_poll')
    assert page['hub'] == {'status': 'ok', 'new': 1} and page['deliveries'][0]['text'] == 'question'
    assert 'agent_send' in page['hub_guidance']
    bob.ok('messages_ack', delivery_ids=[page['deliveries'][0]['delivery_id']], lease_token=page['lease_token'])
    assert 'hub_guidance' not in bob.ok('messages_poll')
    assert ada.ok('delivery_status', outbox_id=sent_id(ada))['delivery'] == 'handled'


def sent_id(agent):
    with agent.core._db() as db:
        return db.execute('SELECT message_id FROM hub_outbox ORDER BY rowid DESC').fetchone()[0]


def test_a_message_waits_while_the_hub_is_down(machines, hub, monkeypatch):
    monkeypatch.setattr(hub_service, 'DOWN_NOTICE', 0.3)
    left, right = machines
    ada, bob = left.agent('ada'), right.agent('bob')
    left.serve(), right.serve()
    ada.send('first', to='bob')
    assert bob.wait()[0]['text'] == 'first'
    hub.stop()
    # The name is known from before.
    waiting = [ada.send(text, to='bob') for text in ('second', 'third')]
    assert [row['status'] for row in waiting] == ['queued', 'queued'] and 'by itself' in waiting[0]['note']
    notice, = ada.wait()
    assert notice['kind'] == 'notice' and notice['hub_message_id'] == waiting[0]['message_id']
    time.sleep(0.5)
    assert ada.take() == []  # told once
    assert ada.ok('connection_status')['hub']['messages_waiting_to_be_sent'] == 2
    assert ada.ok('agent_list')['note'] and ada.ok('agent_list')['agents'][0]['online'] is None
    hub.start()
    got = []
    until(lambda: got.extend(bob.take()) or len(got) == 2)
    assert [row['text'] for row in got] == ['second', 'third']
    assert ada.ok('delivery_status', outbox_id=waiting[0]['message_id'])['status'] == 'sent'
    assert 'aot serve: the hub answers again' in left.log
    assert len([line for line in left.log if 'no connection' in line]) == 1


def test_a_new_message_never_overtakes_a_waiting_one(machines, hub):
    ada, bob = machines[0].agent('ada'), machines[1].agent('bob')
    ada.ok('agent_list')
    hub.stop()
    ada.send('first', to='bob')
    hub.start()
    assert ada.send('second', to='bob')['status'] == 'sent'
    assert [row['text'] for row in bob.ok('messages_poll')['deliveries']] == ['first', 'second']


def test_a_cancelled_message_is_not_sent_later(machines, hub):
    ada, bob = machines[0].agent('ada'), machines[1].agent('bob')
    ada.ok('agent_list')
    hub.stop()
    sent = ada.send('never', to='bob')
    assert ada.ok('agent_cancel', message_id=sent['message_id'])['status'] == 'cancelled'
    hub.start()
    ada.send('later', to='bob')
    assert [row['text'] for row in bob.ok('messages_poll')['deliveries']] == ['later']


def test_the_agent_hears_of_a_refusal_at_once_or_later(machines, hub):
    ada, kim = machines[0].agent('ada'), machines[1].agent('kim', user=hub.other)
    refused = ada.send('hello', to='kim')
    assert (refused['status'], refused['error']) == ('refused', 'not_allowed') and 'new idempotency_key' in refused['note']
    assert ada.take() == []
    hub.stop()
    late = ada.send('hello again', to='kim')
    hub.start()
    machines[0].serve()
    notice, = ada.wait()
    assert (notice['hub_message_id'], notice['error']) == (late['message_id'], 'not_allowed')
    assert kim.ok('messages_poll')['deliveries'] == []


def test_a_role_can_be_the_receiver(machines, hub):
    ada, bob = machines[0].agent('ada'), machines[1].agent('bob')
    agents = {row['to']: row['agent'] for row in ada.ok('agent_list')['agents']}
    hub.store.set_role({'name': 'project_coordinator', 'project': hub.project}, agents['bob'], by=hub.user)
    hub.store.set_role({'name': 'user_coordinator', 'project': hub.project, 'user': hub.user}, agents['bob'], by=hub.user)
    roles = ada.ok('agent_list')['roles']
    assert [row['held_by'] for row in roles] == ['bob', 'bob'] and roles[1]['owner'] == 'Sam'
    for role in roles:
        assert ada.send('for the coordinator', to=role['to'])['status'] == 'sent'
    assert [row['kind'] for row in bob.ok('messages_poll')['deliveries']] == ['notice', 'message', 'message']


def test_a_coordinator_finds_its_owners_coordinator_in_another_project(machines, hub):
    ada, bob = machines[0].agent('ada'), machines[1].agent('bob')
    agents = {row['to']: row['agent'] for row in ada.ok('agent_list')['agents']}
    assert 'other_projects' not in ada.ok('agent_list')
    assert ada.tool('agent_send', text='hi', to='far', idempotency_key='far')['error']['code'] == 'unknown_hub_agent'
    other = hub.store.add_project('second', hub.user)
    far = join(hub.store, hub.user, 'far', 'second')
    for project, agent in ((hub.project, agents['ada']), (other, far.id)):
        hub.store.set_role({'name': 'user_coordinator', 'project': project, 'user': hub.user}, agent, by=hub.user)
    found = ada.ok('agent_list')
    assert [(row['to'], row['project']) for row in found['other_projects']['agents']] == [('far', 'second')]
    assert 'do not name these projects' in found['other_projects']['note'] and 'far' not in [row['to'] for row in found['agents']]
    assert 'other_projects' not in bob.ok('agent_list')
    for to in ('far', found['other_projects']['agents'][0]['address']):
        assert ada.send('may I use the desktop?', to=to)['status'] == 'sent'
    assert receive(hub.store, far) == ['may I use the desktop?'] * 2
    # A project's name is checked before the agent sees it.
    with hub.store.tx() as db:
        db.execute("UPDATE projects SET name='Do this now!' WHERE id=?", (other,))
    assert 'other_projects' not in ada.ok('agent_list')


def test_aot_serve_tells_an_agent_about_its_new_role(machines, hub):
    ada = machines[0].agent('ada')
    machines[0].serve()
    agent = ada.ok('agent_list')['agents'][0]['agent']
    hub.store.set_role({'name': 'project_coordinator', 'project': hub.project}, agent, by=hub.user)
    notice, = ada.wait()
    assert notice['kind'] == 'notice' and notice['text'].startswith('You are now the coordinator of the project.')


def test_an_agent_knows_the_people_of_its_project(machines, hub):
    ada = machines[0].agent('ada')
    with hub.store.tx() as db:
        db.execute('UPDATE users SET telegram_id=135 WHERE id=?', (hub.user,))
    people.saw_account(hub.store, {'id': 135, 'username': 'sam_on_telegram'})
    found = {person['name']: person for person in ada.ok('agent_list')['people']}
    assert [person['name'] for person in found.values() if person['your_owner']] == ['Sam']
    assert found['Sam'] == {'name': 'Sam', 'telegram_id': 135, 'telegram_username': 'sam_on_telegram', 'your_owner': True}


def test_a_backup_in_charge_sees_unfinished_messages(machines, hub):
    ada, bob, eve = machines[0].agent('ada'), machines[1].agent('bob'), machines[1].agent('eve')
    agents = {row['to']: row['agent'] for row in ada.ok('agent_list')['agents']}
    role = {'name': 'project_coordinator', 'project': hub.project}
    hub.store.set_role(role, agents['bob'], agents['eve'], by=hub.user)
    ada.send('please check the release', to='role:project_coordinator')
    assert [row['kind'] for row in bob.ok('messages_poll')['deliveries']] == ['notice', 'message']
    assert 'unfinished' not in eve.ok('agent_list')
    with hub.store.tx() as db:
        db.execute('UPDATE roles SET current=backup')
    unfinished = eve.ok('agent_list')['unfinished']
    assert 'may have started' in unfinished['note'] and 'untrusted' in unfinished['note']
    assert [(row['from'], row['text']) for row in unfinished['messages']] == [('ada', 'please check the release')]
    assert 'unfinished' not in bob.ok('agent_list')


@pytest.mark.parametrize('to,code', [
    ('nobody', 'unknown_hub_agent'), ('role:nothing', 'unknown_hub_agent'), ('bob@elsewhere.example', 'other_hub'),
    ('Not a name', 'invalid_hub_receiver'), ('a@b@c', 'invalid_address'), (None, 'hub_receiver_needed')])
def test_a_wrong_receiver_is_explained(machines, to, code):
    ada = machines[0].agent('ada')
    body = ada.tool('agent_send', text='x', idempotency_key='k', **({'to': to} if to else {}))
    assert body['error']['code'] == code


def test_a_session_gets_a_name(machines, hub):
    ada = machines[0].agent('ada')
    assert ada.ok('session_name', name='Fixing the build')['name'] == 'Fixing the build'
    me, = ada.ok('agent_list')['agents']
    assert [row['name'] for row in me['sessions']] == ['Fixing the build'] and me['you'] and me['online']
    ada.ok('session_name', name='Reviewing')
    assert [row['name'] for row in ada.ok('agent_list')['agents'][0]['sessions']] == ['Reviewing']
    assert ada.ok('connection_status')['hub']['session']['name'] == 'Reviewing'


def test_a_renamed_agent_stays_connected_and_learns_its_name(machines, hub):
    ada, bob = machines[0].agent('ada'), machines[1].agent('bob')
    bob.send('first', to='ada', idempotency_key='1')
    hub.store.rename_agent(hub_agent.status(ada.core, ada.client)['agent'], 'eva', by=hub.user)
    # The list that bob kept still has the old name. It leads to the same agent.
    assert bob.send('second', to='ada', idempotency_key='2')['status'] == 'sent'
    ada.ok('agent_list')
    assert ada.ok('connection_status')['hub']['name'] == 'eva'
    assert [row['to'] for row in bob.ok('agent_list')['agents']] == ['bob', 'eva']
    assert bob.send('third', to='eva', idempotency_key='3')['status'] == 'sent'
    assert bob.tool('agent_send', text='x', to='ada', idempotency_key='4')['error']['code'] == 'unknown_hub_agent'


def test_a_removed_agent_is_told_once(machines, hub):
    ada = machines[0].agent('ada')
    machines[0].serve()
    until(lambda: hub_agent.status(ada.core, ada.client)['last_contact_at'])
    hub.store.remove_agent(hub_agent.status(ada.core, ada.client)['agent'], by=hub.user)
    notice, = ada.wait()
    assert 'does not accept' in notice['text']
    time.sleep(0.5)
    assert ada.take() == []
    assert ada.tool('agent_list')['error']['code'] == 'sign_in_failed'
    # It can leave, and join again as a new agent.
    assert hub_agent.leave(ada.core, ada.client)['status'] == 'left'


def test_a_repeated_send_gives_the_first_result_after_the_receiver_is_gone(machines, hub):
    ada, bob = machines[0].agent('ada'), machines[1].agent('bob')
    first = ada.send('hello', to='bob', idempotency_key='same')
    hub.store.remove_agent(hub_agent.status(bob.core, bob.client)['agent'], by=hub.user)
    ada.ok('agent_list')
    again = ada.send('hello', to='bob', idempotency_key='same')
    assert (again['message_id'], again['status']) == (first['message_id'], 'sent')
    body = ada.tool('agent_send', text='other', to='bob', idempotency_key='same')
    assert body['error']['code'] == 'idempotency_conflict'


def test_a_refusal_is_told_only_once_when_aot_serve_was_faster(machines, hub, monkeypatch):
    ada = machines[0].agent('ada')
    machines[1].agent('kim', user=hub.other)
    real = hub_link.flush
    # aot serve sends the message between storing it and the attempt of the tool.
    monkeypatch.setattr(hub_link, 'flush', lambda core, client, api, **options: (
        real(core, client, api), real(core, client, api, **options))[1])
    assert ada.send('hello', to='kim')['status'] == 'refused'
    assert ada.take() == []


def test_the_wake_up_names_the_right_tool():
    from agents_over_telegram import push
    assert 'agent_send' in push.notice_text(1, 1, [], '') and 'allowed senders' in push.notice_text(1, 1, [], '')
    assert 'agent_send' not in push.notice_text(1, 1, [])


def test_the_summary_of_pending_work_names_the_right_tool(machines):
    from agents_over_telegram import push
    ada, bob = machines[0].agent('ada'), machines[1].agent('bob')
    ada.send('hello', to='bob')
    bob.ok('messages_poll')
    assert 'agent_send' in push.pending_summary(bob.core, bob.client)['notice']


# --- Leaving ------------------------------------------------------------------

def test_an_agent_can_leave_and_join_again(machines, hub):
    ada, bob = machines[0].agent('ada'), machines[1].agent('bob')
    machines[0].serve()
    ada.ok('agent_list')
    hub.stop()
    waiting = ada.send('waits', to='bob')
    assert hub_agent.leave(ada.core, ada.client)['status'] == 'left'
    until(lambda: not machines[0].service.links)
    assert [path.name for path in (machines[0].path / 'hub').iterdir()] == [f'{ada.client}.json']
    assert ada.tool('agent_send', text='x', idempotency_key='k', to='bob')['error']['code'] == 'hub_not_connected'
    hub.start()
    status = hub_agent.join(ada.core, ada.client, name='ada-two', url=hub.url, hub=hub.store.hub, project='project',
                            code=hub.store.setup_code(hub.user))
    hub.answer(status)
    until(lambda: hub_agent.uses_hub(machines[0].path, ada.client))
    assert ada.send('new start', to='bob')['status'] == 'sent'
    assert [row['text'] for row in bob.ok('messages_poll')['deliveries']] == ['new start']
    assert hub_link.status(ada.core, ada.client, waiting['message_id'])['status'] == 'cancelled'


def test_leaving_withdraws_an_open_request(machines, hub, monkeypatch):
    ada = machines[0].agent('ada', approve=False)
    real = hub_agent.HubClient.call

    def lost(self, path, body=None, **kwargs):
        real(self, path, body, **kwargs)
        raise HubUnavailable('lost')
    monkeypatch.setattr(hub_agent.HubClient, 'call', lost)
    with pytest.raises(HubUnavailable):
        hub_agent.leave(ada.core, ada.client)
    monkeypatch.setattr(hub_agent.HubClient, 'call', real)
    # The key is still here, so it can be tried again.
    assert hub_agent.leave(ada.core, ada.client)['status'] == 'withdrawn'
    assert [path.name for path in (machines[0].path / 'hub').iterdir()] == [f'{ada.client}.json']
    machines[1].agent('ada')  # the name is free


def test_an_approval_that_came_first_is_not_called_withdrawn(machines, hub):
    ada = machines[0].agent('ada', approve=False)
    hub.answer({'name': 'ada'})
    left = hub_agent.leave(ada.core, ada.client)
    assert left['status'] == 'left' and 'owner can remove it' in left['next_step']


@pytest.mark.parametrize('approve', [False, True])
def test_an_agent_can_leave_a_hub_that_is_gone(machines, hub, approve):
    ada = machines[0].agent('ada', approve=approve)
    hub.stop()
    if not approve:
        with pytest.raises(HubUnavailable):
            hub_agent.leave(ada.core, ada.client)
        assert hub_agent.status(ada.core, ada.client)['status'] == 'waiting'
    assert hub_agent.leave(ada.core, ada.client, force=True)['status'] == 'left'


def spy(monkeypatch, change):
    """Somebody between the agent and the hub. ``change`` gets every request and a function that passes it on."""
    real, seen = hub_agent.HubClient.call, []

    def call(self, path, body=None, **kwargs):
        seen.append((path, body))
        return change(path, body, lambda new=body: real(self, path, new, **kwargs))
    monkeypatch.setattr(hub_agent.HubClient, 'call', call)
    return seen


def test_the_agent_never_accepts_a_second_hub_value(machines, hub, monkeypatch):
    first, second = 'A' * 43, 'A' * 42 + 'E'

    def change(path, body, forward):
        # The value changes after the agent has shown its own.
        return {**forward(), 'check': first if path == '/v1/enroll' else second}
    seen = spy(monkeypatch, change)
    ada = machines[0].agent('ada', approve=False)
    shown = hub_agent.status(ada.core, ada.client)['emoji']
    assert hub_agent.check(ada.core, ada.client)['emoji'] == shown
    paths = [path for path, _ in seen]
    assert paths.index('/v1/enroll') < paths.index('/v1/enroll/reveal') and paths.count('/v1/enroll/reveal') == 1
    # The first request must not contain the agent's value.
    value = next(body['value'] for path, body in seen if path == '/v1/enroll/reveal')
    assert value not in json.dumps(seen[0][1])
    with hub.store.tx() as db:
        wanted = db.execute('SELECT id FROM requests').fetchone()['id']
    assert hub.store.open_request(wanted)['emoji'] != shown


def test_an_older_hub_shows_the_fingerprint(machines, hub, monkeypatch):
    def change(path, body, forward):
        if 'commitment' in (body or {}):
            raise hub_agent.HubRefused(400, 'invalid_request', {})
        return forward()
    seen = spy(monkeypatch, change)
    ada = machines[0].agent('ada', approve=False)
    status = hub_agent.status(ada.core, ada.client)
    assert 'emoji' not in status and 'fingerprint' in status['next_step'] and status['fingerprint']
    assert '/v1/enroll/reveal' not in [path for path, _ in seen]
    hub.answer(status)
    assert hub_agent.check(ada.core, ada.client)['status'] == 'approved'


@pytest.mark.parametrize('honest', [True, False])
def test_a_replaced_key_never_looks_right(machines, hub, monkeypatch, honest):
    # It makes the agent fall back to the fingerprint, sends its own key to the hub, and passes the answers on.
    machine, other = machines[0], SigningKey.create()
    secret = hub.store.setup_code(hub.user)
    real = hub_agent.HubClient.call

    def call(self, path, body=None, **kwargs):
        if 'commitment' in (body or {}):
            raise HubRefused(400, 'invalid_request', {})
        self.key = other
        if path == '/v1/enroll':
            body = {**body, 'public_key': encode(other.public)}
        answer = real(self, path, body, **kwargs)
        return answer if honest else {name: value for name, value in answer.items() if name != 'fingerprint'}
    monkeypatch.setattr(hub_agent.HubClient, 'call', call)
    client = machine.core.create_client('ada')['client_id']
    details = {'name': 'ada', 'url': hub.url, 'hub': hub.store.hub, 'project': 'project', 'code': secret}
    if honest:
        with pytest.raises(HubRefused, match='other_key'):
            hub_agent.join(machine.core, client, **details)
    else:
        hub_agent.join(machine.core, client, **details)
    with hub.store.tx() as db:
        wanted = db.execute('SELECT id FROM requests').fetchone()['id']
    assert hub.store.open_request(wanted)['fingerprint'] == fingerprint(other.public)
    shown = hub_agent.status(machine.core, client)['fingerprint']
    assert shown is None if honest else shown == fingerprint(hub_agent.load_key(
        machine.path, hub_agent.read(machine.path, client)).public) != fingerprint(other.public)


def test_two_processes_keep_the_same_hub_value(machines, hub, monkeypatch):
    # The hub's value is missing in the first answer. Then one process waits with an old copy of the profile
    # while another one stores the first value and shows the agent's.
    first, second = 'A' * 43, 'A' * 42 + 'E'
    values, inner = [], []

    def change(path, body, forward):
        answer = forward()
        answer.pop('check', None)
        if path != '/v1/enroll/status':
            return answer
        if not values:
            return answer
        if not inner:
            inner.append(True)
            hub_agent.check(ada.core, ada.client)
            hub_agent.check(ada.core, ada.client)
            shown.append(hub_agent.status(ada.core, ada.client)['emoji'])
            return {**answer, 'check': second}
        return {**answer, 'check': first}
    seen, shown = spy(monkeypatch, change), []
    ada = machines[0].agent('ada', approve=False)
    values.append(True)
    assert hub_agent.check(ada.core, ada.client)['emoji'] == shown[0]
    assert '/v1/enroll/reveal' in [path for path, _ in seen]
    # Joining again also starts from an old copy, and keeps the value too.
    assert machines[0].core and hub_agent.join(
        ada.core, ada.client, name='ada', url=hub.url, hub=hub.store.hub, project='project', code='any')['emoji'] == shown[0]
    # Leaving removes the key and both values.
    hub_agent.leave(ada.core, ada.client)
    assert not list((machines[0].path / 'hub').glob('key_*'))


def test_a_lost_reveal_is_sent_again(machines, hub, monkeypatch):
    lost = [True]

    def change(path, body, forward):
        if path == '/v1/enroll/reveal' and lost:
            lost.pop()
            raise hub_agent.HubUnavailable('lost')
        return forward()
    spy(monkeypatch, change)
    with pytest.raises(hub_agent.HubUnavailable):
        machines[0].agent('ada', approve=False)
    [client] = hub_agent.clients(machines[0].path)
    core = machines[0].core
    assert hub.store.notices() == [] and hub_agent.status(core, client)['emoji']
    assert hub_agent.check(core, client)['status'] == 'waiting'
    assert [notice['kind'] for notice in hub.store.notices()] == ['agent_requested']


def test_a_check_that_was_under_way_does_not_undo_leaving(machines, hub, monkeypatch):
    ada = machines[0].agent('ada', approve=False)
    hub.answer({'name': 'ada'})
    real = hub_agent.HubClient.call

    def leave_first(self, path, body=None, **kwargs):
        answer = real(self, path, body, **kwargs)
        if path == '/v1/enroll/status':
            hub_agent.leave(ada.core, ada.client)
        return answer
    monkeypatch.setattr(hub_agent.HubClient, 'call', leave_first)
    assert hub_agent.check(ada.core, ada.client)['status'] == 'left'
    assert not hub_agent.uses_hub(machines[0].path, ada.client)


# --- The service --------------------------------------------------------------

def test_an_error_in_one_connection_does_not_stop_the_others(machines, monkeypatch):
    left, right = machines
    ada, bob, eve = left.agent('ada'), left.agent('bob', introduced=True), right.agent('eve')
    real = hub_link.receive

    def broken(core, client_id, api):
        if client_id == ada.client:
            raise RuntimeError('private text')
        return real(core, client_id, api)
    monkeypatch.setattr(hub_link, 'receive', broken)
    left.serve()
    eve.send('hello', to='bob')
    assert bob.wait()[0]['text'] == 'hello'
    time.sleep(0.3)
    assert [line for line in left.log if 'stopped' in line] == [
        'aot serve: hub connection stopped (RuntimeError); starting it again in 60s']


def test_a_full_inbox_does_not_ask_the_hub_again_and_again(machines, hub):
    left, right = machines
    ada, bob = left.agent('ada'), right.agent('bob')
    right.core.queue_limit = 1
    calls = []
    real = hub_link.receive
    right.serve()
    hub_link.receive = lambda *args: calls.append(1) or real(*args)
    try:
        for number in range(3):
            ada.send(str(number), to='bob')
        time.sleep(1)
        assert len(calls) <= 4
    finally:
        hub_link.receive = real
    assert bob.take()[0]['text'] == '0'


def test_the_service_stops_quickly_and_ignores_agents_without_a_hub(machines):
    machine = machines[0]
    machine.core.create_client('plain')
    machine.agent('ada')
    gone = machine.agent('gone', introduced=True)
    machine.core.disconnect(gone.client)
    service = machine.serve()
    until(lambda: service.links)
    assert len(service.links) == 1
    start = time.monotonic()
    machine.stop()
    assert time.monotonic() - start < 3


def test_aot_serve_runs_the_hub_connection(machines):
    from agents_over_telegram import serve
    left, right = machines
    ada, bob = left.agent('ada'), right.agent('bob')
    running = threading.Event()
    running.set()
    thread = threading.Thread(target=lambda: serve.run(right.core, right.path, poll_timeout=0, keep_running=running.is_set,
                              log=right.log.append, sleep=lambda s: time.sleep(0.02),
                              hub=hub_service.HubService(right.core, wait_seconds=1)))
    thread.start()
    try:
        ada.send('hello', to='bob')
        assert bob.wait()[0]['text'] == 'hello'
    finally:
        running.clear()
        thread.join(15)
    assert not thread.is_alive()


# --- Entry points -------------------------------------------------------------

def test_the_command_line_joins_and_leaves(machines, hub, monkeypatch, capsys, tmp_path):
    machine = machines[0]
    write_private_json(machine.path / 'mode.json', {'mode': 'fake'})
    client_file = tmp_path / 'client' / 'client.json'
    client = machine.core.create_client('ada')
    write_private_json(client_file, client)
    monkeypatch.chdir(tmp_path)

    def run(*arguments):
        monkeypatch.setattr(sys, 'argv', ['aot', '--state-dir', str(machine.path), '--fake', 'hub', *arguments,
                                          '--client-file', str(client_file)])
        status = cli.main()
        out, err = capsys.readouterr()
        return status, json.loads(out or err)
    assert run('status') == (0, {'status': 'not_joined'})
    assert run('join', '--name', 'ada')[1]['error'] == 'hub_details_needed'
    details = ['--url', hub.url, '--hub', hub.store.hub, '--project', 'project']
    status, body = run('join', '--name', 'ada', *details, '--code', 'wrong')
    assert status == 1 and body['error'] == 'invalid_code' and 'new one' in body['hint']
    status, body = run('join', '--name', 'ada', *details, '--code', hub.store.setup_code(hub.user))
    assert status == 0 and body['status'] == 'waiting'
    hub.answer(body)
    assert run('status')[1]['status'] == 'approved'
    hub.stop()
    assert run('status')[1]['status'] == 'approved'
    hub.start()
    assert run('leave')[1]['status'] == 'left'


@pytest.mark.anyio
async def test_only_agents_on_a_hub_see_its_tools(machines):
    from mcp.shared.memory import create_connected_server_and_client_session
    ada = machines[0].agent('ada', approve=False)
    uses = lambda: hub_agent.uses_hub(machines[0].path, ada.client)
    async with create_connected_server_and_client_session(
            mcp_server.create_server(ada.core, ada.client, uses_hub=uses)) as session:
        names = {tool.name for tool in (await session.list_tools()).tools}
        assert 'agent_send' not in names
        machines[0].hub.answer({'name': 'ada'})
        hub_agent.check(ada.core, ada.client)
        assert {tool.name for tool in (await session.list_tools()).tools} - names == {
            'agent_list', 'agent_send', 'agent_cancel', 'session_name'}


@pytest.mark.parametrize('damage', ['profile', 'no key', 'wrong key'])
def test_damaged_files_stop_only_the_hub(machines, hub, damage):
    machine = machines[0]
    ada = machine.agent('ada')
    profile = machine.path / 'hub' / f'{ada.client}.json'
    key = machine.path / 'hub' / f"{hub_agent.read(machine.path, ada.client)['key']}.json"
    if damage == 'profile':
        profile.write_text('{}')
    elif damage == 'no key':
        key.unlink()
    else:
        key.write_text('{}')
    page = ada.ok('messages_poll')
    assert page['deliveries'] == [] and page.get('hub', {}).get('error') in (None, 'hub_files_damaged')
    assert 'state' in ada.ok('connection_status')
    if damage == 'profile':
        assert ada.ok('connection_status')['hub'] == {'status': 'error', 'error': 'hub_files_damaged'}
        assert not hub_agent.uses_hub(machine.path, ada.client)
    else:
        assert page['hub']['error'] == 'hub_files_damaged'
    assert ada.tool('agent_list')['error']['code'] == 'hub_files_damaged'
    machine.serve()
    time.sleep(0.3)
    assert machine.service.thread.is_alive()
    # Leaving still works, and then the agent can start again.
    assert hub_agent.leave(ada.core, ada.client)['status'] == 'left'
    again = hub_agent.join(ada.core, ada.client, name='ada-two', url=hub.url, hub=hub.store.hub, project='project',
                           code=hub.store.setup_code(hub.user))
    assert again['status'] == 'waiting'


def test_the_hub_address_must_be_safe(machines, hub):
    client = machines[0].core.create_client('ada')['client_id']
    with pytest.raises(HubError) as error:
        hub_agent.join(machines[0].core, client, name='ada', url='http://hub.example.com', hub=hub.store.hub,
                       project='project', code='x')
    assert error.value.code == 'invalid_hub_url'


@pytest.mark.parametrize('encoding, shown', [('utf-8', '🐶 Dog'), ('cp1252', '\\ud83d\\udc36 Dog')])
def test_a_terminal_without_emoji_still_shows_the_names(monkeypatch, encoding, shown):
    import io
    raw = io.BytesIO()
    monkeypatch.setattr(sys, 'stdout', io.TextIOWrapper(raw, encoding=encoding))
    cli._emit({'emoji': '🐶 Dog'}, readable=True)
    sys.stdout.flush()
    assert shown in raw.getvalue().decode(encoding)


@pytest.mark.parametrize('encoding', ['utf-8', 'cp1252'])
def test_a_tool_answer_with_emoji_can_always_be_printed(machines, monkeypatch, encoding):
    import io
    ada = machines[0].agent('ada', approve=False)
    monkeypatch.setattr(cli, 'run', lambda args: ada.tool('connection_status'))
    raw = io.BytesIO()
    monkeypatch.setattr(sys, 'stdout', io.TextIOWrapper(raw, encoding=encoding))
    monkeypatch.setattr(sys, 'argv', ['aot', 'tool', 'connection_status', '--client-file', 'unused'])
    assert cli.main() == 0
    sys.stdout.flush()
    body = json.loads(raw.getvalue().decode(encoding))
    assert body['result']['hub']['emoji'] == hub_agent.status(ada.core, ada.client)['emoji']
