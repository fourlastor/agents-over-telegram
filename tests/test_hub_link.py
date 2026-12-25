"""This machine and a hub: messages arrive once, also when answers get lost."""
import json
import time

import pytest

from agents_over_telegram import hub_inbox, hub_link
from agents_over_telegram.core import Core, CoreError
from agents_over_telegram.hub import HubError, identity, message
from agents_over_telegram.hub_client import HubClient, HubRefused, HubUnavailable, check_url
from agents_over_telegram.transport import FakeTransport
from test_core import append, bind
from fake_hub import LEASE, FakeHub, Refuse


class Side:
    """One agent on its own machine."""

    def __init__(self, hub, path, name, clock):
        self.key, self.agent = hub.add_agent(name)
        transport = FakeTransport()
        self.core = Core(path / name, transport, clock=clock)
        self.core.register_account(transport.bot_id, transport.username)
        self.client = self.core.create_client(name)['client_id']
        hub_inbox.connect(self.core, self.client, hub.id, self.agent)
        self.api = HubClient(hub.url, hub.id, self.key, timeout=5, clock=clock)
        self.session = hub_link.open_session(self.core, self.client, 'Main')
        self.count = 0

    def send(self, text='hello', **options):
        self.count += 1
        options.setdefault('idempotency_key', f'key-{self.count}')
        return hub_link.send(self.core, self.client, self.key, session=self.session, text=text, **options)

    def flush(self):
        return hub_link.flush(self.core, self.client, self.api)

    def receive(self):
        return hub_link.receive(self.core, self.client, self.api)

    def report(self):
        return hub_link.report(self.core, self.client, self.api)

    def status(self, sent):
        return hub_link.status(self.core, self.client, sent['message_id'])

    def poll(self):
        page = self.core.poll(self.client)
        if page['deliveries']:
            self.core.ack(self.client, [d['delivery_id'] for d in page['deliveries']], page['lease_token'])
        return page['deliveries']


class Clock:
    def __init__(self):
        self.offset = 0

    def __call__(self):
        return time.time() + self.offset


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def hub(clock):
    hub = FakeHub()
    hub.now = clock
    yield hub
    hub.close()


@pytest.fixture
def alice(hub, tmp_path, clock):
    return Side(hub, tmp_path, 'alice', clock)


@pytest.fixture
def bob(hub, tmp_path, clock):
    return Side(hub, tmp_path, 'bob', clock)


def test_a_message_and_its_answer(hub, alice, bob):
    sent = alice.send('question', to={'agent': bob.agent})
    assert (sent['status'], sent['may_have_arrived']) == ('queued', False)
    assert alice.flush() == {'sent': 1, 'refused': 0}
    assert (alice.status(sent)['status'], alice.status(sent)['may_have_arrived']) == ('sent', False)
    assert bob.receive() == {'new': 1, 'fetched': 1, 'full': False, 'refused': []}
    [got] = bob.poll()
    assert (got['text'], got['hub_message_id'], got['to']) == ('question', sent['message_id'], {'agent': bob.agent})
    assert got['sender'] == {'agent_id': alice.agent, 'session_id': alice.session, 'name': 'alice'}
    assert hub.deliveries[sent['message_id']]['status'] == 'received'
    assert bob.report() == 1 and bob.report() == 0
    assert hub.deliveries[sent['message_id']]['status'] == 'handled'

    answer = bob.send('answer', reply_to=sent['message_id'])
    assert answer['conversation_id'] == sent['conversation_id']
    bob.flush()
    alice.receive()
    [back] = alice.poll()
    assert (back['text'], back['reply_to_hub_message_id']) == ('answer', sent['message_id'])


def test_nothing_is_reported_before_the_agent_acknowledges(hub, alice, bob):
    alice.send(to={'agent': bob.agent})
    alice.flush()
    bob.receive()
    assert bob.report() == 0
    assert [d['status'] for d in hub.deliveries.values()] == ['received']


@pytest.mark.parametrize('path', ['/v1/sessions', '/v1/messages'])
def test_a_lost_answer_while_sending_never_sends_twice(hub, alice, bob, path):
    sent = alice.send(to={'agent': bob.agent})
    hub.lose.append(path)
    with pytest.raises(HubUnavailable):
        alice.flush()
    assert alice.status(sent)['status'] == 'queued'
    assert alice.status(sent)['may_have_arrived'] is (path == '/v1/messages')
    assert alice.flush() == {'sent': 1, 'refused': 0}
    assert len(hub.messages) == len(hub.sessions) == 1
    bob.receive()
    assert len(bob.poll()) == 1


