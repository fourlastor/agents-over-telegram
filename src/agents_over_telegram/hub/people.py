"""Who uses the hub: invitations, linked Telegram accounts, and the questions that the bot has asked.

A question is stored with the account that may answer it and with every value
that it showed. Pressing a button can therefore only do what the message said,
and only once.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets

from . import HubError
from .identity import is_name, new_id
from .store import ONLINE_SECONDS, OPERATOR, Store, _is_label

INVITATION_SECONDS = 86400
MAX_PROJECTS = 30  # In one question that gives access, because the question must name them all.
PROJECTS = ','  # Between the projects of one invitation. No name contains it.
QUESTION_SECONDS = 86400


def _hash(code) -> str:
    return hashlib.sha256(str(code).encode('utf-8', 'replace')).hexdigest()


def by_telegram(db, telegram_id: int):
    return db.execute('SELECT * FROM users WHERE telegram_id=?', (telegram_id,)).fetchone()


def linked_user(store: Store, telegram_id: int) -> dict | None:
    with store.tx() as db:
        row = by_telegram(db, telegram_id)
        return dict(row) if row else None


def saw_account(store: Store, sender: dict) -> None:
    """Keep the username of a linked account. People change it, and somebody else can then take the old one."""
    username = sender.get('username')
    username = username if isinstance(username, str) and re.fullmatch(r'[A-Za-z0-9_]{1,64}', username) else None
    with store.tx() as db:
        row = by_telegram(db, sender['id'])
        if row is None:
            return
        if username is None:
            db.execute('DELETE FROM telegram_names WHERE user=?', (row['id'],))
        else:
            db.execute('INSERT INTO telegram_names(user, username) VALUES(?, ?) ON CONFLICT(user) DO UPDATE SET username=excluded.username',
                       (row['id'], username))


def operators(store: Store, projects=()) -> list[int]:
    """All operators, or those who may manage every project with one of these names."""
    with store.tx() as db:
        return [row['telegram_id'] for row in db.execute(
            'SELECT * FROM users WHERE operator=1 AND telegram_id IS NOT NULL ORDER BY created').fetchall()
                if _manages(store, db, row['id'], projects)]


def _manages(store: Store, db, user: str, projects) -> bool:
    return all(store.may_manage(db, user, project) for project in projects)


# --- Invitations --------------------------------------------------------------

def invite(store: Store, name: str, projects: str | list[str], *, operator: bool = False, by: str = OPERATOR) -> str:
    """A code for one person, for one project or several. ``by`` is OPERATOR in the hub's own terminal, or an operator's user ID.

    A code for a new operator can only be made in the terminal. It links the
    account at once, because nobody could confirm the first one.
    """
    if not _is_label(name):
        raise HubError('invalid_user')
    projects = [projects] if isinstance(projects, str) else sorted(set(projects))
    if not projects:
        raise HubError('no_project')
    if len(projects) > MAX_PROJECTS:
        raise HubError('too_many_projects')
    if not all(map(is_name, projects)):
        raise HubError('invalid_name')
    code, now = secrets.token_urlsafe(24), store.clock()
    with store.tx() as db:
        if by != OPERATOR and (operator or not _manages(store, db, by, projects)):
            raise HubError('not_allowed')
        if not operator:
            if not db.execute('SELECT 1 FROM users WHERE operator=1 AND telegram_id IS NOT NULL').fetchone():
                raise HubError('operator_needed')
            if not all(db.execute('SELECT 1 FROM projects WHERE name=?', (project,)).fetchone() for project in projects):
                raise HubError('unknown_project')
        db.execute("DELETE FROM invitations WHERE expires<=?", (now,))
        db.execute("INSERT INTO invitations(hash, name, project, operator, status, expires) VALUES(?, ?, ?, ?, 'open', ?)",
                   (_hash(code), name, PROJECTS.join(projects), int(operator), now + INVITATION_SECONDS))
        store.audit(db, by, 'invited', name=name, project=', '.join(projects), operator=operator)
    return code


def open_invitation(store: Store, code: str, telegram_id: int, account: str) -> dict:
    """The person opened the link. Returns the invitation, with ``joined`` True when nobody has to confirm it.

    Otherwise a notice for the operators is stored together with it, because the link cannot be opened again.
    They get a full day to answer.
    """
    now = store.clock()
    with store.tx() as db:
        row = db.execute('SELECT * FROM invitations WHERE hash=? AND expires>?', (_hash(code), now)).fetchone()
        if row is None or row['status'] != 'open':
            raise HubError('invalid_invitation')
        db.execute("UPDATE invitations SET status='opened', telegram_id=?, account=?, expires=? WHERE hash=?",
                   (telegram_id, account, now + INVITATION_SECONDS, row['hash']))
        name = row['name']
        if row['operator']:
            name = _link(store, db, row, telegram_id, OPERATOR)
        else:
            store.notify(db, 'invitation_opened', invitation=row['hash'])
        return {'name': name, 'joined': bool(row['operator']), **_projects(row)}


def _projects(row) -> dict:
    names = row['project'].split(PROJECTS)
    return {'projects': names, 'project': ', '.join(names)}


def open_invitations(store: Store, by: str) -> list[dict]:
    """Invitations whose link nobody has opened yet, and that this operator may cancel."""
    with store.tx() as db:
        rows = [{**dict(row), **_projects(row)} for row in db.execute(
            "SELECT * FROM invitations WHERE status='open' AND expires>? ORDER BY expires", (store.clock(),))]
        return [row for row in rows if _manages(store, db, by, row['projects'])]


def cancel_invitation(store: Store, invitation: str, *, by: str) -> dict:
    """End an invitation before somebody opens its link. One that was opened needs an answer: see ``confirm_invitation``."""
    with store.tx() as db:
        row = db.execute('SELECT * FROM invitations WHERE hash=? AND expires>?', (invitation, store.clock())).fetchone()
        if row is not None and not _manages(store, db, by, _projects(row)['projects']):
            raise HubError('not_allowed')
        if row is None or row['status'] not in ('open', 'opened'):
            raise HubError('request_closed')
        if row['status'] == 'opened':
            raise HubError('invitation_opened')
        db.execute("UPDATE invitations SET status='refused' WHERE hash=?", (invitation,))
        store.audit(db, by, 'invitation_cancelled', name=row['name'], project=_projects(row)['project'])
        return {'name': row['name'], **_projects(row)}


def opened_invitations(store: Store, invitation: str | None = None, *, by: str | None = None) -> list[dict]:
    """Invitations that wait for an operator, or only those that ``by`` may answer.

    ``linked`` is the name of an account that the hub already knows.
    """
    with store.tx() as db:
        rows = [{**dict(row), **_projects(row)} for row in db.execute(
            'SELECT i.*, u.name AS linked FROM invitations i LEFT JOIN users u ON u.telegram_id=i.telegram_id '
            "WHERE i.status='opened' AND i.expires>? AND (? IS NULL OR i.hash=?) ORDER BY i.expires",
            (store.clock(), invitation, invitation))]
        return [row for row in rows if by is None or _manages(store, db, by, row['projects'])]


def confirm_invitation(store: Store, invitation: str, *, accept: bool, by: str) -> dict:
    with store.tx() as db:
        row = db.execute('SELECT * FROM invitations WHERE hash=? AND expires>?', (invitation, store.clock())).fetchone()
        if not db.execute('SELECT 1 FROM users WHERE id=? AND operator=1', (by,)).fetchone() or (
                row is not None and not _manages(store, db, by, _projects(row)['projects'])):
            raise HubError('not_allowed')
        if row is None or row['status'] != 'opened':
            raise HubError('request_closed')
        name = row['name']
        if accept:
            name = _link(store, db, row, row['telegram_id'], by)
        else:
            db.execute("UPDATE invitations SET status='refused' WHERE hash=?", (invitation,))
            store.audit(db, by, 'invitation_refused', name=row['name'])
        store.notify(db, 'invitation_answered', telegram_id=row['telegram_id'], name=name, project=_projects(row)['project'],
                     accepted=accept)
        return {'name': name, **_projects(row)}


def _link(store, db, row, telegram_id, by) -> str:
    """Add the person to the projects, and return the person's name. tx is not reentrant, so this writes the rows itself."""
    now = store.clock()
    user = by_telegram(db, telegram_id)
    name = user['id'] if user else new_id('user')
    if user is None:
        db.execute('INSERT INTO users(id, name, telegram_id, created) VALUES(?, ?, ?, ?)',
                   (name, row['name'], telegram_id, now))
        store.audit(db, by, 'user_added', user=name, name=row['name'])
    if row['operator']:
        db.execute('UPDATE users SET operator=1 WHERE id=?', (name,))
        store.audit(db, by, 'operator_added', user=name)
    for wanted in _projects(row)['projects']:
        project = db.execute('SELECT id FROM projects WHERE name=?', (wanted,)).fetchone()
        if project is None:
            if not row['operator']:
                raise HubError('unknown_project')
            project = (new_id('project'),)
            db.execute('INSERT INTO projects(id, name, lead, created) VALUES(?, ?, ?, ?)', (project[0], wanted, name, now))
            store.audit(db, by, 'project_added', project=project[0], name=wanted, lead=name)
        _add(store, db, project[0], name, by)
    db.execute("UPDATE invitations SET status='used' WHERE hash=?", (row['hash'],))
    return user['name'] if user else row['name']


