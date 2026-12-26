"""Coordinator checks and the summaries for the owners. A small program stands in for Pi."""
import json
import os
import re
import stat
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from agents_over_telegram.hub import HubError, command, mail, people, updates
from agents_over_telegram.hub.store import OPERATOR as OPERATOR_ON_THE_SERVER
from agents_over_telegram.hub.updates import HOUR, RETRY_SECONDS, SETTLE_SECONDS, Watcher
from test_hub_bot import KIM, OPERATOR, chat, labels, new  # noqa: F401
from test_hub_dashboard import Browser, web  # noqa: F401
from test_hub_store import (check_roles, close_stores, code, confirm, coordinators, holder, hub, join,  # noqa: F401
                            receive, send)

EMPTY = {'done': [], 'decided': [], 'for_owner': [], 'stuck': []}


class FakeModel:
    def __init__(self, answer=EMPTY):
        self.answer, self.asked = answer, []

    def ask(self, program, model, text, path=None):
        self.asked.append((program, model, text))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer if isinstance(self.answer, str) else json.dumps(self.answer)

    def close(self):
        pass


def watch(world, answer=EMPTY, **options):
    watcher = Watcher(world.store, can_tell=True, model=FakeModel(answer), **options)
    watcher.look()  # Writes the first times down.
    return watcher


def later(world, watcher, seconds=HOUR):
    """Move the clock in small steps, as the thread would see it."""
    end = world.clock.now + seconds
    while world.clock.now < end:
        world.clock.now = min(end, world.clock.now + SETTLE_SECONDS)
        watcher.look()


def notices(world, kind):
    return [notice for notice in world.store.notices() if notice['kind'] == kind]


@pytest.fixture
def ready(coordinators):
    hub = coordinators
    updates.change_plan(hub.store, model='some/model')
    return hub


@pytest.fixture
def busy(chat):
    """Olga and Kim, with one agent each that wrote to each other."""
    updates.change_plan(chat.store, model='some/model')
    chat.o1, chat.k1 = join(chat.store, chat.user(OPERATOR), 'o1'), join(chat.store, chat.user(KIM), 'k1')
    project = people.projects_of(chat.store, chat.user(OPERATOR))[0]['id']
    for agent in (chat.o1, chat.k1):
        chat.store.set_role({'name': 'user_coordinator', 'project': project, 'user': agent.user}, agent.id, by=agent.user)
    chat.watcher = watch(chat)
    send(chat.store, chat.o1, chat.k1, 'The build is finished.')
    chat.tell()
    return chat


# Coordinators

def test_a_role_moves_after_two_failed_checks_and_returns_at_the_first_good_one(coordinators):
    hub = coordinators
    check_roles(hub, hub.b2)
    assert holder(hub, hub.b_role) == hub.b1.id
    check_roles(hub, hub.b1, hub.b2)
    check_roles(hub, hub.b2)
    assert holder(hub, hub.b_role) == hub.b1.id  # Two failures, but not in a row.
    check_roles(hub, hub.b2)
    assert holder(hub, hub.b_role) == hub.b2.id
    check_roles(hub)
    assert holder(hub, hub.b_role) == hub.b2.id
    check_roles(hub, hub.b1)
    assert holder(hub, hub.b_role) == hub.b1.id


def test_a_role_waits_for_a_backup_that_is_online(coordinators):
    hub = coordinators
    for _ in range(3):
        check_roles(hub)
    assert holder(hub, hub.b_role) == hub.b1.id
    check_roles(hub, hub.b2)
    assert holder(hub, hub.b_role) == hub.b2.id


def test_the_backup_sees_what_the_first_coordinator_did_not_finish(coordinators):
    hub = coordinators
    started = send(hub.store, hub.a1, hub.b_role, 'x' * 5000)['id']
    done = send(hub.store, hub.a1, hub.b_role, 'done')['id']
    send(hub.store, hub.a1, hub.b1, 'only for b1')
    receive(hub.store, hub.b1)
    confirm(hub.store, hub.b1, done, 'handled')
    assert hub.store.list_agents(hub.b2.caller)['unfinished'] == []
    check_roles(hub, hub.b2)
    check_roles(hub, hub.b2)
    [item] = hub.store.list_agents(hub.b2.caller)['unfinished']
    assert (item['id'], item['from_name'], item['role'], len(item['text']), item['complete']) == (
        started, 'a1', hub.b_role, 4000, False)
    assert hub.store.list_agents(hub.b1.caller)['unfinished'] == hub.store.list_agents(hub.a1.caller)['unfinished'] == []
    check_roles(hub, hub.b1)
    assert hub.store.list_agents(hub.b2.caller)['unfinished'] == []