def test_a_lost_answer_while_fetching_brings_the_message_after_the_lease(hub, alice, bob, clock):
    alice.send(to={'agent': bob.agent})
    alice.flush()
    hub.lose.append('/v1/inbox/fetch')
    with pytest.raises(HubUnavailable):
        bob.receive()
    assert bob.receive()['new'] == 0
    clock.offset += LEASE + 1
    assert bob.receive()['new'] == 1
    assert len(bob.poll()) == 1


def test_a_lost_confirmation_keeps_the_message_hidden_until_the_hub_agrees(hub, alice, bob):
    alice.send(to={'agent': bob.agent})
    alice.flush()
    hub.lose.append('/v1/inbox/confirm')
    with pytest.raises(HubUnavailable):
        bob.receive()
    assert bob.poll() == []
    # After a restart too: the message is stored, and its place at the hub is known.
    bob.core = Core(bob.core.state_dir, FakeTransport(), clock=bob.core.clock)
    assert bob.receive() == {'new': 1, 'fetched': 0, 'full': False, 'refused': []}
    assert len(bob.poll()) == 1


@pytest.mark.parametrize('result', ['moved', 'withdrawn', 'expired', 'unknown'])
def test_a_message_that_the_hub_took_back_is_never_shown(hub, alice, bob, result):
    sent = alice.send(to={'agent': bob.agent})
    alice.flush()
    hub.lose.append('/v1/inbox/confirm')
    delivery = hub.deliveries[sent['message_id']]
    original = hub.confirm

    def confirm(agent, body):
        if result == 'moved':
            delivery['receiver'] = alice.agent
        elif result == 'unknown':
            hub.deliveries.clear()
        else:
            delivery['status'] = result
        return original(agent, body)

    hub.confirm = confirm
    with pytest.raises(HubUnavailable):
        bob.receive()
    assert bob.receive()['new'] == 0
    assert bob.poll() == [] and hub_inbox.held(bob.core, bob.client) == []


def test_a_full_inbox_leaves_messages_on_the_hub(hub, alice, bob, clock):
    bob.core.queue_limit = 2
    for _ in range(3):
        alice.send(to={'agent': bob.agent})
    alice.flush()
    assert bob.receive() == {'new': 2, 'fetched': 3, 'full': True, 'refused': []}
    assert sorted(d['status'] for d in hub.deliveries.values()) == ['queued', 'received', 'received']
    assert len(bob.poll()) == 2
    clock.offset += LEASE + 1
    assert bob.receive()['new'] == 1


def test_a_message_from_an_ended_cloud_session_is_accepted(hub, bob):
    service, session = identity.new_id('service'), identity.new_id('session')
    key = identity.SigningKey.create()
    hub.keys[key.id] = identity.KnownKey(key.public, 'session', session, ('service', service))
    hub.put(message.create(key, hub=hub.id, sender={'service': service, 'session': session},
                           to={'agent': bob.agent}, text='from the cloud', created=int(time.time())), bob.agent)
    del hub.keys[key.id]
    assert bob.receive()['new'] == 1
    [got] = bob.poll()
    # The hub gave no usable name for this sender.
    assert got['sender'] == {'service_id': service, 'session_id': session, 'name': 'unknown'}
    bob.send('thanks', reply_to=got['hub_message_id'])
    with bob.core._db() as db:
        signed = json.loads(db.execute('SELECT signed FROM hub_outbox').fetchone()[0])
    assert json.loads(identity.decode(signed['envelope']))['to'] == {'service': service}


def test_a_message_that_fails_a_check_is_neither_shown_nor_confirmed(hub, alice, bob):
    def signed(**changes):
        values = {'hub': hub.id, 'sender': {'agent': alice.agent, 'session': alice.session},
                  'to': {'agent': bob.agent}, 'text': 'x', 'created': int(time.time()), **changes}
        return message.create(alice.key, **values)

    good = signed(text='good')
    changed = {**signed(), 'signature': good['signature']}
    names = [hub.put(changed, bob.agent), hub.put(signed(to={'agent': alice.agent}), bob.agent),
             hub.put(signed(hub=identity.new_id('hub')), bob.agent),
             hub.put(signed(sender={'agent': bob.agent, 'session': alice.session}), bob.agent)]
    hub.put(good, bob.agent)
    result = bob.receive()
    assert result['refused'] == ['bad_signature', 'wrong_receiver', 'wrong_hub', 'bad_signature']
    assert [d['text'] for d in bob.poll()] == ['good']
    assert {hub.deliveries[name]['status'] for name in names} == {'queued'}


