"""The summaries of a project in its Telegram group."""
import contextlib
import sqlite3

import pytest

from agents_over_telegram.hub import HubError, backup, people
from agents_over_telegram.hub.store import DATABASE, Store
from agents_over_telegram.transport import TransportError
from test_hub_bot import KIM, OPERATOR, STRANGER, chat, labels, new  # noqa: F401
from test_hub_dashboard import Browser, web  # noqa: F401
from test_hub_store import close_stores, code, hub  # noqa: F401
from test_hub_updates import EMPTY, busy, later, send  # noqa: F401

GROUP, SUPERGROUP = -500, -100500


def member(chat, person, now, before='left', group=GROUP, kind='group', title='Build "team"\n\u202e'):
    """Telegram says that the bot's place in a chat changed. Returns what the bot wrote."""
    count = len(chat.telegram.sent)
    chat.update(my_chat_member={'chat': {'id': group, 'type': kind, 'title': title}, 'from': {'id': person},
                                'old_chat_member': {'status': before}, 'new_chat_member': {'status': now}})
    return chat.telegram.sent[count:]


def project_of(chat):
    return people.projects_of(chat.store, chat.user(OPERATOR))[0]['id']


def group_of(chat):
    project = project_of(chat)
    with chat.store.tx() as db:
        return people.group_of(db, project)


def linked(chat):
    [asked] = member(chat, OPERATOR, 'member')
    return chat.press(OPERATOR, asked, 'project')


def told(chat):
    """Everything, also what the first notices lead to."""
    return [(message['chat']['id'], message) for message in [*chat.tell(), *chat.tell()]]


def test_the_lead_links_a_group_from_the_private_chat(chat):
    [asked] = member(chat, OPERATOR, 'member')
    assert asked['chat']['id'] == OPERATOR and 'the group "Build team"' in asked['text']
    assert 'not in the project' in asked['text'] and labels(asked) == ['project'] and group_of(chat) is None
    answer = chat.press(OPERATOR, asked, 'project')
    assert 'now go to the group "Build team"' in answer['text']
    assert chat.telegram.sent[-1]['chat']['id'] == GROUP and 'reply_markup' not in chat.telegram.sent[-1]
    assert group_of(chat) == {'chat': GROUP, 'title': 'Build team'}
    # A change of its rights is no new group.
    assert member(chat, OPERATOR, 'administrator', before='member') == []


def test_only_the_lead_can_link_a_group(chat):
    assert member(chat, STRANGER, 'member') == []
    [answer] = member(chat, KIM, 'member')
    assert answer['chat']['id'] == KIM and labels(answer) == [] and 'only the lead' in answer['text']
    assert member(chat, OPERATOR, 'member', kind='channel') == member(chat, OPERATOR, 'member', group=OPERATOR, kind='private') == []
    with pytest.raises(HubError, match='unknown_project'):
        people.set_group(chat.store, project_of(chat), GROUP, 'x', by=chat.user(KIM))
    assert group_of(chat) is None


def test_the_bot_answers_nobody_in_a_group(chat):
    linked(chat)
    assert chat.write(OPERATOR, '/start summaries', id=GROUP, type='group') == []
    assert chat.write(OPERATOR, '/agent@hub_bot', id=GROUP, type='group') == []
    assert chat.write(OPERATOR, '/updates', id=GROUP, type='group') == []
    assert chat.write(OPERATOR, '/updates@other_bot', id=GROUP, type='group') == []


def test_a_group_that_the_bot_is_in_already_can_be_linked(chat):
    place = {'id': GROUP, 'type': 'supergroup', 'title': 'Old'}
    assert chat.write(STRANGER, '/updates@hub_bot', **place) == []
    [answer] = chat.write(KIM, '/updates@hub_bot', **place)
    assert answer['chat']['id'] == KIM and 'only the lead' in answer['text'] and labels(answer) == []
    [asked] = chat.write(OPERATOR, '/updates@Hub_Bot ', **place)
    assert asked['chat']['id'] == OPERATOR and asked['text'].startswith('You asked about the group "Old".')
    chat.telegram.outcomes = ['rate_limit']
    again = chat.press(OPERATOR, asked, 'project')
    assert 'You asked about the group "Old".' in again['text']
    asked = again if labels(again) else asked
    chat.press(OPERATOR, asked, 'project')
    assert group_of(chat) == {'chat': GROUP, 'title': 'Old'}


