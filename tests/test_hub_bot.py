"""The hub's Telegram bot, with a real store and without Telegram."""
import itertools
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from agents_over_telegram.hub import HubError, command, people
from agents_over_telegram.hub import bot as bot_module
from agents_over_telegram.hub.bot import Bot
from agents_over_telegram.hub.identity import SigningKey
from agents_over_telegram.hub.store import Store
from agents_over_telegram.transport import FakeTransport, TransportError
from test_hub_store import Clock, close_stores, code, commitment, enroll, enroll_status, join, reveal, send  # noqa: F401
from test_hub_store import STORES

OPERATOR, KIM, STRANGER = 11, 22, 33


class Chat:
    """The bot, and people who write to it."""

    def __init__(self, path):
        self.clock = Clock()
        self.path = path
        self.store = Store.create(path, 'hub.example.com', clock=self.clock)
        STORES.append(self.store)
        self.telegram = FakeTransport()
        self.numbers = itertools.count(1)
        self.restart()

    def restart(self):
        self.bot = Bot(self.store, self.telegram, bot_id=self.telegram.bot_id, username='hub_bot')

    def update(self, **value):
        self.telegram.updates.append({'update_id': next(self.numbers), **value})
        self.bot.read(0)

    def write(self, person, text, **chat):
        before = len(self.telegram.sent)
        self.update(message={'message_id': 1, 'from': {'id': person, 'first_name': f'P{person}', 'is_bot': False},
                             'chat': {'id': person, 'type': 'private', **chat}, 'text': text})
        return self.telegram.sent[before:]

    def press(self, person, message, label, chat=None):
        """Returns the text that replaced the message, or the short answer when there is none."""
        [data] = [row[0]['callback_data'] for row in message['reply_markup']['inline_keyboard'] if row[0]['text'] == label]
        edits = len(self.telegram.edits)
        self.update(callback_query={'id': 'q', 'from': {'id': person}, 'data': data,
                                    'message': {'message_id': message['message_id'], 'chat': {'id': chat or person}}})
        return self.telegram.edits[-1] if len(self.telegram.edits) > edits else None

    def tell(self):
        before = len(self.telegram.sent)
        self.bot.tell()
        return self.telegram.sent[before:]

    def opened(self, person, name):
        """The person opens an invitation. Returns what the operators are asked."""
        self.write(person, '/start ' + people.invite(self.store, name, 'project'))
        return self.tell()

    def invite(self, asked, *projects):
        """The operator chooses projects and creates the link."""
        for project in projects:
            asked = self.press(OPERATOR, asked, f'⬜ {project}')
        return self.press(OPERATOR, asked, labels(asked)[-1])

    def user(self, person):
        return people.linked_user(self.store, person)['id']


def labels(message):
    """Without the Cancel button that the bot adds by itself."""
    return [row[0]['text'] for row in message.get('reply_markup', {}).get('inline_keyboard', [])
            if not row[0]['callback_data'].endswith(':cancel')]


@pytest.fixture
def new(tmp_path):
    return Chat(tmp_path / 'hub')


@pytest.fixture
def chat(new):
    """An operator with the project "project", and Kim as a second person."""
    new.write(OPERATOR, '/start ' + people.invite(new.store, 'Olga', 'project', operator=True))
    [asked] = new.opened(KIM, 'Kim')
    new.press(OPERATOR, asked, 'Confirm Kim')
    new.tell()
    return new


def test_the_first_operator_and_an_invited_person(new):
    first = people.invite(new.store, 'Olga', 'project', operator=True)
    [hello] = new.write(OPERATOR, f'/start {first}')
    assert 'You are an operator' in hello['text'] and '/invite' in hello['text']
    [answer] = new.write(OPERATOR, '/invite Kim')
    link = re.search(r'https://t\.me/hub_bot\?start=(\S+)', answer['text']).group(1)
    [wait] = new.write(KIM, f'/start {link}')
    [asked] = new.tell()
    assert wait['chat']['id'] == KIM and asked['chat']['id'] == OPERATOR
    assert 'can see your Telegram ID and username' in wait['text']
    assert 'Invited: Kim' in asked['text'] and f'Telegram ID: {KIM}\nUsername: none\nName in Telegram: P{KIM}\n' in asked['text']
    # Nothing works before the confirmation, and the link is used up.
    assert people.linked_user(new.store, KIM) is None and new.write(KIM, '/agent') == []
    [used] = new.write(STRANGER, f'/start {link}')
    assert 'not valid' in used['text']
    assert 'can now use the hub' in new.press(OPERATOR, asked, 'Confirm Kim')['text']
    [last] = new.tell()
    assert 'linked as Kim' in last['text'] and last['chat']['id'] == KIM and '/invite' not in last['text']


def test_a_refused_person_stays_outside(new):
    new.write(OPERATOR, '/start ' + people.invite(new.store, 'Olga', 'project', operator=True))
    [asked] = new.opened(KIM, 'Kim')
    new.press(OPERATOR, asked, 'Refuse this account')
    assert people.linked_user(new.store, KIM) is None and 'did not confirm' in new.tell()[0]['text']


@pytest.mark.parametrize('outcome', ['reject', 'rate_limit', 'unknown'])
def test_a_lost_message_does_not_leave_an_invited_person_stuck(chat, outcome):
    chat.telegram.outcomes = [outcome, outcome]  # for the person, and for the operator
    chat.opened(STRANGER, 'Eve')
    chat.restart()
    chat.clock.now += 31
    if outcome == 'reject':  # The operator blocked the bot, and finds the question later.
        [asked, _] = chat.write(OPERATOR, '/invite')
    else:
        [asked] = chat.tell()
    assert 'Invited: Eve' in asked['text']
    chat.press(OPERATOR, asked, 'Confirm Eve')
    assert people.linked_user(chat.store, STRANGER)['name'] == 'Eve'


def test_the_operator_has_a_day_after_the_link_was_opened(chat):
    link = people.invite(chat.store, 'Eve', 'project')
    chat.clock.now += 86000
    chat.write(STRANGER, f'/start {link}')
    [asked] = chat.tell()
    chat.clock.now += 86000
    assert 'Eve can now' in chat.press(OPERATOR, asked, 'Confirm Eve')['text']


def test_an_account_that_is_already_linked_keeps_its_name(chat):
    [asked] = chat.opened(KIM, 'Somebody')
    assert 'already linked as Kim' in asked['text']
    assert 'Kim can now' in chat.press(OPERATOR, asked, 'Confirm Kim')['text']