def test_no_check_right_after_a_start_or_a_sleep(coordinators):
    """All agents look offline then, because the hub was not there."""
    hub = coordinators
    watcher = watch(hub)

    def missed():
        with hub.store.tx() as db:
            return db.execute('SELECT max(missed) FROM roles').fetchone()[0]
    hub.clock.now += 9 * HOUR
    watcher.look()
    assert missed() == 0
    later(hub, watcher, SETTLE_SECONDS + 30)
    assert missed() == 1
    later(hub, watcher, HOUR - 60)
    assert missed() == 1
    later(hub, watcher, SETTLE_SECONDS)
    assert missed() == 2


def test_nothing_happens_before_the_operator_has_looked_at_a_restore(coordinators):
    hub = coordinators
    updates.change_plan(hub.store, model='some/model')
    watcher = watch(hub)
    send(hub.store, hub.a1, hub.b1)
    with hub.store.tx() as db:
        db.execute('UPDATE hub SET review=1')
    later(hub, watcher, 5 * HOUR)
    with hub.store.tx() as db:
        assert db.execute('SELECT max(missed) FROM roles').fetchone()[0] == 0 and watcher.model.asked == []
        db.execute('UPDATE hub SET review=NULL')
    watcher.look()
    with hub.store.tx() as db:
        assert db.execute('SELECT max(missed) FROM roles').fetchone()[0] == 0  # The agents get time to connect.
    assert len(watcher.model.asked) == 1


# When a summary comes

def test_no_messages_no_model(ready):
    watcher = watch(ready)
    later(ready, watcher, 3 * HOUR)
    assert watcher.model.asked == [] and notices(ready, 'update') == []


def test_a_summary_covers_each_message_once(ready):
    send(ready.store, ready.a1, ready.b1, 'before the first start')
    watcher = watch(ready, {**EMPTY, 'done': ['a1 finished the build.']})
    send(ready.store, ready.a1, ready.b1, 'first')
    later(ready, watcher, HOUR - 1)
    assert watcher.model.asked == []
    later(ready, watcher, 1)
    send(ready.store, ready.b1, ready.a1, 'second')
    later(ready, watcher)
    [(program, model, one), (_, _, two)] = watcher.model.asked
    assert (program, model) == ('pi', 'some/model')
    assert 'first' in one and 'before the first start' not in one and 'second' in two and 'first' not in two
    assert len(notices(ready, 'update')) == 4  # Two summaries for two people.
    later(ready, watcher)
    assert len(watcher.model.asked) == 2


def test_a_summary_of_a_project_that_was_removed_meanwhile_is_dropped(ready):
    watcher = watch(ready, {**EMPTY, 'done': ['a1 finished the build.']})
    send(ready.store, ready.a1, ready.b1)
    ask = watcher.model.ask

    def slow(*args):
        with ready.store.tx() as db:
            project = db.execute('SELECT project FROM agents WHERE id=?', (ready.a1.id,)).fetchone()[0]
        ready.store.remove_project(project, by=OPERATOR_ON_THE_SERVER)
        return ask(*args)
    watcher.model.ask = slow
    later(ready, watcher)
    assert len(watcher.model.asked) == 1 and notices(ready, 'update') == []
    with ready.store.tx() as db:
        assert db.execute('SELECT count(*) FROM updates').fetchone()[0] == 0
    later(ready, watcher, 5 * HOUR)
    assert len(watcher.model.asked) == 1


def test_the_model_does_not_get_messages_of_a_removed_project(ready, monkeypatch):
    watcher, news = watch(ready), updates.news
    send(ready.store, ready.a1, ready.b1)

    def read_then_removed(store, project, after):
        found = news(store, project, after)
        store.remove_project(project, by=OPERATOR_ON_THE_SERVER)
        return found
    monkeypatch.setattr(updates, 'news', read_then_removed)
    later(ready, watcher)
    assert watcher.model.asked == []
    later(ready, watcher)
    with ready.store.tx() as db:
        assert db.execute('SELECT count(*) FROM schedule').fetchone()[0] == 0