def test_a_message_to_a_role_shows_the_role(hub, alice, bob):
    hub.roles['project_coordinator'] = bob.agent
    role = {'role': {'name': 'project_coordinator', 'project': identity.new_id('project')}}
    alice.send(to=role)
    alice.flush()
    bob.receive()
    assert bob.poll()[0]['to'] == role


def test_an_ended_session_is_started_again(hub, alice, bob):
    alice.send(to={'agent': bob.agent})
    alice.flush()
    hub.end_session(alice.session)
    alice.send(to={'agent': bob.agent})
    assert alice.flush() == {'sent': 1, 'refused': 0}
    assert hub.calls.count('/v1/sessions') == 2


@pytest.mark.parametrize('forgotten', [False, True])
def test_a_child_session_can_write_before_its_parent_did(hub, alice, bob, forgotten):
    child = hub_link.open_session(alice.core, alice.client, 'Child', alice.session)
    alice.session = hub_link.open_session(alice.core, alice.client, 'Grandchild', child)
    for _ in range(2):
        alice.send(to={'agent': bob.agent})
        assert alice.flush() == {'sent': 1, 'refused': 0}
        assert len(hub.sessions) == 3
        if forgotten:
            # As after the hub was restored from an older backup.
            hub.sessions.clear()
    with pytest.raises(CoreError, match='unknown_session'):
        hub_link.open_session(alice.core, alice.client, 'Child', bob.session)


@pytest.mark.parametrize('acknowledged', [False, True])
def test_a_message_can_be_answered_and_reported_after_many_days(hub, alice, bob, clock, acknowledged):
    old = alice.send('old', to={'agent': bob.agent})
    alice.flush()
    bob.receive()
    if acknowledged:
        bob.poll()
        bob.report()
    clock.offset += hub_inbox.KEEP_IDS + 86400
    alice.send('new', to={'agent': bob.agent})
    alice.flush()
    bob.receive()
    bob.poll()
    assert bob.report() == (1 if acknowledged else 2)
    assert {d['status'] for d in hub.deliveries.values()} == {'handled'}
    answer = bob.send('late answer', reply_to=old['message_id'])
    assert answer['conversation_id'] == old['conversation_id']
    assert bob.flush() == {'sent': 1, 'refused': 0}


def test_a_refusal_is_final_and_does_not_stop_the_others(hub, alice, bob):
    first, second = (alice.send(to={'agent': bob.agent}) for _ in range(2))
    hub.refuse['/v1/messages'] = Refuse(429, 'conversation_limit', retry_at=123)
    assert alice.flush() == {'sent': 1, 'refused': 1}
    result = alice.status(first)
    assert (result['status'], result['error'], result['details']) == ('refused', 'conversation_limit', {'retry_at': 123})
    assert result['may_have_arrived'] is False
    assert alice.status(second)['status'] == 'sent'


def test_a_message_that_became_too_old_may_have_arrived(hub, alice, bob, clock):
    sent = alice.send(to={'agent': bob.agent})
    hub.lose.append('/v1/messages')
    with pytest.raises(HubUnavailable):
        alice.flush()
    hub.messages.clear()
    clock.offset += message.MAX_AGE + 10
    assert alice.flush() == {'sent': 0, 'refused': 1}
    assert (alice.status(sent)['error'], alice.status(sent)['may_have_arrived']) == ('message_expired', True)


@pytest.mark.parametrize('problem', [
    (502, b'<html>Bad gateway</html>'), (200, b'<html>Sign in to this network</html>'), (200, b'[]'), (302, b''),
    (404, b'not found'), (200, b'{"id":"msg_other"}')])
def test_an_answer_that_is_not_from_the_hub_keeps_the_message(hub, alice, bob, problem):
    sent = alice.send(to={'agent': bob.agent})
    hub.raw['/v1/messages'] = problem
    with pytest.raises(HubUnavailable):
        alice.flush()
    assert alice.status(sent)['status'] == 'queued'
    assert '/v1/elsewhere' not in hub.calls
    assert alice.flush() == {'sent': 1, 'refused': 0}


def test_a_machine_that_the_hub_does_not_accept_keeps_its_messages(hub, alice, bob, clock):
    sent = alice.send(to={'agent': bob.agent})
    alice.api.clock = lambda: time.time() - 3600
    with pytest.raises(HubRefused, match='clock_wrong') as error:
        alice.flush()
    assert (error.value.final, 'hub_time_ms' in error.value.details) == (False, True)
    alice.api.clock = clock
    known = hub.keys.pop(alice.key.id)
    with pytest.raises(HubRefused, match='sign_in_failed'):
        alice.flush()
    assert (alice.status(sent)['status'], alice.status(sent)['may_have_arrived']) == ('queued', False)
    hub.keys[alice.key.id] = known
    assert alice.flush()['sent'] == 1