def test_a_group_where_the_bot_cannot_write_changes_nothing(chat):
    linked(chat)
    [asked] = member(chat, OPERATOR, 'member', group=-7, title='Other')
    chat.telegram.outcomes = ['reject']
    answer = chat.press(OPERATOR, asked, 'project')['text']
    assert 'Nothing was changed' in answer and '/updates@hub_bot' in answer
    assert group_of(chat) == {'chat': GROUP, 'title': 'Build team'}


def test_the_summary_goes_to_the_group_only(busy):
    linked(busy)
    busy.watcher.model.answer = {**EMPTY, 'done': ['o1 finished the build.']}
    later(busy, busy.watcher)
    [(where, message)] = told(busy)
    assert where == GROUP and message['text'].startswith('<b>project</b>: 1 new message') and message['parse_mode'] == 'HTML' and '• o1 finished the build.' in message['text']
    assert '/dashboard' not in message['text'] and 'reply_markup' not in message


def test_only_an_exchange_that_is_stuck_also_comes_in_private(busy):
    linked(busy)
    third = busy.store.add_user('Third', telegram_id=77)
    busy.store.add_member(project_of(busy), third, by=busy.user(OPERATOR))
    busy.watcher.model.answer = {**EMPTY, 'done': ['o1 finished the build.'], 'stuck': [{'exchange': 'E1', 'why': 'They repeat.'}]}
    later(busy, busy.watcher)
    messages = dict(told(busy))
    assert set(messages) == {GROUP, OPERATOR, KIM}  # The third person has no agent in the exchange.
    assert 'They repeat.' in messages[GROUP]['text'] and labels(messages[GROUP]) == []
    assert messages[KIM]['text'].startswith('<b>project</b>: your agents may be stuck\n\n• <b>')
    assert 'finished' not in messages[KIM]['text'] and len(labels(messages[KIM])) == 1
    assert 'paused' in busy.press(KIM, messages[KIM], labels(messages[KIM])[0])['text']
    assert code(send, busy.store, busy.k1, busy.o1) == 'exchange_paused'
    busy.store.resume(busy.o1.id, busy.k1.id, by=busy.user(KIM))
    send(busy.store, busy.o1, busy.k1, 'A question.')
    busy.watcher.model.answer = {**EMPTY, 'decided': ['Blue.'], 'for_owner': ['k1 needs a key.']}
    later(busy, busy.watcher)
    messages = dict(told(busy))
    # The operator only hears that Kim paused the exchange.
    assert set(messages) == {GROUP, OPERATOR} and 'paused' in messages[OPERATOR]['text']
    assert 'k1 needs a key' not in messages[OPERATOR]['text'] and '<b>For a person</b>\n• k1 needs a key.' in messages[GROUP]['text']


def test_a_lost_group_gives_the_whole_summary_to_the_people(busy):
    linked(busy)
    busy.watcher.model.answer = {**EMPTY, 'done': ['o1 finished the build.']}
    later(busy, busy.watcher)
    busy.telegram.outcomes = ['reject']
    messages = told(busy)
    assert sorted(where for where, _ in messages) == [OPERATOR, OPERATOR, KIM] and group_of(busy) is None
    texts = [message['text'] for where, message in messages if where == OPERATOR]
    assert any('I cannot write in the group "Build team"' in text for text in texts)
    assert sum('finished the build' in message['text'] for _, message in messages) == 2