def _add(store, db, project: str, user: str, by: str) -> None:
    if db.execute('INSERT OR IGNORE INTO members(project, user) VALUES(?, ?)', (project, user)).rowcount:
        store.audit(db, by, 'member_added', project=project, user=user)


# --- Who may use which project ------------------------------------------------

def managed(store: Store, by: str) -> list[dict]:
    """The projects that this operator manages."""
    with store.tx() as db:
        return _managed(store, db, by)


def _managed(store, db, by) -> list[dict]:
    return [dict(row) for row in db.execute('SELECT p.id, p.name, p.lead FROM projects p JOIN members m ON m.project=p.id WHERE '
                                            'm.user=? ORDER BY p.name', (by,)) if store.may_manage(db, by, row['name'])]


def known_to(store: Store, by: str) -> list[dict]:
    """The people in the projects that this operator manages, each with those projects only."""
    with store.tx() as db:
        found: dict[str, dict] = {}
        for project in _managed(store, db, by):
            for row in db.execute('SELECT u.id, u.name, u.telegram_id, n.username FROM members m JOIN users u ON u.id=m.user LEFT JOIN telegram_names n '
                                  'ON n.user=u.id WHERE m.project=?',
                                  (project['id'],)):
                found.setdefault(row['id'], {**dict(row), 'projects': []})['projects'].append(
                    {'id': project['id'], 'name': project['name'], 'lead': project['lead'] == row['id']})
        return sorted(found.values(), key=lambda person: (person['name'].casefold(), person['id']))