def test_an_owner_with_many_agents_reaches_all_of_them(chat):
    for number in range(65):
        join(chat.store, chat.user(KIM), f'agent-{number:02}')
    [listed] = chat.write(KIM, '/agents')
    seen, page = labels(listed)[:-1], listed
    assert '… and 35 more' in listed['text']
    for _ in range(2):
        page = chat.press(KIM, page, 'More')
        seen += labels(page)[:-1]
    assert seen == [f'agent-{number:02}' for number in range(65)]
    first = chat.press(KIM, page, 'More')
    assert labels(first) == labels(listed)
    page = chat.press(KIM, chat.press(KIM, first, 'More'), 'More')
    sure = chat.press(KIM, chat.press(KIM, page, 'agent-64'), 'Remove')
    assert chat.press(KIM, sure, 'Remove agent-64')['text'] == 'agent-64 was removed.'


def test_an_invitation_ends_after_a_day_and_needs_an_operator(new):
    assert code(people.invite, new.store, 'Kim', 'project') == 'operator_needed'
    link = people.invite(new.store, 'Olga', 'project', operator=True)
    new.clock.now += 86401
    assert 'not valid' in new.write(OPERATOR, f'/start {link}')[0]['text']


def test_only_an_operator_can_invite(chat):
    assert chat.write(KIM, '/invite Eve')[0]['text'] == 'Only an operator of this hub can use this command. /help shows what you can do.'
    assert code(people.invite, chat.store, 'Eve', 'project', by=chat.user(KIM)) == 'not_allowed'
    assert code(people.invite, chat.store, 'Eve', 'project', operator=True, by=chat.user(OPERATOR)) == 'not_allowed'


def test_strangers_and_groups_get_nothing(chat):
    assert 'private' in chat.write(STRANGER, '/start')[0]['text']
    assert chat.write(STRANGER, '/agent') == chat.write(STRANGER, 'hello') == []
    assert chat.write(OPERATOR, '/agent', id=-100, type='supergroup') == []


def test_a_hub_on_localhost_gives_addresses_that_work_there(chat):
    chat.store.host = 'localhost'
    chat.store.use_port(8790)
    [message] = chat.write(OPERATOR, '/agent')
    assert ' --url http://localhost:8790 --hub ' in message['text']
    [message] = chat.write(OPERATOR, '/dashboard')
    assert '<code>http://localhost:8790/dashboard/sign-in?code=' in message['text'] and message['parse_mode'] == 'HTML'


def new_agent(chat, person, name='new'):
    [answer] = chat.write(person, '/agent')
    found = re.search(r'<code>(aot hub join .*? --code (\S+))</code>', answer['text'])
    assert f'--url https://hub.example.com --hub {chat.store.hub} --project project' in found.group(1)
    key = SigningKey.create()
    wanted = enroll(chat.store, key, name, code=found.group(2))
    return key, wanted


@pytest.mark.parametrize('label, status', [('Approve', 'approved'), ('Decline', 'declined')])
def test_the_owner_answers_a_request(chat, label, status):
    key, wanted = new_agent(chat, KIM)
    [asked] = chat.tell()
    assert asked['chat']['id'] == KIM and wanted['fingerprint'] in asked['text'] and 'Name: new' in asked['text']
    assert '60 messages per hour' in asked['text'] and chat.tell() == []
    # Nobody else can press the button, also not the operator.
    assert chat.press(OPERATOR, asked, label) is None and chat.press(OPERATOR, asked, label, chat=KIM) is None
    assert enroll_status(chat.store, key)['status'] == 'waiting'
    assert chat.press(KIM, asked, label)['text'].startswith('new ')
    assert enroll_status(chat.store, key)['status'] == status
    # A second press changes nothing.
    assert chat.press(KIM, asked, label) is None and 'already answered' in chat.telegram.callback_answers[-1]['text']


def test_the_owner_compares_four_emoji(chat):
    store, key = chat.store, SigningKey.create()
    kim = chat.user(KIM)
    enroll(store, key, 'new', code=store.setup_code(kim), commitment=commitment(store, key))
    assert chat.tell() == [] and 'You have no agents' in chat.write(KIM, '/agents')[0]['text']
    wanted = reveal(store, key)
    [asked] = chat.tell()
    emoji = store.open_request(wanted['request'])['emoji']
    assert f'Emoji: {emoji}\n' in asked['text'] and 'the same four emoji' in asked['text']
    assert wanted['fingerprint'] not in asked['text']
    chat.press(KIM, asked, 'Approve')
    assert enroll_status(store, key)['status'] == 'approved'


def test_an_answer_still_works_after_a_restart(chat):
    key, _ = new_agent(chat, KIM)
    [asked] = chat.tell()
    chat.restart()
    chat.press(KIM, asked, 'Approve')
    assert enroll_status(chat.store, key)['status'] == 'approved'


def test_a_button_too_old_does_nothing(chat):
    key, _ = new_agent(chat, KIM)
    [asked] = chat.tell()
    chat.clock.now += 86401
    assert chat.press(KIM, asked, 'Approve') is None
    assert enroll_status(chat.store, key)['status'] == 'expired'


def test_a_withdrawn_request_loses_its_buttons(chat):
    from test_hub_store import withdraw
    key, _ = new_agent(chat, KIM)
    [asked] = chat.tell()
    withdraw(chat.store, key)
    assert chat.tell() == []
    edit = chat.telegram.edits[-1]
    assert (edit['message_id'], 'withdrew' in edit['text'], 'reply_markup' in edit) == (asked['message_id'], True, False)
    assert chat.press(KIM, asked, 'Approve') is None


def test_a_request_is_told_again_after_a_failure(chat):
    new_agent(chat, KIM)
    chat.telegram.outcomes = ['rate_limit']
    assert chat.tell() == [] and chat.tell() == []
    chat.clock.now += 31
    assert len(chat.tell()) == 1 and chat.store.notices() == []


def test_a_blocked_bot_does_not_stop_other_notices(chat):
    new_agent(chat, KIM)
    new_agent(chat, OPERATOR, 'other')
    chat.telegram.outcomes = ['reject']
    [asked] = chat.tell()
    assert asked['chat']['id'] == OPERATOR and chat.store.notices() == []
    # The first owner finds the request with a command.
    assert 'Name: new' in chat.write(KIM, '/agents')[0]['text']