def test_nothing_important_is_not_told(ready):
    watcher = watch(ready)
    send(ready.store, ready.a1, ready.b1)
    later(ready, watcher)
    assert len(watcher.model.asked) == 1 and notices(ready, 'update') == []


def test_each_project_has_its_own_times_and_model(ready):
    other = ready.store.add_project('other', ready.anna)
    c1, c2 = join(ready.store, ready.anna, 'c1', 'other'), join(ready.store, ready.anna, 'c2', 'other')
    updates.change_plan(ready.store, other, hours=3, model='other/model')
    watcher = watch(ready)
    for _ in range(3):
        send(ready.store, ready.a1, ready.b1, 'from project')
        send(ready.store, c1, c2, 'from other')
        later(ready, watcher)
    assert [model for _, model, _ in watcher.model.asked].count('some/model') == 3
    [text] = [text for _, model, text in watcher.model.asked if model == 'other/model']
    assert text.count('from other') == 3 and 'from project' not in text
    updates.change_plan(ready.store, other, hours=0)
    send(ready.store, c1, c2)
    later(ready, watcher, 5 * HOUR)
    assert [model for _, model, _ in watcher.model.asked].count('other/model') == 1


def test_without_a_model_or_a_bot_nothing_is_asked(coordinators):
    hub = coordinators
    watcher = watch(hub)
    send(hub.store, hub.a1, hub.b1)
    later(hub, watcher)
    assert watcher.model.asked == []
    updates.change_plan(hub.store, model='some/model')
    watcher.can_tell = False
    later(hub, watcher)
    assert watcher.model.asked == []


def test_failures_are_told_once_and_nothing_is_lost(ready):
    watcher = watch(ready, HubError('model_failed'))
    send(ready.store, ready.a1, ready.b1, 'important')
    later(ready, watcher)
    later(ready, watcher, 2 * RETRY_SECONDS)
    assert len(watcher.model.asked) == 3
    assert [notice['reason'] for notice in notices(ready, 'updates_failed')] == ['model_failed'] * 2  # Two people.
    watcher.model.answer = {**EMPTY, 'decided': ['Something.']}
    later(ready, watcher, RETRY_SECONDS)
    assert 'important' in watcher.model.asked[-1][2]
    assert len(notices(ready, 'updates_work')) == len(notices(ready, 'update')) == 2
    assert len(notices(ready, 'updates_failed')) == 2


def two_projects(ready):
    other = ready.store.add_project('other', ready.anna)
    return join(ready.store, ready.anna, 'c1', 'other'), join(ready.store, ready.anna, 'c2', 'other')


def test_a_message_between_two_projects_is_in_no_summary(ready):
    hub = ready
    c1, _ = two_projects(hub)
    other = hub.store.list_agents(c1.caller)['project']['id']
    for project, agent in ((hub.project, hub.a1), (other, c1)):
        hub.store.set_role({'name': 'user_coordinator', 'project': project, 'user': hub.anna}, agent.id, by=hub.anna)
    send(hub.store, hub.a1, c1, 'only for the owner')
    send(hub.store, c1, hub.a1, 'also only for the owner')
    assert updates.news(hub.store, hub.project, 0) is updates.news(hub.store, other, 0) is None


def test_operators_hear_once_when_the_model_stops_and_when_it_works(ready):
    hub, repaired = ready, []
    c1, c2 = two_projects(hub)
    with hub.store.tx() as db:
        db.execute('UPDATE users SET operator=1 WHERE id=?', (hub.anna,))
    watcher = watch(hub, HubError('provider_down'), repair=lambda: repaired.append(1))
    send(hub.store, hub.a1, hub.b1)
    send(hub.store, c1, c2)
    later(hub, watcher)
    later(hub, watcher, 2 * RETRY_SECONDS)
    # One message for two projects. Bruno is no operator, and hears it for his project.
    assert [notice['reason'] for notice in notices(hub, 'model_stopped')] == ['provider_down']
    assert [notice['user'] for notice in notices(hub, 'updates_failed')] == [hub.bruno]
    assert set(updates.users_of(hub.store, 'some/model').values()) == {'project', 'other'}
    # A reason that needs a person is told too, and one that does not is not.
    for reason in ('model_not_started', 'model_busy'):
        watcher.model.answer = HubError(reason)
        later(hub, watcher, RETRY_SECONDS)
    assert [notice['reason'] for notice in notices(hub, 'model_stopped')] == ['provider_down', 'model_not_started'] and repaired
    watcher.model.answer = {**EMPTY, 'done': ['Something.']}
    later(hub, watcher, RETRY_SECONDS)
    assert len(notices(hub, 'model_works')) == 1
    assert [notice['user'] for notice in notices(hub, 'updates_work')] == [hub.bruno]