def _may_give(store, db, projects: list[str], by: str) -> list[dict]:
    """The projects, if this operator manages them all."""
    mine = {project['id']: project for project in _managed(store, db, by)}
    if not projects or not all(project in mine for project in projects):
        raise HubError('not_allowed')
    return [mine[project] for project in projects]


def ask_to_give(store: Store, user: str, projects: list[str], *, by: str) -> None:
    """Let the bot ask this operator. The dashboard cannot give access by itself.

    The caller checks that the operator knows this person. By the time of the answer, the person can be in no project.
    """
    if len(projects) > MAX_PROJECTS:
        raise HubError('too_many_projects')
    with store.tx() as db:
        _may_give(store, db, projects, by)
        store.notify(db, 'access_wanted', user=user, projects=projects, by=by)


def give(store: Store, user: str, projects: list[str], *, by: str) -> list[str]:
    """Add a person who already uses the hub to more projects. Returns their names."""
    with store.tx() as db:
        found = _may_give(store, db, projects, by)
        if not db.execute('SELECT 1 FROM users WHERE id=?', (user,)).fetchone():
            raise HubError('unknown_user')
        for project in found:
            _add(store, db, project['id'], user, by)
        names = [project['name'] for project in found]
        store.notify(db, 'access_given', user=user, projects=projects)
        return names


# --- Questions ----------------------------------------------------------------

def ask(store: Store, telegram_id: int, kind: str, details: dict) -> str:
    """Store a question before it is sent. Its ID goes into the buttons."""
    question = secrets.token_urlsafe(12)
    with store.tx() as db:
        db.execute('DELETE FROM questions WHERE expires<=?', (store.clock(),))
        db.execute('INSERT INTO questions(id, telegram_id, kind, details, expires) VALUES(?, ?, ?, ?, ?)',
                   (question, telegram_id, kind, json.dumps(details), store.clock() + QUESTION_SECONDS))
    return question


def sent(store: Store, question: str, message_id: int) -> None:
    with store.tx() as db:
        db.execute('UPDATE questions SET message_id=? WHERE id=?', (message_id, question))


