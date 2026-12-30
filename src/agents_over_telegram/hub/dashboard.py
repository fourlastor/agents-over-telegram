"""The dashboard: what an owner sees of the hub in a browser (issue #189).

Everything is under /dashboard, so that a proxy can ask for one more sign-in
there without stopping the agents. Every query names the owner, and finds only
the projects that this owner is a member of. Every page works without its script.

It can only show things and take access away. Anything that gives access needs
a button in Telegram, also when an operator starts it here.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import shutil
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qsl, urlencode

from . import HubError, people, updates
from .identity import is_id
from .mail import DAY, HOUR, NOT_PAUSED
from .pages import (COPY, FONT, FONT_PATH, POLICY, Markup, ago, bullet, count, form, hidden, icon, join, left, line, link, mark, moment,
                    page, size, table, tag)
from .pi import ACCOUNTS, NO_KEYS, REASONS
from .store import ONLINE_SECONDS, SETTINGS, Store, pair

LOG = logging.getLogger(__name__)
ROOT = '/dashboard'
COOKIE = '__Host-aot-hub'
LINK_SECONDS = 300
VISIT_SECONDS = 12 * HOUR
MAX_FORM = 16384  # An answer to Pi can be a long address.
MAX_FIELDS = 300  # One for each project of a person.
MAX_AT_ONCE = 4
PAGE = 50
PREVIEW = 600
LATE_SECONDS = HOUR
RECENT_DAYS = 7
LOW_SPACE = 1_000_000_000
STATIONS = 6

_MINE = '{} IN (SELECT project FROM members WHERE user=:user)'
# A message in a project of this person, or one between two projects that is from their own agent. ``a`` and ``b`` are its agents.
_BETWEEN = f"m.project='' AND a.user=:user AND ({_MINE.format('a.project')} OR {_MINE.format('b.project')})"
_VISIBLE = f"({_MINE.format('m.project')} OR {_BETWEEN})"
_STATUS = {'queued': ('waiting', 'soft'), 'received': ('received', ''), 'handled': ('handled', 'good'),
           'expired': ('expired', 'bad'), 'withdrawn': ('withdrawn', 'soft')}
_PROBLEMS = {
    'not_found': (404, 'Not found', 'This page does not exist, or you cannot see it.'),
    'wrong_method': (405, 'Not possible', 'This address does not work this way.'),
    'wrong_form': (403, 'Not accepted', 'This form is too old, or it came from another page. Go back and try again.'),
    'link_not_valid': (403, 'This link is not valid any more',
                       'A link works once, for 5 minutes. Write /dashboard to the hub bot in Telegram to get a new one.'),
    'sign_in_needed': (401, 'Sign in', 'Write /dashboard to the hub bot in Telegram. It answers with a link to this page.'),
    'request_too_large': (413, 'Too large', 'This request is too large.'),
    'request_too_slow': (408, 'Too slow', 'The request did not arrive in time.'),
    'search_too_slow': (503, 'This took too long', 'Try more exact words, or choose an agent.'),
    'storage_busy': (503, 'The hub is busy', 'Please try again.'),
    'not_allowed': (403, 'Not allowed', 'You may not do this.'),
    'name_taken': (409, 'This name is taken', 'It is in use on this hub, or an agent had it before. Go back and choose another one.'),
    'invalid_name': (400, 'This name does not work',
                     'A name has 1 to 63 lowercase letters, digits and hyphens. Go back and change it.'),
    'invalid_user': (400, 'This name does not work', 'Go back and write a name of 1 to 100 characters.'),
    'invalid_setting': (400, 'This setting does not work', 'Go back and choose a model from the list, and a time.'),
    'project_lead': (400, 'Not possible', 'The lead of a project cannot be removed from it.'),
    'unknown_user': (404, 'Not found', 'This person is not in the project any more.'),
    'unknown_project': (404, 'Not found', 'This project does not exist any more.'),
    'test_is_running': (409, 'Please wait', 'The hub is still testing another model. Try again in a few minutes.'),
    'pi_not_found': (409, 'Pi is missing', 'Summaries need the program Pi, and the hub does not have it yet.'),
    'pi_not_supported': (409, 'Not possible', "Pi has no build for the hub's computer."),
    'pi_not_working': (502, 'Pi did not answer', 'Please try again. The log of the hub can say more.'),
    'unknown_provider': (404, 'Not found', 'Pi does not know this provider.'),
    'invalid_answer': (400, 'This answer does not work', 'It is empty or too long, or it starts with an exclamation mark. Go back and '
                                                         'change it.'),
    'no_project': (400, 'Choose a project', 'Go back and choose at least one project.'),
    'too_many_projects': (400, 'Too many projects', f'Go back and choose at most {people.MAX_PROJECTS} projects at once.'),
    'request_closed': (409, 'Already over', 'This invitation was already answered or cancelled, or its time is over.'),
    'invitation_opened': (409, 'Somebody opened this link', 'Go back to the people. There you can refuse the account.'),
    'sign_in_over': (409, 'This sign-in is over', 'Go back to the settings and start again.'),
    'unknown_agent': (404, 'Not found', 'This agent does not exist any more.'),
}


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8', 'replace')).hexdigest()


# --- Sign-in ------------------------------------------------------------------

def create_link(store: Store, user: str) -> str:
    """A link for one owner. A new one replaces the earlier one."""
    code = secrets.token_urlsafe(24)
    with store.tx() as db:
        # A restore can bring back a removed person, and it ends every sign-in. So nobody reads before the operator has looked.
        if store.in_review(db):
            raise HubError('hub_in_review')
        db.execute('DELETE FROM dashboard_links WHERE user=?', (user,))
        db.execute('INSERT INTO dashboard_links(hash, user, expires) VALUES(?, ?, ?)',
                   (_hash(code), user, store.clock() + LINK_SECONDS))
    return f'{store.url}{ROOT}/sign-in?code={code}'


def linked_name(store: Store, code: str) -> str:
    with store.read() as db:
        found = db.execute('SELECT u.name FROM dashboard_links l JOIN users u ON u.id=l.user WHERE l.hash=? AND l.expires>?',
                           (_hash(code), store.clock())).fetchone()
    if found is None:
        raise HubError('link_not_valid')
    return found['name']


def sign_in(store: Store, code: str) -> str:
    """Use up the link. Returns the secret for the cookie."""
    secret, now = secrets.token_urlsafe(32), store.clock()
    with store.tx() as db:
        found = db.execute('DELETE FROM dashboard_links WHERE hash=? AND expires>? RETURNING user',
                           (_hash(code), now)).fetchone()
        if found is None:
            raise HubError('link_not_valid')
        db.execute('INSERT INTO dashboard_visits(hash, user, expires) VALUES(?, ?, ?)',
                   (_hash(secret), found['user'], now + VISIT_SECONDS))
        store.audit(db, found['user'], 'dashboard_opened')
    return secret


def sign_out(store: Store, secret: str) -> None:
    with store.tx() as db:
        db.execute('DELETE FROM dashboard_visits WHERE hash=?', (_hash(secret),))


def visitor(db, secret: str, now: float) -> dict:
    found = db.execute('SELECT u.id, u.name, u.operator FROM dashboard_visits v JOIN users u ON u.id=v.user '
                       'WHERE v.hash=? AND v.expires>?', (_hash(secret), now)).fetchone()
    if found is None:
        raise HubError('sign_in_needed')
    return dict(found)


def form_token(secret: str) -> str:
    """Belongs to one visit. It does not reveal the cookie."""
    return _hash('form\n' + secret)


# --- What an owner may see ----------------------------------------------------

def projects(db, user: str) -> list[dict]:
    return [dict(found) for found in db.execute(
        'SELECT p.id, p.name, p.rowid AS number, l.name AS lead '
        f'FROM projects p JOIN users l ON l.id=p.lead WHERE {_MINE.format("p.id")} ORDER BY p.name',
        {'user': user})]


def one_project(db, user: str, project: str) -> dict:
    found = db.execute(f'SELECT p.id, p.name, p.rowid AS number FROM projects p WHERE p.id=:id AND {_MINE.format("p.id")}',
                       {'user': user, 'id': project}).fetchone()
    if found is None:
        raise HubError('not_found')
    return dict(found)


def agents(db, user: str, now: float, project: str | None = None) -> dict[str, dict]:
    """Also the removed ones, because old messages name them."""
    return {found['id']: {**dict(found), 'online': found['removed'] is None and (found['seen'] or 0) >= now - ONLINE_SECONDS}
            for found in db.execute(
                'SELECT a.*, u.name AS owner, p.name AS project_name FROM agents a JOIN users u ON u.id=a.user JOIN projects p '
                f'ON p.id=a.project WHERE {_MINE.format("a.project")} AND (:project IS NULL OR a.project=:project) '
                'ORDER BY a.name', {'user': user, 'project': project})}


def _only_mine(user: str, first: dict, second: dict) -> bool:
    """Whether this person may see an exchange. One between two projects is only for the owner of both agents."""
    return first['project'] == second['project'] or first['user'] == second['user'] == user


def exchanges(db, user: str, known: dict, now: float, *, project: str | None = None, only_paused: bool = False) -> list[dict]:
    """Paused exchanges first, then those of the last 24 hours. ``known`` are the agents that the owner may see.

    To count the messages of a day is slow, so a page that needs only the paused exchanges must say so.
    """
    paused = {found['pair']: found for found in db.execute('SELECT * FROM exchanges WHERE paused IS NOT NULL')}
    recent = {} if only_paused else {found['pair']: found['n'] for found in db.execute(
        'SELECT pair, count(*) AS n FROM messages WHERE arrived>? GROUP BY pair ORDER BY n DESC', (now - DAY,))}
    answer = []
    for both in [*paused, *(both for both in recent if both not in paused)]:
        members = both.split('|')
        # Nobody can resume an exchange with a removed agent, so it is not a problem to solve.
        if (all(agent in known for agent in members) and _only_mine(user, *(known[agent] for agent in members))
                and (project is None or project in [known[agent]['project'] for agent in members])) and (both not in paused or not any(known[agent]['removed'] for agent in members)):
            answer.append({'agents': sorted(members, key=lambda agent: known[agent]['name']), 'messages': recent.get(both, 0), 'paused': both in paused,
                           'reason': paused[both]['reason'] if both in paused else None,
                           'since': paused[both]['paused'] if both in paused else None})
    return answer


def sessions(db, user: str, project: str) -> list[tuple[int, dict]]:
    """Running sessions, each one after the session that started it, with its level."""
    found = {row['id']: dict(row) for row in db.execute(
        'SELECT s.*, a.name AS agent_name FROM sessions s JOIN agents a ON a.id=s.agent WHERE a.project=:project AND '
        f'{_MINE.format("a.project")} AND a.removed IS NULL AND s.ended IS NULL ORDER BY s.created, s.rowid',
        {'user': user, 'project': project})}
    children: dict = {}
    for session in found.values():
        children.setdefault(session['parent'] if session['parent'] in found else None, []).append(session)
    answer, waiting = [], [(0, session) for session in reversed(children.get(None, []))]
    while waiting:
        level, session = waiting.pop()
        answer.append((level, session))
        waiting += [(level + 1, child) for child in reversed(children.get(session['id'], []))]
    return answer


def _words(search: str) -> str:
    """Every word must be there, or a word that starts with it. Quoted, so that nothing is an operator."""
    return ' '.join('"' + word.replace('"', '""') + '"*' for word in search.replace('\0', ' ').split() if any(c.isalnum() for c in word))


def messages(db, user: str, project: str, *, search: str = '', agent: str = '', conversation: str = '', both: str = '',
             before: int | None = None, limit: int = PAGE) -> list[dict]:
    """Newest first. ``both`` are the two agents of one exchange, as the store writes them."""
    words = _words(search)
    if search.strip() and not words:
        return []
    source = 'messages_search f JOIN messages m ON m.seq=f.rowid' if words else 'messages m'
    order = 'f.rowid' if words else 'm.seq'
    where = [f"(m.project=:project OR :project IN (a.project, b.project) AND {_BETWEEN})", _MINE.format(':project')]
    if words:
        where.append('messages_search MATCH :words')
    if agent:
        where.append('(m.sender=:agent OR d.receiver=:agent)')
    if conversation:
        where.append('m.conversation=:conversation')
    if both:
        where.append('m.pair=:both')
    if before is not None:
        where.append(f'{order}<:before')
    return [dict(found) for found in db.execute(
        f'{_MESSAGE} FROM {source} {_MESSAGE_JOINS} WHERE {" AND ".join(where)} ORDER BY {order} DESC LIMIT :limit',
        {'project': project, 'user': user, 'words': words, 'agent': agent, 'conversation': conversation,
         'both': both, 'before': before, 'limit': limit})]


# The page of a message between two projects is in the project of its sender, if this person is still there.
_MESSAGE = (f"SELECT m.seq, m.id, m.project='' AS outside, CASE WHEN m.project<>'' THEN m.project WHEN {_MINE.format('a.project')} "
            'THEN a.project ELSE b.project END AS project, '
            'm.sender, m.conversation, m.reply_to, m.role, m.arrived, m.key, m.text, '
            'd.receiver, d.status, d.changed, s.name AS session_name, a.name AS sender_name, b.name AS receiver_name')
_MESSAGE_JOINS = ('JOIN deliveries d ON d.seq=m.seq JOIN agents a ON a.id=m.sender JOIN agents b ON b.id=d.receiver '
                  'LEFT JOIN sessions s ON s.id=m.session')


def one_message(db, user: str, message: str) -> dict:
    found = db.execute(f'{_MESSAGE} FROM messages m {_MESSAGE_JOINS} WHERE m.id=:id AND {_VISIBLE}',
                       {'user': user, 'id': message}).fetchone()
    if found is None:
        raise HubError('not_found')
    return dict(found)


def are_paused(first: dict, second: dict) -> str:
    return f"{first['name']} and {second['name']} are paused" if first['id'] != second['id'] else f"The sessions of {first['name']} are paused"


def row_of(agents) -> str:
    """The id of the row of an exchange, so that a link can go to it."""
    return 'exchange-' + '-'.join(sorted(agents))


def problems(db, user: dict, known: dict, now: float, bot: str = 'the hub bot') -> list[dict]:
    """What is wrong, first what this owner can solve (``mine``). ``target`` is the place in the project that shows more.

    ``past`` is what nobody can solve any more, so it does not count as something that needs a person.
    """
    answer = []

    def add(icon: str, project: str, title: str, text, target: str | None = '', *, mine: bool = True, past: bool = False):
        answer.append({'icon': icon, 'project': project, 'title': title, 'text': text, 'target': target, 'mine': mine, 'past': past})

    for found in db.execute("SELECT name, project, created, expires FROM requests WHERE user=? AND status='waiting' AND expires>? AND id NOT IN "
                            '(SELECT request FROM request_checks WHERE agent_value IS NULL) ORDER BY created',
                            (user['id'], now)):
        add('alert', found['project'], f"{found['name']} waits for your approval", [
            f"It asked {ago(found['created'], now)}, and the request ends in {left(found['expires'], now)}. Write /agents to ", bot, ' in Telegram.'], None)
    for exchange in exchanges(db, user['id'], known, now, only_paused=True):
        first, second = (known[agent] for agent in exchange['agents'])
        mine = user['id'] in (first['user'], second['user'])
        why = 'They reached the daily limit' if exchange['reason'] == 'daily_limit' else 'An owner paused this exchange'
        add('pause', first['project'], are_paused(first, second), [f"{why} {ago(exchange['since'], now)}. ", [
            'To resume it, write /exchanges to ', bot, ' in Telegram.'] if mine else ' or '.join(
                sorted({first['owner'], second['owner']})) + ' can resume it.'], '#' + row_of(exchange['agents']), mine=mine)
    for found in db.execute(f'SELECT r.current, r.user, r.project, p.lead FROM roles r JOIN projects p ON p.id=r.project WHERE '
                            f'{_MINE.format("r.project")} ORDER BY p.name, r.name', {'user': user['id']}):
        current = known.get(found['current'])
        if current and not current['online']:
            starts, chooses = current['user'] == user['id'], (found['user'] or found['lead']) == user['id']
            step = ('Start it on its computer' + (', or choose another one with /coordinators in Telegram.' if chooses else '.')
                    if starts else f"Ask {current['owner']} to start it, or choose another one with /coordinators in Telegram."
                    if chooses else f"{current['owner']} can start it.")
            role = f"the coordinator of {current['owner']}" if found['user'] else 'the project coordinator'
            seen = f"The hub saw it {ago(current['seen'], now)}." if current['seen'] else 'It was never online.'
            add('away', found['project'], f"{current['name']} is offline", f'It is {role}. {seen} {step}', mine=starts or chooses)
    for found in db.execute('SELECT s.project, (SELECT error FROM updates WHERE project=s.project ORDER BY id DESC LIMIT 1) AS error '
                            f'FROM schedule s WHERE s.failing AND {_MINE.format("s.project")}', {'user': user['id']}):
        reason = updates.reason(found['error'])
        add('alert', found['project'], 'The summary does not work', f'{reason[:1].upper()}{reason[1:]}. ' + (
            'You can choose and test a model in the settings.' if user['operator'] else
            'The operator of the hub can repair it.'), '/updates', mine=bool(user['operator']))
    for status, since, one, many, step in (
            ('queued', None, 'It has waited for more than one hour.', 'They have waited for more than one hour.',
             'Check that the agent is running.'),
            ('expired', now - RECENT_DAYS * DAY, f'It expired in the last {RECENT_DAYS} days.',
             f'They expired in the last {RECENT_DAYS} days.', 'If this is still important, ask the sender to send it again.')):
        for found in db.execute(
                'SELECT d.receiver, count(*) AS n FROM deliveries d JOIN messages m ON m.seq=d.seq JOIN agents a ON a.id=m.sender '
                'JOIN agents b ON b.id=d.receiver WHERE d.status=:status '
                f'AND {_VISIBLE} AND (:since IS NULL OR d.changed>:since) AND (:since IS NOT NULL OR '
                f'm.arrived<:late AND {NOT_PAUSED}) GROUP BY d.receiver ORDER BY n DESC',
                {'user': user['id'], 'status': status, 'since': since, 'late': now - LATE_SECONDS}):
            receiver = known.get(found['receiver'])
            if receiver:
                mine, past = receiver['user'] == user['id'], status == 'expired'
                add('clock', receiver['project'], f"{receiver['name']} did not get {count(found['n'], 'message')}",
                    f"{one if found['n'] == 1 else many} {step if mine or past else receiver['owner'] + ' can check the agent.'}",
                    '/messages?' + urlencode({'agent': receiver['id']}), mine=mine and not past, past=past)
    return sorted(answer, key=lambda problem: not problem['mine'])


def stations(members: list[dict], first: set, paused: set) -> tuple[list[tuple[dict, bool]], int, int]:
    """The agents of a project in the order of its line, how many there is no room for, and how many pauses the line cannot show.

    Agents with a paused exchange are neighbours when that is possible, and ``True`` means a gap after the agent.
    """
    line: list[dict] = []
    waiting = sorted(members, key=lambda agent: (agent['id'] not in first, agent['name']))
    while waiting:
        after = next((agent for agent in waiting if line and frozenset((line[-1]['id'], agent['id'])) in paused), waiting[0])
        waiting.remove(after)
        line.append(after)
    if len(line) > STATIONS:
        stopped = set().union(*paused)
        kept = {agent['id'] for agent in sorted(line, key=lambda agent: (agent['id'] not in stopped, agent['id'] not in first))[:STATIONS - 1]}
        line = [agent for agent in line if agent['id'] in kept]
    shown = [(agent, bool(after) and frozenset((agent['id'], after['id'])) in paused) for agent, after in zip(line, [*line[1:], None])]
    return shown, len(members) - len(line), len(paused) - sum(gap for _, gap in shown)


# --- Pages --------------------------------------------------------------------

def every(hours: int) -> str:
    return {0: 'Never', 1: 'Every hour', 24: 'Once a day'}.get(hours, f'Every {hours} hours')


def _formatted(text: str) -> list:
    """A text from the model of the summaries."""
    return [tag('code', part) if code else part for code, part in updates.spans(text)]


def _who(person: dict) -> str:
    """What tells two people with the same name apart."""
    account = f"@{person['username']}" if person['username'] else f"Telegram ID {person['telegram_id']}"
    return f"{account}, in {', '.join(project['name'] for project in person['projects'])}"


class _Visit:
    """One request of an owner who is signed in."""

    def __init__(self, store: Store, db, user: dict, secret: str, query: dict, bot: str | None = None, chooser=None,
                 models=None):
        self.chooser, self.models, self.bot_name = chooser, models, bot
        self.runs_hub = store.runs_hub(db, user['id'])
        self.store, self.db, self.user, self.query = store, db, user, query
        self.token, self.now = form_token(secret), store.clock()
        self.known = agents(db, user['id'], self.now)
        self.projects = {project['id']: project for project in projects(db, user['id'])}
        self.bot = link(f'https://t.me/{bot}', 'the hub bot', rel='noreferrer') if bot else 'the hub bot'
        self.problems = problems(db, user, self.known, self.now, self.bot)
        if user['operator'] and shutil.disk_usage(store.path.parent).free < LOW_SPACE:
            self.problems.insert(0, {'icon': 'alert', 'project': None, 'title': 'The disk of the hub is almost full', 'target': None,
                                     'text': f'Less than {size(LOW_SPACE)} is left. Make some space on its computer.', 'mine': True, 'past': False})
        self.mine = [problem for problem in self.problems if problem['mine']]

    def page(self, title: str, *content, here: str = '', project: dict | None = None, tab: str = '',
             live: bool = True, script: str | None = None) -> bytes:
        """``title`` is also the heading, except on a page of a project, which has its name and its tabs on top."""
        number = len(self.mine)
        places = [link(ROOT + path, name, tag('span', number, class_='badge number') if name == 'Problems' and number else None,
                       aria_current='page' if here == name else None)
                  for path, name in (('', 'Projects'), ('/problems', 'Problems'), ('/storage', 'Storage and limits'),
                                     *([('/people', 'People'), ('/settings', 'Settings')] if self.runs_hub else []))]
        top = [tag('header', tag('b', 'AOT hub'), tag('nav', places, aria_label='Hub'),
                   self.form('/sign-out', f"Sign out {self.user['name']}", {}), class_='bar')]
        if project:
            base = f"{ROOT}/project/{project['id']}"
            tabs = [link(base + path, name, aria_current='page' if tab == name else None)
                    for path, name in (('', 'Agents'), ('/sessions', 'Sessions'), ('/messages', 'Messages'), ('/updates', 'Summaries'),
                                       *([('/manage', 'Manage')] if self.store.may_manage(self.db, self.user['id'], project['name'])
                                         else []))]
            top.append(tag('div', tag('div', bullet(project['name']), tag('h1', project['name'])),
                           tag('nav', tabs, class_='tabs', aria_label='Project'), class_=f"band {line(project['number'])}"))
            content = [tag('div', *content, class_=line(project['number']))]
        done = {'removed': 'The agent was removed.', 'renamed': 'The agent has its new name.', 'saved': 'Saved.', 'added': 'The project is ready, and you lead it.',
                'person': 'The person was removed from the project.', 'project': 'The project was removed.',
                'cancelled': 'The invitation was cancelled. Its link does not work any more.', 'refused': 'The account was refused.',
                'access': 'The person was removed from these projects.', 'same': 'Nothing was changed.',
                'asked': 'The hub bot asks you in Telegram now. The person is added when you press the button there.',
                'out': 'The hub is signed out of this provider.',
                'in': 'The hub is signed in. Next, choose a model under Summaries.',
                'testing': 'The hub tests the model now, and saves it if it works.'}.get(self.query.get('done'))
        return page(title, self._notice(done) if done else None,
                    None if project else tag('h1', title), *content, top=join(*top), live=live, script=script)

    @staticmethod
    def _notice(*text) -> Markup:
        return tag('p', icon('check', 20), tag('span', *text), class_='notice', role='status')

    def _both(self, project: str) -> str:
        """The exchange that the address names. This person must be able to see it in this project."""
        members = self.query.get('pair', '').split('|')
        if members == ['']:
            return ''
        found = [self.known[agent] for agent in members if agent in self.known]
        if len(members) != 2 or len(found) != 2 or project not in [agent['project'] for agent in found] or not _only_mine(
                self.user['id'], *found):
            raise HubError('not_found')
        return pair(*members)

    def form(self, target: str, label: str, fields: dict, **kwargs):
        return form(ROOT + target, label, {'token': self.token, **fields}, **kwargs)

    def _signs(self, shown: list[dict], *, class_: str = 'signs') -> Markup:
        parts, keys = [], Counter()
        for problem in shown:
            key = f"{problem['icon']} {problem['project']} {problem['title']}"
            keys[key] += 1  # One agent can have the same problem twice, for example as two kinds of coordinator.
            project = self.projects.get(problem['project'])
            title = tag('b', problem['title'])
            if project and problem['target'] is not None:
                title = link(f"{ROOT}/project/{project['id']}{problem['target']}", title)
            parts.append(tag('li', mark(problem['icon']), tag('div', title, tag('p', problem['text']),
                                                              tag('p', 'Project: ', project['name'], class_='where') if project else None),
                             data_key=f'{key} {keys[key]}'))
        return tag('ul', parts, class_=class_)

    def _line(self, project: dict, paused: set, first: dict) -> Markup:
        members = [agent for agent in self.known.values() if agent['project'] == project['id'] and agent['removed'] is None]
        if not members:
            return tag('p', 'No agents yet.', class_='soft nobody')
        shown, more, unseen = stations(members, set(first), {pair for pair in paused if pair <= {agent['id'] for agent in members}})
        parts = []
        for agent, gap in shown:
            words = [first.get(agent['id']), None if agent['online'] else 'offline']
            parts.append(tag('li', tag('span', agent['name']), ' ', tag('small', ', '.join(word for word in words if word)),
                             [mark('pause'), tag('span', 'paused', class_='cause', aria_hidden='true'),
                              hidden(' The exchange with the next agent is paused.')] if gap else None,
                             class_=' '.join(name for name, on in (('off', not agent['online']), ('cut', gap)) if on) or None))
        if more:
            parts.append(tag('li', f'{more} more', class_='more'))
        cuts = sum(gap for _, gap in shown)
        return tag('div', tag('ol', parts, class_='stations'), tag(
            'p', mark('pause'), f"{unseen} {'more ' if cuts else ''}paused exchange{'' if unseen == 1 else 's'}", class_='unseen')
            if unseen else None, class_='track')

    def home(self) -> bytes:
        number, most = len(self.mine), 4
        others = sum(not problem['mine'] and not problem['past'] for problem in self.problems)
        paused = {frozenset(exchange['agents']) for exchange in exchanges(self.db, self.user['id'], self.known, self.now, only_paused=True)}
        first = {role['current']: 'coordinator' if role['user'] else 'project coordinator'
                 for role in self.db.execute('SELECT current, user FROM roles ORDER BY user DESC')}
        # Only here, because it is slow.
        written = {found['project']: found['n'] for found in self.db.execute(
            'SELECT project, count(*) AS n FROM messages WHERE arrived>? GROUP BY project', (self.now - DAY,))}
        rows = [tag('li', tag('div', bullet(project['name']), tag(
            'div', link(f"{ROOT}/project/{project['id']}", project['name']), tag('span', 'Lead: ', project['lead'], class_='soft small')),
            class_='name'), self._line(project, paused, first),
            tag('div', tag('b', f"{written.get(project['id'], 0):,}"), tag(
                'span', 'message' if written.get(project['id']) == 1 else 'messages', ' in 24 hours', class_='soft small'), class_='total number'),
            class_=line(project['number']), data_key=project['id']) for project in self.projects.values()]
        return self.page(
            f"{count(number, 'thing needs', 'things need')} you" if number else 'Nothing needs you',
            self._signs(self.mine[:most]) if number else
            None,
            tag('p', link(ROOT + '/problems', ' and '.join(words for words in (
                f'Show all {number} things that need you' if number > most else None,
                f"{count(others, 'problem')} that other people can solve" if others else None) if words)), class_='note')
            if number > most or others else None,
            tag('h2', 'Projects'), tag('ul', rows, class_='projects') if rows else
            tag('div', tag('p', tag('b', 'You are not in a project yet.')), tag('p', [
                'You can make one in the ', link(ROOT + '/settings', 'settings'), '.'] if self.runs_hub else ['Ask the operator of the hub to invite you. The operator writes /invite to ', self.bot,
                                               ' in Telegram, and sends you the link.']), class_='panel empty'),
            here='Projects')

    def all_problems(self) -> bytes:
        others = [problem for problem in self.problems if not problem['mine'] and not problem['past']]
        past = [problem for problem in self.problems if problem['past']]
        return self.page('Problems', self._signs(self.mine) if self.mine else
                         tag('p', 'Nothing needs you.' if self.problems else 'There are no problems.', class_='lead'),
                         [tag('h2', 'Other people can solve these'), self._signs(others, class_='signs others')] if others else None,
                         [tag('h2', 'Messages that expired'), self._signs(past, class_='signs others')] if past else None,
                         here='Problems')

    def project(self, project: str) -> bytes:
        found = one_project(self.db, self.user['id'], project)
        roles: dict = {}
        for role in self.db.execute('SELECT * FROM roles WHERE project=?', (project,)):
            title = 'coordinator' if role['user'] else 'project coordinator'  # A coordinator belongs to the agent's owner.
            roles.setdefault(role['holder'], []).append(title + ('' if role['current'] == role['holder'] else ' (away)'))
            if role['backup']:
                roles.setdefault(role['backup'], []).append(
                    f"backup {title}" + (' (in charge now)' if role['current'] == role['backup'] else ''))
        running = {row['agent']: row['n'] for row in self.db.execute(
            'SELECT agent, count(*) AS n FROM sessions WHERE ended IS NULL GROUP BY agent')}
        waiting = {row['receiver']: row['oldest'] for row in self.db.execute(
            'SELECT d.receiver, min(m.arrived) AS oldest FROM deliveries d JOIN messages m ON m.seq=d.seq JOIN agents a ON a.id=m.sender '
            f"JOIN agents b ON b.id=d.receiver WHERE d.status IN ('queued', 'received') AND {_VISIBLE} GROUP BY d.receiver",
            {'user': self.user['id']})}
        limit = self.store.setting(self.db, 'pair_day')
        stops = [tag(
            'li', tag('div', tag('b', agent['name']), tag('span', ', '.join(roles.get(agent['id'], [f"agent of {agent['owner']}"])
                                                                          + ([f"agent of {agent['owner']}"] if agent['id'] in roles else [])),
                                                          class_='soft small')),
            tag('span', 'online', class_='good') if agent['online'] else tag(
                'span', 'offline, ' + (f"seen {ago(agent['seen'], self.now)}" if agent['seen'] else 'never seen'), class_='soft'),
            tag('span', count(running.get(agent['id'], 0), 'session'),
                f", oldest open message {ago(waiting[agent['id']], self.now)}" if agent['id'] in waiting else None, class_='soft open'),
            tag('div', [link(f"{ROOT}/{path}/{agent['id']}", label, aria_label=f"{label} {agent['name']}", class_='button')
                        for path, label in (('rename', 'Rename'), ('remove', 'Remove'))]
                if self.store.may_change(self.db, self.user['id'], agent) else None, class_='end'),
            class_='stop' + ('' if agent['online'] else ' off'), data_key=agent['id'])
            for agent in sorted(self.known.values(), key=lambda agent: agent['id'] not in roles)
            if agent['project'] == project and agent['removed'] is None]
        pairs, paused, can_pause = [], set(), False
        both = self._both(project)
        for exchange in exchanges(self.db, self.user['id'], self.known, self.now, project=project):
            first, second = (self.known[agent] for agent in exchange['agents'])
            # No message can go to a removed agent, so there is nothing to pause.
            mine = self.user['id'] in (first['user'], second['user']) and not (first['removed'] or second['removed'])
            can_pause = can_pause or mine
            if exchange['paused']:
                paused.add(pair(*exchange['agents']))
            names = f"{first['name']} and {second['name']}"
            other = next((agent['project_name'] for agent in (first, second) if agent['project'] != project), None)
            pairs.append(tag(
                'li', tag('div', tag('b', first['name']), hidden(' and '), tag(
                    'span', mark('pause') if exchange['paused'] else None, class_='link cut' if exchange['paused'] else 'link'),
                    tag('b', second['name']), tag('span', f'with {other}, only for you', class_='soft small') if other else None),
                tag('span', link(f"{ROOT}/project/{project}/messages?{urlencode({'pair': pair(first['id'], second['id'])})}",
                                 count(exchange['messages'], 'message') if exchange['messages'] else 'Older messages',
                                 hidden(f' between {names}')), ', ',
                    tag('span', f"paused {ago(exchange['since'], self.now)}", class_='warn') if exchange['paused'] else 'open',
                    class_='soft number'),
                tag('div', self.form('/pause', 'Pause', {'first': first['id'], 'second': second['id']}, name=f'Pause {names}')
                    if mine and not exchange['paused'] else None, class_='end'), class_='pair', id=row_of(exchange['agents']),
                data_key='|'.join(sorted(exchange['agents']))))
        return self.page(
            found['name'], tag('h2', 'Agents'),
            tag('ul', stops, class_='panel') if stops else tag('p', 'No agents yet.', class_='panel empty'),
            tag('h2', 'Exchanges in the last 24 hours'),
            tag('p', 'When you pause an exchange, the hub refuses new messages between the two agents. To resume it, write /exchanges to ', self.bot, ' in Telegram.',
                class_='soft before') if can_pause else None,
            self._notice(are_paused(*sorted((self.known[agent] for agent in both.split('|')), key=lambda agent: agent['name'])), '.')
            if both in paused and self.query.get('done') == 'paused' else None,
            tag('ul', pairs, class_='panel') if pairs else tag('p', 'None.', class_='panel empty soft'),
            tag('p', f'The hub pauses an exchange after {count(limit, "message")} in 24 hours.', class_='note'), project=found, tab='Agents')

    def _tree(self, found: list[tuple[int, dict]]) -> Markup:
        """Lists inside lists. Not more than four levels, because a phone has no room for more."""
        parts, depth = [], -1
        for level, session in found:
            level = min(level, 4, depth + 1)
            parts.append('<ul>' if level > depth and depth >= 0 else '</li>' + '</ul></li>' * (depth - level) if depth >= 0 else '')
            depth = level
            online = self.known[session['agent']]['online']
            parts.append(f'<li data-key="{session["id"]}">' + tag(
                'div', tag('div', tag('b', session['name']), ' ', tag('span', session['agent_name'], None if online else ', offline', class_='soft')),
                tag('span', 'active ', ago(session['seen'], self.now)),
                tag('span', 'since ', moment(session['created']), class_='soft small'), class_='row' if online else 'row off'))
        return tag('ul', Markup(''.join(parts) + '</li>' + '</ul></li>' * depth), class_='panel tree')

    def sessions(self, project: str) -> bytes:
        found = one_project(self.db, self.user['id'], project)
        running = sessions(self.db, self.user['id'], project)
        return self.page(f"{found['name']}: sessions", tag('h2', 'Running sessions'), self._tree(running) if running else
                         tag('p', 'No sessions are running.', class_='panel empty'),
                         tag('p', 'A branch shows a session that another one started.', class_='note') if running else None,
                         project=found, tab='Sessions')

    def _message(self, message: dict, *, whole: bool = False):
        name, style = _STATUS[message['status']]
        if message['status'] == 'queued' and message['arrived'] < self.now - LATE_SECONDS:
            style = 'warn'
        text = message['text'] if whole else message['text'][:PREVIEW]
        target = f"{ROOT}/message/{message['id']}"
        return tag('article', tag('div', moment(message['arrived']) if whole else link(
            target, moment(message['arrived']), aria_label=f"{moment(message['arrived'])}, from {message['sender_name']} to {message['receiver_name']}"),
                                  class_='time number'),
                   tag('div', tag('header', tag('b', message['sender_name'], icon('to'), hidden(' to '), message['receiver_name']),
                                  tag('span', message['session_name'], class_='soft') if message['session_name'] else None,
                                  tag('span', name, class_=style or None),
                                  tag('span', 'between two projects, only for you', class_='soft') if message['outside'] else None),
                       tag('p', text, class_='text', dir='auto'),
                       tag('p', link(target, f"Show all {len(message['text']):,} characters"), class_='more-text')
                       if len(text) < len(message['text']) else None), data_key=message['id'])

    def messages(self, project: str) -> bytes:
        found = one_project(self.db, self.user['id'], project)
        known = {name: agent for name, agent in self.known.items() if agent['project'] == project}
        search = self.query.get('search', '')[:200]
        agent = self.query.get('agent', '') if self.query.get('agent', '') in known else ''
        conversation = self.query.get('conversation', '')
        conversation = conversation if is_id(conversation, 'conversation') else ''
        both = self._both(project)
        before = self.query.get('before', '')
        before = int(before) if before.isascii() and before.isdigit() and len(before) < 16 else None
        shown = messages(self.db, self.user['id'], project, search=search, agent=agent, conversation=conversation,
                         both=both, before=before, limit=PAGE + 1)
        base = f'{ROOT}/project/{project}/messages'
        older = None
        if len(shown) > PAGE:
            kept = {'search': search, 'agent': agent, 'conversation': conversation, 'pair': both, 'before': shown[PAGE - 1]['seq']}
            older = tag('p', link(f'{base}?{urlencode({name: value for name, value in kept.items() if value})}', 'Older messages',
                                  class_='button'), class_='actions')
        days = self.store.setting(self.db, 'log_days')
        return self.page(
            f"{found['name']}: messages",
            tag('form', tag('label', 'Words in the message', tag('input', type='search', name='search', value=search, maxlength='200')),
                tag('label', 'Agent', tag('select', tag('option', 'All agents', value=''), [
                    tag('option', one['name'] + (' (removed)' if one['removed'] else ''), value=one['id'],
                        selected=one['id'] == agent) for one in known.values()], name='agent')),
                tag('input', type='hidden', name='conversation', value=conversation) if conversation else None,
                tag('input', type='hidden', name='pair', value=both) if both else None,
                tag('button', 'Search', class_='main'), action=base, class_='search', role='search'),
            tag('p', 'Only one conversation. ', link(base, 'Show all messages'), class_='notice') if conversation else None,
            tag('p', 'Only between ', ' and '.join(sorted(self.known[one]['name'] for one in both.split('|'))), '. ',
                link(base, 'Show all messages'), class_='notice') if both else None,
            tag('div', [self._message(message) for message in shown[:PAGE]], class_='panel log') if shown else
            tag('p', 'No messages found.' if search or agent or before else 'No messages yet.', class_='panel empty'), older,
            tag('p', f'The hub keeps messages for {count(days, "day")}.', class_='note'), project=found, tab='Messages')

    def updates(self, project: str) -> bytes:
        found = one_project(self.db, self.user['id'], project)
        plan, parts = updates.plan(self.db, project), []
        for one in self.db.execute('SELECT * FROM updates WHERE project=? ORDER BY id DESC LIMIT ?', (project, PAGE)):
            content = json.loads(one['content']) if one['content'] else {}
            lines = [[tag('h3', title), tag('ul', [tag('li', _formatted(text)) for text in content[name]])] for name, title in (
                ('done', 'Done'), ('decided', 'Decided'), ('for_owner', 'For the owners')) if content.get(name)]
            if content.get('stuck'):
                known = self.known
                lines.append([tag('h3', 'Maybe stuck'), tag('ul', [tag('li', ' and '.join(
                    known[agent]['name'] for agent in stuck['pair'].split('|') if agent in known), ': ', _formatted(stuck['why']))
                    for stuck in content['stuck']])])
            parts.append(tag('article', tag('div', tag('div', moment(one['at'])), count(one['messages'], 'message'), class_='time number soft'), tag(
                'div', tag('p', f"No summary, because {updates.reason(one['error'])}.", class_='bad') if one['error'] else
                lines or tag('p', 'Nothing important.', class_='soft')), data_key=one['id']))
        return self.page(f"{found['name']}: summaries", tag('h2', 'Summaries'), tag('div', parts, class_='panel log') if parts else
                         tag('p', 'No summaries yet.', class_='panel empty'),
                         tag('p', 'An AI model writes the summaries, and they can be wrong. ', {0: 'They are turned off.'}.get(
                             plan.hours, f"They come every {count(plan.hours, 'hour')}, when there are new messages.")
                             if plan.model else 'There is no AI model yet. The operator of the hub chooses one in the settings.', class_='note'),
                         project=found, tab='Summaries')

    def message(self, name: str) -> bytes:
        found = one_message(self.db, self.user['id'], name)
        details = [('Conversation', link(f"{ROOT}/project/{found['project']}/messages?"
                                         + urlencode({'conversation': found['conversation']}), 'Show all of its messages')),
                   ('State changed', moment(found['changed'])), ('Message ID', found['id']), ('Signed with', found['key'])]
        if found['role']:
            details.insert(0, ('Sent to', 'the coordinator' if found['role'].startswith('user') else 'the project coordinator'))
        if found['reply_to']:
            details.insert(0, ('Answer to', link(f"{ROOT}/message/{found['reply_to']}", 'an earlier message')))
        return self.page('Message', tag('h2', 'Message'), tag('div', self._message(found, whole=True), class_='panel log'),
                         tag('dl', [[tag('dt', title), tag('dd', value)] for title, value in details]),
                         project=one_project(self.db, self.user['id'], found['project']), tab='Messages')

    def storage(self) -> bytes:
        used = self.db.execute(
            'SELECT p.name, count(m.seq) AS n, coalesce(sum(length(m.envelope)), 0) AS size, min(m.arrived) AS oldest FROM '
            f'projects p LEFT JOIN messages m ON m.project=p.id WHERE {_MINE.format("p.id")} GROUP BY p.id ORDER BY size DESC',
            {'user': self.user['id']}).fetchall()
        disk = None
        if self.user['operator']:
            total = 0
            for suffix in ('', '-wal', '-shm'):
                file = self.store.path.with_name(self.store.path.name + suffix)
                total += file.stat().st_size if file.exists() else 0
            free = shutil.disk_usage(self.store.path.parent).free
            disk = tag('p', f'The database of the hub uses {size(total)}. The disk has {size(free)} left.', class_='lead')
        names = {'max_text': 'Longest message, in characters', 'conversation_hour': 'Messages per hour from one agent in one '
                 'conversation', 'pair_hour': 'Messages per hour from one agent to one other agent',
                 'agent_hour': 'Messages per hour from one agent', 'pair_day': 'Messages in 24 hours between two agents, both '
                 'directions', 'log_days': 'Days that the hub keeps a message'}
        return self.page(
            'Storage and limits', disk, tag('h2', 'Messages of each project'),
            table('Storage', ('Project', 'Messages', 'Size', 'Oldest'), [
                (one['name'], f"{one['n']:,}", 'about ' + size(one['size']) if one['size'] else '–',
                 moment(one['oldest']) if one['oldest'] else '–') for one in used], right=(1, 2), class_='stack') if used else
            tag('p', 'You are not in a project yet.', class_='panel empty'),
            tag('h2', 'Limits'), table('Limits', ('Limit', 'Value'), [
                (names[name], f'{self.store.setting(self.db, name):,}') for name in SETTINGS], right=(1,)), here='Storage and limits')

    # Only for operators. Each page checks it again, and so does each change.

    def _managed(self, project: str) -> dict:
        found = one_project(self.db, self.user['id'], project)
        if not self.store.may_manage(self.db, self.user['id'], found['name']):
            raise HubError('not_found')
        return found

    def _fields(self, target: str, label: str, fields: dict, *inputs, class_: str | None = 'main') -> Markup:
        """A form with fields to fill in."""
        return tag('form', [tag('input', type='hidden', name=key, value=value) for key, value in {'token': self.token, **fields}.items()],
                   *inputs, tag('button', label, class_=class_), method='post', action=ROOT + target, class_='settings panel empty')

    def _where(self, project: str):
        group = people.group_of(self.db, project)
        return tag('p', f"They go to the Telegram group “{group['title']}”. The lead can change that with /updates in the hub's bot." if group else
                   "They go to each person's private chat with the hub's bot. To send them to a Telegram group, the lead adds the bot to that "
                   'group.', class_='note')

    def _plan(self, project: str = '') -> list:
        """The form for the model and the time. An empty field of a project follows the hub."""
        own = self.db.execute('SELECT * FROM watcher WHERE project=?', (project,)).fetchone()
        hub, model, hours = updates.plan(self.db, ''), own and own['model'], own and own['hours']
        testing, failed = self.chooser.testing, self.chooser.failed.get(project)
        problem = updates.stopped(self.db, model)
        choices = [(str(value), every(value)) for value in sorted({*updates.EVERY, *([hours] if hours else [])} - {0})] + [('0', 'Never')]
        if project:
            choices.insert(0, ('', f'The same as the hub ({every(hub.hours).lower()})'))
        chosen = str(hours) if hours is not None else '' if project else str(hub.hours)
        state = None
        if testing and testing['project'] == project:
            state = tag('p', f"The hub is testing {testing['model']}. This page shows the result.", class_='before warn', role='status',
                        data_soon=True)
        elif failed and failed['model'] != model:
            state = tag('p', f"{failed['model']} was not saved, because {updates.reason(failed['error'])}.", class_='before bad', role='status')
        elif problem:
            state = tag('p', f"{model} {'still does not work' if failed else 'stopped working'}, because "
                             f"{updates.reason(failed['error'] if failed else problem)}. To test it now, press Save.",
                        class_='before bad', role='status')
        help_ = self.models if isinstance(self.models, str) else None
        names, groups = [] if help_ else self.models or [], {}
        for name in names:
            groups.setdefault(name.partition('/')[0], []).append(name)
        first = f"The same as the hub ({hub.model or 'none'})" if project else None if model else 'Choose a model'
        options = [tag('option', first, value='', selected=not model) if first else None,
                   tag('option', f'{model} (not in the list now)', value=model, selected=True) if model and model not in names else None,
                   [tag('optgroup', [tag('option', name.partition('/')[2], value=name, selected=name == model) for name in found],
                        label=provider) for provider, found in groups.items()]]
        return [state, tag('p', help_, class_='before') if help_ else None, self._fields(
            '/settings', 'Save', {'project': project},
            tag('label', 'AI model for summaries', tag('select', options, name='model')) if names or model else None,
            tag('label', 'How often summaries come', tag('select', [
                tag('option', text, value=value, selected=value == chosen) for value, text in choices], name='hours'))),
            tag('p', "The provider of the model gets the text of the agents' messages. The hub tests a new model with two example "
                'messages before it saves it.', class_='note')]

    def _pi(self) -> list:
        pi = self.chooser.pi
        failed = tag('p', f"Pi was not installed or updated, because {REASONS.get(pi.error, 'of an unexpected error')}.",
                     class_='bad') if pi.error else None
        if pi.working:
            return [tag('p', 'The hub is installing Pi now. This page shows when it is ready.', class_='panel empty', role='status',
                        data_soon=True)]
        if not pi.program:
            return [failed, tag('div', tag('p', tag('b', 'The hub needs the program Pi to ask an AI model.')), tag(
                'p', 'It downloads Pi from the releases of Pi on GitHub, about 60 MB, into its own folder. After that it looks for a new '
                'version every day.'), tag('div', self.form('/pi-install', 'Install Pi', {}, class_='main'), class_='actions'),
                class_='panel empty')]
        rows = [tag('li', tag('div', tag('b', name), tag('div', 'Signed in with ', 'a key' if how == 'key' else 'an account',
                                                         class_='soft small')),
                    self.form('/pi-sign-out', 'Sign out', {'provider': name}, name=f'Sign out of {name}'), class_='person', data_key=name)
                for name, how in pi.signed_in().items()]
        try:
            providers = pi.providers()
        except HubError:
            providers = []
        return [failed, tag('ul', rows, class_='panel') if rows else tag('p', 'The hub is not signed in to a provider yet.',
                                                                         class_='panel empty'),
                [tag('h3', 'Add a provider'), self._fields(
                    '/pi-sign-in', 'Continue', {}, tag('label', 'Provider', tag('select', [
                        tag('option', 'Choose a provider', value='', selected=True),
                        tag('optgroup', [tag('option', f'{name} ({ACCOUNTS[name]})', value=f'account:{name}')
                                         for name in providers if name in ACCOUNTS], label='With an account'),
                        tag('optgroup', [tag('option', name, value=f'key:{name}')
                                         for name in providers if name not in NO_KEYS], label='With a key')], name='how', required=True)))]
                if providers else tag('p', 'Pi did not list its providers.', class_='bad'),
                tag('p', f"Pi {pi.state().get('version', '')}. The hub updates it by itself. The keys stay in the hub's folder on its "
                    'computer, and are not in its backups.', class_='note')]

    def sign_in(self) -> bytes:
        one = self.chooser.pi.sign_in
        if one is None:
            raise HubError('not_found')
        settings = link(ROOT + '/settings', 'Back to the settings', class_='button')
        if one.ended == 0:
            return self.page(f'Signed in to {one.provider}', tag('p', 'Next, choose the model that writes the summaries.', class_='lead'), tag(
                'div', link(ROOT + '/settings#summaries', 'Choose a model', class_='button main'), class_='actions'), here='Settings')
        text, question = one.shown, None
        if one.answered and one.ended is None:
            text = 'One moment, please.'
        elif text.endswith((':', '?')) and one.ended is None:  # Then the last line is a question, and it becomes the name of the field.
            text, _, question = text.rpartition('\n')
            question = question.rstrip(':')
        lines = []
        for part in re.split(r'(https://[^\s<>"]+)', text.strip()):
            lines.append(link(part, part, rel='noreferrer', target='_blank') if part.startswith('https://') else part)
        if one.ended is not None:
            return self.page(f'The sign-in to {one.provider} did not work', tag('p', 'Pi, the program that signs in, wrote this:',
                                                                              class_='lead'),
                             tag('div', lines, class_='panel empty text'),
                             tag('div', self.form('/pi-sign-in', 'Try again', {
                                 'how': f"{'key' if one.key else 'account'}:{one.provider}"}, class_='main'), settings,
                                 class_='actions'), here='Settings')
        secret = one.key or bool(re.search('key|token|secret|password', question or '', re.IGNORECASE))
        field = self._fields('/pi-answer', 'Continue', {}, tag(
            'label', question or ('Your answer' if one.key else 'Code or address from the other page, only if you are asked for it'), tag(
                'input', name='answer', type='password' if secret else 'text', required=True, maxlength='4000', autocomplete='off',
                spellcheck='false')))
        end = [field if question or not one.key or (text and not one.answered) else None,
               tag('p', "The hub keeps this only in Pi's folder on its computer, and never shows a key again." if secret else
                   'Sign in on the other page. This page then goes on by itself.', class_='note'),
               tag('div', self.form('/pi-cancel', 'Cancel', {}), class_='actions')]
        return self.page(f'Sign in to {one.provider}', tag('div', lines if text.strip() else 'One moment, please.', class_='panel empty text')
                         if text.strip() or one.key and not question else None,
                         tag('div', end, class_='steps', data_soon=True), here='Settings')

    def settings(self) -> bytes:
        rows = [tag('li', tag('div', link(f"{ROOT}/project/{project['id']}/manage", tag('b', project['name'])),
                              tag('div', 'Lead: ', project['lead'], class_='soft small')), data_key=project['id'])
                for project in self.projects.values() if self.store.may_manage(self.db, self.user['id'], project['name'])]
        return self.page('Settings', tag('h2', 'AI providers'), self._pi(), tag('h2', 'Summaries', id='summaries'), self._plan(), tag('h2', 'Projects'),
                         tag('ul', rows, class_='panel') if rows else tag('p', 'You are not in a project yet.', class_='panel empty'),
                         tag('h2', 'New project'), self._fields('/project-new', 'Create project', {}, tag(
                             'label', 'Name, with lowercase letters, digits and hyphens', tag(
                                 'input', name='name', required=True, maxlength='63', pattern='[a-z0-9][a-z0-9\\-]*',
                                 autocomplete='off', spellcheck='false'))), here='Settings')

    @staticmethod
    def _boxes(projects: list[dict], chosen=()) -> Markup:
        """One box for each project. The lead of a project cannot leave it."""
        return tag('fieldset', tag('legend', 'Projects'), [tag('label', tag(
            'input', type='checkbox', name=f"in:{project['id']}", value='1', checked=project['id'] in chosen or project.get('fixed'),
            disabled=project.get('fixed')), tag('span', project['name'], ' (lead)' if project.get('fixed') else None))
            for project in projects], class_='boxes')

    def people(self) -> bytes:
        rows, waiting, sent = [], [], []
        for person in people.known_to(self.store, self.user['id']):
            me = person['id'] == self.user['id']
            rows.append(tag('li', tag('div', tag('b', person['name'], ' (you)' if me else None), tag('div', ', '.join(
                project['name'] + (' (lead)' if project['lead'] else '') for project in person['projects']), class_='soft small')),
                None if me else link(f"{ROOT}/people/{person['id']}", 'Change access', class_='button', aria_label=f"Change access of {person['name']}"),
                class_='person', data_key=person['id']))
        for one in people.opened_invitations(self.store, by=self.user['id']):
            waiting.append(tag('li', tag('div', tag('b', one['name']), tag('div', one['project'], class_='soft small'),
                                         tag('p', one['account'], class_='text small'),
                                         tag('p', 'To confirm this account, write /invite to ', self.bot, ' in Telegram. ',
                                             left(one['expires'], self.now), ' left. If you refuse it, the invitation ends.', class_='small')),
                               self.form('/invitation-refuse', 'Refuse', {'invitation': one['hash']}, name=f"Refuse {one['name']}"),
                               class_='person', data_key=one['hash']))
        for one in people.open_invitations(self.store, self.user['id']):
            sent.append(tag('li', tag('div', tag('b', one['name']), tag(
                'div', one['project'], ', as an operator' if one['operator'] else None, '. The link ends in ', left(one['expires'], self.now), '.',
                class_='soft small')), self.form('/invitation-cancel', 'Cancel', {'invitation': one['hash']},
                                                 name=f"Cancel the invitation of {one['name']}"), class_='person', data_key=one['hash']))
        mine = people.managed(self.store, self.user['id'])
        return self.page(
            'People', [tag('h2', 'Waiting for you'), tag('ul', waiting, class_='panel')] if waiting else None,
            tag('h2', 'In your projects'), tag('ul', rows, class_='panel') if rows else
            tag('p', 'You are not in a project yet.', class_='panel empty'),
            tag('h2', 'Open invitations'), tag('ul', sent, class_='panel') if sent else
            tag('p', 'None. An invitation is here until somebody opens its link.', class_='panel empty soft'),
            [tag('h2', 'Add a person'), self._fields('/invite', 'Continue', {}, self._name_field(),
                self._boxes(mine, [project['id'] for project in mine] if len(mine) == 1 else ())), tag(
                'p', 'Choose somebody who is on this hub already, or write a new name to create an invitation link. Everybody in a project can read all of its messages, also the old ones.', class_='note')]
            if self.bot_name and mine else None, here='People')

    def _name_field(self, project: str = '') -> Markup:
        """It suggests the people that this operator knows, except those who are in the project already."""
        found = [person for person in people.known_to(self.store, self.user['id'])
                 if person['id'] != self.user['id'] and project not in [there['id'] for there in person['projects']]]
        return tag('label', 'Name of the person', tag('input', name='name', required=True, maxlength='64', autocomplete='off', list='people'),
                   tag('datalist', [tag('option', _who(person), value=person['name']) for person in found], id='people'))

    def same_person(self, project: str, found: list[dict], name: str, wanted: list[str]) -> bytes:
        """The name belongs to somebody who uses the hub already. ``project`` is empty for the page with all people."""
        names = {one['id']: one['name'] for one in people.managed(self.store, self.user['id'])}
        rows = []
        for person in found:
            there = [one['id'] for one in person['projects']]
            new = [one for one in wanted if one not in there]
            rows.append(tag('li', tag('div', tag('b', person['name']), tag('div', _who(person), class_='soft small')), self.form(
                '/person', f"Add {person['name']}", {'user': person['id'], 'sure': '1', 'project-page': project, **{f'add:{one}': '1' for one in new}},
                class_='main') if new else tag('span', 'You' if person['id'] == self.user['id'] else 'Already there', class_='soft'),
                class_='person', data_key=person['id']))
        there = [{one['id'] for one in person['projects']} for person in found]
        new, at = [one for one in wanted if not all(one in projects for projects in there)], self._managed(project) if project else None
        both = ', '.join(names[one] for one in new or wanted)
        return self.page(
            f"Add {name}?", tag('h2', f'Add {name}?') if project else None,
            tag('p', f"{'This person is' if len(found) == 1 else 'These people are'} on this hub already. To add them to {both}, you need no "
                     'new link. The hub bot asks you once more in Telegram.' if new else f"{'This person is' if len(found) == 1 else 'These people are'} in {both} already.", class_='before'),
            tag('ul', rows, class_='panel'),
            tag('h2', 'Is it somebody else?'), tag('p', f'Then create an invitation link for another person with the name {name}.'),
            tag('div', self.form('/invite', 'Create link', {'name': name, 'new': '1', **({'project': project} if project else {
                f'in:{one}': '1' for one in wanted})}),
                link(f'{ROOT}/project/{project}/manage' if project else ROOT + '/people', 'Cancel', class_='button'), class_='actions'),
            here='' if project else 'People', project=at, tab='Manage', live=False)

    def _person(self, user: str) -> dict:
        found = next((one for one in people.known_to(self.store, self.user['id']) if one['id'] == user != self.user['id']), None)
        if found is None:
            raise HubError('not_found')
        return found

    def person(self, user: str) -> bytes:
        found = self._person(user)
        there = {project['id']: project for project in found['projects']}
        boxes = [{**project, 'fixed': project['id'] in there and there[project['id']]['lead']}
                 for project in people.managed(self.store, self.user['id'])]
        return self.page(found['name'], tag('p', f"Telegram ID: {found['telegram_id']}", class_='lead'), tag('h2', 'Access'), self._fields(
            '/person', 'Save', {'user': user}, self._boxes(boxes, there)), tag(
            'p', 'You see only the projects that you manage. To add a project, you also press a button in Telegram.', class_='note'),
            tag('div', link(ROOT + '/people', 'Back to the people', class_='button'), class_='actions'), here='People')

    def leaves(self, user: str, removed: list[str], added: list[str]) -> bytes:
        """The second question, because the agents of the person are lost."""
        found, names = self._person(user), {project['id']: project['name'] for project in people.managed(self.store, self.user['id'])}
        gone = sorted(agent['name'] for agent in self.known.values()
                      if agent['user'] == user and agent['project'] in removed and agent['removed'] is None)
        both = ', '.join(names[project] for project in removed)
        return self.page(f"Remove {found['name']} from {count(len(removed), 'project')}?", tag('dl', tag('dt', 'Projects'), tag('dd', both), tag(
            'dt', 'Agents'), tag('dd', ', '.join(gone) or 'none')), tag(
            'p', 'All these agents are removed at once, and the person can no longer read the projects. This cannot be undone, and no other '
            'agent can get these names. The messages stay.', class_='text'),
            tag('p', 'The person is then in none of your projects. To add them again, you need a new invitation.')
            if len(removed) == len(found['projects']) and not added else None,
            tag('p', 'The hub bot then asks you in Telegram to add: ', ', '.join(names[project] for project in added), '.') if added else None,
            tag('div', self.form('/person', f"Remove {found['name']}", {
                'user': user, 'sure': '1', **{f'out:{project}': '1' for project in removed}, **{f'add:{project}': '1' for project in added}},
                class_='danger'), link(f'{ROOT}/people/{user}', 'Cancel', class_='button'), class_='actions'), here='People', live=False)

    def manage(self, project: str) -> bytes:
        found = self._managed(project)
        members = people.members_of(self.store, project)
        rows = []
        for person in members:
            number = sum(agent['user'] == person['id'] and agent['project'] == project and agent['removed'] is None
                         for agent in self.known.values())
            rows.append(tag('li', tag('div', tag('b', person['name']), tag(
                'div', 'Lead, ' if person['lead'] else None, count(number, 'agent'), class_='soft small')),
                None if person['lead'] else link(f"{ROOT}/project/{project}/remove-person/{person['id']}", 'Remove', class_='button',
                                                 aria_label=f"Remove {person['name']}"), class_='person', data_key=person['id']))
        lead = any(person['lead'] and person['id'] == self.user['id'] for person in members)
        return self.page(
            f"{found['name']}: manage", tag('h2', 'People'), tag('ul', rows, class_='panel'),
            [tag('h2', 'Add a person'), self._fields('/invite', 'Continue', {'project': project}, self._name_field(project)), tag(
                'p', 'Choose somebody who is on this hub already, or write a new name to create an invitation link.', class_='note'),
                tag('p', 'For several projects at once, and to cancel an invitation, use ', link(ROOT + '/people', 'People'), '.', class_='note')
                if self.runs_hub else None]
            if self.bot_name else None,
            tag('h2', 'Summaries'), self._plan(project), self._where(project),
            [tag('h2', 'Remove this project'), tag('p', 'This also removes all its agents and messages.'),
             tag('div', link(f'{ROOT}/project/{project}/remove', f"Remove {found['name']}", class_='button'), class_='actions')] if lead else
            tag('p', 'Only the lead can remove this project.', class_='note'), project=found, tab='Manage')

    def remove_project(self, project: str) -> bytes:
        found = self._managed(project)
        if self.db.execute('SELECT lead FROM projects WHERE id=?', (project,)).fetchone()['lead'] != self.user['id']:
            raise HubError('not_found')
        members, active, written = people.size_of(self.store, project)
        return self.page(f"Remove {found['name']}?", tag('h2', f"Remove the project {found['name']}?"), tag(
            'p', f"It has {count(members, 'person', 'people')}, {count(active, 'agent')} and {count(written, 'message')}. All agents and "
            'messages are removed at once, and nobody can open the project any more. This cannot be undone, and no other agent can get '
            'the names of these agents. Backups keep the messages for up to 7 more days.'),
            tag('div', self.form('/project-remove', f"Remove {found['name']}", {'project': project}, class_='danger'),
                link(f'{ROOT}/project/{project}/manage', 'Cancel', class_='button'), class_='actions'),
            project=found, tab='Manage', live=False)

    def remove_person(self, project: str, user: str) -> bytes:
        found = self._managed(project)
        person = next((one for one in people.members_of(self.store, project) if one['id'] == user and not one['lead']), None)
        if person is None:
            raise HubError('not_found')
        return self.page(f"Remove {person['name']}?", tag('h2', f"Remove {person['name']} from {found['name']}?"), tag(
            'p', 'All their agents in this project are removed at once, and they can no longer read the project. This cannot be undone, '
            'and no other agent can get these names. The messages stay. You can invite the person again later.'),
            tag('p', f"Telegram ID: {person['telegram_id']}", class_='note'),
            tag('div', self.form('/person-remove', f"Remove {person['name']}", {'project': project, 'user': user}, class_='danger'),
                link(f'{ROOT}/project/{project}/manage', 'Cancel', class_='button'), class_='actions'),
            project=found, tab='Manage', live=False)

    def invited(self, project: str, name: str, code: str, projects: list[str]) -> bytes:
        """``project`` is empty for an invitation from the page with all people."""
        found, address = self._managed(project) if project else None, f'https://t.me/{self.bot_name}?start={code}'
        return self.page(f'Invitation for {name}', tag('h2', f'Invitation for {name}') if project else None, tag(
            'p', f"Send this link to {name}. It works once, for 24 hours. It is shown only now. Projects: {', '.join(projects)}.", class_='before'),
            tag('div', tag('p', address, class_='text', id='link'), tag('button', 'Copy link', type='button', class_='main', hidden=True, data_copy='link'),
                tag('span', class_='hidden', role='status'), class_='panel empty copy'),
            tag('p', 'When it is opened, you get a message in Telegram, and you confirm the account there.', class_='note'),
            tag('div', link(f'{ROOT}/project/{project}/manage' if project else ROOT + '/people', 'Done', class_='button'), class_='actions'),
            here='' if project else 'People', project=found, tab='Manage', live=False, script=COPY)

    def _changeable(self, agent: str) -> tuple[dict, dict, Markup | None]:
        found = self.known.get(agent)
        if found is None or found['removed'] is not None or not self.store.may_change(self.db, self.user['id'], found):
            raise HubError('not_found')
        return found, one_project(self.db, self.user['id'], found['project']), None if found['user'] == self.user['id'] else tag(
            'p', f"This agent belongs to {found['owner']}, who gets a message about it.")

    def rename(self, agent: str) -> bytes:
        found, project, owner = self._changeable(agent)
        return self.page(f"Rename {found['name']}", tag('h2', f"Rename {found['name']}"), owner, tag(
            'p', 'It stays connected and keeps its messages. No other agent can get the old name.', class_='before'),
            self._fields('/rename', 'Rename', {'agent': agent}, tag(
                'label', 'New name', tag('input', name='name', value=found['name'], required=True, maxlength='63', autocomplete='off',
                                         autocapitalize='none', spellcheck='false', pattern=r'[a-z0-9][a-z0-9\-]*'))),
            tag('p', 'A name has lowercase letters, digits and hyphens.', class_='note'),
            tag('div', link(f"{ROOT}/project/{found['project']}", 'Cancel', class_='button'), class_='actions'),
            project=project, tab='Agents', live=False)

    def remove(self, agent: str) -> bytes:
        found, project, owner = self._changeable(agent)
        return self.page(f"Remove {found['name']}?", tag('h2', f"Remove {found['name']}?"), owner, tag('p', 'It can no longer send or receive '
                         'messages. Messages that nobody has received yet are withdrawn. This cannot be undone, and no other agent '
                         'can get this name.'),
                         tag('div', self.form('/remove', f"Remove {found['name']}", {'agent': agent}, class_='danger'),
                             link(f"{ROOT}/project/{found['project']}", 'Cancel', class_='button'), class_='actions'),
                         project=project, tab='Agents', live=False)


# --- Requests -----------------------------------------------------------------

class Dashboard:
    """Answers every request under /dashboard."""

    def __init__(self, store: Store):
        self.store = store
        self.chooser = updates.Chooser(store)
        self.bot: str | None = None  # The Telegram name of the bot of the hub.
        self._cookie_name = COOKIE if store.url.startswith('https:') else COOKIE.removeprefix('__Host-')
        # Its own threads: a small computer has only a few others, and the agents need those.
        self._threads = ThreadPoolExecutor(MAX_AT_ONCE, 'aot-hub-dashboard')

    @staticmethod
    def owns(scope) -> bool:
        path = scope['raw_path']
        return path == ROOT.encode() or path.startswith(ROOT.encode() + b'/')

    async def __call__(self, scope, body, send):
        headers: list = []
        try:
            status, content, headers = await self._answer(scope, body)
        except HubError as error:
            status, title, text = _PROBLEMS.get(error.code, (500, 'Something went wrong', 'Please try again.'))
            content = page(title, tag('p', text), None if error.code == 'sign_in_needed' else tag('p', link(ROOT, 'Go to your projects', class_='button')))
        except Exception as error:
            # Only the kind of error: its text could contain a message.
            LOG.error('dashboard request failed: %s', type(error).__name__)
            status, content = 500, page('Something went wrong', tag('p', 'Please try again.'))
        if content is None:
            return
        font = content is FONT
        await send({'type': 'http.response.start', 'status': status, 'headers': [
            (b'content-type', b'font/woff2' if font else b'text/html; charset=utf-8'), (b'content-length', str(len(content)).encode()),
            (b'cache-control', b'public, max-age=604800' if font else b'no-store'), (b'x-content-type-options', b'nosniff'),
            (b'content-security-policy', POLICY.encode()), (b'cross-origin-opener-policy', b'same-origin'),
            # Not no-referrer: a browser would then hide the origin of a form.
            (b'referrer-policy', b'same-origin'), *headers]})
        await send({'type': 'http.response.body', 'body': content})

    async def _answer(self, scope, body):
        headers: dict[str, list[str]] = {}
        for name, value in scope['headers']:
            headers.setdefault(name.decode('latin-1'), []).append(value.decode('latin-1'))
        path = scope['raw_path'].decode('latin-1')[len(ROOT):]
        cookies = [part.strip().partition('=') for value in headers.get('cookie', ()) for part in value.split(';')]
        secret = next((value for name, _, value in cookies if name == self._cookie_name), '')
        if scope['method'] in ('GET', 'HEAD'):
            query = self._fields(scope['query_string'])
            work = self._show, path, query, secret
        elif scope['method'] == 'POST':
            # Before the body. A page of another site cannot send this header with our name.
            if headers.get('origin') != [self.store.url]:
                raise HubError('wrong_form')
            try:
                sent = await body(MAX_FORM)
            except asyncio.TimeoutError:
                raise HubError('request_too_slow') from None
            if sent is None:
                return 0, None, []
            work = self._change, path, self._fields(sent), secret
        else:
            raise HubError('wrong_method')
        return await asyncio.get_running_loop().run_in_executor(self._threads, *work)

    @staticmethod
    def _fields(raw: bytes) -> dict[str, str]:
        try:
            return dict(parse_qsl(raw.decode('ascii', 'replace'), keep_blank_values=True, max_num_fields=MAX_FIELDS))
        except ValueError:
            raise HubError('not_found') from None

    def _show(self, path: str, query: dict, secret: str):
        if ROOT + path == FONT_PATH:  # Also for the pages before the sign-in. It is the same for everybody.
            return 200, FONT, []
        if path == '/sign-in':
            code = query.get('code', '')
            name = linked_name(self.store, code)
            # A button, because a program that looks at the link for a preview must not use it up.
            return 200, page('AOT hub', tag('p', 'Sign in as ', tag('b', name), '? You stay signed in for 12 hours.'),
                             form(ROOT + '/sign-in', 'Sign in', {'code': code}, class_='main')), []
        parts = path.split('/')[1:]
        # Before the page starts to read, because Pi can need some seconds.
        models = self._models(secret) if parts == ['settings'] or parts[2:] == ['manage'] else None
        with self.store.read() as db:
            visit = self._visit(db, secret, query, models)
            match parts:
                case [] | ['']:
                    content = visit.home()
                case ['problems']:
                    content = visit.all_problems()
                case ['storage']:
                    content = visit.storage()
                case ['project', project]:
                    content = visit.project(project)
                case ['project', project, 'sessions']:
                    content = visit.sessions(project)
                case ['project', project, 'messages']:
                    content = visit.messages(project)
                case ['project', project, 'updates']:
                    content = visit.updates(project)
                case ['project', project, 'manage']:
                    content = visit.manage(project)
                case ['project', project, 'remove']:
                    content = visit.remove_project(project)
                case ['project', project, 'remove-person', user]:
                    content = visit.remove_person(project, user)
                case ['people'] if visit.runs_hub:
                    content = visit.people()
                case ['people', user] if visit.runs_hub:
                    content = visit.person(user)
                case ['settings'] if visit.runs_hub:
                    content = visit.settings()
                case ['settings', 'sign-in'] if visit.runs_hub:
                    content = visit.sign_in()
                case ['message', message]:
                    content = visit.message(message)
                case ['rename', agent]:
                    content = visit.rename(agent)
                case ['remove', agent]:
                    content = visit.remove(agent)
                case _:
                    raise HubError('not_found')
        return 200, content, []

    def _visit(self, db, secret: str, query: dict, models=None) -> _Visit:
        return _Visit(self.store, db, visitor(db, secret, self.store.clock()), secret, query, self.bot, self.chooser, models)

    def _models(self, secret: str):
        """The models for an operator, or why there are none."""
        with self.store.read() as db:
            if not self.store.runs_hub(db, visitor(db, secret, self.store.clock())['id']):
                return None
        try:
            return self.chooser.models() or 'To choose a model, first add an AI provider in the settings of the hub.'
        except HubError as error:
            if error.code == 'pi_not_found':
                return 'To choose a model, first install Pi in the settings of the hub.'
            return 'Pi did not answer with its list of models.'

    def _manage(self, path: str, fields: dict, user: str, secret: str):
        """The changes that only an operator can make. The store checks again whether this person may do it."""
        project = fields.get('project', '')
        with self.store.read() as db:
            if project:
                name = one_project(db, user, project)['name']
            if not (self.store.may_manage(db, user, name) if project else self.store.runs_hub(db, user)):
                raise HubError('not_found')
        back = f'/project/{project}/manage' if project else '/settings'
        if path.startswith('/pi-') and not project:
            return self._pi(path, fields, user)
        if path == '/settings':
            return self._go(f'{back}?done={self._set(project, fields, user)}')
        if path == '/project-new':
            return self._go(f"/project/{self.store.add_project(fields.get('name', ''), user, by=user)}/manage?done=added")
        if path == '/invite':
            person = ' '.join(fields.get('name', '').split())
            wanted = [name] if project else self._chosen(fields, 'in:', user)
            same = [one for one in people.known_to(self.store, user) if one['name'].casefold() == person.casefold()]
            if same and wanted and self.bot is not None and not fields.get('new'):
                chosen = [project] if project else self._chosen(fields, 'in:', user, names=False)
                with self.store.read() as db:
                    return 200, self._visit(db, secret, {}).same_person(project, same, person, chosen), []
            code = people.invite(self.store, person, wanted, by=user)
            with self.store.read() as db:
                return 200, self._visit(db, secret, {}).invited(project, person, code, wanted), []
        if path == '/invitation-cancel' and not project:
            people.cancel_invitation(self.store, fields.get('invitation', ''), by=user)
            return self._go('/people?done=cancelled')
        if path == '/invitation-refuse' and not project:
            people.confirm_invitation(self.store, fields.get('invitation', ''), accept=False, by=user)
            return self._go('/people?done=refused')
        if path == '/person' and not project:
            return self._person(fields, user, secret)
        if not project:
            raise HubError('not_found')
        if path == '/project-remove':
            self.store.remove_project(project, by=user)
            return self._go('?done=project')
        if path != '/person-remove':
            raise HubError('not_found')
        self.store.remove_member(project, fields.get('user', ''), by=user)
        return self._go(f'{back}?done=person')

    def _chosen(self, fields: dict, start: str, user: str, *, names: bool = True) -> list[str]:
        """The projects whose fields begin with ``start``. This operator must manage them all."""
        mine = {project['id']: project['name'] for project in people.managed(self.store, user)}
        chosen = [name.removeprefix(start) for name in fields if name.startswith(start)]
        if not all(project in mine for project in chosen):
            raise HubError('not_found')
        return [mine[project] if names else project for project in chosen]

    def _person(self, fields: dict, user: str, secret: str):
        """Taking access away needs a second page. Giving access needs a button in Telegram."""
        name = fields.get('user', '')
        found = next((one for one in people.known_to(self.store, user) if one['id'] == name != user), None)
        if found is None:
            raise HubError('not_found')
        there = {project['id']: project['lead'] for project in found['projects']}
        if fields.get('sure'):
            removed, added = (self._chosen(fields, start, user, names=False) for start in ('out:', 'add:'))
            # Somebody else can have removed the person already.
            removed = [project for project in removed if project in there]
        else:
            wanted = self._chosen(fields, 'in:', user, names=False)
            removed = [project for project, lead in there.items() if not lead and project not in wanted]
            added = [project for project in wanted if project not in there]
            if removed:
                with self.store.read() as db:
                    return 200, self._visit(db, secret, {}).leaves(name, removed, added), []
        if added:
            if self.bot is None:
                raise HubError('not_allowed')
            people.ask_to_give(self.store, name, added, by=user)
        for project in removed:
            self.store.remove_member(project, name, by=user)
        page = fields.get('project-page', '')
        if page in [project['id'] for project in people.managed(self.store, user)]:
            return self._go(f'/project/{page}/manage?done=asked')
        return self._go(f"/people?done={'asked' if added else 'access' if removed else 'same'}")

    def _pi(self, path: str, fields: dict, user: str):
        pi, provider = self.chooser.pi, fields.get('provider', '')
        match path:
            case '/pi-install':
                pi.install(by=user)
            case '/pi-sign-out':
                pi.sign_out(provider)
                return self._go('/settings?done=out')
            case '/pi-cancel':
                pi.cancel()
            case '/pi-sign-in':
                how, _, provider = fields.get('how', '').partition(':')
                if how not in ('account', 'key'):
                    raise HubError('unknown_provider')
                pi.begin(provider, key=how == 'key')
                return self._go('/settings/sign-in')
            case '/pi-answer':
                if pi.sign_in is None:
                    raise HubError('sign_in_over')
                pi.sign_in.answer(fields.get('answer', ''))
                pi.sign_in.settle()
                return self._go('/settings?done=in' if pi.sign_in.ended == 0 else '/settings/sign-in')
            case _:
                raise HubError('not_found')
        return self._go('/settings')

    def _set(self, project: str, fields: dict, user: str) -> str:
        model, hours = fields.get('model', '').strip(), fields.get('hours', '')
        if hours not in (*(('',) if project else ()), *map(str, range(169))):
            raise HubError('invalid_setting')
        with self.store.read() as db:
            own = db.execute('SELECT * FROM watcher WHERE project=?', (project,)).fetchone()
            old = (own and own['model']) or ''
            test = bool(model) and (model != old or updates.stopped(db, model) is not None)
        if test:
            self.chooser.choose(project, model, by=user)
        updates.change_plan(self.store, project, hours=int(hours) if hours else None, by=user, clear=(
            *(() if hours else ('hours',)), *(('model',) if project and old and not model else ())))
        return 'testing' if test else 'saved'

    def _change(self, path: str, fields: dict, secret: str):
        if path == '/sign-in':
            return self._go('', self._cookie(sign_in(self.store, fields.get('code', '')), VISIT_SECONDS))
        with self.store.read() as db:
            user = visitor(db, secret, self.store.clock())['id']
            if not hmac.compare_digest(fields.get('token', '').encode(), form_token(secret).encode()):
                raise HubError('wrong_form')
            known = agents(db, user, self.store.clock())
        if path == '/sign-out':
            sign_out(self.store, secret)
            return 200, page('You are signed out', tag('p', 'Write /dashboard to the hub bot in Telegram to sign in again.')), [
                self._cookie('', 0)]
        if path == '/pause':
            first, second = fields.get('first', ''), fields.get('second', '')
            if first not in known or second not in known:
                raise HubError('not_found')
            self.store.pause(first, second, by=user)
            return self._go(f"/project/{known[first]['project']}?{urlencode({'done': 'paused', 'pair': pair(first, second)})}#{row_of((first, second))}")
        if path in ('/remove', '/rename'):
            agent = fields.get('agent', '')
            if agent not in known:
                raise HubError('not_found')
            if path == '/rename':
                self.store.rename_agent(agent, fields.get('name', '').strip(), by=user)
            else:
                self.store.remove_agent(agent, by=user)
            return self._go(f"/project/{known[agent]['project']}?done={path[1:]}d")
        if path in ('/settings', '/project-new', '/project-remove', '/person-remove', '/person', '/invite', '/invitation-cancel',
                    '/invitation-refuse') or path.startswith('/pi-'):
            return self._manage(path, fields, user, secret)
        raise HubError('not_found')

    @staticmethod
    def _go(target: str, *headers):
        return 303, b'', [(b'location', (ROOT + target).encode()), *headers]

    def _cookie(self, value: str, seconds: int):
        # Safari takes a Secure cookie only over https. A hub on localhost has none.
        secure = 'Secure; ' if self.store.url.startswith('https:') else ''
        return b'set-cookie', f'{self._cookie_name}={value}; Path=/; Max-Age={seconds}; {secure}HttpOnly; SameSite=Strict'.encode()