def test_the_result_arrives_when_the_old_message_cannot_change(chat, monkeypatch):
    new_agent(chat, KIM)
    [asked] = chat.tell()

    def gone(*args, **kwargs):
        raise TransportError(400)
    monkeypatch.setattr(chat.telegram, 'edit_message_text', gone)
    chat.press(KIM, asked, 'Approve')
    assert chat.telegram.sent[-1]['text'] == 'new can now use the hub.'


def test_an_agent_is_removed_after_a_second_question(chat):
    agent = join(chat.store, chat.user(KIM), 'old')
    chat.tell()
    [shown] = chat.write(KIM, '/agents')  # With one agent, there is nothing to choose.
    assert shown['text'] == 'old\n\nProject: project\nOwner: you\nNow: offline' and labels(shown) == ['Rename', 'Remove']
    sure = chat.press(KIM, shown, 'Remove')
    assert 'cannot be undone' in sure['text'] and people.agents_of(chat.store, agent.user)
    assert chat.press(KIM, sure, 'Remove old')['text'] == 'old was removed.'
    assert people.agents_of(chat.store, agent.user) == []


def test_the_lead_removes_and_renames_agents_of_other_people(chat):
    join(chat.store, chat.user(OPERATOR), 'boss')
    first, second = join(chat.store, chat.user(KIM), 'first'), join(chat.store, chat.user(KIM), 'second')
    chat.tell()
    [listed] = chat.write(OPERATOR, '/agents')
    assert listed['text'] == ('Agents in project:\n\nboss: offline\nfirst (Kim): offline\nsecond (Kim): offline\n\nWhich agent?')
    assert labels(listed) == ['boss', 'first', 'second']
    assert [labels(message) for message in chat.write(KIM, '/agents')] == [['first', 'second']]
    [again] = chat.write(OPERATOR, '/agents')
    how = chat.press(OPERATOR, chat.press(OPERATOR, again, 'first'), 'Rename')
    assert '<code>/rename first new-name</code>' in how['text'] and how['parse_mode'] == 'HTML'

    assert 'first is now tullio' in chat.write(OPERATOR, '/rename first tullio')[0]['text']
    [told] = chat.tell()
    assert told['chat']['id'] == KIM and told['text'] == 'project: Olga renamed your agent first to tullio. It stays connected.'
    shown = chat.press(OPERATOR, listed, 'second')
    assert 'Owner: Kim' in shown['text']
    sure = chat.press(OPERATOR, shown, 'Remove')
    assert 'It belongs to Kim, who gets a message' in sure['text']
    assert chat.press(OPERATOR, sure, 'Remove second')['text'] == 'second was removed.'
    [told] = chat.tell()
    assert told['chat']['id'] == KIM and told['text'] == 'project: Olga removed your agent second from this hub.'

    # Their own agents: nobody is told.
    assert 'tullio is now first' in chat.write(KIM, '/rename tullio first')[0]['text'] and chat.tell() == []
    assert [row['id'] for row in people.agents_of(chat.store, chat.user(KIM))] == [first.id]
    for text, answer in (('/rename boss mine', 'no agent with this name'), ('/rename first', 'for example: /rename'),
                         ('/rename first Bad', 'lowercase'), ('/rename first boss', 'has this name'), ('/rename first second', 'had it before')):
        assert answer in chat.write(KIM, text)[0]['text']


def test_agents_of_several_projects_are_shown_in_short_steps(chat):
    kim, olga = chat.user(KIM), chat.user(OPERATOR)
    chat.store.add_member(chat.store.add_project('website', olga), kim)
    for user, name, project in ((olga, 'boss', 'project'), (kim, 'his', 'project'), (olga, 'web', 'website')):
        join(chat.store, user, name, project=project)
    chat.tell()
    [listed] = chat.write(OPERATOR, '/agents')
    assert listed['text'] == ('Agents by project:\n\nproject: boss (offline), his (Kim, offline)\nwebsite: web (offline)\n\nWhich project?')
    assert labels(listed) == ['project', 'website']
    which = chat.press(OPERATOR, listed, 'project')
    assert labels(which) == ['boss', 'his']
    assert chat.press(OPERATOR, which, 'Close')['text'] == 'Agents in project:\n\nboss: offline\nhis (Kim): offline'
    [listed], [old] = chat.write(OPERATOR, '/agents'), chat.write(OPERATOR, '/agents')
    shown = chat.press(OPERATOR, listed, 'website')
    assert labels(shown) == ['Rename', 'Remove']
    chat.press(OPERATOR, chat.press(OPERATOR, shown, 'Remove'), 'Remove web')
    assert 'no agents in website any more' in chat.press(OPERATOR, old, 'website')['text']
    # Kim does not manage the project, and sees no agent of another person.
    assert chat.write(KIM, '/agents')[0]['text'].startswith('his\n')


def test_an_operator_who_does_not_lead_leaves_the_agents_of_the_lead_alone(chat):
    chat.write(STRANGER, '/start ' + people.invite(chat.store, 'Lee', 'project', operator=True))
    boss, his = join(chat.store, chat.user(OPERATOR), 'boss'), join(chat.store, chat.user(KIM), 'his')
    lee = chat.user(STRANGER)
    assert [row['name'] for row in people.others_agents(chat.store, lee)] == ['his']
    assert code(chat.store.remove_agent, boss.id, by=lee) == code(chat.store.rename_agent, boss.id, 'x', by=lee) == 'not_allowed'
    chat.store.remove_agent(his.id, by=lee)


def test_an_operator_creates_a_project_and_invites_someone_who_is_already_linked(chat):
    assert 'Your projects: project.' in chat.write(OPERATOR, '/project')[0]['text']
    assert 'lowercase' in chat.write(OPERATOR, '/project My Site')[0]['text']
    assert 'already has a project' in chat.write(OPERATOR, '/project project')[0]['text']
    assert 'you lead it' in chat.write(OPERATOR, '/project website')[0]['text']
    assert chat.write(KIM, '/project mine')[0]['text'] == chat.write(KIM, '/people')[0]['text'] == 'Only an operator of this hub can use this command. /help shows what you can do.'
    assert [row['name'] for row in people.projects_of(chat.store, chat.user(KIM))] == ['project']
    [which] = chat.write(OPERATOR, '/invite Kim')
    link = re.search(r'start=(\S+)', chat.invite(which, 'website')['text']).group(1)
    chat.write(KIM, f'/start {link}')
    chat.press(OPERATOR, chat.tell()[0], 'Confirm Kim')
    assert [row['name'] for row in people.projects_of(chat.store, chat.user(KIM))] == ['project', 'website']