def test_a_quiet_hub_also_notices_that_the_model_is_gone(ready):
    watcher = watch(ready)
    later(ready, watcher, updates.DAY + HOUR)
    assert len(watcher.model.asked) == 1 and not notices(ready, 'model_stopped')
    watcher.model.answer = HubError('model_gone')
    later(ready, watcher, updates.DAY + 2 * HOUR)
    assert [notice['model'] for notice in notices(ready, 'model_stopped')] == ['some/model']
    assert len(watcher.model.asked) == 4  # Then every hour.
    # Another model was tested and chosen, so the old problem is forgotten.
    updates.change_plan(ready.store, model='other/model')
    with ready.store.tx() as db:
        assert updates.stopped(db, 'some/model') is None
    assert updates.users_of(ready.store, 'some/model') == {}


def test_a_failed_project_without_summaries_does_not_stop_the_daily_test(ready):
    two_projects(ready)
    watcher = watch(ready, HubError('model_answer_invalid'))
    send(ready.store, ready.a1, ready.b1)
    later(ready, watcher)
    updates.change_plan(ready.store, ready.project, hours=0)
    watcher.model.answer = HubError('model_gone')
    later(ready, watcher, 2 * updates.DAY)
    assert len(notices(ready, 'model_stopped')) == 1


def test_an_operator_does_not_hear_twice_that_it_works(ready):
    with ready.store.tx() as db:
        db.execute('UPDATE users SET operator=1 WHERE id=?', (ready.anna,))
    watcher = watch(ready, HubError('model_failed'))
    send(ready.store, ready.a1, ready.b1)
    later(ready, watcher)
    watcher.model.answer = HubError('model_gone')
    later(ready, watcher, RETRY_SECONDS)
    watcher.model.answer = EMPTY
    later(ready, watcher, RETRY_SECONDS)
    assert len(notices(ready, 'model_works')) == 1
    assert [notice['user'] for notice in notices(ready, 'updates_work')] == [ready.bruno]


@pytest.mark.parametrize('text, reason', [
    ('Warning: Model "x" not found for provider "y". Using custom model id.\n400: {"message":"Model x isn\'t included in OpenCode Go."}',
     'model_gone'),
    ('Warning: Model "x" not found for provider "y". Using custom model id.\n401: {"type":"authentication_error"}', 'model_signed_out'),
    ('Error: Model "x/y" not found. Use --list-models to see available models.', 'model_gone'),
    ('No API key found for google.\n\nUse /login to log into a provider', 'model_signed_out'),
    ('402: insufficient credits', 'model_no_credit'), ('429: You exceeded your current quota', 'model_no_credit'),
    ('429: slow down', 'model_busy'), ('503: overloaded', 'provider_down'), ('TypeError: fetch failed', 'provider_down'),
    ('503: The model is overloaded and not available right now', 'provider_down'), ('500: model not found', 'provider_down'),
    ('403: insufficient permissions for this resource', 'model_signed_out'), ('400: Insufficient account balance', 'model_no_credit'),
    ('429: Rate limit reached for model x. See https://example.com/account/billing', 'model_busy'),
    ('something else', 'model_failed')])
def test_the_reason_comes_from_what_pi_says(text, reason):
    assert updates._why(1, text) == reason
    assert updates._why(127, text) == updates._why(-9, text) == 'model_not_started'


def test_a_failed_save_does_not_ask_the_model_again_at_once(ready, monkeypatch):
    c1, c2 = two_projects(ready)
    watcher = watch(ready)

    def full(*_args, **_kwargs):
        raise HubError('storage_error')
    monkeypatch.setattr(updates, '_save', full)
    send(ready.store, ready.a1, ready.b1)
    send(ready.store, c1, c2)
    later(ready, watcher, HOUR)
    assert len(watcher.model.asked) == 2  # Also the second project.
    for _ in range(120):
        ready.clock.now += 30
        watcher.look()
    assert len(watcher.model.asked) == 2 + 2 * 4


