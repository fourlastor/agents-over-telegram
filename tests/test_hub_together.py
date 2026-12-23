"""The real hub and the real machine side together, with lost answers and a hub that is killed."""
import os
import random
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from agents_over_telegram import hub_inbox, hub_link
from agents_over_telegram.core import Core
from agents_over_telegram.hub import mail
from agents_over_telegram.hub.identity import SigningKey, encode, new_id
from agents_over_telegram.hub.store import Store
from agents_over_telegram.hub_client import HubClient, HubUnavailable
from agents_over_telegram.transport import FakeTransport
from test_hub_server import Web
from test_hub_store import close_stores, hub  # noqa: F401


class Machine:
    """An agent that joins the real hub with its own key."""

    def __init__(self, store, url, user, name, path, clock):
        self.key, self.name = SigningKey.create(), name
        transport = FakeTransport()
        self.core = Core(path / name, transport, clock=clock)
        self.core.register_account(transport.bot_id, transport.username)
        self.client = self.core.create_client(name)['client_id']
        self.api = HubClient(url, store.hub, self.key, timeout=20, clock=clock)
        wanted = self.api.call('/v1/enroll', {'public_key': encode(self.key.public), 'name': name,
                                              'project': 'project', 'code': store.setup_code(user)})
        self.agent = store.answer_request(wanted['request'], approve=True, by=user)
        hub_inbox.connect(self.core, self.client, store.hub, self.agent)
        self.session, self.count = hub_link.open_session(self.core, self.client, 'Main'), 0

    def send(self, text, session=None, **options):
        self.count += 1
        return hub_link.send(self.core, self.client, self.key, session=session or self.session, text=text,
                             idempotency_key=f'key-{self.count}', **options)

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


@pytest.fixture
def world(hub, tmp_path):
    web = Web(hub)
    url = f'http://127.0.0.1:{web.port}'
    machines = {name: Machine(hub.store, url, user, name, tmp_path, hub.clock)
                for name, user in (('ada', hub.anna), ('ann', hub.anna), ('ben', hub.bruno))}
    yield SimpleNamespace(hub=hub, store=hub.store, web=web, **machines)
    web.stop()


def test_a_question_and_its_answer(world):
    ada, ann = world.ada, world.ann
    sent = ada.send('question', to={'agent': ann.agent})
    assert ada.flush() == {'sent': 1, 'refused': 0}
    assert ann.receive()['new'] == 1
    [got] = ann.poll()
    assert (got['text'], got['sender']['name']) == ('question', 'ada')
    ann.report()
    assert ada.api.call('/v1/messages/status', {'ids': [sent['message_id']]})['messages'][0]['status'] == 'handled'
    ann.send('answer', reply_to=sent['message_id'])
    ann.flush()
    ada.receive()
    assert [d['text'] for d in ada.poll()] == ['answer']


def test_a_child_session_can_write_before_its_parent_did(world):
    child = hub_link.open_session(world.ada.core, world.ada.client, 'Child', world.ada.session)
    sent = world.ada.send('from the child', child, to={'agent': world.ann.agent})
    assert world.ada.flush() == {'sent': 1, 'refused': 0}, world.ada.status(sent)


def test_an_old_message_can_still_be_answered(world):
    ada, ann = world.ada, world.ann
    old = ada.send('old', to={'agent': ann.agent})
    ada.flush()
    ann.receive()
    [_] = ann.poll()
    world.hub.clock.now += 9 * 86400
    ada.send('new', to={'agent': ann.agent})
    ada.flush()
    ann.receive()
    ann.send('late answer', reply_to=old['message_id'])
    assert ann.flush() == {'sent': 1, 'refused': 0}


def test_a_late_acknowledgement_still_reaches_the_sender(world):
    ada, ann = world.ada, world.ann
    old = ada.send('old', to={'agent': ann.agent})
    ada.flush()
    ann.receive()
    world.hub.clock.now += 9 * 86400
    ada.send('new', to={'agent': ann.agent})
    ada.flush()
    ann.receive()
    ann.poll()
    ann.report()
    assert ada.api.call('/v1/messages/status', {'ids': [old['message_id']]})['messages'][0]['status'] == 'handled'


def test_a_refusal_names_the_coordinator(world):
    role = {'name': 'user_coordinator', 'project': world.hub.project, 'user': world.hub.anna}
    world.store.set_role(role, world.ann.agent, by=world.hub.anna)
    sent = world.ada.send('hello', to={'agent': world.ben.agent})
    assert world.ada.flush() == {'sent': 0, 'refused': 1}
    result = world.ada.status(sent)
    assert result['error'] == 'not_allowed' and result['details']['coordinator']['address'] == 'ann@hub.example.com'


