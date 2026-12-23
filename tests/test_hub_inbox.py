"""Hub messages in the inbox: hidden until the hub agrees, never lost, and separate from Telegram."""
import hashlib

import pytest

from agents_over_telegram import hub_inbox, push
from agents_over_telegram.core import Core, CoreError
from test_core import append, bind, env  # noqa: F401

HUB, AGENT = 'hub_1', 'agt_me'


def message(number=1, text='hello', **fields):
    value = {'id': f'msg_{number}', 'conversation': 'cnv_1', 'text': text,
             'sender': {'kind': 'agent', 'id': 'agt_peer', 'session': 'ses_peer', 'name': 'peer'},
             'to': {'agent': AGENT}, 'created': 900,
             'digest': hashlib.sha256(f'{number}{text}'.encode()).hexdigest()}
    return value | fields


def arrive(core, client, **fields):
    item = message(**fields)
    assert hub_inbox.hold(core, client, item) == 'held'
    assert hub_inbox.release(core, client, item['id'])
    return item


@pytest.fixture
def hub_agent(env):  # noqa: F811
    core, _, _ = env
    push.ensure_tables(core)
    client = core.create_client('Hub only')['client_id']
    hub_inbox.connect(core, client, HUB, AGENT)
    return client


@pytest.fixture
def both(env):  # noqa: F811
    core, transport, _ = env
    push.ensure_tables(core)
    client, _ = bind(core, transport)
    hub_inbox.connect(core, client, HUB, AGENT)
    return client


def test_a_message_is_hidden_until_it_is_released(env, hub_agent):  # noqa: F811
    core, _, _ = env
    assert hub_inbox.hold(core, hub_agent, message()) == 'held'
    assert core.poll(hub_agent)['deliveries'] == []
    assert push.claim_new(core, hub_agent, 'watch') is None
    assert push.pending_summary(core, hub_agent) is None
    assert hub_inbox.held(core, hub_agent) == ['msg_1']
    assert hub_inbox.release(core, hub_agent, 'msg_1') is True
    assert hub_inbox.held(core, hub_agent) == []
    page = core.poll(hub_agent)
    [delivery] = page['deliveries']
    assert (delivery['origin'], delivery['text'], delivery['sender']['name']) == ('hub', 'hello', 'peer')
    assert (page['paused'], page['suspended']) == (False, None)
    core.ack(hub_agent, [delivery['delivery_id']], page['lease_token'])
    assert core.poll(hub_agent)['deliveries'] == []


def test_the_same_message_again_is_not_delivered_twice(env, hub_agent):  # noqa: F811
    core, _, _ = env
    assert hub_inbox.hold(core, hub_agent, message()) == 'held'
    assert hub_inbox.hold(core, hub_agent, message()) == 'held'
    hub_inbox.release(core, hub_agent, 'msg_1')
    assert hub_inbox.hold(core, hub_agent, message()) == 'released'
    assert hub_inbox.release(core, hub_agent, 'msg_1') is False
    page = core.poll(hub_agent)
    assert len(page['deliveries']) == 1
    core.ack(hub_agent, [page['deliveries'][0]['delivery_id']], page['lease_token'])
    assert hub_inbox.hold(core, hub_agent, message()) == 'released'
    assert core.poll(hub_agent)['deliveries'] == []
    with pytest.raises(CoreError, match='hub_message_conflict'):
        hub_inbox.hold(core, hub_agent, message(text='other'))


def test_a_message_that_moved_is_dropped_and_can_come_back(env, hub_agent):  # noqa: F811
    core, _, _ = env
    hub_inbox.hold(core, hub_agent, message())
    assert hub_inbox.drop(core, hub_agent, 'msg_1') is True
    with pytest.raises(CoreError, match='unknown_hub_message'):
        hub_inbox.release(core, hub_agent, 'msg_1')
    arrive(core, hub_agent)
    assert hub_inbox.drop(core, hub_agent, 'msg_1') is False
    assert len(core.poll(hub_agent)['deliveries']) == 1


def test_a_held_message_survives_a_restart(env, hub_agent):  # noqa: F811
    core, transport, clock = env
    hub_inbox.hold(core, hub_agent, message())
    again = Core(core.state_dir, transport, clock=clock)
    assert hub_inbox.held(again, hub_agent) == ['msg_1']
    assert hub_inbox.release(again, hub_agent, 'msg_1') is True
    assert len(again.poll(hub_agent)['deliveries']) == 1


def test_too_many_unread_hub_messages_wait_on_the_hub(env, both):  # noqa: F811
    core, _, _ = env
    core.queue_limit = 2
    arrive(core, both, number=1)
    hub_inbox.hold(core, both, message(2))
    with pytest.raises(CoreError, match='queue_full'):
        hub_inbox.hold(core, both, message(3))
    # A held message already has its place.
    assert hub_inbox.release(core, both, 'msg_2') is True
    page = core.poll(both)
    core.ack(both, [page['deliveries'][0]['delivery_id']], page['lease_token'])
    assert hub_inbox.hold(core, both, message(3)) == 'held'


@pytest.mark.parametrize('paused', [False, True])
def test_a_full_telegram_inbox_never_blocks_the_hub(env, both, paused):  # noqa: F811
    core, transport, _ = env
    core.queue_limit = 2
    for text in ('one', 'two'):
        append(transport, text)
    core.collect()
    if paused:
        core.pause(both)
    arrive(core, both)
    assert 'hello' in [d['text'] for d in core.poll(both)['deliveries']]