def test_nothing_is_asked_when_nothing_can_be_saved(ready):
    watcher = watch(ready)
    send(ready.store, ready.a1, ready.b1)
    with ready.store.tx() as db:
        db.execute("CREATE TRIGGER full BEFORE UPDATE ON schedule BEGIN SELECT RAISE(ABORT, 'full'); END")
    later(ready, watcher, 2 * HOUR)
    assert watcher.model.asked == []


def test_an_unexpected_error_is_told_and_waits_too(ready):
    c1, c2 = two_projects(ready)
    watcher = watch(ready, OSError('no space'))
    send(ready.store, ready.a1, ready.b1)
    send(ready.store, c1, c2)
    later(ready, watcher)
    assert len(watcher.model.asked) == 2
    assert {notice['reason'] for notice in notices(ready, 'updates_failed')} == {'unexpected'}
    later(ready, watcher, RETRY_SECONDS - 1)
    assert len(watcher.model.asked) == 2


def test_a_shorter_time_also_moves_the_coordinator_check(coordinators):
    hub = coordinators
    updates.change_plan(hub.store, hub.project, hours=24)
    watch(hub)
    updates.change_plan(hub.store, hub.project, hours=1, by=hub.anna)
    with hub.store.tx() as db:
        row = db.execute('SELECT * FROM schedule').fetchone()
    assert row['check_at'] == row['update_at'] == hub.clock.now + HOUR


def test_a_long_log_is_shortened_from_the_old_end(ready):
    for name in ('pair_hour', 'pair_day', 'agent_hour', 'conversation_hour'):
        ready.store.change_setting(name, 10_000)
    for number in range(60):
        send(ready.store, ready.a1, ready.b1, f'number {number} ' + 'x' * 3000)
    found = updates.news(ready.store, ready.project, 0)
    value = json.loads(found.text.partition('\n')[2])
    assert found.count == 60 and len(found.text) < updates.MAX_INPUT * 1.2
    assert value['messages'][-1]['text'].startswith('number 59 ') and value['messages'][-1]['text'].endswith('[shortened]')
    assert value['older_messages_left_out'] == 60 - len(value['messages']) > 0
    assert value['messages_in_24_hours'] == {'E1': 60}


# What the model may cause

def test_only_the_expected_answer_is_used():
    pairs = {'E1': 'agent_a|agent_b'}

    def read(value):
        return updates.read_answer(value if isinstance(value, str) else json.dumps(value), pairs)
    good = {**EMPTY, 'done': ['x' * 500, ' ', *['more'] * 9], 'stuck': [
        {'exchange': 'E1', 'why': 'They repeat themselves.'}, {'exchange': 'E1', 'why': 'again'}, {'exchange': 'E2', 'why': 'no'}]}
    result = read('```json\n' + json.dumps(good) + '\n```')
    assert len(result['done'][0]) == updates.MAX_ITEM and len(result['done']) == 4
    assert result['stuck'] == [{'pair': 'agent_a|agent_b', 'why': 'They repeat themselves.'}]
    for bad in ('', 'Sorry', '[]', '{}', {**EMPTY, 'approve': []}, {**EMPTY, 'done': 'text'}, {**EMPTY, 'done': [1]},
                {**EMPTY, 'stuck': ['E1']}, {**EMPTY, 'stuck': [{'exchange': 'E1', 'why': None}]},
                {**EMPTY, 'stuck': [{'exchange': 'E1', 'why': 'x', 'agents': ['a']}]}, '{' * 20_000,
                '{"done": [], "done": [], "decided": [], "for_owner": [], "stuck": []}'):
        assert code(read, bad) == 'model_answer_invalid', bad
    assert read({**EMPTY, 'stuck': [{'exchange': ['E1'], 'why': 'x'}]})['stuck'] == []