def take(store: Store, question: str, telegram_id: int) -> tuple[str, dict] | None:
    """The question, for the one account that was asked. Nobody can take it a second time."""
    with store.tx() as db:
        row = db.execute('DELETE FROM questions WHERE id=? AND telegram_id=? AND expires>? RETURNING kind, details',
                         (question, telegram_id, store.clock())).fetchone()
    return (row['kind'], json.loads(row['details'])) if row else None


def close(store: Store, kind: str, name: str, value: str) -> list[tuple[int, int]]:
    """Remove open questions about something that is over. Returns the chat and message of each."""
    with store.tx() as db:
        rows = db.execute('DELETE FROM questions WHERE kind=? AND json_extract(details, ?)=? '
                          'RETURNING telegram_id, message_id', (kind, f'$.{name}', value)).fetchall()
    return [(row[0], row[1]) for row in rows if row[1] is not None]


# --- What the bot shows -------------------------------------------------------

def projects_of(store: Store, user: str) -> list[dict]:
    with store.tx() as db:
        return [{'id': row['id'], 'name': row['name'], 'lead': row['lead'] == user} for row in db.execute(
            'SELECT p.* FROM projects p JOIN members m ON m.project=p.id WHERE m.user=? ORDER BY p.name', (user,))]


def members_of(store: Store, project: str) -> list[dict]:
    """Everybody in a project, the lead first."""
    with store.tx() as db:
        return [{'id': row['id'], 'name': row['name'], 'telegram_id': row['telegram_id'], 'lead': bool(row['lead'])}
                for row in db.execute('SELECT u.*, p.lead=u.id AS lead FROM members m JOIN users u ON u.id=m.user JOIN '
                                      'projects p ON p.id=m.project WHERE m.project=? ORDER BY p.lead=u.id DESC, u.name, '
                                      'u.id', (project,))]


def size_of(store: Store, project: str) -> tuple[int, int, int]:
    """How many people, agents and messages a project has."""
    with store.tx() as db:
        return tuple(db.execute('SELECT (SELECT count(*) FROM members WHERE project=:p), (SELECT count(*) FROM agents WHERE '
                                'project=:p AND removed IS NULL), (SELECT count(*) FROM messages WHERE project=:p)',
                                {'p': project}).fetchone())


def agents_of(store: Store, user: str, project: str | None = None) -> list[dict]:
    with store.tx() as db:
        online = store.clock() - ONLINE_SECONDS
        return [{'id': row['id'], 'name': row['name'], 'project': row['project_name'],
                 'online': row['seen'] is not None and row['seen'] >= online} for row in db.execute(
            'SELECT a.*, p.name AS project_name FROM agents a JOIN projects p ON p.id=a.project WHERE a.user=? AND '
            'a.removed IS NULL AND (? IS NULL OR a.project=?) ORDER BY a.name', (user, project, project))]


def others_agents(store: Store, user: str) -> list[dict]:
    """The agents of other people that this person may remove or rename."""
    with store.tx() as db:
        online = store.clock() - ONLINE_SECONDS
        return [{'id': row['id'], 'name': row['name'], 'project': row['project_name'], 'owner': row['owner'],
                 'online': row['seen'] is not None and row['seen'] >= online} for row in db.execute(
            'SELECT a.*, p.name AS project_name, u.name AS owner FROM agents a JOIN projects p ON p.id=a.project JOIN users u ON '
            'u.id=a.user JOIN members m ON m.project=a.project AND m.user=:user WHERE a.user<>:user AND a.removed IS NULL '
            'ORDER BY p.name, a.name', {'user': user}).fetchall() if store.may_change(db, user, row)]


def waiting_requests(store: Store, user: str) -> list[str]:
    with store.tx() as db:
        return [row[0] for row in db.execute("SELECT id FROM requests WHERE user=? AND status='waiting' AND expires>? "
                                             'ORDER BY created', (user, store.clock()))]


def names(store: Store, agents) -> dict[str, dict]:
    with store.tx() as db:
        found = {}
        for agent in set(agents):
            row = db.execute('SELECT a.name, a.user, a.removed, u.name AS owner, u.telegram_id FROM agents a JOIN users u ON '
                             'u.id=a.user WHERE a.id=?', (agent,)).fetchone()
            if row:
                found[agent] = dict(row)
        return found