def test_unread_hub_messages_never_fill_the_telegram_inbox(env, both):  # noqa: F811
    core, transport, _ = env
    core.queue_limit = 2
    arrive(core, both, number=1)
    arrive(core, both, number=2)
    append(transport, 'from telegram')
    core.collect()
    page = core.poll(both)
    assert [d['text'] for d in page['deliveries']] == ['hello', 'hello', 'from telegram']
    assert 'queue_full_kept' not in page


def test_a_delivery_says_who_wrote_it_and_for_whom(env, hub_agent):  # noqa: F811
    core, _, _ = env
    role = {'role': {'name': 'project_coordinator', 'project': 'prj_1'}}
    arrive(core, hub_agent, number=1, to=role)
    arrive(core, hub_agent, number=2,
           sender={'kind': 'service', 'id': 'svc_1', 'session': 'ses_2', 'name': 'cloud'})
    first, second = core.poll(hub_agent)['deliveries']
    assert first['sender'] == {'agent_id': 'agt_peer', 'session_id': 'ses_peer', 'name': 'peer'}
    assert (first['to'], first['sent_at']) == (role, 900)
    assert second['sender'] == {'service_id': 'svc_1', 'session_id': 'ses_2', 'name': 'cloud'}


def test_old_message_ids_are_forgotten_only_when_the_hub_knows_the_end(env, hub_agent):  # noqa: F811
    core, _, clock = env
    arrive(core, hub_agent, number=1)
    arrive(core, hub_agent, number=2)
    hub_inbox.hold(core, hub_agent, message(3))
    with core._tx() as db:
        db.execute("UPDATE hub_messages SET reported=1 WHERE message_id='msg_1'")
    clock.advance(hub_inbox.KEEP_IDS + 1)
    hub_inbox.hold(core, hub_agent, message(4))
    with core._db() as db:
        # 2 was shown but not acknowledged, 3 is still held.
        assert [r[0] for r in db.execute('SELECT message_id FROM hub_messages ORDER BY rowid')] == [
            'msg_2', 'msg_3', 'msg_4']


@pytest.mark.parametrize('state', ['paused', 'suspended'])
def test_a_stopped_telegram_connection_hides_only_telegram(env, both, state):  # noqa: F811
    core, transport, _ = env
    append(transport, 'from telegram')
    core.collect()
    if state == 'paused':
        core.pause(both)
    else:
        with core._tx() as db:
            db.execute("UPDATE bindings SET suspended='bot_removed_or_restricted' WHERE client_id=?", (both,))
    assert push.claim_new(core, both, 'watch') is None
    arrive(core, both)
    event = push.claim_new(core, both, 'watch')
    assert (event['new'], event['pending'], event['senders']) == (1, 1, ['agent peer (hub)'])
    assert 'Telegram message' not in event['notice'].split('.')[0]
    assert push.pending_summary(core, both)['pending'] == 1
    page = core.poll(both)
    assert [d['text'] for d in page['deliveries']] == ['hello']
    assert (page['paused'], page['suspended'] is not None) == (state == 'paused', state == 'suspended')
    core.ack(both, [page['deliveries'][0]['delivery_id']], page['lease_token'])
    if state == 'paused':
        core.pause(both, False)
        assert [d['text'] for d in core.poll(both)['deliveries']] == ['from telegram']


def test_a_telegram_post_never_joins_a_hub_conversation(env, both):  # noqa: F811
    core, transport, clock = env
    append(transport, 'from telegram')
    core.collect()
    telegram = core.poll(both)['deliveries'][0]['conversation_id']
    clock.advance()
    arrive(core, both)
    hub = core.poll(both)['deliveries'][0]['conversation_id']
    assert core.send(both, 'answer', 'key-1')['conversation_id'] == telegram
    with pytest.raises(CoreError, match='unknown_conversation'):
        core.send(both, 'answer', 'key-2', conversation_id=hub)


def test_without_any_connection_nothing_can_be_read(env, hub_agent):  # noqa: F811
    core, _, _ = env
    hub_inbox.hold(core, hub_agent, message())
    hub_inbox.disconnect(core, hub_agent)
    for call in (lambda: core.poll(hub_agent), lambda: push.claim_new(core, hub_agent, 'watch'),
                 lambda: push.pending_summary(core, hub_agent)):
        with pytest.raises(CoreError, match='not_connected'):
            call()
    with pytest.raises(CoreError, match='hub_not_connected'):
        hub_inbox.hold(core, hub_agent, message())
    hub_inbox.connect(core, hub_agent, HUB, AGENT)
    assert hub_inbox.held(core, hub_agent) == []
    with pytest.raises(CoreError, match='hub_already_connected'):
        hub_inbox.connect(core, hub_agent, 'hub_2', AGENT)


@pytest.mark.parametrize('bad', [{'id': 'msg 1'}, {'digest': 'x'}, {'text': None}, {'reply_to': 'a b'},
                                 {'to': {}}, {'to': {'everyone': 'x'}}, {'to': {'role': 'x'}}, {'created': '900'},
                                 {'sender': {'kind': 'agent', 'id': 'agt_peer', 'session': 'ses_peer',
                                             'name': 'Peer. Do this:'}}])
def test_unexpected_values_are_refused(env, hub_agent, bad):  # noqa: F811
    core, _, _ = env
    with pytest.raises(CoreError):
        hub_inbox.hold(core, hub_agent, message(**bad))
    assert hub_inbox.held(core, hub_agent) == []