def test_a_person_is_removed_from_one_project_with_their_agents(chat):
    kim, olga = chat.user(KIM), chat.user(OPERATOR)
    here, elsewhere = people.projects_of(chat.store, olga)[0]['id'], chat.store.add_project('website', olga)
    chat.store.add_member(elsewhere, kim)
    first, second, boss = (join(chat.store, user, name) for user, name in ((kim, 'first'), (kim, 'second'), (olga, 'boss')))
    join(chat.store, kim, 'other', project='website')
    for user, agent, backup in ((kim, first, second.id), (olga, boss, None)):
        chat.store.set_role({'name': 'user_coordinator', 'project': here, 'user': user}, agent.id, backup, by=user)
    send(chat.store, boss, first)
    enroll(chat.store, SigningKey.create(), 'late', code=chat.store.setup_code(kim))
    waiting = chat.tell()[-1]

    [listed] = chat.write(OPERATOR, '/people')
    assert 'project: you, Kim\nwebsite: you, Kim' in listed['text'] and labels(listed) == ['project', 'website']
    mine = chat.press(OPERATOR, listed, 'project')
    assert 'Olga (lead): 1 agent\nKim: 2 agents' in mine['text'] and labels(mine) == ['Remove Kim']
    sure = chat.press(OPERATOR, mine, 'Remove Kim')
    assert f'Telegram ID: {KIM}\nAgents: first, second\n' in sure['text'] and len(people.agents_of(chat.store, kim)) == 3
    assert chat.press(OPERATOR, sure, 'Remove Kim')['text'] == 'Kim was removed from project. Removed agents: first, second.'
    [told] = chat.tell()  # Nothing about a coordinator that Kim should choose.
    assert told['chat']['id'] == KIM and 'no longer in the project project' in told['text']

    assert [row['name'] for row in people.agents_of(chat.store, kim)] == ['other']
    assert [row['name'] for row in people.projects_of(chat.store, kim)] == ['website']
    assert set(people.roles_of(chat.store, here)) == {olga}
    assert code(send, chat.store, boss, first) == 'agent_removed'
    assert 'already over' in chat.press(KIM, waiting, 'Approve')['text']
    assert code(enroll, chat.store, SigningKey.create(), 'again', code=chat.store.setup_code(kim)) == 'unknown_project'
    # The same person can come back.
    chat.store.add_member(here, kim)
    enroll(chat.store, SigningKey.create(), 'again', code=chat.store.setup_code(kim))


def test_who_can_remove_whom(chat):
    kim, olga = chat.user(KIM), chat.user(OPERATOR)
    project = people.projects_of(chat.store, olga)[0]['id']
    lee = chat.store.add_user('Lee', telegram_id=STRANGER)
    chat.store.add_member(project, lee)
    assert code(chat.store.remove_member, project, lee, by=kim) == 'not_allowed'
    assert code(chat.store.remove_member, project, olga, by=olga) == 'project_lead'
    [listed] = chat.write(OPERATOR, '/people')
    sure = chat.press(OPERATOR, listed, 'Remove Lee')
    assert chat.press(OPERATOR, sure, 'Cancel')['text'] == 'Lee was not removed.'
    [listed] = chat.write(OPERATOR, '/people')
    sure = chat.press(OPERATOR, listed, 'Remove Lee')
    chat.store.remove_member(project, lee, by=olga)
    # An old question does not remove a person who was invited again.
    chat.store.add_member(project, lee)
    assert chat.press(OPERATOR, sure, 'Remove Lee') is None
    assert [row['name'] for row in people.members_of(chat.store, project)] == ['Olga', 'Kim', 'Lee']


def test_an_operator_who_left_a_project_cannot_use_old_buttons(chat):
    kim, olga = chat.user(KIM), chat.user(OPERATOR)
    project = people.projects_of(chat.store, olga)[0]['id']
    lee = chat.store.add_user('Lee', telegram_id=STRANGER)
    chat.store.add_member(project, lee)
    with chat.store.tx() as db:
        db.execute('UPDATE users SET operator=1 WHERE id=?', (kim,))
    [first], [second] = chat.write(KIM, '/people'), chat.write(KIM, '/people')
    sure = chat.press(KIM, first, 'Remove Lee')
    chat.store.remove_member(project, kim, by=olga)
    for message in (second, sure):
        assert 'may not' in chat.press(KIM, message, 'Remove Lee')['text']
    assert [row['name'] for row in people.members_of(chat.store, project)] == ['Olga', 'Lee']


def test_an_operator_who_left_a_project_cannot_invite_to_it(chat):
    kim, olga = chat.user(KIM), chat.user(OPERATOR)
    project = people.projects_of(chat.store, olga)[0]['id']
    chat.store.add_project('other', kim)
    with chat.store.tx() as db:
        db.execute('UPDATE users SET operator=1 WHERE id=?', (kim,))
    [which] = chat.write(KIM, '/invite Me')
    asked = chat.opened(STRANGER, 'Eve')
    assert {message['chat']['id'] for message in asked} == {OPERATOR, KIM}
    chat.store.remove_member(project, kim, by=olga)
    chat.tell()
    assert 'may not' in chat.press(KIM, which, '⬜ project')['text']
    [old] = [message for message in asked if message['chat']['id'] == KIM]
    assert 'may not' in chat.press(KIM, old, 'Confirm Eve')['text']
    assert 'Eve' not in str(chat.write(KIM, '/invite')) and 'Eve' in str(chat.write(OPERATOR, '/invite'))
    assert [message['chat']['id'] for message in chat.opened(44, 'Zoe')] == [OPERATOR]


def test_old_exchange_buttons_do_not_work_after_the_agent_is_gone(chat):
    kim, olga = chat.user(KIM), chat.user(OPERATOR)
    project = people.projects_of(chat.store, olga)[0]['id']
    one, boss = join(chat.store, kim, 'one'), join(chat.store, olga, 'boss')
    for user, agent in ((kim, one), (olga, boss)):
        chat.store.set_role({'name': 'user_coordinator', 'project': project, 'user': user}, agent.id, by=user)
    send(chat.store, boss, one)
    [listed] = chat.write(KIM, '/exchanges')
    chat.store.remove_member(project, kim, by=olga)
    chat.tell()
    assert 'may not' in chat.press(KIM, listed, labels(listed)[0])['text']
    assert chat.tell() == []
    # And Kim hears nothing more about the exchange.
    chat.store.pause(boss.id, one.id, by=olga)
    assert chat.tell() == []