def test_a_text_cannot_become_a_link_a_mention_or_a_second_line():
    text = updates._quiet('See https://evil.example/x or evil.example,\nask @someone, /invite Eve \u202e#tag v1.2')
    assert '\n' not in text and '\u202e' not in text and 'https' not in text
    for trap in ('evil.example', '@someone', '/invite', '#tag'):
        assert trap not in text
    assert text.replace('\u2060', '') == 'See [link] or evil.example, ask @someone, /invite Eve #tag v1.2'


def test_the_summary_in_telegram_and_its_pause_button(busy):
    [pair] = {mail.pair(busy.o1.id, busy.k1.id)}
    busy.watcher.model.answer = {**EMPTY, 'done': ['o1 finished the build.'], 'for_owner': ['k1 needs a key.'],
                                 'stuck': [{'exchange': 'E1', 'why': 'They repeat themselves.'}]}
    later(busy, busy.watcher)
    told = sorted(busy.tell(), key=lambda message: message['chat']['id'])
    assert [message['chat']['id'] for message in told] == [OPERATOR, KIM]
    text = told[1]['text']
    assert text.startswith('<b>project</b>: 1 new message between agents') and '<b>Done</b>\n• o1 finished the build.' in text
    assert '<b>For a person</b>\n• k1 needs a key.' in text and 'Decided' not in text and 'can be wrong' in text
    [label] = labels(told[1])
    assert label in ('Pause o1 and k1', 'Pause k1 and o1')
    after = busy.press(KIM, told[1], label)
    assert told[1]['parse_mode'] == after['parse_mode'] == 'HTML' and after['text'].startswith(text) and 'paused' in after['text'] and labels(after) == []
    assert code(send, busy.store, busy.o1, busy.k1) == 'exchange_paused'
    assert pair in people.update_for(busy.store, busy.user(KIM), 1)['paused']


@pytest.mark.parametrize('text', ['evil.`com', '/`start', 'evil`.com', '`evil`.com', 'evil.`com`', '/`start`', '`evil.``com`', '@`some`one', '#`tag`',
                                  ' '.join(['`a`'] * 5) + ' evil.`com` and `evil.example` /`start`'])
def test_code_cannot_help_to_make_a_link_or_a_command(text):
    parts = updates.spans(updates._quiet(text))
    assert sum(code for code, _ in parts) <= updates.MAX_CODE
    # Telegram looks at the whole text. A trap that is only in one part with code is harmless.
    shown = ''.join('\x00' if code and re.search(r'evil\.example', part) else part for code, part in parts)
    assert not re.search(r'evil\.com|evil\.example|/start|@some|#tag', shown)


def test_the_most_code_in_one_message_is_all_formatted():
    assert (len(updates.LISTS) * updates.MAX_ITEMS + updates.MAX_STUCK) * updates.MAX_CODE + 10 < 100


def test_the_model_can_only_format_code(busy):
    busy.watcher.model.answer = {**EMPTY, 'done': ['o1 ran `aot serve --install` at `f220e96` in `hub/bot.py`.', 'A <b>bold & [name](x) `cut'],
                                 'stuck': [{'exchange': 'E1', 'why': 'They repeat `<x>`.'}]}
    later(busy, busy.watcher)
    [operator, kim] = sorted(busy.tell(), key=lambda message: message['chat']['id'])
    assert '• o1 ran <code>aot serve --install</code> at <code>f220e96</code> in <code>hub/bot.py</code>\u2060.\n' in kim['text']
    assert '• A &lt;b&gt;bold &amp; [name](x) \u2060cut\n' in kim['text'] and '</b>: They repeat <code>&lt;x&gt;</code>\u2060.' in kim['text']
    # A question that an older version of the hub stored is plain text.
    with busy.store.tx() as db:
        db.execute("UPDATE questions SET details=json_remove(json_set(details, '$.text', 'a <b> & c'), '$.html')")
    after = busy.press(OPERATOR, operator, labels(operator)[0])
    assert after['text'].startswith('a <b> & c\n\n') and 'parse_mode' not in after


@pytest.mark.parametrize('letter', ['w', '😀'])
def test_the_longest_summary_fits_in_one_message(busy, letter):
    long = [f'`{letter * 400}`'] * 9
    busy.watcher.model.answer = {'done': long, 'decided': long, 'for_owner': long, 'stuck': [{'exchange': 'E1', 'why': letter * 400}]}
    later(busy, busy.watcher)
    # Telegram counts without the tags.
    assert all(len(re.sub('<[^>]+>', '', message['text']).encode('utf-16-le')) // 2 < 4096 - 2 * (updates.MAX_ITEM + 2 * 64 + 10)
               for message in busy.tell())