def exchanges_of(store: Store, user: str, limit: int = 20) -> list[dict]:
    """Paused exchanges of this owner's agents first, then those of the last 24 hours."""
    with store.tx() as db:
        mine = {row[0] for row in db.execute('SELECT id FROM agents WHERE user=? AND removed IS NULL', (user,))}
        paused = [row[0] for row in db.execute('SELECT pair FROM exchanges WHERE paused IS NOT NULL ORDER BY paused DESC')]
        recent = db.execute('SELECT pair, count(*) AS n FROM messages WHERE arrived>? GROUP BY pair ORDER BY n DESC',
                            (store.clock() - 86400,)).fetchall()
    count = {row['pair']: row['n'] for row in recent}
    pairs = [*paused, *(row['pair'] for row in recent if row['pair'] not in paused)]
    return [{'agents': both.split('|'), 'paused': both in paused, 'messages': count.get(both, 0)}
            for both in pairs if mine & set(both.split('|'))][:limit]


def roles_of(store: Store, project: str) -> dict[str, dict]:
    """The coordinators of a project. The key is the user's ID, or '' for the project coordinator."""
    with store.tx() as db:
        return {row['user']: dict(row) for row in db.execute('SELECT * FROM roles WHERE project=?', (project,))}


def project_name(store: Store, project: str) -> str | None:
    with store.tx() as db:
        row = db.execute('SELECT name FROM projects WHERE id=?', (project,)).fetchone()
        return row[0] if row else None


# --- The Telegram group of a project ------------------------------------------

def group_of(db, project: str) -> dict | None:
    """The group that gets the summaries of a project instead of the private chats."""
    row = db.execute('SELECT chat, title FROM summary_groups WHERE project=?', (project,)).fetchone()
    return dict(row) if row else None


def set_group(store: Store, project: str, chat: int | None, title: str = '', *, by: str) -> None:
    """Only the lead decides who can read about the project. None means the private chats again."""
    with store.tx() as db:
        if not db.execute('SELECT 1 FROM projects p JOIN members m ON m.project=p.id AND m.user=p.lead WHERE p.id=? AND p.lead=?',
                          (project, by)).fetchone():
            raise HubError('unknown_project')
        if chat is None:
            db.execute('DELETE FROM summary_groups WHERE project=?', (project,))
        elif db.execute('SELECT 1 FROM summary_groups WHERE chat=? AND project<>?', (chat, project)).fetchone():
            raise HubError('group_taken')
        else:
            db.execute('INSERT INTO summary_groups(project, chat, title) VALUES(?, ?, ?) ON CONFLICT(project) DO UPDATE SET '
                       'chat=excluded.chat, title=excluded.title', (project, chat, title))
        store.audit(db, by, 'summary_group_changed', project=project, chat=chat, title=title)


def move_group(store: Store, old: int, new: int) -> None:
    """Telegram gives a group another ID when it becomes a supergroup."""
    with store.tx() as db:
        db.execute('UPDATE summary_groups SET chat=? WHERE chat=?', (new, old))


def lose_group(store: Store, chat: int) -> None:
    """The bot cannot write there any more. The summaries go to the private chats again, and each lead learns about it."""
    with store.tx() as db:
        for row in db.execute('DELETE FROM summary_groups WHERE chat=? RETURNING *', (chat,)).fetchall():
            lead = db.execute('SELECT lead FROM projects WHERE id=?', (row['project'],)).fetchone()[0]
            store.audit(db, OPERATOR, 'summary_group_lost', project=row['project'], chat=chat, title=row['title'])
            store.notify(db, 'group_lost', user=lead, project=row['project'], title=row['title'])


def update_for(store: Store, user: str | None, update: int) -> dict | None:
    """A summary, if this person is still a member of the project. Without a person, it is for the project's group."""
    with store.tx() as db:
        row = db.execute('SELECT s.*, p.name AS project_name FROM updates s JOIN projects p ON p.id=s.project WHERE s.id=:update AND '
                         's.content IS NOT NULL AND EXISTS (SELECT 1 FROM members WHERE project=s.project AND user=coalesce(:user, '
                         'user))', {'update': update, 'user': user}).fetchone()
        paused = {pair[0] for pair in db.execute('SELECT pair FROM exchanges WHERE paused IS NOT NULL')}
    return {'project': row['project_name'], 'messages': row['messages'], 'content': json.loads(row['content']),
            'paused': paused} if row else None