def test_only_the_lead_manages_people_until_a_restored_hub_is_reviewed(chat):
    kim, olga = chat.user(KIM), chat.user(OPERATOR)
    project = people.projects_of(chat.store, olga)[0]['id']
    lee = chat.store.add_user('Lee', telegram_id=STRANGER)
    chat.store.add_member(project, lee)
    with chat.store.tx() as db:
        db.execute('UPDATE users SET operator=1 WHERE id=?', (kim,))
        db.execute('UPDATE hub SET review=1')
    assert code(chat.store.remove_member, project, lee, by=kim) == 'not_allowed'
    assert code(people.invite, chat.store, 'Eve', 'project', by=kim) == 'not_allowed'
    people.invite(chat.store, 'Eve', 'project', by=olga)
    chat.store.remove_member(project, lee, by=olga)
    chat.store.add_member(project, lee)
    assert chat.tell() == []  # Lee is back before the notice was sent.


def test_a_lead_removes_a_project_with_everything_in_it(chat):
    kim, olga = chat.user(KIM), chat.user(OPERATOR)
    project = people.projects_of(chat.store, olga)[0]['id']
    kept = chat.store.add_project('website', olga)
    one, two = join(chat.store, olga, 'one'), join(chat.store, olga, 'two')
    his = join(chat.store, kim, 'his')
    a, b = join(chat.store, olga, 'a', project='website'), join(chat.store, olga, 'b', project='website')
    chat.store.set_role({'name': 'project_coordinator', 'project': project}, one.id, two.id, by=olga)
    chat.store.set_role({'name': 'user_coordinator', 'project': project, 'user': olga}, one.id, by=olga)
    send(chat.store, one, two, 'secret words')
    send(chat.store, a, b, 'other words')
    chat.store.pause(one.id, two.id, by=olga)
    enroll(chat.store, SigningKey.create(), 'late', code=chat.store.setup_code(kim))
    link = people.invite(chat.store, 'Eve', 'project')
    [where], [agent] = chat.write(OPERATOR, '/invite Eve'), chat.write(OPERATOR, '/agent')
    chat.tell()

    [mine] = chat.write(OPERATOR, '/project')
    [plans] = chat.write(OPERATOR, '/updates')
    hours = chat.press(OPERATOR, chat.write(OPERATOR, '/updates')[0], 'project')
    assert labels(mine) == ['project', 'website']
    [again] = chat.write(OPERATOR, '/project')
    sure = chat.press(OPERATOR, chat.press(OPERATOR, mine, 'project'), 'Remove the project')
    assert 'People, with you: 2\nAgents: 3\nMessages: 1\n' in sure['text']
    assert code(chat.store.remove_project, project, by=kim) == 'not_allowed'
    assert chat.press(OPERATOR, sure, 'Remove project')['text'] == 'The project project was removed. Removed agents: his, one, two.'
    [told] = chat.tell()
    assert told['chat']['id'] == KIM and 'no longer in the project project' in told['text']

    assert [row['name'] for row in people.projects_of(chat.store, olga)] == ['website']
    assert people.projects_of(chat.store, kim) == [] and people.exchanges_of(chat.store, olga)[0]['agents'] == sorted([a.id, b.id])
    with chat.store.tx() as db:
        assert [row[0] for row in db.execute('SELECT text FROM messages')] == ['other words']
        assert db.execute("SELECT count(*) FROM messages_search WHERE messages_search MATCH 'secret'").fetchone()[0] == 0
        for table, count in (('deliveries', 1), ('conversations', 1), ('exchanges', 0), ('roles', 0), ('invitations', 0)):
            assert db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == count, table
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
    # Old buttons, links and agents do nothing.
    assert 'no longer exists' in chat.press(OPERATOR, again, 'project')['text']
    assert 'no longer exists' in chat.press(OPERATOR, plans, 'project')['text']
    assert 'no longer exists' in chat.press(OPERATOR, hours, labels(hours)[0])['text']
    assert 'not valid' in chat.write(STRANGER, f'/start {link}')[0]['text']
    assert code(send, chat.store, his, one) == 'bad_signature'
    # The name is free again, for a new and empty project.
    assert 'you lead it' in chat.write(OPERATOR, '/project project')[0]['text']
    assert people.size_of(chat.store, people.projects_of(chat.store, olga)[0]['id']) == (1, 0, 0)
    assert people.size_of(chat.store, kept) == (1, 2, 1)
    for old, label in ((where, '⬜ project'), (agent, 'project')):  # They know only the name, so they must not lead to the new project.
        assert chat.press(OPERATOR, old, label) is None
        assert 'already answered' in chat.telegram.callback_answers[-1]['text']


def link_in(message):
    return re.search(r'start=(\S+)', message['text']).group(1)


def test_one_invitation_for_several_projects(chat):
    olga = chat.user(OPERATOR)
    for name in ('app', 'secret', 'website'):
        chat.store.add_project(name, olga)
    [asked] = chat.write(OPERATOR, '/invite Eve')
    assert labels(asked) == ['⬜ app', '⬜ project', '⬜ secret', '⬜ website']  # No link without a project.
    asked = chat.press(OPERATOR, chat.press(OPERATOR, asked, '⬜ secret'), '✅ secret')
    assert labels(asked) == ['⬜ app', '⬜ project', '⬜ secret', '⬜ website']
    answer = chat.invite(asked, 'website', 'app', 'project')
    assert 'Projects: app, project, website.' in answer['text']
    [wait] = chat.write(STRANGER, f'/start {link_in(answer)}')
    assert 'app' not in wait['text']  # Nobody knows yet who opened it.
    chat.store.remove_project(next(row['id'] for row in people.projects_of(chat.store, olga) if row['name'] == 'app'), by=olga)
    [asked] = chat.tell()
    assert 'Projects: project, website\n' in asked['text']
    chat.press(OPERATOR, asked, 'Confirm Eve')
    assert [row['name'] for row in people.projects_of(chat.store, chat.user(STRANGER))] == ['project', 'website']
    assert 'Projects: project, website.' in chat.tell()[0]['text']