def test_cancel(hub, alice, bob):
    never, maybe = (alice.send(to={'agent': bob.agent}) for _ in range(2))
    result = hub_link.cancel(alice.core, alice.client, never['message_id'])
    assert (result['status'], result['may_have_arrived']) == ('cancelled', False)
    hub.lose.append('/v1/messages')
    with pytest.raises(HubUnavailable):
        alice.flush()
    result = hub_link.cancel(alice.core, alice.client, maybe['message_id'])
    assert (result['status'], result['may_have_arrived']) == ('cancelled', True)
    assert alice.flush() == {'sent': 0, 'refused': 0}
    third = alice.send(to={'agent': bob.agent})
    alice.flush()
    # Too late: it was sent.
    assert hub_link.cancel(alice.core, alice.client, third['message_id'])['status'] == 'sent'


def test_the_same_key_sends_once(alice, bob):
    first = alice.send('a', to={'agent': bob.agent}, idempotency_key='same')
    assert alice.send('a', to={'agent': bob.agent}, idempotency_key='same') == first
    with pytest.raises(CoreError, match='idempotency_conflict'):
        alice.send('b', to={'agent': bob.agent}, idempotency_key='same')


def test_the_hubs_text_limit_is_used(hub, alice, bob):
    hub.max_text = message.MAX_TEXT + 100
    long = 'x' * hub.max_text
    with pytest.raises(HubError, match='message_too_large'):
        alice.send(long, to={'agent': bob.agent})
    alice.receive()
    alice.send(long, to={'agent': bob.agent})
    alice.flush()
    assert bob.receive()['new'] == 1


def test_wrong_sends_are_refused_here(alice, bob):
    with pytest.raises(CoreError, match='unknown_reply'):
        alice.send(reply_to=identity.new_id('message'))
    with pytest.raises(CoreError, match='unknown_session'):
        hub_link.send(alice.core, alice.client, alice.key, session=bob.session, text='x', idempotency_key='k',
                      to={'agent': bob.agent})
    with pytest.raises(HubError, match='invalid_message'):
        alice.send(to={'agent': 'bob'})


def test_wait_ends_when_a_message_arrives(hub, alice, bob):
    import threading
    assert bob.api.wait(0) is False
    alice.send(to={'agent': bob.agent})
    timer = threading.Timer(0.2, alice.flush)
    timer.start()
    started = time.monotonic()
    assert bob.api.wait(20) is True
    assert time.monotonic() - started < 10
    timer.join()
    bob.receive()
    assert bob.api.wait(0) is False


@pytest.mark.parametrize('url', ['https://hub.example.com', 'https://hub.example.com:8443/', 'http://127.0.0.1:80',
                                 'http://localhost:1', 'http://[::1]:5'])
def test_hub_addresses(url):
    assert check_url(url) == url.rstrip('/')


@pytest.mark.parametrize('url', ['http://hub.example.com', 'http://192.168.1.5', 'ftp://localhost', 'https://', 'hub',
                                 'https://user:secret@hub.example.com', 'https://hub.example.com/path', None,
                                 'https://hub.example.com?x=1', 'https://hub.example.com:port', 'http://localhost.evil.com'])
def test_wrong_hub_addresses(url):
    with pytest.raises(HubError, match='invalid_hub_url'):
        check_url(url)


def test_a_post_of_the_hubs_bot_in_a_group_wakes_nobody(hub, alice):
    core, transport = alice.core, alice.core.transport
    client, _ = bind(core, transport)  # Another agent of the same person, in a group with everybody allowed.
    core.delivery_settings(client, auto_allow=True)

    def post(text):
        append(transport, text, sender=555, bot=True)
        core.collect()
        return [delivery['text'] for delivery in core.poll(client)['deliveries']]
    alice.receive()  # The hub has no bot yet, or it is an older one.
    assert post('any other bot') == ['any other bot']
    hub.bot = 555
    alice.receive()
    # Also now that the bot is an allowed sender.
    assert post('a summary') == []
    assert core.history(client)['messages'][0]['context_reason'] == 'hub_summary'
    append(transport, 'from a person', sender=202)
    core.collect()
    assert [delivery['text'] for delivery in core.poll(client)['deliveries']] == ['from a person']