def test_only_members_and_only_owners_of_the_agents_get_buttons(busy):
    third = busy.store.add_user('Third', telegram_id=77)
    project = busy.store.add_project('elsewhere', third)
    assert project
    with busy.store.tx() as db:
        name = db.execute("SELECT id FROM projects WHERE name='project'").fetchone()[0]
    busy.store.add_member(name, third, by=busy.user(OPERATOR))
    busy.watcher.model.answer = {**EMPTY, 'stuck': [{'exchange': 'E1', 'why': 'They repeat themselves.'}]}
    later(busy, busy.watcher)
    assert {message['chat']['id']: len(labels(message)) for message in busy.tell()} == {OPERATOR: 1, KIM: 1, 77: 0}
    outsider = busy.store.add_user('Outsider', telegram_id=78)
    assert people.update_for(busy.store, outsider, 1) is None


def test_failures_in_telegram(busy):
    busy.watcher.model.answer = HubError('model_too_slow')
    later(busy, busy.watcher)
    told = busy.tell()
    assert len(told) == 2 and 'the model did not answer in time' in told[0]['text'] and 'still arrive' in told[0]['text']
    busy.watcher.model.answer = EMPTY
    later(busy, busy.watcher, RETRY_SECONDS)
    assert ['summaries work again' in message['text'] for message in busy.tell()] == [True, True]


# Settings

def test_the_lead_chooses_how_often(busy):
    [answer] = busy.write(KIM, '/updates')
    assert 'project: every hour' in answer['text'] and labels(answer) == []
    [answer] = busy.write(OPERATOR, '/updates')
    asked = busy.press(OPERATOR, answer, 'Change: project')
    assert labels(asked) == ['Every hour', 'Every 3 hours', 'Once a day', 'Never']
    assert 'never' in busy.press(OPERATOR, asked, 'Never')['text']
    later(busy, busy.watcher, 2 * HOUR)
    assert busy.watcher.model.asked == []


def test_who_may_change_what(hub):
    change = updates.change_plan
    assert code(change, hub.store, hub.project, hours=3, by=hub.bruno) == 'not_allowed'
    assert code(change, hub.store, hub.project, model='x/y', by=hub.anna) == 'not_allowed'
    assert code(change, hub.store, hours=3, by=hub.anna) == 'not_allowed'
    assert code(change, hub.store, 'project_unknown', hours=3) == 'unknown_project'
    for bad in (-1, 169, 1.5, True):
        assert code(change, hub.store, hours=bad) == 'invalid_setting'
    for bad in ('--api-key', 'a b', '', 'x\n'):
        assert code(change, hub.store, model=bad) == 'invalid_setting'
    change(hub.store, hub.project, hours=3, by=hub.anna)
    change(hub.store, hours=24, model='x/y')
    with hub.store.tx() as db:
        assert updates.plan(db, hub.project) == updates.Plan(3, 'x/y', None)
        assert updates.plan(db, '') == updates.Plan(24, 'x/y', None)


# A real process in place of Pi

def program(tmp_path, body):
    path = tmp_path / 'pi'
    path.write_text(f'#!{sys.executable}\nimport json, os, sys, time\n{body}\n')
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


needs_scripts = pytest.mark.skipif(os.name == 'nt', reason='a script with #! does not start on Windows')


@needs_scripts
def test_pi_gets_the_messages_through_a_pipe_and_has_no_tools(tmp_path):
    path = program(tmp_path, 'print(json.dumps([sys.argv[1:], sys.stdin.read(), os.listdir()]))')
    arguments, text, folder = json.loads(updates.Model().ask(path, 'some/model', 'secret text \ud800'))
    assert {'--no-tools', '--no-mcp', '--no-extensions', '--no-context-files', '--no-session', '--no-approve'} <= set(arguments)
    assert text.startswith('secret text') and 'secret' not in str(arguments) and folder == []