def test_an_operator_must_manage_every_project_of_an_invitation(chat):
    kim, olga = chat.user(KIM), chat.user(OPERATOR)
    chat.store.add_project('website', olga)
    with chat.store.tx() as db:
        db.execute('UPDATE users SET operator=1 WHERE id=?', (kim,))
    assert code(people.invite, chat.store, 'Eve', ['project', 'website'], by=kim) == 'not_allowed'
    assert code(people.invite, chat.store, 'Eve', [], by=olga) == 'no_project'
    link = people.invite(chat.store, 'Eve', ['project', 'website'], by=olga)
    [found] = people.open_invitations(chat.store, olga)
    assert people.open_invitations(chat.store, kim) == []
    assert code(people.cancel_invitation, chat.store, found['hash'], by=kim) == 'not_allowed'
    chat.write(STRANGER, f'/start {link}')
    assert [message['chat']['id'] for message in chat.tell()] == [OPERATOR]
    assert code(people.confirm_invitation, chat.store, found['hash'], accept=True, by=kim) == 'not_allowed'


def test_the_first_page_of_projects_does_not_come_back_after_a_press_on_the_second(chat):
    for number in range(40):
        chat.store.add_project(f'a{number:02}', chat.user(OPERATOR))
    [asked] = chat.write(OPERATOR, '/invite Eve')
    asked = chat.press(OPERATOR, chat.press(OPERATOR, asked, 'More'), '⬜ a35')
    assert '✅ a35' in labels(asked) and '⬜ a00' not in labels(asked) and 'Create the link (1 project)' in labels(asked)
    asked = chat.press(OPERATOR, asked, 'More')  # The link can be made from every page.
    assert '⬜ a00' in labels(asked) and '✅ a35' not in labels(asked)
    assert 'Project: a35.' in chat.press(OPERATOR, asked, 'Create the link (1 project)')['text']


def test_a_question_that_gives_access_names_every_project(chat):
    olga, kim = chat.user(OPERATOR), chat.user(KIM)
    names = [f'a{number:02}' for number in range(31)]
    made = [chat.store.add_project(name, olga) for name in names]
    assert code(people.invite, chat.store, 'Eve', names, by=olga) == 'too_many_projects'
    assert code(people.ask_to_give, chat.store, kim, made, by=olga) == 'too_many_projects'
    [asked] = chat.write(OPERATOR, '/invite Eve')
    for name in names[:30]:
        asked = chat.press(OPERATOR, asked, f'⬜ {name}')
    assert 'cannot have more' in asked['text']
    asked = chat.press(OPERATOR, chat.press(OPERATOR, asked, 'More'), '⬜ a30')
    assert '⬜ a30' in labels(asked) and 'Create the link (30 projects)' in labels(asked)
    assert ', '.join(names[:30]) + '.' in chat.press(OPERATOR, asked, 'Create the link (30 projects)')['text']


def test_long_lists_fit_in_a_message(chat):
    names = [f'{number:02}-' + 'x' * 60 for number in range(12)]
    for name in names:
        chat.store.add_project(name, chat.user(OPERATOR))
    for number in range(40):
        people.invite(chat.store, f'{number:02}' + 'y' * 98, names)
    [listed] = chat.write(OPERATOR, '/invite')
    assert len(listed['text']) < 4096 and ' and 9 more' in listed['text'] and re.search(r'… and \d+ more', listed['text'])
    assert len(labels(listed)) == 31  # All can still be cancelled: 30 here, and the others after More.


def test_open_invitations_are_listed_and_cancelled(chat):
    assert 'No invitation is open' in chat.write(OPERATOR, '/invite')[0]['text']
    link, other = people.invite(chat.store, 'Eve', 'project'), people.invite(chat.store, 'Zoe', 'project')
    chat.clock.now += 3600
    [listed] = chat.write(OPERATOR, '/invite')
    assert 'Eve: project. The link ends in 23 hours' in listed['text'] and labels(listed) == ['Cancel invitation: Eve, project', 'Cancel invitation: Zoe, project']
    assert 'Eve was cancelled' in chat.press(OPERATOR, listed, 'Cancel invitation: Eve, project')['text']
    assert 'not valid' in chat.write(STRANGER, f'/start {link}')[0]['text']
    [listed] = chat.write(OPERATOR, '/invite')
    assert labels(listed) == ['Cancel invitation: Zoe, project']
    chat.write(STRANGER, f'/start {other}')  # Somebody is faster.
    assert 'Somebody opened this link' in chat.press(OPERATOR, listed, 'Cancel invitation: Zoe, project')['text']
    [asked, listed] = chat.write(OPERATOR, '/invite')
    assert labels(asked) == ['Confirm Zoe', 'Refuse this account'] and 'If you refuse, the invitation ends.' in asked['text'] and labels(listed) == []


def test_every_question_can_be_cancelled(chat):
    olga = chat.user(OPERATOR)
    chat.store.add_project('website', olga)
    one, two = join(chat.store, olga, 'one'), join(chat.store, olga, 'two')
    send(chat.store, one, two)
    people.invite(chat.store, 'Eve', 'project')
    chat.tell()
    with chat.store.tx() as db:
        before = db.execute('SELECT count(*) FROM audit').fetchone()[0]
    for command_, lists in (('/invite Eve', False), ('/invite', True), ('/agent', False), ('/agents', True), ('/exchanges', True),
                            ('/coordinators', True), ('/updates', True), ('/people', True), ('/project', False), ('/settings', False)):
        asked = chat.write(OPERATOR, command_)[-1]
        button = 'Close' if lists else 'Cancel'  # A list has nothing to cancel.
        after = chat.press(OPERATOR, asked, button)
        assert after['text'] == (re.sub(r'\n\nWhich [a-z ]+\?$', '', asked['text']) if lists else 'Cancelled. Nothing was changed.') and 'reply_markup' not in after, command_
        assert chat.press(OPERATOR, asked, button) is None  # It works once.
    # Also in the middle, and never twice in one message.
    for command_, *steps in (('/coordinators', 'project', 'My coordinator', 'one', 'No backup'), ('/agents', 'one'), ('/agents', 'one', 'Remove'),
                             ('/project', 'project', 'How often summaries come'), ('/project', 'project', 'Remove the project'),
                             ('/updates', 'project'), ('/people', 'project'), ('/people', 'project', 'Remove Kim'), ('/invite Eve', '⬜ project')):
        asked = chat.write(OPERATOR, command_)[0]
        for step in steps:
            asked = chat.press(OPERATOR, asked, step)
        [button] = {'Cancel', 'Close'} & {row[0]['text'] for row in asked['reply_markup']['inline_keyboard']}
        assert 'reply_markup' not in chat.press(OPERATOR, asked, button)
    with chat.store.tx() as db:
        assert db.execute('SELECT count(*) FROM audit').fetchone()[0] == before