def test_a_short_problem_is_tried_again(busy):
    linked(busy)
    busy.watcher.model.answer = {**EMPTY, 'done': ['o1 finished the build.']}
    later(busy, busy.watcher)
    busy.telegram.outcomes = ['rate_limit']
    assert told(busy) == [] and group_of(busy)
    busy.clock.now += 31
    assert [where for where, _ in told(busy)] == [GROUP]


def test_a_group_that_becomes_a_supergroup_keeps_its_summaries(busy):
    linked(busy)
    busy.watcher.model.answer = {**EMPTY, 'done': ['o1 finished the build.']}
    later(busy, busy.watcher)
    busy.telegram.outcomes = [TransportError(400, migrate_to_chat_id=SUPERGROUP)]
    assert [where for where, _ in told(busy)] == [SUPERGROUP] and group_of(busy)['chat'] == SUPERGROUP


def test_a_group_that_moved_and_then_refuses_is_lost(busy):
    linked(busy)
    busy.watcher.model.answer = {**EMPTY, 'done': ['o1 finished the build.']}
    later(busy, busy.watcher)
    busy.telegram.outcomes = [TransportError(400, migrate_to_chat_id=SUPERGROUP), 'reject']
    messages = told(busy)
    assert sorted(where for where, _ in messages) == [OPERATOR, OPERATOR, KIM] and group_of(busy) is None


@pytest.mark.parametrize('message', [{'chat': {'id': GROUP, 'type': 'group'}, 'migrate_to_chat_id': SUPERGROUP},
                                     {'chat': {'id': SUPERGROUP, 'type': 'supergroup'}, 'migrate_from_chat_id': GROUP}])
def test_telegram_says_that_a_group_moved(chat, message):
    linked(chat)
    chat.update(message={'message_id': 5, 'from': {'id': STRANGER}, **message})
    assert group_of(chat)['chat'] == SUPERGROUP
    member(chat, STRANGER, 'left', before='member')  # From the old group.
    assert group_of(chat)['chat'] == SUPERGROUP


def test_leaving_the_old_group_of_a_supergroup_is_no_loss(chat, monkeypatch):
    linked(chat)

    def moved(*_):
        raise TransportError(400, migrate_to_chat_id=SUPERGROUP)
    monkeypatch.setattr(chat.telegram, 'get_chat_member', moved)
    member(chat, OPERATOR, 'left', before='member')
    assert group_of(chat)['chat'] == SUPERGROUP and told(chat) == []


@pytest.mark.parametrize('outcome', ['rate_limit', 'unknown'])
def test_a_short_problem_while_linking_keeps_the_choice(chat, outcome):
    [asked] = member(chat, OPERATOR, 'member')
    chat.telegram.outcomes = [outcome]
    again = chat.press(OPERATOR, asked, 'project')
    assert 'did not answer' in again['text'] and 'Allow me' not in again['text'] and group_of(chat) is None
    assert 'now go to' in chat.press(OPERATOR, again, 'project')['text'] and group_of(chat)['chat'] == GROUP


def test_a_group_has_one_project(chat):
    chat.store.add_project('second', chat.user(OPERATOR), by=chat.user(OPERATOR))
    [first], [old] = member(chat, OPERATOR, 'member'), member(chat, OPERATOR, 'member')
    chat.press(OPERATOR, first, 'project')
    assert 'only one project' in chat.press(OPERATOR, old, 'second')['text'] and group_of(chat)['chat'] == GROUP
    member(chat, OPERATOR, 'left', before='member')
    [asked] = member(chat, OPERATOR, 'member')
    assert 'now go to' in chat.press(OPERATOR, asked, 'second')['text'] and group_of(chat) is None


def test_removing_the_bot_from_the_group(chat):
    linked(chat)
    assert member(chat, STRANGER, 'kicked', before='member') == [] and group_of(chat) is None
    [(where, message)] = told(chat)
    assert where == OPERATOR and 'private chats' in message['text']
    member(chat, STRANGER, 'left', before='member')
    assert told(chat) == []


