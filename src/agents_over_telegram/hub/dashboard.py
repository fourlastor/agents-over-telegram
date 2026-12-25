"""The dashboard: what an owner sees of the hub in a browser (issue #189).

Everything is under /dashboard, so that a proxy can ask for one more sign-in
there without stopping the agents. Every query names the owner, and finds only
the projects that this owner is a member of. Every page works without its script.

It can only show things and take access away. Anything that gives access needs
a button in Telegram.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import shutil
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qsl, urlencode

from . import HubError, updates
from .identity import is_id
from .mail import DAY, HOUR, NOT_PAUSED
from .pages import (FONT, FONT_PATH, POLICY, Markup, ago, bullet, count, form, hidden, icon, join, left, line, link, mark, moment,
                    page, size, table, tag)
from .store import ONLINE_SECONDS, SETTINGS, Store, pair

LOG = logging.getLogger(__name__)
ROOT = '/dashboard'
COOKIE = '__Host-aot-hub'
LINK_SECONDS = 300
VISIT_SECONDS = 12 * HOUR
MAX_FORM = 4096
MAX_AT_ONCE = 4
PAGE = 50
PREVIEW = 600
LATE_SECONDS = HOUR
RECENT_DAYS = 7
LOW_SPACE = 1_000_000_000
STATIONS = 6

_MINE = '{} IN (SELECT project FROM members WHERE user=:user)'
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
    'not_allowed': (403, 'Not allowed', 'Only the owner of the agent can do this.'),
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


def exchanges(db, known: dict, now: float, *, only_paused: bool = False) -> list[dict]:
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
        if all(agent in known for agent in members) and (both not in paused or not any(known[agent]['removed'] for agent in members)):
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
    where = ['m.project=:project', _MINE.format('m.project')]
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


_MESSAGE = ('SELECT m.seq, m.id, m.project, m.sender, m.conversation, m.reply_to, m.role, m.arrived, m.key, m.text, '
            'd.receiver, d.status, d.changed, s.name AS session_name, a.name AS sender_name, b.name AS receiver_name')
_MESSAGE_JOINS = ('JOIN deliveries d ON d.seq=m.seq JOIN agents a ON a.id=m.sender JOIN agents b ON b.id=d.receiver '
                  'LEFT JOIN sessions s ON s.id=m.session')


def one_message(db, user: str, message: str) -> dict:
    found = db.execute(f'{_MESSAGE} FROM messages m {_MESSAGE_JOINS} WHERE m.id=:id AND {_MINE.format("m.project")}',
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

    for found in db.execute("SELECT name, project, created, expires FROM requests WHERE user=? AND status='waiting' AND expires>? ORDER BY created",
                            (user['id'], now)):
        add('alert', found['project'], f"{found['name']} waits for your approval", [
            f"It asked {ago(found['created'], now)}, and the request ends in {left(found['expires'], now)}. Write /agents to ", bot, ' in Telegram.'], None)
    for exchange in exchanges(db, known, now, only_paused=True):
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
            'To test a model, run aot hub updates --model PROVIDER/MODEL on the computer of the hub.' if user['operator'] else
            'The operator of the hub can repair it.'), '/updates', mine=bool(user['operator']))
    for status, since, one, many, step in (
            ('queued', None, 'It has waited for more than one hour.', 'They have waited for more than one hour.',
             'Check that the agent is running.'),
            ('expired', now - RECENT_DAYS * DAY, f'It expired in the last {RECENT_DAYS} days.',
             f'They expired in the last {RECENT_DAYS} days.', 'If this is still important, ask the sender to send it again.')):
        for found in db.execute(
                'SELECT d.receiver, count(*) AS n FROM deliveries d JOIN messages m ON m.seq=d.seq WHERE d.status=:status '
                f'AND {_MINE.format("m.project")} AND (:since IS NULL OR d.changed>:since) AND (:since IS NOT NULL OR '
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

class _Visit:
    """One request of an owner who is signed in."""

    def __init__(self, store: Store, db, user: dict, secret: str, query: dict, bot: str | None = None):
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
             live: bool = True) -> bytes:
        """``title`` is also the heading, except on a page of a project, which has its name and its tabs on top."""
        number = len(self.mine)
        places = [link(ROOT + path, name, tag('span', number, class_='badge number') if name == 'Problems' and number else None,
                       aria_current='page' if here == name else None)
                  for path, name in (('', 'Projects'), ('/problems', 'Problems'), ('/storage', 'Storage and limits'))]
        top = [tag('header', tag('b', 'AOT hub'), tag('nav', places, aria_label='Hub'),
                   self.form('/sign-out', f"Sign out {self.user['name']}", {}), class_='bar')]
        if project:
            base = f"{ROOT}/project/{project['id']}"
            tabs = [link(base + path, name, aria_current='page' if tab == name else None)
                    for path, name in (('', 'Agents'), ('/sessions', 'Sessions'), ('/messages', 'Messages'), ('/updates', 'Summaries'))]
            top.append(tag('div', tag('div', bullet(project['name']), tag('h1', project['name'])),
                           tag('nav', tabs, class_='tabs', aria_label='Project'), class_=f"band {line(project['number'])}"))
            content = [tag('div', *content, class_=line(project['number']))]
        return page(title, self._notice('The agent was removed.') if self.query.get('done') == 'removed' else None,
                    None if project else tag('h1', title), *content, top=join(*top), live=live)

    @staticmethod
    def _notice(*text) -> Markup:
        return tag('p', icon('check', 20), tag('span', *text), class_='notice', role='status')

    def _both(self, known: dict) -> str:
        """The exchange that the address names. Its agents must be in ``known``."""
        members = self.query.get('pair', '').split('|')
        if members == ['']:
            return ''
        if len(members) != 2 or any(agent not in known for agent in members):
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
        paused = {frozenset(exchange['agents']) for exchange in exchanges(self.db, self.known, self.now, only_paused=True)}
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
                'To make one, run this on the computer of the hub: aot hub invite --operator --name YOUR-NAME --project PROJECT']
                if self.user['operator'] else ['Ask the operator of the hub to invite you. The operator writes /invite to ', self.bot,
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
            "SELECT d.receiver, min(m.arrived) AS oldest FROM deliveries d JOIN messages m ON m.seq=d.seq WHERE d.status IN "
            "('queued', 'received') GROUP BY d.receiver")}
        limit = self.store.setting(self.db, 'pair_day')
        stops = [tag(
            'li', tag('div', tag('b', agent['name']), tag('span', ', '.join(roles.get(agent['id'], [f"agent of {agent['owner']}"])
                                                                          + ([f"agent of {agent['owner']}"] if agent['id'] in roles else [])),
                                                          class_='soft small')),
            tag('span', 'online', class_='good') if agent['online'] else tag(
                'span', 'offline, ' + (f"seen {ago(agent['seen'], self.now)}" if agent['seen'] else 'never seen'), class_='soft'),
            tag('span', count(running.get(agent['id'], 0), 'session'),
                f", oldest open message {ago(waiting[agent['id']], self.now)}" if agent['id'] in waiting else None, class_='soft open'),
            tag('div', link(f"{ROOT}/remove/{agent['id']}", 'Remove', aria_label=f"Remove {agent['name']}", class_='button')
                if agent['user'] == self.user['id'] else None, class_='end'),
            class_='stop' + ('' if agent['online'] else ' off'), data_key=agent['id'])
            for agent in sorted(self.known.values(), key=lambda agent: agent['id'] not in roles)
            if agent['project'] == project and agent['removed'] is None]
        pairs, paused, can_pause = [], set(), False
        here = {name: agent for name, agent in self.known.items() if agent['project'] == project}
        both = self._both(here)
        for exchange in exchanges(self.db, here, self.now):
            first, second = (self.known[agent] for agent in exchange['agents'])
            # No message can go to a removed agent, so there is nothing to pause.
            mine = self.user['id'] in (first['user'], second['user']) and not (first['removed'] or second['removed'])
            can_pause = can_pause or mine
            if exchange['paused']:
                paused.add(pair(*exchange['agents']))
            names = f"{first['name']} and {second['name']}"
            pairs.append(tag(
                'li', tag('div', tag('b', first['name']), hidden(' and '), tag(
                    'span', mark('pause') if exchange['paused'] else None, class_='link cut' if exchange['paused'] else 'link'),
                    tag('b', second['name'])),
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
            tag('p', 'Pause stops an exchange at once. To resume it, write /exchanges to ', self.bot, ' in Telegram.',
                class_='soft before') if can_pause else None,
            self._notice(are_paused(*sorted((here[agent] for agent in both.split('|')), key=lambda agent: agent['name'])), '.')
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
                                  tag('span', name, class_=style or None)),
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
        both = self._both(known)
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
            tag('p', 'Only between ', ' and '.join(sorted(known[one]['name'] for one in both.split('|'))), '. ',
                link(base, 'Show all messages'), class_='notice') if both else None,
            tag('div', [self._message(message) for message in shown[:PAGE]], class_='panel log') if shown else
            tag('p', 'No messages found.' if search or agent or before else 'No messages yet.', class_='panel empty'), older,
            tag('p', f'The hub keeps messages for {count(days, "day")}.', class_='note'), project=found, tab='Messages')

    def updates(self, project: str) -> bytes:
        found = one_project(self.db, self.user['id'], project)
        plan, parts = updates.plan(self.db, project), []
        for one in self.db.execute('SELECT * FROM updates WHERE project=? ORDER BY id DESC LIMIT ?', (project, PAGE)):
            content = json.loads(one['content']) if one['content'] else {}
            lines = [[tag('h3', title), tag('ul', [tag('li', text) for text in content[name]])] for name, title in (
                ('done', 'Done'), ('decided', 'Decided'), ('for_owner', 'For the owners')) if content.get(name)]
            if content.get('stuck'):
                known = self.known
                lines.append([tag('h3', 'Maybe stuck'), tag('ul', [tag('li', ' and '.join(
                    known[agent]['name'] for agent in stuck['pair'].split('|') if agent in known), ': ', stuck['why'])
                    for stuck in content['stuck']])])
            parts.append(tag('article', tag('div', tag('div', moment(one['at'])), count(one['messages'], 'message'), class_='time number soft'), tag(
                'div', tag('p', f"No summary, because {updates.reason(one['error'])}.", class_='bad') if one['error'] else
                lines or tag('p', 'Nothing important.', class_='soft')), data_key=one['id']))
        return self.page(f"{found['name']}: summaries", tag('h2', 'Summaries'), tag('div', parts, class_='panel log') if parts else
                         tag('p', 'No summaries yet.', class_='panel empty'),
                         tag('p', 'An AI model writes the summaries, and they can be wrong. ', {0: 'They are turned off.'}.get(
                             plan.hours, f"They come every {count(plan.hours, 'hour')}, when there are new messages.")
                             if plan.model else "There is no model yet. The operator chooses one on the hub's computer, with: aot hub updates --model PROVIDER/MODEL", class_='note'),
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

    def remove(self, agent: str) -> bytes:
        found = self.known.get(agent)
        if found is None or found['removed'] is not None or found['user'] != self.user['id']:
            raise HubError('not_found')
        project = one_project(self.db, self.user['id'], found['project'])
        return self.page(f"Remove {found['name']}?", tag('h2', f"Remove {found['name']}?"), tag('p', 'It can no longer send or receive '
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
            return dict(parse_qsl(raw.decode('ascii', 'replace'), keep_blank_values=True, max_num_fields=20))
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
        with self.store.read() as db:
            visit = _Visit(self.store, db, visitor(db, secret, self.store.clock()), secret, query, self.bot)
            parts = path.split('/')[1:]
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
                case ['message', message]:
                    content = visit.message(message)
                case ['remove', agent]:
                    content = visit.remove(agent)
                case _:
                    raise HubError('not_found')
        return 200, content, []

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
        if path == '/remove':
            agent = fields.get('agent', '')
            if agent not in known:
                raise HubError('not_found')
            self.store.remove_agent(agent, by=user)
            return self._go(f"/project/{known[agent]['project']}?done=removed")
        raise HubError('not_found')

    @staticmethod
    def _go(target: str, *headers):
        return 303, b'', [(b'location', (ROOT + target).encode()), *headers]

    def _cookie(self, value: str, seconds: int):
        # Safari takes a Secure cookie only over https. A hub on localhost has none.
        secure = 'Secure; ' if self.store.url.startswith('https:') else ''
        return b'set-cookie', f'{self._cookie_name}={value}; Path=/; Max-Age={seconds}; {secure}HttpOnly; SameSite=Strict'.encode()