def test_a_waiting_invitation_ends_with_the_removal(chat):
    kim, olga = chat.user(KIM), chat.user(OPERATOR)
    project = people.projects_of(chat.store, olga)[0]['id']
    [asked] = chat.opened(KIM, 'Kim')
    chat.store.remove_member(project, kim, by=olga)
    assert 'already over' in chat.press(OPERATOR, asked, 'Confirm Kim')['text']
    assert people.projects_of(chat.store, kim) == []


def test_the_dashboard_stays_closed_until_a_restored_hub_is_reviewed(chat):
    with chat.store.tx() as db:
        db.execute('UPDATE hub SET review=1')
    [answer] = chat.write(KIM, '/dashboard')
    assert 'restored from a backup' in answer['text'] and 'http' not in answer['text']
    with chat.store.tx() as db:
        db.execute('UPDATE hub SET review=NULL')
    assert 'sign-in?code=' in chat.write(KIM, '/dashboard')[0]['text']


def test_exchanges_can_be_paused_and_resumed(chat):
    one, two = join(chat.store, chat.user(KIM), 'one'), join(chat.store, chat.user(KIM), 'two')
    chat.tell()
    assert 'no exchange' in chat.write(KIM, '/exchanges')[0]['text']
    send(chat.store, one, two)
    [listed] = chat.write(KIM, '/exchanges')
    [button] = labels(listed)
    paused = chat.press(KIM, listed, button)
    assert 'paused' in paused['text'] and code(send, chat.store, one, two) == 'exchange_paused'
    assert chat.tell() == []  # The owner who paused it knows.
    assert 'resumed' in chat.press(KIM, paused, 'Resume')['text']
    send(chat.store, one, two)


def test_only_paused_exchanges_have_a_button_when_there_are_several(chat):
    one, two, three, four = (join(chat.store, chat.user(KIM), name) for name in ('one', 'two', 'three', 'four'))
    for other in (two, three, four):
        send(chat.store, one, other)
    chat.store.pause(one.id, two.id, by=chat.user(KIM))
    chat.tell()
    [listed] = chat.write(KIM, '/exchanges')
    resume, pause = labels(listed)
    assert resume.startswith('Resume ') and 'two' in resume and pause == 'Pause one of them' and ': 1 message\n' in listed['text']
    which = chat.press(KIM, listed, pause)
    [button] = [label for label in labels(which) if 'three' in label]
    assert len(labels(which)) == 2 and 'paused' in chat.press(KIM, which, button)['text']
    assert code(send, chat.store, one, three) == 'exchange_paused'


def test_both_owners_learn_about_the_daily_limit(chat):
    one, two = join(chat.store, chat.user(KIM), 'one'), join(chat.store, chat.user(OPERATOR), 'two')
    chat.tell()
    with chat.store.tx() as db:
        chat.store.pause_pair(db, '|'.join(sorted((one.id, two.id))), 'daily_limit', 'hub')
    chat.telegram.outcomes = ['sent', 'rate_limit']
    assert [m['chat']['id'] for m in chat.tell()] == [OPERATOR]
    chat.clock.now += 31
    [asked] = chat.tell()
    assert asked['chat']['id'] == KIM and 'daily limit' in asked['text']
    assert 'resumed' in chat.press(KIM, asked, 'Resume')['text']


def test_coordinators_are_chosen_with_buttons(chat):
    one, two = join(chat.store, chat.user(KIM), 'one'), join(chat.store, chat.user(KIM), 'two')
    [agent] = chat.write(KIM, '/coordinators')  # One project, and Kim does not lead it: only the agent is asked.
    assert labels(agent) == ['one', 'two'] and 'Project coordinator: nobody' in agent['text']
    backup = chat.press(KIM, agent, 'one')
    assert labels(backup) == ['No backup', 'two']
    save = chat.press(KIM, backup, 'two')
    assert people.roles_of(chat.store, chat.store.list_agents(one.caller)['project']['id']) == {}
    assert 'one, backup: two' in chat.press(KIM, save, 'Save')['text']
    assert 'one, backup: two' in chat.write(KIM, '/coordinators')[0]['text']
    [operator] = chat.write(OPERATOR, '/coordinators')
    assert labels(operator) == [] and 'You have no agents in this project' in operator['text']
    chat.store.remove_agent(one.id, by=chat.user(KIM))
    chat.store.remove_agent(two.id, by=chat.user(KIM))
    assert 'no backup' in chat.tell()[-1]['text']


def test_the_project_is_chosen_before_the_role(chat):
    olga = chat.user(OPERATOR)
    chat.store.add_project('second', olga, by=olga)
    one = join(chat.store, olga, 'one', 'second')
    [listed] = chat.write(OPERATOR, '/coordinators')
    assert labels(listed) == ['project', 'second'] and 'second: nobody' in listed['text']
    roles = chat.press(OPERATOR, listed, 'second')
    assert labels(roles) == ['My coordinator', 'Project coordinator', 'Both, the same agent']
    save = chat.press(OPERATOR, roles, 'Both, the same agent')  # The only agent, so there is nothing else to ask.
    assert labels(save) == ['Save', 'Cancel'] and 'Your coordinator and the project coordinator in second\nAgent: one' in save['text']
    assert 'second: one' in chat.press(OPERATOR, save, 'Save')['text']
    project = chat.store.list_agents(one.caller)['project']['id']
    assert {owner: row['holder'] for owner, row in people.roles_of(chat.store, project).items()} == {'': one.id, olga: one.id}
    assert 'second: one, backup: none' in chat.write(OPERATOR, '/coordinators')[0]['text']


def test_a_member_with_one_agent_sees_the_coordinators(chat):
    join(chat.store, chat.user(KIM), 'one')
    [save] = chat.write(KIM, '/coordinators')
    assert labels(save) == ['Save', 'Cancel'] and 'A coordinator can write' in save['text']
    assert 'Your coordinator: nobody\nProject coordinator: nobody' in save['text'] and 'Agent: one' in save['text']
    chat.press(KIM, save, 'Save')
    [listed] = chat.write(KIM, '/coordinators')
    assert labels(listed) == [] and 'Your coordinator: one, backup: none' in listed['text'] and 'nothing to choose' in listed['text']


@pytest.mark.parametrize('failing', [1, 2])
def test_both_roles_are_saved_or_none(chat, monkeypatch, failing):
    one = join(chat.store, chat.user(OPERATOR), 'one')
    project = chat.store.list_agents(one.caller)['project']['id']
    save = chat.press(OPERATOR, chat.write(OPERATOR, '/coordinators')[0], 'Both, the same agent')
    real, calls = chat.store._save_role, []

    def broken(*args):
        calls.append(args)
        if len(calls) == failing:
            raise HubError('storage_busy')
        real(*args)
    monkeypatch.setattr(chat.store, '_save_role', broken)
    assert 'nothing was changed' in chat.press(OPERATOR, save, 'Save')['text']
    assert len(calls) == failing and people.roles_of(chat.store, project) == {}


