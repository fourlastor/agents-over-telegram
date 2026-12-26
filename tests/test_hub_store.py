"""Joining, access rules, limits, delivery and coordinators of the hub, without a network."""
import json
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from agents_over_telegram.hub import HubError, mail, message, request, store as store_module
from agents_over_telegram.hub.identity import (KnownKey, SigningKey, check_commitment, check_emoji, decode, encode,
                                               new_id)
from agents_over_telegram.hub.store import OPERATOR, Caller, Store, introduce

NOW = 1_798_000_000
STORES = []


@pytest.fixture(autouse=True)
def close_stores(monkeypatch):
    monkeypatch.setattr(Store, 'SYNCHRONOUS', 'NORMAL')
    yield
    while STORES:
        STORES.pop().close()


class Clock:
    now = float(NOW)

    def __call__(self):
        return self.now


def code(function, *args, **kwargs):
    with pytest.raises(HubError) as caught:
        function(*args, **kwargs)
    return caught.value.code


def refusal(function, *args, **kwargs):
    with pytest.raises(HubError) as caught:
        function(*args, **kwargs)
    return caught.value


def signed_request(store, key, path, fields, **kwargs):
    body = json.dumps(fields).encode()
    headers = request.sign(key, hub=store.hub, path=path, body=body, now_ms=int(store.clock() * 1000), **kwargs)
    return headers, {'target': path, 'method': 'POST', 'body': body}


def enroll(store, key, name, project='project', signer=None, **proof):
    fields = {'public_key': encode(key.public), 'name': name, 'project': project, **proof}
    headers, rest = signed_request(store, signer or key, '/v1/enroll', fields)
    return store.enroll(headers, fields=fields, **rest)


def enroll_status(store, key):
    headers, rest = signed_request(store, key, '/v1/enroll/status', {})
    return store.enroll_status(headers, **rest)


def join(store, user, name, project='project'):
    """Add an agent as an owner would, and start its session."""
    key = SigningKey.create()
    wanted = enroll(store, key, name, project, code=store.setup_code(user))
    agent = store.answer_request(wanted['request'], approve=True, by=user)
    caller, session = Caller(agent, key.id), new_id('session')
    store.start_session(caller, session, 'main')
    return SimpleNamespace(id=agent, key=key, caller=caller, session=session, user=user, name=name)


def write(store, sender, to, text='hello', *, age=0, **kwargs):
    if not isinstance(to, dict):
        to = {'agent': to.id}
    elif 'name' in to:
        to = {'role': to}
    return message.create(sender.key, hub=store.hub, sender={'agent': sender.id, 'session': sender.session}, to=to,
                          text=text, created=int(store.clock() - age), max_text=256 * 1024, **kwargs)


def send(store, sender, to, text='hello', **kwargs):
    return mail.send(store, sender.caller, write(store, sender, to, text, **kwargs))


def fetch(store, agent, limit=20):
    return mail.fetch(store, agent.caller, limit)['messages']


def confirm(store, agent, name, state='received'):
    return mail.confirm(store, agent.caller, [{'id': name, 'state': state}])[0]['result']


def receive(store, agent):
    """Fetch everything, confirm it, and return the texts."""
    messages = [message.verify(item['signed'], hub=store.hub, find_key=lambda _name: known(item))
                for item in fetch(store, agent)]
    for item in messages:
        assert confirm(store, agent, item.id) == 'accepted'
    return [item.text for item in messages]


def known(item):
    key = item['key']
    return KnownKey(decode(key['public']), key['owner_kind'], key['owner'], key['belongs_to'])


def status(store, agent, name):
    return mail.status(store, agent.caller, [name])[0]['status']


@pytest.fixture
def hub(tmp_path):
    """Two owners in one project. Anna leads it and has three agents, Bruno has two."""
    clock = Clock()
    store = Store.create(tmp_path / 'hub', 'hub.example.com', clock=clock)
    STORES.append(store)
    anna, bruno = store.add_user('Anna', telegram_id=1), store.add_user('Bruno', telegram_id=2)
    project = store.add_project('project', anna)
    store.add_member(project, bruno, by=anna)
    world = SimpleNamespace(store=store, clock=clock, directory=tmp_path / 'hub', project=project, anna=anna,
                            bruno=bruno)
    for name in ('a1', 'a2', 'a3'):
        setattr(world, name, join(store, anna, name))
    for name in ('b1', 'b2'):
        setattr(world, name, join(store, bruno, name))
    world.a_role = {'name': 'user_coordinator', 'project': project, 'user': anna}
    world.b_role = {'name': 'user_coordinator', 'project': project, 'user': bruno}
    return world


@pytest.fixture
def coordinators(hub):
    hub.store.set_role(hub.a_role, hub.a1.id, hub.a2.id, by=hub.anna)
    hub.store.set_role(hub.b_role, hub.b1.id, hub.b2.id, by=hub.bruno)
    return hub


def check_roles(hub, *online):
    """One check, while the machines of only these agents are connected."""
    with hub.store.tx() as db:
        db.execute('UPDATE agents SET seen=NULL')
        for agent in online:
            db.execute('UPDATE agents SET seen=? WHERE id=?', (hub.clock.now, agent.id))
    hub.store.check_roles(hub.project, next_at=0)


def holder(hub, role):
    with hub.store.tx() as db:
        return hub.store.role_holder(db, role)


# The database

def test_a_hub_is_created_once_and_keeps_its_identity(tmp_path):
    first = Store.create(tmp_path / 'hub', 'hub.example.com')
    first.close()
    assert code(Store.create, tmp_path / 'hub', 'other.example.com') == 'hub_already_exists'
    again = Store(tmp_path / 'hub')
    assert (again.hub, again.host) == (first.hub, 'hub.example.com')
    again.close()


def test_a_missing_foreign_or_newer_database_is_refused(tmp_path):
    assert code(Store, tmp_path / 'none') == 'hub_not_set_up'
    assert code(Store.create, tmp_path / 'bad', 'not a host') == 'invalid_host'
    store = Store.create(tmp_path / 'hub', 'hub.example.com')
    store._connection.execute('PRAGMA user_version=99')
    store.close()
    assert code(Store, tmp_path / 'hub') == 'unsupported_database'
    (tmp_path / 'other').mkdir(mode=0o700)
    db = sqlite3.connect(tmp_path / 'other' / 'hub.sqlite3')
    db.close()
    (tmp_path / 'other' / 'hub.sqlite3').chmod(0o600)
    assert code(Store, tmp_path / 'other') == 'unsupported_database'


# Joining