@needs_scripts
def test_pi_runs_with_the_path_of_the_terminal_where_it_was_tested(hub, tmp_path, monkeypatch):
    monkeypatch.setenv('PATH', f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    command.run(SimpleNamespace(action='updates', directory=hub.directory, project=None, every=None, model='x/y',
                                pi=program(tmp_path, f'print(json.dumps({EMPTY!r}))')))
    monkeypatch.setenv('PATH', '/usr/bin:/bin')
    with hub.store.tx() as db:
        plan = updates.plan(db, '')
    path = program(tmp_path, 'print(os.environ["PATH"])')
    assert updates.Model().ask(path, 'x/y', '', plan.path).startswith(str(tmp_path))


@needs_scripts
def test_what_can_go_wrong_with_pi(tmp_path, monkeypatch):
    def ask(body):
        return code(updates.Model().ask, program(tmp_path, body), 'some/model', 'x' * 200_000)
    assert ask('sys.exit(1)') == 'model_failed'
    assert ask('sys.exit("401: refused")') == 'model_signed_out'
    assert ask('print("x" * 100_000)') == 'model_answer_invalid'
    assert code(updates.Model().ask, str(tmp_path / 'missing'), 'm', 'x') == 'model_not_started'
    monkeypatch.setattr(updates, 'MODEL_SECONDS', 0.5)
    started = time.monotonic()
    # Also when a child of Pi keeps the pipe open.
    assert ask('import subprocess; subprocess.Popen(["sleep", "60"]); time.sleep(60)') == 'model_too_slow'
    assert time.monotonic() - started < 10


@needs_scripts
def test_a_stop_does_not_wait_for_the_model(ready, tmp_path):
    updates.change_plan(ready.store, program=program(
        tmp_path, 'import subprocess; subprocess.Popen(["sleep", "60"]); time.sleep(60)'))
    watcher = Watcher(ready.store, can_tell=True)
    watcher.look()
    send(ready.store, ready.a1, ready.b1)
    ready.clock.now += HOUR
    thread = threading.Thread(target=watcher.look)
    thread.start()
    while watcher.model._process is None:
        time.sleep(0.01)
    started = time.monotonic()
    watcher.stop()
    thread.join(10)
    assert not thread.is_alive() and time.monotonic() - started < 5
    assert notices(ready, 'updates_failed') == []  # A stop is not a failure.


@needs_scripts
def test_the_command_tests_the_model_before_it_saves_it(hub, tmp_path):
    def run(**options):
        return command.run(SimpleNamespace(action='updates', directory=hub.directory,
                                           **{'project': None, 'every': None, 'model': None, 'pi': None, **options}))
    broken = program(tmp_path, 'sys.exit(1)')
    assert code(run, model='x/y', pi=broken) == 'model_failed'
    assert run()['projects'] == {name: {'every_hours': 1, 'model': None} for name in ('(default)', 'project')}
    good = program(tmp_path, f'print(json.dumps({EMPTY!r}))')
    assert code(run, pi=good) == 'model_needed'
    assert run(model='x/y', pi=good)['test'] == EMPTY
    result = run(project='project', every=3)
    assert result['projects'] == {'(default)': {'every_hours': 1, 'model': 'x/y'}, 'project': {'every_hours': 3, 'model': 'x/y'}}
    assert code(run, project='missing', every=3) == 'unknown_project'


# The dashboard

def test_the_dashboard_shows_summaries_and_failures(coordinators, web):
    hub = coordinators
    updates.change_plan(hub.store, model='some/model')
    watcher = watch(hub, {**EMPTY, 'done': ['<b>a1</b> is finished.'], 'stuck': [{'exchange': 'E1', 'why': 'Thanks again.'}]})
    send(hub.store, hub.a1, hub.b1)
    later(hub, watcher)
    path = f'/dashboard/project/{hub.project}/updates'
    page = Browser(web, hub.bruno).get(path).replace('\u2060', '')
    assert '&lt;b&gt;a1&lt;/b&gt; is finished.' in page and 'a1 and b1: Thanks again.' in page.replace('b1 and a1', 'a1 and b1')
    watcher.model.answer = HubError('model_failed')
    send(hub.store, hub.a1, hub.b1)
    later(hub, watcher)
    browser = Browser(web, hub.bruno)
    assert 'the model gave an error' in browser.get(path) and 'The summary does not work' in browser.get('/dashboard/problems')
    carla = hub.store.add_user('Carla', telegram_id=3)
    Browser(web, carla).get(path, 404)