def test_both_roles_are_refused_together_for_a_former_lead(chat):
    olga, kim = chat.user(OPERATOR), chat.user(KIM)
    one = join(chat.store, olga, 'one')
    project = chat.store.list_agents(one.caller)['project']['id']
    save = chat.press(OPERATOR, chat.write(OPERATOR, '/coordinators')[0], 'Both, the same agent')
    with chat.store.tx() as db:
        db.execute('UPDATE projects SET lead=? WHERE id=?', (kim, project))
    assert 'Nothing was changed' in chat.press(OPERATOR, save, 'Save')['text']
    assert people.roles_of(chat.store, project) == {}


def test_an_update_is_handled_once(chat):
    count = len(chat.telegram.sent)
    chat.restart()
    chat.bot.read(0)
    assert len(chat.telegram.sent) == count
    chat.update(message={'from': 'nonsense'})
    chat.update(callback_query={'from': {'id': KIM}, 'data': 5})
    assert chat.write(KIM, '/help')


def test_an_account_is_described_on_one_line():
    text = bot_module._account({'id': 33, 'first_name': 'Kim", @kim,\nTelegram ID: 22 \u202e"', 'username': 'evil'})
    assert text == 'Telegram ID: 33\nUsername: @evil\nName in Telegram: Kim , @kim, Telegram ID: 22'


def test_the_threads_start_and_stop(chat, monkeypatch):
    new_agent(chat, KIM)
    monkeypatch.setattr(chat.telegram, 'get_updates', lambda *_: chat.bot.closing.wait(0.05) and [] or [])
    before = len(chat.telegram.sent)
    chat.bot.start()
    for _ in range(100):
        if len(chat.telegram.sent) > before:
            break
        chat.bot.closing.wait(0.05)
    chat.bot.stop()
    assert len(chat.telegram.sent) == before + 1
    assert not any(thread.is_alive() for thread in chat.bot.threads)


def test_the_commands_of_the_operator(tmp_path, monkeypatch):
    directory = tmp_path / 'hub'
    Store.create(directory, 'hub.example.com').close()
    token = '123456:' + 'a' * 35
    monkeypatch.setattr(command, '_transport', lambda value: FakeTransport())
    invite = SimpleNamespace(action='invite', directory=directory, name='Olga', project='project', operator=True)
    assert code(command.run, invite) == 'no_bot'
    monkeypatch.setattr(command.sys, 'stdin', SimpleNamespace(isatty=lambda: False, read=lambda size: token + '\n'))
    saved = command.run(SimpleNamespace(action='bot', directory=directory))
    assert saved['bot'] == 'aot_test_bot' and token not in json.dumps(saved)
    assert command.run(invite)['link'].startswith('https://t.me/aot_test_bot?start=')
    monkeypatch.setattr(command.sys, 'stdin', SimpleNamespace(isatty=lambda: False, read=lambda size: 'wrong'))
    with pytest.raises(HubError, match='invalid_bot_token'):
        command.run(SimpleNamespace(action='bot', directory=directory))


@pytest.mark.skipif(os.name == 'nt', reason='needs SIGTERM')
def test_the_hub_runs_its_bot(tmp_path):
    """The real command: the bot answers while the hub listens, and a second hub on the port does not start its bot."""
    directory = tmp_path / 'hub'
    store = Store.create(directory, 'hub.example.com')
    STORES.append(store)
    link = people.invite(store, 'Olga', 'project', operator=True)
    (directory / bot_module.FILE).write_text(json.dumps({'token': '123456:' + 'a' * 35, 'id': 5, 'username': 'hub_bot'}))
    (directory / bot_module.FILE).chmod(0o600)
    program = """
import sys, time
from pathlib import Path
from types import SimpleNamespace
from agents_over_telegram.hub import command
from agents_over_telegram.transport import FakeTransport
class Telegram(FakeTransport):
    def set_my_commands(self, *args):
        print('bot started', flush=True)
    def get_updates(self, offset, timeout=0):
        time.sleep(0.05)
        return super().get_updates(offset)
command._transport = lambda token: Telegram([{'update_id': 1, 'message': {'from': {'id': 11},
    'chat': {'id': 11, 'type': 'private'}, 'text': '/start ' + sys.argv[3]}}])
command.run(SimpleNamespace(action='serve', directory=Path(sys.argv[1]), port=int(sys.argv[2])))
"""
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    arguments = [sys.executable, '-c', program, str(directory), str(port), link]
    first = subprocess.Popen(arguments, stdout=subprocess.PIPE, text=True)
    try:
        for _ in range(400):
            if people.linked_user(store, 11):
                break
            time.sleep(0.05)
        assert people.linked_user(store, 11)['name'] == 'Olga'
        second = subprocess.run(arguments, capture_output=True, text=True, timeout=30)
        assert second.returncode != 0 and 'bot started' not in second.stdout
        first.send_signal(signal.SIGTERM)
        output, _ = first.communicate(timeout=15)
        assert output.count('bot started') == 1
    finally:
        first.kill()
        first.wait()


def test_a_long_list_keeps_its_close_button_on_every_page(chat):
    for number in range(35):
        join(chat.store, chat.user(KIM), f'agent-{number:02}')
    [first] = chat.write(KIM, '/agents')
    second = chat.press(KIM, first, 'More')
    for shown in (first, second):
        assert shown['reply_markup']['inline_keyboard'][-1][0]['text'] == 'Close'


def test_updates_tells_each_person_who_can_choose_the_model(chat):
    assert 'Choose one with /settings.' in chat.write(OPERATOR, '/updates')[0]['text']
    [told] = chat.write(KIM, '/updates')
    assert 'The operator of the hub must choose one.' in told['text'] and '/settings' not in told['text']


def test_a_pause_says_what_happens_to_waiting_messages(chat):
    olga = chat.user(OPERATOR)
    one, two = join(chat.store, olga, 'one'), join(chat.store, olga, 'two')
    send(chat.store, one, two)
    [asked] = chat.write(OPERATOR, '/exchanges')
    paused = chat.press(OPERATOR, asked, labels(asked)[0])
    assert 'New messages between them are refused' in paused['text'] and 'up to 7 days' in paused['text']