def test_an_agent_joins_with_a_code_after_the_owner_approves(hub):
    store, key = hub.store, SigningKey.create()
    wanted = enroll(store, key, 'new', code=store.setup_code(hub.anna))
    assert wanted['status'] == 'waiting' and enroll_status(store, key)['status'] == 'waiting'
    assert store.notices()[-1]['kind'] == 'agent_requested'
    shown = store.open_request(wanted['request'])
    assert (shown['name'], shown['user'], shown['project_name'], shown['fingerprint']) == (
        'new', hub.anna, 'project', wanted['fingerprint'])
    # It cannot do anything before that.
    headers, rest = signed_request(store, key, '/v1/agents/list', {})
    assert code(store.sign_in, headers, **rest) == 'sign_in_failed'
    agent = store.answer_request(wanted['request'], approve=True, by=hub.anna)
    answer = enroll_status(store, key)
    assert (answer['status'], answer['agent'], answer['user']) == ('approved', agent, hub.anna)
    headers, rest = signed_request(store, key, '/v1/agents/list', {})
    assert store.sign_in(headers, **rest) == Caller(agent, key.id)


def commitment(store, key, value=b'v' * 32):
    return encode(check_commitment(store.hub, key.public, value))


def reveal(store, key, value=b'v' * 32, **extra):
    fields = {'value': encode(value), **extra}
    headers, rest = signed_request(store, key, '/v1/enroll/reveal', fields)
    return store.reveal(headers, fields=fields, **rest)


def test_the_owner_is_asked_after_both_random_values_are_fixed(hub):
    store, key = hub.store, SigningKey.create()
    secret, fixed = store.setup_code(hub.anna), commitment(store, key)
    wanted = enroll(store, key, 'new', code=secret, commitment=fixed)
    told = len(store.notices())
    # A lost answer: the same hub value again, also without the commitment.
    assert enroll(store, key, 'new', code=secret, commitment=fixed) == wanted == enroll_status(store, key)
    assert enroll(store, key, 'new', code=secret) == wanted
    shown = store.open_request(wanted['request'])
    assert (shown['ready'], shown['emoji']) == (False, None)
    assert code(store.answer_request, wanted['request'], approve=True, by=hub.anna) == 'request_not_ready'
    # Another value than the one that the commitment fixed.
    assert code(reveal, store, key, b'w' * 32) == 'invalid_request' and len(store.notices()) == told
    assert reveal(store, key) == wanted == reveal(store, key)
    assert [notice['kind'] for notice in store.notices()[told:]] == ['agent_requested']
    shown = store.open_request(wanted['request'])
    assert shown['ready'] and shown['emoji'] == check_emoji(store.hub, key.public, b'v' * 32,
                                                            decode(wanted['check'], size=32))
    assert store.answer_request(wanted['request'], approve=True, by=hub.anna)


def test_a_key_gets_only_one_hub_value(hub):
    store, key = hub.store, SigningKey.create()
    fixed = commitment(store, key)
    enroll(store, key, 'new', code=store.setup_code(hub.anna), commitment=fixed)
    secret = store.setup_code(hub.anna)
    assert code(enroll, store, key, 'new', code=secret, commitment=commitment(store, key, b'w' * 32)) == 'key_already_used'
    withdraw(store, key)
    assert store.notices() == [] or store.notices()[-1]['kind'] != 'agent_requested'
    for proof in ({'commitment': fixed}, {}):
        assert code(enroll, store, key, 'new', code=secret, **proof) == 'key_already_used'
    # The setup code still works for a new key.
    other = SigningKey.create()
    assert enroll(store, other, 'new', code=secret, commitment=commitment(store, other))['status'] == 'waiting'


def test_a_wrong_commitment_or_value_is_refused(hub):
    store, key = hub.store, SigningKey.create()
    secret = store.setup_code(hub.anna)
    for wrong in (None, 5, '', encode(b'v' * 31)):
        assert code(enroll, store, key, 'new', code=secret, commitment=wrong) == 'invalid_request'
    enroll(store, key, 'new', code=secret)  # As an agent from before the emoji.
    assert code(reveal, store, key) == 'invalid_request'
    assert code(reveal, store, SigningKey.create()) == 'sign_in_failed'
    assert store.open_request(store.notices()[-1]['request'])['ready']


def test_only_the_named_owner_can_answer_and_only_once(hub):
    store, key = hub.store, SigningKey.create()
    wanted = enroll(store, key, 'new', code=store.setup_code(hub.anna))['request']
    assert code(store.answer_request, wanted, approve=True, by=hub.bruno) == 'unknown_request'
    store.answer_request(wanted, approve=False, by=hub.anna)
    assert code(store.answer_request, wanted, approve=True, by=hub.anna) == 'request_closed'
    assert enroll_status(store, key)['status'] == 'declined'


def test_an_approval_after_the_request_expired_does_nothing(hub):
    store, key = hub.store, SigningKey.create()
    wanted = enroll(store, key, 'new', code=store.setup_code(hub.anna))['request']
    hub.clock.now += store_module.REQUEST_SECONDS
    assert code(store.answer_request, wanted, approve=True, by=hub.anna) == 'request_closed'
    assert enroll_status(store, key)['status'] == 'expired'


def withdraw(store, key, **kwargs):
    headers, rest = signed_request(store, key, '/v1/enroll/withdraw', {}, **kwargs)
    return store.withdraw_request(headers, **rest)


def test_an_agent_can_withdraw_its_request(hub):
    store, key = hub.store, SigningKey.create()
    wanted = enroll(store, key, 'new', code=store.setup_code(hub.anna))['request']
    assert withdraw(store, key)['status'] == 'withdrawn' == enroll_status(store, key)['status']
    assert code(store.answer_request, wanted, approve=True, by=hub.anna) == 'request_closed'
    notice = store.notices()[-1]
    assert (notice['kind'], notice['request'], notice['user']) == ('agent_request_withdrawn', wanted, hub.anna)
    # Again changes nothing. The name is free, for this key and for another one.
    count = len(store.notices())
    assert withdraw(store, key)['status'] == 'withdrawn' and len(store.notices()) == count
    enroll(store, key, 'new', code=store.setup_code(hub.anna))
    withdraw(store, key)
    enroll(store, SigningKey.create(), 'new', code=store.setup_code(hub.anna))
    hub.clock.now += 91 * 86400
    store.clean_up()
    assert code(enroll_status, store, key) == 'sign_in_failed'


@pytest.mark.parametrize('approve', [True, False])
def test_the_owners_answer_stays_when_the_agent_withdraws_too_late(hub, approve):
    store, key = hub.store, SigningKey.create()
    wanted = enroll(store, key, 'new', code=store.setup_code(hub.anna))['request']
    store.answer_request(wanted, approve=approve, by=hub.anna)
    assert withdraw(store, key)['status'] == ('approved' if approve else 'declined')
    assert ('agent' in enroll_status(store, key)) is approve


def test_an_old_withdrawal_cannot_close_a_newer_request(hub):
    store, key = hub.store, SigningKey.create()
    enroll(store, key, 'new', code=store.setup_code(hub.anna))
    headers, rest = signed_request(store, key, '/v1/enroll/withdraw', {})
    store.withdraw_request(headers, **rest)
    enroll(store, key, 'new', code=store.setup_code(hub.anna))
    assert code(store.withdraw_request, headers, **rest) == 'sign_in_failed'
    assert enroll_status(store, key)['status'] == 'waiting'
    # Only the key of the request can withdraw it.
    assert code(withdraw, store, SigningKey.create()) == 'sign_in_failed'
    assert withdraw(store, hub.a1.key)['status'] == 'approved' and enroll_status(store, key)['status'] == 'waiting'