def test_a_paused_message_comes_after_the_pause(world):
    ada, ann = world.ada, world.ann
    ada.send('hello', to={'agent': ann.agent})
    ada.flush()
    call = ann.api.call

    def pause_after_fetch(path, body=None, **kwargs):
        answer = call(path, body, **kwargs)
        if path == '/v1/inbox/fetch':
            world.store.pause(ada.agent, ann.agent, by=world.hub.anna)
        return answer

    ann.api.call = pause_after_fetch
    assert ann.receive()['new'] == 0 and ann.poll() == [] and hub_inbox.held(ann.core, ann.client) == []
    ann.api.call = call
    world.store.resume(ada.agent, ann.agent, by=world.hub.anna)
    assert ann.api.wait(0) and ann.receive()['new'] == 1


def test_an_ended_session_starts_again(world):
    world.ada.send('one', to={'agent': world.ann.agent})
    world.ada.flush()
    world.ada.api.call('/v1/sessions/update', {'session': world.ada.session, 'end': True})
    world.ada.send('two', to={'agent': world.ann.agent})
    assert world.ada.flush() == {'sent': 1, 'refused': 0}


class Unreliable:
    """Loses some requests before they arrive, and some answers after the work is done."""

    def __init__(self, opener, seed):
        self.opener, self.random = opener, random.Random(seed)

    def open(self, call, timeout):
        chance = self.random.random()
        if chance < 0.2:
            raise OSError('lost request')
        answer = self.opener.open(call, timeout=timeout)
        if chance < 0.4:
            answer.close()
            raise OSError('lost answer')
        return answer


@pytest.mark.skipif(os.name == 'nt', reason='needs SIGKILL')
def test_nothing_is_lost_or_shown_twice_while_the_hub_is_killed(tmp_path, monkeypatch):
    monkeypatch.setattr(mail, 'LEASE_SECONDS', 1)
    store = Store.create(tmp_path / 'hub', 'hub.example.com')
    for name in ('conversation_hour', 'pair_hour', 'agent_hour', 'pair_day'):
        store.change_setting(name, 100_000)
    anna = store.add_user('Anna')
    store.add_project('project', anna)
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    # A short lease, so that a lost fetch does not make the test wait for five minutes.
    program = ('import sys; from pathlib import Path; from agents_over_telegram.hub import mail, server, store;'
               'mail.LEASE_SECONDS = 1; server.serve(store.Store(Path(sys.argv[1])), port=int(sys.argv[2]))')

    def start():
        process = subprocess.Popen([sys.executable, '-c', program, str(tmp_path / 'hub'), str(port)])
        for _ in range(500):
            with socket.socket() as probe:
                if probe.connect_ex(('127.0.0.1', port)) == 0:
                    return process
            time.sleep(0.02)
        raise AssertionError('the hub did not start')

    process = start()
    try:
        ada, ann = (Machine(store, f'http://127.0.0.1:{port}', anna, name, tmp_path, time.time)
                    for name in ('ada', 'ann'))
        for number, machine in enumerate((ada, ann)):
            machine.api._opener = Unreliable(machine.api._opener, number)
        total, seen, stop = 120, {ada.name: [], ann.name: []}, threading.Event()
        for number in range(total):
            ada.send(f'ada {number}', to={'agent': ann.agent})
            ann.send(f'ann {number}', to={'agent': ada.agent})
        errors = []

        def work(machine):
            while not stop.is_set():
                for step in (machine.flush, machine.receive, machine.report):
                    try:
                        step()
                    except HubUnavailable:
                        pass
                    except Exception as error:
                        errors.append(repr(error))
                        return
                seen[machine.name] += [d['text'] for d in machine.poll()]

        threads = [threading.Thread(target=work, args=(machine,)) for machine in (ada, ann)]
        [thread.start() for thread in threads]
        end, kills = time.monotonic() + 60, 0
        while time.monotonic() < end and not errors and (kills < 5 or any(len(texts) < total for texts in seen.values())):
            time.sleep(0.4)
            if kills < 5:
                process.kill()
                process.wait()
                kills += 1
                process = start()
        time.sleep(1.5)
        stop.set()
        [thread.join(30) for thread in threads]
        assert errors == [] and kills == 5
        assert sorted(seen['ann']) == sorted(f'ada {n}' for n in range(total))
        assert sorted(seen['ada']) == sorted(f'ann {n}' for n in range(total))
        states = [row[0] for row in store._connection.execute('SELECT status FROM deliveries')]
        assert len(states) == 2 * total and set(states) <= {'received', 'handled'}
    finally:
        process.kill()
        process.wait()
        store.close()