def test_the_lead_goes_back_to_private_chats(chat):
    [before] = chat.write(OPERATOR, '/updates')
    assert labels(before) == ['project'] and 'https://t.me/hub_bot?startgroup=summaries' in before['text']
    linked(chat)
    [shown] = chat.write(OPERATOR, '/updates')
    assert 'in the group "Build team"' in shown['text']
    [kim] = chat.write(KIM, '/updates')
    assert labels(kim) == [] and 'startgroup' not in kim['text']
    asked = chat.press(OPERATOR, shown, 'project')
    assert labels(asked) == ['How often they come', 'Stop sending them to the group'] and group_of(chat)
    assert 'private chats' in chat.press(OPERATOR, asked, 'Stop sending them to the group')['text'] and group_of(chat) is None
    linked(chat)
    asked = chat.press(OPERATOR, chat.press(OPERATOR, chat.write(OPERATOR, '/updates')[0], 'project'), 'How often they come')
    assert 'once a day' in chat.press(OPERATOR, asked, 'Once a day')['text'] and group_of(chat)


@pytest.mark.parametrize('still_member', [True, False])
def test_an_old_button_does_not_show_the_group_to_a_former_lead(chat, still_member):
    kim, project = chat.user(KIM), project_of(chat)
    olga = chat.user(OPERATOR)
    [old] = chat.write(OPERATOR, '/updates')
    linked(chat)
    often, stop = [chat.press(OPERATOR, chat.write(OPERATOR, '/updates')[0], 'project') for _ in range(2)]
    with chat.store.tx() as db:
        db.execute('UPDATE projects SET lead=? WHERE id=?', (kim, project))
        if not still_member:
            db.execute('DELETE FROM members WHERE project=? AND user=?', (project, olga))
    for message, button in ((old, 'project'), (often, 'How often they come'), (stop, 'Stop sending them to the group')):
        text = chat.press(OPERATOR, message, button)['text']
        assert 'no longer exists, or you cannot change it' in text and 'Build' not in text
    with chat.store.tx() as db:
        assert people.group_of(db, project)['chat'] == GROUP


def test_the_dashboard_says_where_summaries_go(hub, web):
    with hub.store.tx() as db:
        db.execute('UPDATE users SET operator=1 WHERE id=?', (hub.anna,))
        project, lead = db.execute("SELECT id, lead FROM projects WHERE name='project'").fetchone()
    page = f'/dashboard/project/{project}/manage'
    browser = Browser(web, hub.anna)
    assert 'private chat with the hub' in browser.get(page)
    people.set_group(hub.store, project, GROUP, '<b>Team</b>', by=lead)
    assert 'Telegram group “&lt;b&gt;Team&lt;/b&gt;”' in browser.get(page)


def test_a_removed_project_has_no_group(chat):
    linked(chat)
    chat.store.remove_project(project_of(chat), by=chat.user(OPERATOR))
    with chat.store.tx() as db:
        assert db.execute('SELECT count(*) FROM summary_groups').fetchone()[0] == 0


def test_a_hub_from_before_groups_gets_the_table_and_a_restore_forgets_groups(chat):
    linked(chat)
    path, now = chat.path, chat.clock.now
    chat.store.close()
    old = backup.make(path, now)
    backup.restore(path, old, now)
    with contextlib.closing(sqlite3.connect(path / DATABASE)) as db:
        assert db.execute('SELECT count(*) FROM summary_groups').fetchone()[0] == 0
        db.execute('DROP TABLE summary_groups')
    old = backup.make(path, now + 1)
    backup.restore(path, old, now + 1)
    with contextlib.closing(sqlite3.connect(path / DATABASE)) as db:
        db.execute('DROP TABLE summary_groups')
    store = Store(path, clock=chat.clock)
    with store.tx() as db:
        assert db.execute('SELECT count(*) FROM summary_groups').fetchone()[0] == 0
    store.close()