def test_a_code_works_once_for_ten_minutes_and_only_the_newest(hub):
    store = hub.store
    old, new = store.setup_code(hub.anna), store.setup_code(hub.anna)
    assert code(enroll, store, SigningKey.create(), 'new', code=old) == 'invalid_code'
    enroll(store, SigningKey.create(), 'new', code=new)
    assert code(enroll, store, SigningKey.create(), 'newer', code=new) == 'invalid_code'
    late = store.setup_code(hub.anna)
    hub.clock.now += store_module.CODE_SECONDS
    assert code(enroll, store, SigningKey.create(), 'newer', code=late) == 'invalid_code'
    for wrong in ('', None, 7, ['x'], '\ud800'):
        assert code(enroll, store, SigningKey.create(), 'newer', code=wrong) == 'invalid_code'


def test_codes_are_stored_only_as_hashes(hub):
    secret = hub.store.setup_code(hub.anna)
    dump = '\n'.join(map(str, (tuple(row) for table in ('codes', 'audit', 'notices')
                               for row in hub.store._connection.execute(f'SELECT * FROM {table}'))))
    assert secret not in dump


def test_a_failed_request_does_not_use_up_the_code(hub):
    store = hub.store
    secret = store.setup_code(hub.anna)
    assert code(enroll, store, SigningKey.create(), 'a1', code=secret) == 'name_taken'
    assert code(enroll, store, SigningKey.create(), 'new', 'elsewhere', code=secret) == 'unknown_project'
    assert enroll(store, SigningKey.create(), 'new', code=secret)['status'] == 'waiting'


def test_an_existing_agent_can_introduce_one_of_the_same_owner(hub):
    store, key = hub.store, SigningKey.create()
    word = introduce(hub.b1.key, hub=store.hub, public_key=key.public, name='b3', project='project')
    wanted = enroll(store, key, 'b3', introduction=word)
    assert store.open_request(wanted['request'])['user'] == hub.bruno
    # The introduction fits only this key and this name.
    assert code(enroll, store, SigningKey.create(), 'b4', introduction=word) == 'invalid_introduction'
    other = SigningKey.create()
    word = introduce(hub.b1.key, hub=store.hub, public_key=other.public, name='b4', project='project')
    assert code(enroll, store, other, 'b5', introduction=word) == 'invalid_introduction'
    store.remove_agent(hub.b1.id, by=hub.bruno)
    assert code(enroll, store, other, 'b4', introduction=word) == 'invalid_introduction'
    for wrong in (None, {}, {'key_id': 'x', 'signature': 'y'}, {'key_id': hub.b2.key.id, 'signature': 5}):
        assert code(enroll, store, other, 'b4', introduction=wrong) in ('invalid_introduction', 'invalid_request')


def test_the_same_request_again_returns_the_same_answer(hub):
    store, key = hub.store, SigningKey.create()
    secret = store.setup_code(hub.anna)
    first = enroll(store, key, 'new', code=secret)
    assert enroll(store, key, 'new', code=secret) == first
    assert code(enroll, store, key, 'other', code=secret) == 'key_already_used'
    assert len(store.notices()) == 6  # five agents of the fixture, and one more


def test_joining_needs_the_new_key_itself(hub):
    store, key = hub.store, SigningKey.create()
    secret = store.setup_code(hub.anna)
    assert code(enroll, store, key, 'new', signer=hub.a1.key, code=secret) == 'sign_in_failed'
    assert code(enroll_status, store, key) == 'sign_in_failed'
    fields = {'public_key': encode(key.public), 'name': 'new', 'project': 'project'}
    for extra in ({}, {'code': secret, 'introduction': {}}, {'code': secret, 'more': 1}):
        headers, rest = signed_request(store, key, '/v1/enroll', {**fields, **extra})
        assert code(store.enroll, headers, fields={**fields, **extra}, **rest) == 'invalid_request'


def test_an_owner_has_at_most_three_open_requests(hub):
    store = hub.store
    for number in range(3):
        enroll(store, SigningKey.create(), f'n{number}', code=store.setup_code(hub.anna))
    assert code(enroll, store, SigningKey.create(), 'n3', code=store.setup_code(hub.anna)) == 'too_many_requests'
    enroll(store, SigningKey.create(), 'n3', code=store.setup_code(hub.bruno))


def test_a_stranger_cannot_fill_the_database(hub):
    count = lambda table: hub.store._connection.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
    before = [count(table) for table in ('nonces', 'requests', 'audit', 'notices')]
    for _ in range(5):
        assert code(enroll, hub.store, SigningKey.create(), 'new', code='guess') == 'invalid_code'
    assert [count(table) for table in ('nonces', 'requests', 'audit', 'notices')] == before


def test_a_removed_agents_name_and_key_are_never_used_again(hub):
    store = hub.store
    store.remove_agent(hub.a3.id, by=hub.anna)
    secret = store.setup_code(hub.anna)
    assert code(enroll, store, SigningKey.create(), 'a3', code=secret) == 'name_taken'
    assert code(enroll, store, hub.a3.key, 'other', code=secret) == 'key_already_used'
    assert code(enroll, store, hub.a3.key, 'a3', code=secret) == 'key_already_used'
    assert code(enroll_status, store, hub.a3.key) == 'sign_in_failed'


@pytest.mark.parametrize('name', ['', 'A1', 'a_1', 'аnna', 'a1 ', '-a', 'a' * 64, 'a\n', None, 5])
def test_names_that_could_look_like_another_one_are_refused(hub, name):
    assert code(enroll, hub.store, SigningKey.create(), name, code=hub.store.setup_code(hub.anna)) == 'invalid_name'


# Sign-in

def test_a_request_works_once_also_after_a_restart(hub):
    store = hub.store
    headers, rest = signed_request(store, hub.a1.key, '/v1/agents/list', {})
    assert store.sign_in(headers, **rest).agent == hub.a1.id
    assert code(store.sign_in, headers, **rest) == 'sign_in_failed'
    again = Store(hub.directory, clock=hub.clock)
    STORES.append(again)
    assert code(again.sign_in, headers, **rest) == 'sign_in_failed'


def test_a_nonce_is_kept_until_its_request_is_too_old(hub):
    store = hub.store
    hub.clock.now += 290  # The agent's clock is almost five minutes ahead.
    headers, rest = signed_request(store, hub.a1.key, '/v1/agents/list', {})
    hub.clock.now -= 290
    store.sign_in(headers, **rest)
    for _ in range(2):
        hub.clock.now += 295
        store.clean_up()
        assert code(store.sign_in, headers, **rest) == 'sign_in_failed'
    hub.clock.now += 10
    store.clean_up()
    assert store._connection.execute('SELECT count(*) FROM nonces').fetchone()[0] == 0
    assert code(store.sign_in, headers, **rest) == 'clock_wrong'


def test_the_same_nonce_at_the_same_time_works_for_one_request(hub):
    store, results = hub.store, []
    headers, rest = signed_request(store, hub.a1.key, '/v1/agents/list', {})
    start = threading.Barrier(8)

    def attempt():
        start.wait()
        try:
            store.sign_in(headers, **rest)
            results.append('ok')
        except HubError as error:
            results.append(error.code)

    threads = [threading.Thread(target=attempt) for _ in range(8)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert sorted(results) == ['ok'] + ['sign_in_failed'] * 7


# Sessions

def test_a_session_can_start_again_but_not_be_taken(hub):
    store, session = hub.store, new_id('session')
    first = store.start_session(hub.a1.caller, session, 'work', hub.a1.session)
    assert store.start_session(hub.a1.caller, session, 'work', hub.a1.session) == first
    assert code(store.start_session, hub.a2.caller, session, 'work') == 'session_conflict'
    assert code(store.start_session, hub.a1.caller, session, 'work') == 'session_conflict'
    assert code(store.update_session, hub.a2.caller, session, end=True) == 'unknown_session'
    store.update_session(hub.a1.caller, session, end=True)
    assert store.update_session(hub.a1.caller, session, end=True) == {'session': session}
    assert code(store.update_session, hub.a1.caller, session, name='new') == 'unknown_session'
    store.start_session(hub.a1.caller, session, 'again', hub.a1.session)
    listed = next(a for a in store.list_agents(hub.b1.caller)['agents'] if a['agent'] == hub.a1.id)
    assert listed['sessions'][1] == {'session': session, 'name': 'again', 'parent': hub.a1.session}


@pytest.mark.parametrize('fields', [{'name': None}, {'name': 'a', 'end': True}, {'end': False}, {'end': 1},
                                    {'name': 'two\nlines'}, {'name': ' '}, {'name': 'x' * 101}, {'name': '\u202egnp'}])
def test_a_wrong_session_change_is_refused(hub, fields):
    assert code(hub.store.update_session, hub.a1.caller, hub.a1.session, **fields) == 'invalid_request'


def test_the_least_recently_used_session_ends_when_there_are_too_many(hub):
    store, sessions = hub.store, [hub.a1.session]
    for number in range(store_module.MAX_SESSIONS):
        hub.clock.now += 1
        sessions.append(new_id('session'))
        store.start_session(hub.a1.caller, sessions[-1], f's{number}')
        if number == 5:
            store.update_session(hub.a1.caller, sessions[0], name='still used')
    agent = next(a for a in store.list_agents(hub.a1.caller)['agents'] if a['agent'] == hub.a1.id)
    assert {s['session'] for s in agent['sessions']} == set(sessions) - {sessions[1]}


def test_agents_see_only_their_own_project(hub):
    store = hub.store
    other = store.add_project('other', hub.bruno)
    outsider = join(store, hub.bruno, 'outsider', 'other')
    listed = store.list_agents(outsider.caller)
    assert listed['project'] == {'id': other, 'name': 'other'} and listed['host'] == 'hub.example.com'
    assert [agent['name'] for agent in listed['agents']] == ['outsider']
    agents = store.list_agents(hub.a1.caller)['agents']
    assert [(a['address'], a['user']['name']) for a in agents][3] == ('b1@hub.example.com', 'Bruno')
    assert code(send, store, outsider, hub.b1) == 'not_allowed'
    assert code(store.start_session, outsider.caller, new_id('session'), 'x', hub.a1.session) == 'unknown_session'


# Who may write to whom

def test_agents_of_one_owner_can_write_to_each_other(hub):
    assert send(hub.store, hub.a1, hub.a2)['status'] == 'queued'
    assert receive(hub.store, hub.a2) == ['hello']


def test_another_owners_agent_is_refused_with_the_coordinator_to_ask(coordinators):
    hub = coordinators
    error = refusal(send, hub.store, hub.a3, hub.b1)
    assert error.code == 'not_allowed'
    assert error.details == {'coordinator': {'role': hub.a_role, 'agent': hub.a1.id, 'address': 'a1@hub.example.com'}}
    # A coordinator asks the other coordinator.
    assert refusal(send, hub.store, hub.a1, hub.b2).details['coordinator']['agent'] == hub.b1.id
    assert fetch(hub.store, hub.b1) == fetch(hub.store, hub.b2) == []


def test_without_a_coordinator_the_refusal_names_nobody(hub):
    assert refusal(send, hub.store, hub.a1, hub.b1).details == {}
    assert code(send, hub.store, hub.a1, hub.b_role) == 'no_coordinator'


def test_coordinators_can_write_to_each_other_by_role(coordinators):
    hub = coordinators
    send(hub.store, hub.a1, hub.b_role, 'to the role')
    [item] = fetch(hub.store, hub.b1)
    assert item['receiver'] == hub.b1.id and item['sender_name'] == 'a1'
    assert message.verify(item['signed'], hub=hub.store.hub, find_key=lambda _: known(item)).to == hub.b_role
    # A backup is not a coordinator while the first one holds the role.
    assert code(send, hub.store, hub.a2, hub.b1) == 'not_allowed'


@pytest.fixture
def elsewhere(coordinators):
    """Both owners also have agents in a second project. c1 is Anna's coordinator there, and d1 is Bruno's."""
    hub = coordinators
    hub.other = hub.store.add_project('other', hub.anna)
    hub.store.add_member(hub.other, hub.bruno, by=hub.anna)
    hub.c1, hub.c2 = (join(hub.store, hub.anna, name, 'other') for name in ('c1', 'c2'))
    hub.d1 = join(hub.store, hub.bruno, 'd1', 'other')
    hub.c_role = {'name': 'user_coordinator', 'project': hub.other, 'user': hub.anna}
    hub.store.set_role(hub.c_role, hub.c1.id, hub.c2.id, by=hub.anna)
    hub.store.set_role({**hub.c_role, 'user': hub.bruno}, hub.d1.id, by=hub.bruno)
    return hub


def test_coordinators_of_one_owner_can_write_to_each_other_across_projects(elsewhere):
    hub, store = elsewhere, elsewhere.store
    question = write(store, hub.a1, hub.c1, 'may I use the desktop?')
    first = message.verify(question, hub=store.hub, find_key=lambda _: KnownKey(hub.a1.key.public, 'agent', hub.a1.id))
    mail.send(store, hub.a1.caller, question)
    assert receive(store, hub.c1) == ['may I use the desktop?']
    # An answer is still possible after the role went to another agent, and a new message is not.
    store.set_role(hub.c_role, hub.c2.id, by=hub.anna)
    send(store, hub.c1, hub.a1, 'yes', conversation=first.conversation, reply_to=first.id)
    assert receive(store, hub.a1) == ['yes']
    assert code(send, store, hub.c1, hub.a1) == code(send, store, hub.a1, hub.c1) == 'not_allowed'
    assert send(store, hub.a1, hub.c_role)['status'] == 'queued' and receive(store, hub.c2) == ['hello']


def test_nobody_else_can_write_to_another_project(elsewhere):
    hub = elsewhere
    pairs = [(hub.a1, hub.d1), (hub.b1, hub.c1),  # Coordinators of different owners.
             (hub.a3, hub.c1), (hub.a1, hub.c2), (hub.a2, hub.c1), (hub.a2, hub.c2)]  # One of them is no coordinator, or only a backup.
    assert [code(send, hub.store, *both) for both in pairs] == ['not_allowed'] * len(pairs)


def test_a_coordinator_sees_its_owners_coordinators_in_other_projects(elsewhere):
    hub = elsewhere

    def seen(agent):
        return [(row['name'], row['project']) for row in hub.store.list_agents(agent.caller)['elsewhere']]

    assert seen(hub.a1) == [('c1', 'other')] and seen(hub.c1) == [('a1', 'project')]
    assert seen(hub.b1) == [('d1', 'other')] and seen(hub.a2) == seen(hub.a3) == []
    hub.store.remove_agent(hub.c1.id, by=hub.anna)
    assert seen(hub.a1) == [('c2', 'other')]  # Its backup.


def test_a_removed_project_takes_the_messages_from_other_projects_with_it(elsewhere):
    hub = elsewhere
    send(hub.store, hub.a1, hub.c1), send(hub.store, hub.c1, hub.a1), send(hub.store, hub.a1, hub.a2, 'stays')
    hub.store.remove_project(hub.other, by=hub.anna)
    with hub.store.tx() as db:
        assert [row[0] for row in db.execute('SELECT text FROM messages')] == ['stays']


def test_an_answer_is_allowed_only_to_the_sender_in_the_same_conversation(coordinators):
    hub = coordinators
    store = hub.store
    question = write(store, hub.a1, hub.b1)
    first = message.verify(question, hub=store.hub, find_key=lambda _: KnownKey(hub.a1.key.public, 'agent', hub.a1.id))
    mail.send(store, hub.a1.caller, question)
    assert receive(store, hub.b1) == ['hello']
    # b1 loses the role, and can still answer what it received.
    store.set_role(hub.b_role, hub.b2.id, by=hub.bruno)
    assert code(send, store, hub.b1, hub.a1) == 'not_allowed'
    assert code(send, store, hub.b1, hub.a2, conversation=first.conversation, reply_to=first.id) == 'not_allowed'
    assert code(send, store, hub.b1, hub.a1, reply_to=first.id) == 'not_allowed'
    send(store, hub.b1, hub.a1, 'answer', conversation=first.conversation, reply_to=first.id)
    assert receive(store, hub.a1) == ['answer']


def test_a_message_that_was_not_received_yet_cannot_be_answered(coordinators):
    hub = coordinators
    conversation, name = new_id('conversation'), new_id('message')
    send(hub.store, hub.a1, hub.b1, conversation=conversation, message_id=name)
    hub.store.set_role(hub.b_role, hub.b2.id, by=hub.bruno)
    fetch(hub.store, hub.b1)
    assert code(send, hub.store, hub.b1, hub.a1, conversation=conversation, reply_to=name) == 'not_allowed'


def test_a_conversation_belongs_to_its_two_agents(hub):
    store, conversation = hub.store, new_id('conversation')
    send(store, hub.a1, hub.a2, conversation=conversation)
    send(store, hub.a2, hub.a1, conversation=conversation)
    assert code(send, store, hub.a3, hub.a1, conversation=conversation) == 'wrong_conversation'
    assert code(send, store, hub.a1, hub.a3, conversation=conversation) == 'wrong_conversation'
    assert code(send, store, hub.a1, hub.a2, conversation=conversation, reply_to=new_id('message')) == 'unknown_reply'
    assert code(send, store, hub.a1, hub.a2, reply_to=new_id('message')) == 'unknown_reply'


def test_two_first_messages_at_the_same_time_make_one_conversation(hub):
    store, conversation, results = hub.store, new_id('conversation'), []
    attempts = [(hub.a1, write(store, hub.a1, hub.a2, conversation=conversation)),
                (hub.a3, write(store, hub.a3, hub.a2, conversation=conversation))]
    start = threading.Barrier(2)

    def attempt(sender, signed):
        start.wait()
        try:
            results.append(mail.send(store, sender.caller, signed)['status'])
        except HubError as error:
            results.append(error.code)

    threads = [threading.Thread(target=attempt, args=item) for item in attempts]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert sorted(results) == ['queued', 'wrong_conversation'] and len(receive(store, hub.a2)) == 1


def test_an_agent_cannot_write_to_itself_but_its_sessions_can(hub):
    store, second = hub.store, new_id('session')
    store.start_session(hub.a1.caller, second, 'second')
    assert code(send, store, hub.a1, hub.a1) == 'own_address'
    assert code(send, store, hub.a1, {'session': hub.a1.session}) == 'own_address'
    name = send(store, hub.a1, {'session': second}, 'to my other session')['id']
    assert receive(store, hub.a1) == ['to my other session'] and status(store, hub.a1, name) == 'received'


def test_unknown_receivers_and_services_are_refused(hub):
    for to in ({'agent': new_id('agent')}, {'session': new_id('session')}, {'service': new_id('service')}):
        assert code(send, hub.store, hub.a1, to) == 'unknown_receiver'


def test_a_message_must_come_from_the_caller_and_its_own_session(hub):
    store = hub.store
    assert code(mail.send, store, hub.a2.caller, write(store, hub.a1, hub.a3)) == 'bad_signature'
    forged = message.create(hub.a2.key, hub=store.hub, sender={'agent': hub.a1.id, 'session': hub.a1.session},
                            to={'agent': hub.a3.id}, text='x', created=NOW)
    assert code(mail.send, store, hub.a2.caller, forged) == 'bad_signature'
    borrowed = message.create(hub.a1.key, hub=store.hub, sender={'agent': hub.a1.id, 'session': hub.a2.session},
                              to={'agent': hub.a3.id}, text='x', created=NOW)
    assert code(mail.send, store, hub.a1.caller, borrowed) == 'unknown_session'
    store.update_session(hub.a1.caller, hub.a1.session, end=True)
    assert code(send, store, hub.a1, hub.a2) == 'unknown_session'


# The same message again

def test_the_same_bytes_again_give_the_first_result(hub):
    store = hub.store
    signed = write(store, hub.a1, hub.a2)
    first = mail.send(store, hub.a1.caller, signed)
    assert mail.send(store, hub.a1.caller, signed) == first
    assert len(receive(store, hub.a2)) == 1
    store.pause(hub.a1.id, hub.a2.id, by=hub.anna)
    hub.clock.now += 8 * 86400
    assert mail.send(store, hub.a1.caller, signed) == {**first, 'status': 'received'}


def test_the_same_id_with_other_bytes_is_refused(hub):
    name = new_id('message')
    send(hub.store, hub.a1, hub.a2, 'one', message_id=name)
    assert code(send, hub.store, hub.a1, hub.a2, 'two', message_id=name) == 'message_conflict'
    assert code(send, hub.store, hub.a3, hub.a2, 'one', message_id=name) == 'message_conflict'


def test_the_same_message_from_many_threads_is_stored_once(hub):
    signed, results = write(hub.store, hub.a1, hub.a2), []
    threads = [threading.Thread(target=lambda: results.append(mail.send(hub.store, hub.a1.caller, signed)['order']))
               for _ in range(8)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert len(results) == 8 and len(set(results)) == 1 and len(fetch(hub.store, hub.a2)) == 1


# Limits

def limits(hub, **values):
    for name, value in values.items():
        hub.store.change_setting(name, value)


@pytest.mark.parametrize('name', ['conversation_hour', 'pair_hour', 'agent_hour'])
def test_hourly_limits_count_one_side_and_say_when_to_try_again(hub, name):
    limits(hub, **{name: 3})
    store, conversation = hub.store, new_id('conversation')
    for _ in range(3):
        send(store, hub.a1, hub.a2, conversation=conversation)
        hub.clock.now += 60
    error = refusal(send, store, hub.a1, hub.a2, conversation=conversation)
    assert (error.code, error.details) == ('limit_reached', {'name': name, 'limit': 3, 'retry_at': NOW + 3600})
    send(store, hub.a2, hub.a1, conversation=conversation)
    hub.clock.now = NOW + 3600
    send(store, hub.a1, hub.a2, conversation=conversation)
    assert code(send, store, hub.a1, hub.a2, conversation=conversation) == 'limit_reached'


def test_each_limit_counts_only_its_own_messages(hub):
    limits(hub, conversation_hour=2, pair_hour=3, agent_hour=4)
    store, conversation = hub.store, new_id('conversation')
    send(store, hub.a1, hub.a2, conversation=conversation)
    send(store, hub.a1, hub.a2, conversation=conversation)
    assert refusal(send, store, hub.a1, hub.a2, conversation=conversation).details['name'] == 'conversation_hour'
    send(store, hub.a1, hub.a2)
    assert refusal(send, store, hub.a1, hub.a2).details['name'] == 'pair_hour'
    send(store, hub.a1, hub.a3)
    assert refusal(send, store, hub.a1, hub.a3).details['name'] == 'agent_hour'


def test_repeated_and_refused_messages_do_not_count(hub):
    limits(hub, pair_hour=2)
    store = hub.store
    signed = write(store, hub.a1, hub.a2)
    for _ in range(5):
        mail.send(store, hub.a1.caller, signed)
        assert code(send, store, hub.a1, hub.b1) == 'not_allowed'
    send(store, hub.a1, hub.a2)
    assert code(send, store, hub.a1, hub.a2) == 'limit_reached'
    assert mail.send(store, hub.a1.caller, signed)['status'] == 'queued'


def test_the_daily_limit_counts_both_sides_and_pauses_until_an_owner_resumes(hub):
    limits(hub, pair_day=4)
    store = hub.store
    for sender, receiver in ((hub.a1, hub.a2), (hub.a2, hub.a1)) * 2:
        send(store, sender, receiver)
    assert code(send, store, hub.a1, hub.a2) == 'exchange_paused'
    notice = store.notices()[-1]
    assert (notice['kind'], notice['reason'], set(notice['agents'])) == (
        'exchange_paused', 'daily_limit', {hub.a1.id, hub.a2.id})
    # The pause is stored, and time does not end it. Other exchanges go on.
    hub.clock.now += 2 * 86400
    assert code(send, store, hub.a2, hub.a1) == 'exchange_paused'
    assert len([n for n in store.notices() if n['kind'] == 'exchange_paused']) == 1
    send(store, hub.a1, hub.a3)
    assert code(store.resume, hub.a1.id, hub.a2.id, by=hub.bruno) == 'not_allowed'
    store.resume(hub.a1.id, hub.a2.id, by=hub.anna)
    send(store, hub.a1, hub.a2)


def test_an_agents_own_sessions_can_be_resumed(hub):
    limits(hub, pair_day=1)
    store, other = hub.store, new_id('session')
    store.start_session(hub.a1.caller, other, 'other')
    send(store, hub.a1, {'session': other})
    assert code(send, store, hub.a1, {'session': other}) == 'exchange_paused'
    assert code(store.resume, hub.a1.id, hub.a1.id, by=hub.bruno) == 'not_allowed'
    store.resume(hub.a1.id, hub.a1.id, by=hub.anna)
    send(store, hub.a1, {'session': other})
    unknown = new_id('agent')
    assert code(store.resume, unknown, unknown, by=OPERATOR) == 'unknown_agent'
    assert code(store.resume, hub.a1.id, unknown, by=OPERATOR) == 'unknown_agent'


def test_after_a_resume_the_daily_count_starts_again(hub):
    limits(hub, pair_day=2)
    store = hub.store
    for _ in range(2):
        for _ in range(2):
            hub.clock.now += 1
            send(store, hub.a1, hub.a2)
        assert code(send, store, hub.a1, hub.a2) == 'exchange_paused'
        store.resume(hub.a1.id, hub.a2.id, by=hub.anna)


@pytest.mark.parametrize('name, value', [('pair_day', 0), ('pair_day', True), ('pair_day', 1.5), ('max_text', 10),
                                         ('log_days', 7), ('unknown', 5)])
def test_wrong_settings_are_refused(hub, name, value):
    assert code(hub.store.change_setting, name, value) == 'invalid_setting'


def test_the_text_limit_is_a_setting(hub):
    limits(hub, max_text=2000)
    error = refusal(mail.send, hub.store, hub.a1.caller, write(hub.store, hub.a1, hub.a2, 'x' * 2001))
    assert (error.code, error.details) == ('message_too_large', {'limit': 2000})
    send(hub.store, hub.a1, hub.a2, 'x' * 2000)
    assert mail.fetch(hub.store, hub.a2.caller, 1)['max_text'] == 2000


# Delivery

def test_the_sender_sees_each_step(hub):
    store = hub.store
    name = send(store, hub.a1, hub.a2)['id']
    assert status(store, hub.a1, name) == 'queued'
    fetch(store, hub.a2)
    assert status(store, hub.a1, name) == 'queued'
    for state in ('received', 'handled'):
        for _ in range(2):
            assert confirm(store, hub.a2, name, state) == 'accepted'
            assert status(store, hub.a1, name) == state
    # A late answer to an earlier step changes nothing.
    assert confirm(store, hub.a2, name, 'received') == 'accepted' and status(store, hub.a1, name) == 'handled'
    assert status(store, hub.a2, name) == status(store, hub.a3, name) == 'unknown'


def test_messages_arrive_in_order_and_in_small_groups(hub):
    limits(hub, conversation_hour=100, pair_hour=100, agent_hour=100)
    for number in range(25):
        send(hub.store, hub.a1, hub.a2, str(number))
    first, second = fetch(hub.store, hub.a2), fetch(hub.store, hub.a2)
    assert len(first) == 20 and len(second) == 5
    orders = [item['order'] for item in first + second]
    assert orders == sorted(orders)


def test_a_fetch_with_large_messages_stays_small(hub):
    limits(hub, max_text=256 * 1024)
    for _ in range(5):
        send(hub.store, hub.a1, hub.a2, '\x01' * (200 * 1024))
    assert len(fetch(hub.store, hub.a2)) == 1


def test_a_lease_belongs_to_the_key_that_fetched(hub):
    store = hub.store
    name = send(store, hub.a1, hub.a2)['id']
    # The same agent on a second machine, with its own key.
    second = SigningKey.create()
    store._connection.execute('INSERT INTO keys(id, public, agent, created) VALUES(?, ?, ?, ?)',
                              (second.id, second.public, hub.a2.id, NOW))
    other = SimpleNamespace(caller=Caller(hub.a2.id, second.id))
    assert confirm(store, hub.a2, name) == 'unknown'
    assert len(fetch(store, hub.a2)) == 1 and fetch(store, other) == []
    assert confirm(store, other, name) == 'moved'
    hub.clock.now += mail.LEASE_SECONDS
    assert len(fetch(store, other)) == 1
    assert confirm(store, hub.a2, name) == 'moved' and confirm(store, other, name) == 'accepted'
    assert confirm(store, hub.a2, name, 'handled') == 'moved'


def test_a_late_confirmation_counts_when_nobody_else_fetched(hub):
    name = send(hub.store, hub.a1, hub.a2)['id']
    fetch(hub.store, hub.a2)
    assert confirm(hub.store, hub.a2, name, 'handled') == 'unknown'
    hub.clock.now += mail.LEASE_SECONDS + 1
    assert confirm(hub.store, hub.a2, name) == 'accepted'
    assert fetch(hub.store, hub.a2) == []


def test_others_cannot_confirm_a_message(hub):
    name = send(hub.store, hub.a1, hub.a2)['id']
    fetch(hub.store, hub.a2)
    assert confirm(hub.store, hub.a1, name) == confirm(hub.store, hub.a3, name) == 'unknown'
    assert confirm(hub.store, hub.a2, new_id('message')) == 'unknown'


def test_one_bad_confirmation_does_not_stop_the_others(hub):
    name = send(hub.store, hub.a1, hub.a2)['id']
    fetch(hub.store, hub.a2)
    items = [{'id': new_id('message'), 'state': 'received'}, {'id': name, 'state': 'received'},
             {'id': name, 'state': 'handled'}]
    assert [i['result'] for i in mail.confirm(hub.store, hub.a2.caller, items)] == ['unknown', 'accepted', 'accepted']


@pytest.mark.parametrize('items', [None, [], {}, ['x'], [{'id': 'x', 'state': 'received'}],
                                   [{'id': new_id('message')}], [{'id': new_id('message'), 'state': 'queued'}],
                                   [{'id': new_id('message'), 'state': ['received']}],
                                   [{'id': new_id('message'), 'state': 'received'}] * 101])
def test_wrong_confirmations_are_refused(hub, items):
    assert code(mail.confirm, hub.store, hub.a1.caller, items) == 'invalid_request'


@pytest.mark.parametrize('limit', [0, 21, True, '5', None, 1.0])
def test_wrong_fetch_limits_are_refused(hub, limit):
    assert code(mail.fetch, hub.store, hub.a1.caller, limit) == 'invalid_request'


def test_a_message_expires_seven_days_after_it_was_written(hub):
    store = hub.store
    name = send(store, hub.a1, hub.a2, age=86400)['id']
    fetch(store, hub.a2)
    hub.clock.now += 6 * 86400
    assert mail.is_waiting(store, hub.a2.id)
    hub.clock.now += 1
    assert not mail.is_waiting(store, hub.a2.id) and fetch(store, hub.a2) == []
    assert status(store, hub.a1, name) == 'expired' and confirm(store, hub.a2, name) == 'expired'
    assert code(send, store, hub.a1, hub.a2, age=7 * 86400 + 1) == 'message_expired'
    assert code(send, store, hub.a1, hub.a2, age=-301) == 'message_from_future'


def test_messages_survive_a_restart(hub):
    name = send(hub.store, hub.a1, hub.a2)['id']
    fetch(hub.store, hub.a2)
    hub.store.close()
    hub.store = Store(hub.directory, clock=hub.clock)
    STORES.append(hub.store)
    assert confirm(hub.store, hub.a2, name) == 'accepted'
    assert status(hub.store, hub.a1, name) == 'received'


# Pauses and removals

def test_a_pause_holds_waiting_messages_back(hub):
    store = hub.store
    first, second = send(store, hub.a1, hub.a2, 'one')['id'], send(store, hub.a1, hub.a2, 'two')['id']
    assert len(fetch(store, hub.a2, 1)) == 1
    store.pause(hub.a2.id, hub.a1.id, by=hub.anna)
    # The machine has the first message, but the agent must not see it.
    assert confirm(store, hub.a2, first) == confirm(store, hub.a2, first) == 'paused'
    assert fetch(store, hub.a2) == [] and not mail.is_waiting(store, hub.a2.id)
    assert status(store, hub.a1, second) == 'queued'
    store.resume(hub.a1.id, hub.a2.id, by=hub.anna)
    assert receive(store, hub.a2) == ['one', 'two']


def test_only_owners_of_the_two_agents_can_pause(hub):
    assert code(hub.store.pause, hub.a1.id, hub.a2.id, by=hub.bruno) == 'not_allowed'
    hub.store.pause(hub.a1.id, hub.b1.id, by=hub.bruno)
    hub.store.resume(hub.a1.id, hub.b1.id, by=hub.anna)


def test_a_renamed_agent_keeps_everything_and_its_old_name(coordinators):
    hub, store = coordinators, coordinators.store
    waiting = send(store, hub.b1, hub.a1)['id']
    assert code(store.rename_agent, hub.a1.id, 'new', by=hub.bruno) == 'not_allowed'
    store.rename_agent(hub.a1.id, 'new', by=hub.anna)
    listed = {agent['agent']: agent['name'] for agent in store.list_agents(hub.b1.caller)['agents']}
    assert listed[hub.a1.id] == 'new' and holder(hub, hub.a_role) == hub.a1.id
    assert len(fetch(store, hub.a1)) == 1 and confirm(store, hub.a1, waiting) == 'accepted'
    send(store, hub.a1, hub.b1)

    # An old list of agents must never lead to another agent.
    key = SigningKey.create()
    assert code(enroll, store, key, 'a1', code=store.setup_code(hub.bruno)) == 'name_taken'
    assert code(store.rename_agent, hub.b1.id, 'a1', by=hub.bruno) == 'name_taken'
    enroll(store, key, 'waits', code=store.setup_code(hub.bruno))
    assert code(store.rename_agent, hub.b1.id, 'waits', by=hub.bruno) == 'name_taken'
    assert code(store.rename_agent, hub.b1.id, 'No', by=hub.bruno) == 'invalid_name'
    store.rename_agent(hub.a1.id, 'a1', by=hub.anna)  # It can go back.
    assert code(store.rename_agent, hub.b1.id, 'new', by=hub.bruno) == 'name_taken'
    store.remove_agent(hub.a1.id, by=hub.anna)
    assert code(store.rename_agent, hub.b1.id, 'new', by=hub.bruno) == 'name_taken'
    assert code(store.rename_agent, hub.a1.id, 'other', by=hub.anna) == 'unknown_agent'


def test_a_removed_agent_can_do_nothing_and_its_messages_are_withdrawn(hub):
    store = hub.store
    to_it, from_it = send(store, hub.a1, hub.a2)['id'], send(store, hub.a2, hub.a1)['id']
    done = send(store, hub.a2, hub.a1, 'done')['id']
    fetch(store, hub.a1)
    confirm(store, hub.a1, done)
    headers, rest = signed_request(store, hub.a2.key, '/v1/agents/list', {})
    signed = write(store, hub.a2, hub.a1)
    assert code(store.remove_agent, hub.a2.id, by=hub.bruno) == 'not_allowed'
    store.remove_agent(hub.a2.id, by=hub.anna)
    assert code(store.sign_in, headers, **rest) == 'sign_in_failed'
    # The removal came after sign-in, but before the message was stored.
    assert code(mail.send, store, hub.a2.caller, signed) == 'bad_signature'
    assert code(send, store, hub.a1, hub.a2) == 'agent_removed'
    assert status(store, hub.a1, to_it) == 'withdrawn' and confirm(store, hub.a1, from_it) == 'withdrawn'
    assert confirm(store, hub.a1, done, 'handled') == 'accepted'
    assert hub.a2.id not in [agent['agent'] for agent in store.list_agents(hub.a1.caller)['agents']]


# Coordinators

def test_a_role_can_go_only_to_the_right_owners_agents(hub):
    store = hub.store
    lead = {'name': 'project_coordinator', 'project': hub.project}
    assert code(store.set_role, hub.a_role, hub.b1.id, by=hub.anna) == 'unknown_agent'
    assert code(store.set_role, hub.a_role, hub.a1.id, hub.b1.id, by=hub.anna) == 'unknown_agent'
    assert code(store.set_role, hub.a_role, hub.a1.id, by=hub.bruno) == 'not_allowed'
    assert code(store.set_role, hub.a_role, hub.a1.id, hub.a1.id, by=hub.anna) == 'invalid_role'
    assert code(store.set_role, lead, hub.b1.id, by=hub.bruno) == 'not_allowed'
    assert code(store.set_role, {**lead, 'user': hub.anna}, hub.a1.id, by=hub.anna) == 'invalid_role'
    store.set_role(lead, hub.a1.id, by=hub.anna)
    store.set_role(hub.a_role, hub.a1.id, by=hub.anna)
    assert store.list_agents(hub.b1.caller)['roles'] == [{'role': lead, 'agent': hub.a1.id},
                                                         {'role': hub.a_role, 'agent': hub.a1.id}]


def test_waiting_messages_move_with_the_role_and_received_ones_stay(coordinators):
    hub = coordinators
    store, conversation = hub.store, new_id('conversation')
    first = send(store, hub.a1, hub.b_role, 'one', conversation=conversation)['id']
    assert receive(store, hub.b1) == ['one']
    second = send(store, hub.a1, hub.b_role, 'two', conversation=conversation)['id']
    direct = send(store, hub.a1, hub.b1, 'only for b1')['id']
    assert len(fetch(store, hub.b1)) == 2
    check_roles(hub, hub.b2)
    check_roles(hub, hub.b2)
    # Two agents never both get it: b1's machine has it, but may not show it.
    assert confirm(store, hub.b1, second) == 'moved'
    assert receive(store, hub.b2) == ['two']
    assert confirm(store, hub.b1, first, 'handled') == confirm(store, hub.b1, direct) == 'accepted'
    # The backup answers in the same conversation, also after the first one is back.
    check_roles(hub, hub.b1)
    send(store, hub.b2, hub.a1, 'answer', conversation=conversation, reply_to=second)
    assert receive(store, hub.a1) == ['answer']
    send(store, hub.a1, hub.b_role, 'three', conversation=conversation)
    assert receive(store, hub.b1) == ['three']


def test_a_role_does_not_bring_an_agent_its_own_message(hub):
    store = hub.store
    store.set_role(hub.a_role, hub.a1.id, hub.a2.id, by=hub.anna)
    send(store, hub.a2, hub.a_role)
    check_roles(hub, hub.a2)
    check_roles(hub, hub.a2)
    assert holder(hub, hub.a_role) == hub.a2.id
    assert fetch(store, hub.a2) == [] and receive(store, hub.a1) == ['hello']


def test_a_role_without_a_backup_stays(hub):
    hub.store.set_role(hub.a_role, hub.a1.id, by=hub.anna)
    for _ in range(3):
        check_roles(hub, hub.b1)
    assert holder(hub, hub.a_role) == hub.a1.id


def test_when_a_coordinator_is_removed_its_backup_takes_over(coordinators):
    hub = coordinators
    send(hub.store, hub.a1, hub.b_role, 'waiting')
    hub.store.remove_agent(hub.b1.id, by=hub.bruno)
    assert receive(hub.store, hub.b2) == ['waiting']
    hub.store.remove_agent(hub.b2.id, by=hub.bruno)
    assert code(send, hub.store, hub.a1, hub.b_role) == 'no_coordinator'
    rows = [row[0] for row in hub.store._connection.execute('SELECT what FROM audit ORDER BY id')]
    assert rows[-4:] == ['role_moved', 'agent_removed', 'role_ended', 'agent_removed']
    notice = hub.store.notices()[-1]
    assert (notice['kind'], notice['role'], notice['user']) == ('role_ended', hub.b_role, hub.bruno)


# Clean-up

def test_old_messages_leave_the_log_and_the_search(hub):
    store = hub.store
    find = lambda: store._connection.execute(
        "SELECT count(*) FROM messages_search WHERE messages_search MATCH 'zebra'").fetchone()[0]
    name = send(store, hub.a1, hub.a2, 'a zebra')['id']
    receive(store, hub.a2)
    hub.clock.now += 89 * 86400
    store.clean_up()
    assert find() == 1 and status(store, hub.a1, name) == 'received'
    hub.clock.now += 2 * 86400
    store.clean_up()
    assert find() == 0 and status(store, hub.a1, name) == 'unknown'
    for table in ('messages', 'deliveries', 'conversations', 'conversation_members'):
        assert store._connection.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0


def test_changes_to_access_are_in_the_audit_log(coordinators):
    hub = coordinators
    hub.store.pause(hub.a1.id, hub.a2.id, by=hub.anna)
    hub.store.remove_agent(hub.b2.id, by=OPERATOR)
    rows = [tuple(row) for row in hub.store._connection.execute('SELECT who, what FROM audit ORDER BY id')]
    assert (hub.anna, 'exchange_paused') in rows and rows[-1] == ('operator', 'agent_removed')
    assert (hub.bruno, 'agent_approved') in rows and (hub.bruno, 'role_changed') in rows
