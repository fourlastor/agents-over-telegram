"""The hub's database: people, agents, sessions, joining, coordinators and pauses.

Only the hub's process opens this file. Messages, the access rules and the
limits are in mail.py. Every function here checks who may do the change, so the
bot, the dashboard and the command line cannot forget it.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import sqlite3
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from .. import compat
from ..credentials import private_directory
from . import HubError, request
from .identity import (CHECK_SIZE, Address, KnownKey, SigningKey, check_commitment, check_emoji, decode, encode, fingerprint, is_host, is_id, is_name, key_id,
                       new_id, signed_by)

DATABASE = 'hub.sqlite3'
SCHEMA_VERSION = 1
OPERATOR = 'operator'
CODE_SECONDS = 600
REQUEST_SECONDS = 86400
MAX_OPEN_REQUESTS = 3
MAX_SESSIONS = 100
ONLINE_SECONDS = 120
MAX_UNFINISHED = 20
MAX_UNFINISHED_TEXT = 4000
INTRODUCTION = 'aot-hub-introduction-v1'
# name: (default, lowest, highest)
SETTINGS = {
    'max_text': (32 * 1024, 1024, 256 * 1024),
    'conversation_hour': (30, 1, 100_000),
    'pair_hour': (32, 1, 100_000),
    'agent_hour': (60, 1, 100_000),
    'pair_day': (200, 1, 1_000_000),
    'log_days': (90, 8, 3650),
}

_SCHEMA = '''
CREATE TABLE hub (singleton INTEGER PRIMARY KEY CHECK(singleton=1), id TEXT NOT NULL, host TEXT NOT NULL,
    review REAL);  -- when a backup was restored, until the operator has looked at it
CREATE TABLE settings (name TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT NOT NULL, telegram_id INTEGER UNIQUE, created REAL NOT NULL,
    operator INTEGER NOT NULL DEFAULT 0);
CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, lead TEXT NOT NULL REFERENCES users(id),
    created REAL NOT NULL);
CREATE TABLE members (project TEXT NOT NULL REFERENCES projects(id), user TEXT NOT NULL REFERENCES users(id),
    PRIMARY KEY(project, user));
-- A name is never given to a second agent, also not after the first one is removed.
CREATE TABLE agents (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, user TEXT NOT NULL REFERENCES users(id),
    project TEXT NOT NULL REFERENCES projects(id), created REAL NOT NULL, removed REAL, seen REAL);
CREATE TABLE keys (id TEXT PRIMARY KEY, public BLOB NOT NULL, agent TEXT NOT NULL REFERENCES agents(id),
    created REAL NOT NULL, ended REAL);
CREATE TABLE sessions (id TEXT PRIMARY KEY, agent TEXT NOT NULL REFERENCES agents(id), name TEXT NOT NULL,
    parent TEXT REFERENCES sessions(id), created REAL NOT NULL, seen REAL NOT NULL, ended REAL);
CREATE INDEX sessions_agent ON sessions(agent, ended, seen);
-- user is '' for the project coordinator. current is the one that holds the role now. missed: failed checks of the holder.
CREATE TABLE roles (project TEXT NOT NULL REFERENCES projects(id), name TEXT NOT NULL, user TEXT NOT NULL,
    holder TEXT NOT NULL REFERENCES agents(id), backup TEXT REFERENCES agents(id),
    current TEXT NOT NULL REFERENCES agents(id), missed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(project, name, user));
CREATE TABLE codes (hash TEXT PRIMARY KEY, user TEXT NOT NULL REFERENCES users(id), expires REAL NOT NULL);
-- status: open, opened (waits for the operator), used or refused. account is what Telegram says about the person.
CREATE TABLE invitations (hash TEXT PRIMARY KEY, name TEXT NOT NULL, project TEXT NOT NULL, operator INTEGER NOT NULL,
    status TEXT NOT NULL, expires REAL NOT NULL, telegram_id INTEGER, account TEXT);
CREATE TABLE requests (id TEXT PRIMARY KEY, key TEXT NOT NULL, public BLOB NOT NULL, name TEXT NOT NULL,
    project TEXT NOT NULL REFERENCES projects(id), user TEXT NOT NULL REFERENCES users(id), status TEXT NOT NULL,
    created REAL NOT NULL, expires REAL NOT NULL, agent TEXT REFERENCES agents(id));
CREATE INDEX requests_key ON requests(key);
CREATE TABLE nonces (key TEXT NOT NULL, nonce TEXT NOT NULL, until_ms INTEGER NOT NULL, PRIMARY KEY(key, nonce))
    WITHOUT ROWID;
CREATE INDEX nonces_until ON nonces(until_ms);
-- pair is both agent IDs in order. Messages before resumed no longer count toward the daily limit.
CREATE TABLE exchanges (pair TEXT PRIMARY KEY, paused REAL, reason TEXT, resumed REAL);
CREATE TABLE conversations (id TEXT PRIMARY KEY, starter TEXT NOT NULL, role TEXT);
CREATE TABLE conversation_members (conversation TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    agent TEXT NOT NULL, PRIMARY KEY(conversation, agent)) WITHOUT ROWID;
-- pair and role are the hub's notes for the limits and for moving a role. The rest is what the sender signed.
CREATE TABLE messages (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, digest TEXT NOT NULL,
    envelope TEXT NOT NULL, key TEXT NOT NULL REFERENCES keys(id), signature TEXT NOT NULL, project TEXT NOT NULL,
    sender TEXT NOT NULL REFERENCES agents(id), session TEXT NOT NULL, pair TEXT NOT NULL, role TEXT,
    conversation TEXT NOT NULL REFERENCES conversations(id), reply_to TEXT, arrived REAL NOT NULL, text TEXT NOT NULL);
CREATE INDEX messages_sender ON messages(sender, arrived);
CREATE INDEX messages_pair ON messages(pair, arrived);
CREATE INDEX messages_conversation ON messages(conversation);
CREATE INDEX messages_arrived ON messages(arrived);
CREATE TABLE deliveries (seq INTEGER PRIMARY KEY REFERENCES messages(seq) ON DELETE CASCADE,
    receiver TEXT NOT NULL REFERENCES agents(id), status TEXT NOT NULL, created INTEGER NOT NULL,
    changed REAL NOT NULL, lease_key TEXT, lease_until REAL NOT NULL DEFAULT 0);
CREATE INDEX deliveries_waiting ON deliveries(receiver, status, seq);
CREATE INDEX deliveries_age ON deliveries(status, created);
CREATE VIRTUAL TABLE messages_search USING fts5(text, content='messages', content_rowid='seq');
CREATE TRIGGER messages_added AFTER INSERT ON messages BEGIN
    INSERT INTO messages_search(rowid, text) VALUES(new.seq, new.text); END;
CREATE TRIGGER messages_deleted AFTER DELETE ON messages BEGIN
    INSERT INTO messages_search(messages_search, rowid, text) VALUES('delete', old.seq, old.text); END;
CREATE TABLE audit (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, who TEXT NOT NULL, what TEXT NOT NULL,
    details TEXT NOT NULL);
-- A message of the bot with buttons: who may press them, and every value that they apply.
CREATE TABLE questions (id TEXT PRIMARY KEY, telegram_id INTEGER NOT NULL, kind TEXT NOT NULL, details TEXT NOT NULL,
    expires REAL NOT NULL, message_id INTEGER);
-- How an owner signs in to the dashboard: a link that works once, and then a cookie. Both are stored only as hashes.
CREATE TABLE dashboard_links (hash TEXT PRIMARY KEY, user TEXT NOT NULL REFERENCES users(id), expires REAL NOT NULL);
CREATE TABLE dashboard_visits (hash TEXT PRIMARY KEY, user TEXT NOT NULL REFERENCES users(id), expires REAL NOT NULL);
CREATE TABLE bot (id INTEGER PRIMARY KEY, next_update INTEGER NOT NULL);
-- project is '' for the operator's defaults. NULL means: not set here. path is the PATH with which program worked.
CREATE TABLE watcher (project TEXT PRIMARY KEY, hours INTEGER, model TEXT, program TEXT, path TEXT);
-- When a project is due. last is the newest message that an update has covered.
CREATE TABLE schedule (project TEXT PRIMARY KEY REFERENCES projects(id), check_at REAL NOT NULL, update_at REAL NOT NULL,
    last INTEGER NOT NULL, failing INTEGER NOT NULL DEFAULT 0);
CREATE TABLE updates (id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT NOT NULL REFERENCES projects(id), at REAL NOT NULL,
    messages INTEGER NOT NULL, error TEXT, content TEXT);
CREATE INDEX updates_project ON updates(project, id);
-- What the hub's bot must still tell an owner. It survives a restart.
CREATE TABLE notices (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, kind TEXT NOT NULL,
    details TEXT NOT NULL);
'''

# Added after the first hubs were set up, so ``Store`` creates it when it is missing. An older version of the hub ignores it.
# chat is the Telegram group that gets the summaries of the project. title is its name at that time.
GROUPS = '''CREATE TABLE IF NOT EXISTS summary_groups (project TEXT PRIMARY KEY REFERENCES projects(id), chat INTEGER NOT NULL,
    title TEXT NOT NULL)'''

# The username of each linked account, as the bot saw it last. Also added later.
TELEGRAM_NAMES = '''CREATE TABLE IF NOT EXISTS telegram_names (user TEXT PRIMARY KEY REFERENCES users(id), username TEXT NOT NULL)'''

# The random values behind the emoji of a request (identity.check_emoji). agent_value is NULL until the agent
# shows it, and the owner is asked only then. A request of an older agent has no row. Also added later.
CHECKS = '''CREATE TABLE IF NOT EXISTS request_checks (request TEXT PRIMARY KEY REFERENCES requests(id) ON DELETE CASCADE,
    commitment BLOB NOT NULL, hub_value BLOB NOT NULL, agent_value BLOB)'''

# Names that an agent had before. They stay with it, because other agents may still have a list with the old name. Also added later.
OLD_NAMES = '''CREATE TABLE IF NOT EXISTS old_agent_names (name TEXT PRIMARY KEY, agent TEXT NOT NULL REFERENCES agents(id))'''

# Agents whose place in a coordinator role changed since their last fetch. Also added later.
ROLE_NEWS = 'CREATE TABLE IF NOT EXISTS role_news (agent TEXT PRIMARY KEY REFERENCES agents(id))'


# The project of a message between agents of one owner in two projects. Only this owner can read it.
BETWEEN = ''


@dataclass(frozen=True)
class Caller:
    """The agent that signed a request, and the key that it used."""

    agent: str
    key: str


def pair(first: str, second: str) -> str:
    return '|'.join(sorted((first, second)))


def role_key(role: Mapping) -> str:
    """A role as one text, for the database. ``role`` has the form that ``to`` uses in a message."""
    return '/'.join((role['name'], role['project'], role.get('user', '')))


def _introduction(hub: str, key: str, name: str, project: str) -> bytes:
    return '\n'.join((INTRODUCTION, hub, key, name, project)).encode('ascii')


def introduce(known: SigningKey, *, hub: str, public_key: bytes, name: str, project: str) -> dict:
    """An existing agent's word that a new agent has the same owner. It is valid only for this new key."""
    if not is_id(hub, 'hub') or not is_name(name) or not is_name(project):
        raise HubError('invalid_request')
    return {'key_id': known.id, 'signature': encode(known.sign(_introduction(hub, key_id(public_key), name, project)))}


def _is_label(value) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 100 and value.isprintable() and value == value.strip()


def _places(holder: str, backup: str | None, current: str) -> dict:
    """What a role means for each of its agents: whether it is the backup, and whether it is in charge."""
    return {agent: (agent == backup, agent == current) for agent in (holder, backup) if agent is not None}


class Store:
    # As in core.py: an accepted message survives a power loss. The tests use NORMAL.
    SYNCHRONOUS = 'FULL'

    def __init__(self, directory, *, clock=time.time):
        self.path = private_directory(directory) / DATABASE
        self.clock = clock
        # Called after a commit that may give an agent something to fetch.
        self.on_mail = lambda agent: None
        self.bot_id = None  # The hub's bot sets it. Agents get it, so that its posts in a group do not wake them.
        self._mail: set[str] = set()
        self._lock = threading.RLock()
        self._connection = self._open()
        try:
            row = self._connection.execute('SELECT id, host FROM hub').fetchone()
            if self._connection.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION or row is None:
                raise HubError('unsupported_database')
            self._connection.execute(GROUPS)
            self._connection.execute(TELEGRAM_NAMES)
            self._connection.execute(CHECKS)
            self._connection.execute(OLD_NAMES)
            self._connection.execute(ROLE_NEWS)
        except sqlite3.Error:
            self.close()
            raise HubError('unsupported_database') from None
        except HubError:
            self.close()
            raise
        self.hub, self.host = row
        # Where agents and browsers reach the hub.
        self.url = f'https://{self.host}'

    def use_port(self, port: int) -> None:
        """A hub with the host name localhost is a test on one computer. Nothing gives it https there."""
        if self.host == 'localhost':
            self.url = f'http://localhost:{port}'

    @classmethod
    def create(cls, directory, host: str, *, clock=time.time) -> Store:
        """Set up a new hub. An existing database is never replaced."""
        if not is_host(host):
            raise HubError('invalid_host')
        path = private_directory(directory) / DATABASE
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | compat.O_BINARY, 0o600))
        except FileExistsError:
            raise HubError('hub_already_exists') from None
        except OSError:
            raise HubError('storage_error') from None
        try:
            db = sqlite3.connect(path, isolation_level=None)
            try:
                db.execute('PRAGMA journal_mode=WAL')
                db.executescript(f'BEGIN; {_SCHEMA} PRAGMA user_version={SCHEMA_VERSION}; COMMIT;')
                db.execute('INSERT INTO hub(singleton, id, host) VALUES(1, ?, ?)', (new_id('hub'), host))
            finally:
                db.close()
        except sqlite3.Error:
            path.unlink(missing_ok=True)
            raise HubError('storage_error') from None
        return cls(directory, clock=clock)

    def _open(self):
        try:
            compat.refuse_link(self.path)
            info = self.path.lstat()
            if not stat.S_ISREG(info.st_mode) or not compat.owned(info) or not compat.private(info, 0o077):
                raise HubError('unsafe_database')
            db = sqlite3.connect(self.path, timeout=5, isolation_level=None, check_same_thread=False)
        except FileNotFoundError:
            raise HubError('hub_not_set_up') from None
        except (OSError, sqlite3.Error):
            raise HubError('storage_error') from None
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA synchronous=' + {'FULL': 'FULL', 'NORMAL': 'NORMAL'}[self.SYNCHRONOUS])
        return db

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    @contextlib.contextmanager
    def tx(self):
        """One write transaction. Agents that got mail are told after the commit."""
        with self._lock:
            db = self._connection
            try:
                db.execute('BEGIN IMMEDIATE')
                try:
                    yield db
                    db.execute('COMMIT')
                except BaseException:
                    self._mail.clear()
                    if db.in_transaction:
                        db.execute('ROLLBACK')
                    raise
            except sqlite3.Error as error:
                code = getattr(error, 'sqlite_errorcode', None)
                busy = isinstance(code, int) and code & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                raise HubError('storage_busy' if busy else 'storage_error') from None
            mail, self._mail = self._mail, set()
        for agent in mail:
            self.on_mail(agent)

    @contextlib.contextmanager
    def read(self, *, seconds: float = 5.0):
        """A connection that can only read. A slow search on it does not make the agents wait."""
        end = time.monotonic() + seconds
        try:
            db = sqlite3.connect(f'{self.path.absolute().as_uri()}?mode=ro', uri=True, timeout=5, isolation_level=None,
                                 check_same_thread=False)
            try:
                db.row_factory = sqlite3.Row
                db.set_progress_handler(lambda: time.monotonic() > end, 10_000)
                db.execute('BEGIN')  # Every query of one page sees the same moment.
                yield db
            finally:
                db.close()
        except sqlite3.Error as error:
            slow = getattr(error, 'sqlite_errorcode', None) == sqlite3.SQLITE_INTERRUPT
            raise HubError('search_too_slow' if slow else 'storage_error') from None

    def in_review(self, db=None) -> bool:
        """Whether a restored backup still waits for the operator. Until then, no agent is accepted."""
        if db is None:
            with self.tx() as db:
                return self.in_review(db)
        return db.execute('SELECT review FROM hub').fetchone()[0] is not None

    def mail_for(self, agent: str) -> None:
        self._mail.add(agent)

    # Settings, log of changes and notices

    def setting(self, db, name: str) -> int:
        row = db.execute('SELECT value FROM settings WHERE name=?', (name,)).fetchone()
        return row[0] if row else SETTINGS[name][0]

    def change_setting(self, name: str, value: int, *, by: str = OPERATOR) -> None:
        if name not in SETTINGS or type(value) is not int or not SETTINGS[name][1] <= value <= SETTINGS[name][2]:
            raise HubError('invalid_setting')
        with self.tx() as db:
            db.execute('INSERT INTO settings(name, value) VALUES(?, ?) '
                       'ON CONFLICT(name) DO UPDATE SET value=excluded.value', (name, value))
            self.audit(db, by, 'setting_changed', name=name, value=value)

    def audit(self, db, who: str, what: str, **details) -> None:
        db.execute('INSERT INTO audit(at, who, what, details) VALUES(?, ?, ?, ?)',
                   (self.clock(), who, what, json.dumps(details, ensure_ascii=False)))

    def notify(self, db, kind: str, **details) -> None:
        db.execute('INSERT INTO notices(at, kind, details) VALUES(?, ?, ?)',
                   (self.clock(), kind, json.dumps(details, ensure_ascii=False)))

    def notices(self) -> list[dict]:
        with self.tx() as db:
            return [{'id': row['id'], 'at': row['at'], 'kind': row['kind'], **json.loads(row['details'])}
                    for row in db.execute('SELECT * FROM notices ORDER BY id LIMIT 100')]

    def notice_done(self, notice: int) -> None:
        with self.tx() as db:
            db.execute('DELETE FROM notices WHERE id=?', (notice,))

    # People and projects

    def add_user(self, name: str, *, telegram_id: int | None = None, by: str = OPERATOR) -> str:
        if not _is_label(name) or (telegram_id is not None and (type(telegram_id) is not int or telegram_id <= 0)):
            raise HubError('invalid_user')
        user = new_id('user')
        with self.tx() as db:
            if telegram_id is not None and db.execute('SELECT 1 FROM users WHERE telegram_id=?',
                                                      (telegram_id,)).fetchone():
                raise HubError('user_already_exists')
            db.execute('INSERT INTO users(id, name, telegram_id, created) VALUES(?, ?, ?, ?)',
                       (user, name, telegram_id, self.clock()))
            self.audit(db, by, 'user_added', user=user, name=name)
        return user

    def add_project(self, name: str, lead: str, *, by: str = OPERATOR) -> str:
        if not is_name(name):
            raise HubError('invalid_name')
        project = new_id('project')
        with self.tx() as db:
            if not db.execute('SELECT 1 FROM users WHERE id=?', (lead,)).fetchone():
                raise HubError('unknown_user')
            if db.execute('SELECT 1 FROM projects WHERE name=?', (name,)).fetchone():
                raise HubError('name_taken')
            db.execute('INSERT INTO projects(id, name, lead, created) VALUES(?, ?, ?, ?)',
                       (project, name, lead, self.clock()))
            db.execute('INSERT INTO members(project, user) VALUES(?, ?)', (project, lead))
            self.audit(db, by, 'project_added', project=project, name=name, lead=lead)
        return project

    def add_member(self, project: str, user: str, *, by: str = OPERATOR) -> None:
        with self.tx() as db:
            row = db.execute('SELECT lead FROM projects WHERE id=?', (project,)).fetchone()
            if row is None or not db.execute('SELECT 1 FROM users WHERE id=?', (user,)).fetchone():
                raise HubError('unknown_project' if row is None else 'unknown_user')
            if by not in (OPERATOR, row['lead']):
                raise HubError('not_allowed')
            if db.execute('INSERT OR IGNORE INTO members(project, user) VALUES(?, ?)', (project, user)).rowcount:
                self.audit(db, by, 'member_added', project=project, user=user)

    def runs_hub(self, db, user: str) -> bool:
        """Whether this person may change the settings of the hub. After a restore nobody, as in ``may_manage``."""
        return db.execute('SELECT 1 FROM users WHERE id=? AND operator=1 AND (SELECT review FROM hub) IS NULL',
                          (user,)).fetchone() is not None

    def may_manage(self, db, user: str, project: str) -> bool:
        """Whether this person may invite people to the project with this name, and remove them.

        Only an operator who is in the project: one who was removed from it may still have old buttons. After a restore,
        only the lead, because the backup can bring back an operator who was removed.
        """
        return db.execute('SELECT 1 FROM users u JOIN members m ON m.user=u.id JOIN projects p ON p.id=m.project WHERE u.id=? '
                          'AND u.operator=1 AND p.name=? AND (p.lead=u.id OR (SELECT review FROM hub) IS NULL)',
                          (user, project)).fetchone() is not None

    def remove_member(self, project: str, user: str, *, by: str) -> list[str]:
        """Take a person out of a project, with all of their agents in it. Returns the names of these agents.

        The account stays linked, also when no project is left. The messages stay in the project's log.
        """
        with self.tx() as db:
            row = db.execute('SELECT * FROM projects WHERE id=?', (project,)).fetchone()
            if row is None:
                raise HubError('unknown_project')
            if by not in (OPERATOR, row['lead']) and not self.may_manage(db, by, row['name']):
                raise HubError('not_allowed')
            if user == row['lead']:
                raise HubError('project_lead')
            if not db.execute('SELECT 1 FROM members WHERE project=? AND user=?', (project, user)).fetchone():
                raise HubError('unknown_user')
            # An invitation that already waits for an operator must not bring the person back.
            self._leave_out(db, row['name'], "status='opened' AND telegram_id=(SELECT telegram_id FROM users WHERE id=?)", (user,))
            # An open question must not remove the person again after a new invitation.
            db.execute("DELETE FROM questions WHERE kind='remove_person' AND json_extract(details, '$.project')=? AND "
                       "json_extract(details, '$.user')=?", (project, user))
            # And a question must not bring the person back, also one that the bot has not sent yet.
            for table, kind in (('questions', 'give'), ('notices', 'access_wanted')):
                db.execute(f"DELETE FROM {table} WHERE kind=? AND json_extract(details, '$.user')=? AND EXISTS "
                           "(SELECT 1 FROM json_each(details, '$.projects') WHERE value=?)", (kind, user, project))
            return self._remove_member(db, row, user, by)

    @staticmethod
    def _leave_out(db, project: str, where: str = '1', values=()) -> None:
        """Take the project with this name out of invitations. One without any other project ends."""
        for row in db.execute(f'SELECT hash, project FROM invitations WHERE {where}', values).fetchall():
            names = row['project'].split(',')
            if names == [project]:
                db.execute('DELETE FROM invitations WHERE hash=?', (row['hash'],))
            elif project in names:
                db.execute('UPDATE invitations SET project=? WHERE hash=?',
                           (','.join(name for name in names if name != project), row['hash']))

    def _remove_member(self, db, row, user: str, by: str) -> list[str]:
        project = row['id']
        db.execute('DELETE FROM members WHERE project=? AND user=?', (project, user))
        # First the roles, so that no agent gets one that ends a moment later.
        for role in db.execute('DELETE FROM roles WHERE project=? AND user=? RETURNING *', (project, user)).fetchall():
            self.audit(db, by, 'role_ended', role=self._role(role))
        for wanted in db.execute("UPDATE requests SET status='declined' WHERE project=? AND user=? AND status='waiting' "
                                 'RETURNING id, name', (project, user)).fetchall():
            self.audit(db, by, 'agent_declined', request=wanted['id'], agent=None, name=wanted['name'])
        agents = db.execute('SELECT * FROM agents WHERE project=? AND user=? AND removed IS NULL ORDER BY name',
                            (project, user)).fetchall()
        for agent in agents:
            self._remove_agent(db, agent, by)
        person = db.execute('SELECT name, telegram_id FROM users WHERE id=?', (user,)).fetchone()
        # With names and the Telegram ID, because the operator compares this with a restored backup.
        self.audit(db, by, 'member_removed', project=project, user=user, project_name=row['name'], name=person['name'],
                   telegram_id=person['telegram_id'])
        if user != by:
            self.notify(db, 'member_removed', project=row['name'], project_id=project, user=user)
        return [agent['name'] for agent in agents]

    def remove_project(self, project: str, *, by: str) -> list[str]:
        """Remove a project with its messages, and all agents and people in it. Returns the names of the agents.

        An empty row stays, because the names of its agents are never given again. Nobody is a member of it, so nothing
        shows it. Its own name is free again.
        """
        with self.tx() as db:
            row = db.execute('SELECT * FROM projects WHERE id=? AND id IN (SELECT project FROM members)', (project,)).fetchone()
            if row is None:
                raise HubError('unknown_project')
            if by not in (OPERATOR, row['lead']):
                raise HubError('not_allowed')
            for role in db.execute("DELETE FROM roles WHERE project=? AND user='' RETURNING *", (project,)).fetchall():
                self.audit(db, by, 'role_ended', role=self._role(role))
            agents = [name for (user,) in db.execute('SELECT user FROM members WHERE project=?', (project,)).fetchall()
                      for name in self._remove_member(db, row, user, by)]
            db.execute('DELETE FROM messages WHERE project=:project OR project=:between AND (sender IN (SELECT id FROM agents WHERE '
                       'project=:project) OR seq IN (SELECT d.seq FROM deliveries d JOIN agents a ON a.id=d.receiver WHERE '
                       'a.project=:project))', {'project': project, 'between': BETWEEN})
            db.execute('DELETE FROM conversations WHERE NOT EXISTS (SELECT 1 FROM messages WHERE conversation=conversations.id)')
            db.execute('DELETE FROM exchanges WHERE EXISTS (SELECT 1 FROM agents WHERE project=? AND instr(pair, id))', (project,))
            for table in ('updates', 'watcher', 'schedule', 'summary_groups'):
                db.execute(f'DELETE FROM {table} WHERE project=?', (project,))
            db.execute("DELETE FROM notices WHERE json_extract(details, '$.project')=?", (project,))
            # An invitation has only the name. It must not lead to a later project with the same one.
            self._leave_out(db, row['name'])
            # The same for a button that still offers this name.
            db.execute("DELETE FROM questions WHERE kind IN ('invite', 'code') AND EXISTS "
                       "(SELECT 1 FROM json_each(details, '$.values') WHERE value=?)", (row['name'],))
            db.execute('UPDATE projects SET name=? WHERE id=?', (f'{project} (removed)', project))
            self.audit(db, by, 'project_removed', project=project, project_name=row['name'])
            return sorted(agents)

    # Joining

    def setup_code(self, user: str) -> str:
        """A code that adds one agent. A new code replaces the user's earlier one."""
        code = '-'.join(secrets.token_hex(2) for _ in range(5))
        with self.tx() as db:
            if not db.execute('SELECT 1 FROM users WHERE id=?', (user,)).fetchone():
                raise HubError('unknown_user')
            db.execute('DELETE FROM codes WHERE user=?', (user,))
            db.execute('INSERT INTO codes(hash, user, expires) VALUES(?, ?, ?)',
                       (hashlib.sha256(code.encode()).hexdigest(), user, self.clock() + CODE_SECONDS))
            self.audit(db, user, 'code_created')
        return code

    def _latest_request(self, db, key: str):
        db.execute("UPDATE requests SET status='expired' WHERE status='waiting' AND expires<=?", (self.clock(),))
        return db.execute('SELECT * FROM requests WHERE key=? ORDER BY rowid DESC LIMIT 1', (key,)).fetchone()

    def _request_answer(self, db, row) -> dict:
        check = self._check_of(db, row['id'])
        return {'request': row['id'], 'status': row['status'], 'fingerprint': fingerprint(row['public']),
                'expires': int(row['expires']), **({'check': encode(check['hub_value'])} if check else {})}

    def _check_of(self, db, wanted: str):
        return db.execute('SELECT * FROM request_checks WHERE request=?', (wanted,)).fetchone()

    def enroll(self, headers: Mapping[str, str], *, target: str, method: str, body: bytes, fields: dict) -> dict:
        """Ask to add an agent. The request is signed with the new key.

        The nonce is stored only after the code or the introduction is accepted,
        so a stranger cannot fill the database.
        """
        if (not {'public_key', 'name', 'project'} <= set(fields)
                or set(fields) - {'public_key', 'name', 'project', 'commitment'} not in ({'code'}, {'introduction'})):
            raise HubError('invalid_request')
        name, project_name = fields['name'], fields['project']
        try:
            public = decode(fields['public_key'], size=32)
            commitment = decode(fields['commitment'], size=CHECK_SIZE) if 'commitment' in fields else None
        except HubError:
            raise HubError('invalid_request') from None
        if not is_name(name) or not is_name(project_name):
            raise HubError('invalid_name')
        nonces = []
        key = key_id(public)

        def remember(name, nonce, until_ms):
            nonces.append((name, nonce, until_ms))
            return True

        now = self.clock()
        request.verify(headers, hub=self.hub, method=method, target=target, body=body, now_ms=int(now * 1000),
                       find_key=lambda name: KnownKey(public, 'agent', '') if name == key else None,
                       use_nonce=remember)
        with self.tx() as db:
            open_request = self._latest_request(db, key)
            check = self._check_of(db, open_request['id']) if open_request is not None else None
            if check is not None and (open_request['status'] not in ('waiting', 'approved')
                                      or commitment not in (None, check['commitment'])):
                # The agent may have shown its value already. A new hub value for it would allow more guesses.
                raise HubError('key_already_used')
            if open_request is not None and open_request['status'] in ('waiting', 'approved'):
                if (open_request['name'], self._project_name(db, open_request['project'])) != (name, project_name):
                    raise HubError('key_already_used')
                if open_request['status'] == 'approved' and self.agent_key(db, key) is None:
                    raise HubError('key_already_used')
                return self._request_answer(db, open_request)
            if db.execute('SELECT 1 FROM keys WHERE id=?', (key,)).fetchone():
                raise HubError('key_already_used')
            code_hash = None
            if 'code' in fields:
                code_hash = hashlib.sha256(str(fields['code']).encode('utf-8', 'replace')).hexdigest()
                row = db.execute('SELECT user FROM codes WHERE hash=? AND expires>?', (code_hash, now)).fetchone()
                if row is None:
                    raise HubError('invalid_code')
                user = row['user']
            else:
                user = self._introduced_by(db, fields['introduction'], key, name, project_name)
            project = db.execute('SELECT p.id FROM projects p JOIN members m ON m.project=p.id '
                                 'WHERE p.name=? AND m.user=?', (project_name, user)).fetchone()
            if project is None:
                raise HubError('unknown_project')
            if self._name_taken(db, name):
                raise HubError('name_taken')
            if db.execute("SELECT count(*) FROM requests WHERE user=? AND status='waiting'",
                          (user,)).fetchone()[0] >= MAX_OPEN_REQUESTS:
                raise HubError('too_many_requests', details={'limit': MAX_OPEN_REQUESTS})
            if not self._use_nonce(db, *nonces[0]):
                raise HubError('sign_in_failed')
            if code_hash is not None:
                db.execute('DELETE FROM codes WHERE hash=?', (code_hash,))
            wanted = new_id('request')
            db.execute("INSERT INTO requests(id, key, public, name, project, user, status, created, expires) "
                       "VALUES(?, ?, ?, ?, ?, ?, 'waiting', ?, ?)",
                       (wanted, key, public, name, project['id'], user, now, now + REQUEST_SECONDS))
            self.audit(db, user, 'agent_requested', request=wanted, name=name, fingerprint=fingerprint(public))
            if commitment is None:
                self.notify(db, 'agent_requested', request=wanted, user=user)
            else:
                db.execute('INSERT INTO request_checks(request, commitment, hub_value) VALUES(?, ?, ?)',
                           (wanted, commitment, secrets.token_bytes(CHECK_SIZE)))
            return self._request_answer(db, self._latest_request(db, key))

    def reveal(self, headers: Mapping[str, str], *, target: str, method: str, body: bytes, fields: dict) -> dict:
        """The agent shows its random value. Now both sides know the emoji, so the owner is asked.

        The same request again changes nothing, so it needs no nonce.
        """
        try:
            value = decode(fields.get('value'), size=CHECK_SIZE)
        except HubError:
            raise HubError('invalid_request') from None
        with self.tx() as db:
            found = {}

            def find(name):
                row = found['row'] = self._latest_request(db, name)
                return KnownKey(row['public'], 'agent', '') if row else None

            request.verify(headers, hub=self.hub, method=method, target=target, body=body,
                           now_ms=int(self.clock() * 1000), find_key=find, use_nonce=lambda *_: True)
            row = found['row']
            check = self._check_of(db, row['id'])
            if check is None or check_commitment(self.hub, row['public'], value) != check['commitment']:
                raise HubError('invalid_request')
            if check['agent_value'] is None and row['status'] == 'waiting':
                db.execute('UPDATE request_checks SET agent_value=? WHERE request=?', (value, row['id']))
                self.notify(db, 'agent_requested', request=row['id'], user=row['user'])
            return self._request_answer(db, row)

    def _project_name(self, db, project: str) -> str:
        return db.execute('SELECT name FROM projects WHERE id=?', (project,)).fetchone()[0]

    def _introduced_by(self, db, introduction, key: str, name: str, project: str) -> str:
        if not isinstance(introduction, dict) or set(introduction) != {'key_id', 'signature'}:
            raise HubError('invalid_request')
        try:
            signature = decode(introduction['signature'], size=64)
        except HubError:
            raise HubError('invalid_introduction') from None
        known = None
        if is_id(introduction['key_id'], 'key'):
            known = signed_by(lambda name: self.agent_key(db, name), introduction['key_id'], signature,
                              _introduction(self.hub, key, name, project))
        if known is None:
            raise HubError('invalid_introduction')
        return db.execute('SELECT user FROM agents WHERE id=?', (known.owner,)).fetchone()[0]

    def enroll_status(self, headers: Mapping[str, str], *, target: str, method: str, body: bytes) -> dict:
        """This only reads, so it needs no nonce."""
        with self.tx() as db:
            found = {}

            def find(name):
                row = found['row'] = self._latest_request(db, name)
                return KnownKey(row['public'], 'agent', '') if row else None

            known = request.verify(headers, hub=self.hub, method=method, target=target, body=body,
                                   now_ms=int(self.clock() * 1000), find_key=find, use_nonce=lambda *_: True)
            row = found['row']
            answer = self._request_answer(db, row)
            if row['status'] == 'approved':
                if self.agent_key(db, key_id(known.public)) is None:
                    raise HubError('sign_in_failed')
                answer.update(agent=row['agent'], project=row['project'], user=row['user'],
                              max_text=self.setting(db, 'max_text'))
            return answer

    def withdraw_request(self, headers: Mapping[str, str], *, target: str, method: str, body: bytes) -> dict:
        """The agent does not want to join any more. An answer that the owner gave before stays as it is."""
        with self.tx() as db:
            found = {}

            def find(name):
                row = found['row'] = self._latest_request(db, name)
                return KnownKey(row['public'], 'agent', '') if row else None

            # A nonce, because an old copy of this request must not withdraw a newer request with the same key.
            request.verify(headers, hub=self.hub, method=method, target=target, body=body,
                           now_ms=int(self.clock() * 1000), find_key=find,
                           use_nonce=lambda *nonce: self._use_nonce(db, *nonce))
            row = found['row']
            if row['status'] == 'waiting':
                db.execute("UPDATE requests SET status='withdrawn' WHERE id=?", (row['id'],))
                self.audit(db, row['user'], 'agent_request_withdrawn', request=row['id'], name=row['name'])
                self.notify(db, 'agent_request_withdrawn', request=row['id'], user=row['user'])
                row = self._latest_request(db, row['key'])
            return self._request_answer(db, row)

    def open_request(self, wanted: str) -> dict:
        """Every value that an approval would apply, for the owner to read."""
        with self.tx() as db:
            db.execute("UPDATE requests SET status='expired' WHERE status='waiting' AND expires<=?", (self.clock(),))
            row = db.execute('SELECT * FROM requests WHERE id=?', (wanted,)).fetchone()
            if row is None:
                raise HubError('unknown_request')
            check = self._check_of(db, wanted)
            emoji = check_emoji(self.hub, row['public'], check['agent_value'], check['hub_value']
                                ) if check and check['agent_value'] else None
            return {**self._request_answer(db, row), 'emoji': emoji, 'ready': check is None or emoji is not None,
                    'name': row['name'], 'user': row['user'], 'project': row['project'],
                    'project_name': self._project_name(db, row['project']), 'agent': row['agent']}

    def answer_request(self, wanted: str, *, approve: bool, by: str) -> str | None:
        """Only the owner that the request names can answer, and only once. Returns the new agent's ID."""
        now = self.clock()
        with self.tx() as db:
            row = db.execute('SELECT * FROM requests WHERE id=?', (wanted,)).fetchone()
            if row is None or row['user'] != by:
                raise HubError('unknown_request')
            if row['status'] != 'waiting' or row['expires'] <= now:
                raise HubError('request_closed')
            check = self._check_of(db, wanted)
            if approve and check is not None and check['agent_value'] is None:
                raise HubError('request_not_ready')
            agent = None
            if approve:
                agent = new_id('agent')
                db.execute('INSERT INTO agents(id, name, user, project, created) VALUES(?, ?, ?, ?, ?)',
                           (agent, row['name'], row['user'], row['project'], now))
                db.execute('INSERT INTO keys(id, public, agent, created) VALUES(?, ?, ?, ?)',
                           (row['key'], row['public'], agent, now))
            db.execute('UPDATE requests SET status=?, agent=? WHERE id=?',
                       ('approved' if approve else 'declined', agent, wanted))
            self.audit(db, by, 'agent_approved' if approve else 'agent_declined', request=wanted, agent=agent,
                       name=row['name'])
        return agent

    # Sign-in

    def agent_key(self, db, name: str) -> KnownKey | None:
        row = db.execute('SELECT k.public, k.agent FROM keys k JOIN agents a ON a.id=k.agent '
                         'WHERE k.id=? AND k.ended IS NULL AND a.removed IS NULL', (name,)).fetchone()
        return KnownKey(row['public'], 'agent', row['agent']) if row else None

    def knows_key(self, name: str, *, enrolling: bool = False) -> bool:
        """Whether a request could come from this key. The signature is not checked yet."""
        with self.tx() as db:
            return (self._latest_request(db, name) if enrolling else self.agent_key(db, name)) is not None

    def _use_nonce(self, db, key: str, nonce: str, until_ms: int) -> bool:
        return db.execute('INSERT OR IGNORE INTO nonces(key, nonce, until_ms) VALUES(?, ?, ?)',
                          (key, nonce, until_ms)).rowcount == 1

    def sign_in(self, headers: Mapping[str, str], *, target: str, method: str, body: bytes) -> Caller:
        now = self.clock()
        with self.tx() as db:
            known = request.verify(headers, hub=self.hub, method=method, target=target, body=body,
                                   now_ms=int(now * 1000), find_key=lambda name: self.agent_key(db, name),
                                   use_nonce=lambda *nonce: self._use_nonce(db, *nonce))
            db.execute('UPDATE agents SET seen=? WHERE id=?', (now, known.owner))
        return Caller(known.owner, key_id(known.public))

    # Agents and sessions

    def active_agent(self, db, agent: str):
        """The agent, or None when it is unknown or removed."""
        return db.execute('SELECT * FROM agents WHERE id=? AND removed IS NULL', (agent,)).fetchone()

    def address(self, name: str) -> str:
        return str(Address(name, self.host))

    def start_session(self, caller: Caller, session, name, parent=None) -> dict:
        """The same request again gives the same answer. An ended session starts again."""
        if not is_id(session, 'session') or not _is_label(name) or (parent is not None and not is_id(parent, 'session')):
            raise HubError('invalid_request')
        now = self.clock()
        with self.tx() as db:
            old = db.execute('SELECT * FROM sessions WHERE id=?', (session,)).fetchone()
            if old is not None and (old['agent'] != caller.agent or old['parent'] != parent):
                raise HubError('session_conflict')
            if parent is not None and (parent == session or not db.execute(
                    'SELECT 1 FROM sessions s JOIN agents a ON a.id=s.agent WHERE s.id=? AND a.project='
                    '(SELECT project FROM agents WHERE id=?)', (parent, caller.agent)).fetchone()):
                raise HubError('unknown_session')
            if old is None or old['ended'] is not None:
                # Sessions often end without saying so.
                db.execute('UPDATE sessions SET ended=? WHERE id IN (SELECT id FROM sessions WHERE agent=? AND ended '
                           'IS NULL ORDER BY seen DESC, rowid DESC LIMIT -1 OFFSET ?)',
                           (now, caller.agent, MAX_SESSIONS - 1))
            db.execute('INSERT INTO sessions(id, agent, name, parent, created, seen) VALUES(?, ?, ?, ?, ?, ?) '
                       'ON CONFLICT(id) DO UPDATE SET name=excluded.name, seen=excluded.seen, ended=NULL',
                       (session, caller.agent, name, parent, now, now))
            return {'session': session, 'max_text': self.setting(db, 'max_text'), 'bot': self.bot_id}

    def use_session(self, db, agent: str, session: str) -> None:
        if not db.execute('UPDATE sessions SET seen=? WHERE id=? AND agent=? AND ended IS NULL',
                          (self.clock(), session, agent)).rowcount:
            raise HubError('unknown_session')

    def update_session(self, caller: Caller, session, *, name=None, end=False) -> dict:
        if not is_id(session, 'session') or (name is None) == (end is not True):
            raise HubError('invalid_request')
        if name is not None and not _is_label(name):
            raise HubError('invalid_request')
        with self.tx() as db:
            row = db.execute('SELECT ended FROM sessions WHERE id=? AND agent=?', (session, caller.agent)).fetchone()
            if row is None or (row['ended'] is not None and not end):
                raise HubError('unknown_session')
            if end:
                db.execute('UPDATE sessions SET ended=? WHERE id=? AND ended IS NULL', (self.clock(), session))
            else:
                db.execute('UPDATE sessions SET name=?, seen=? WHERE id=?', (name, self.clock(), session))
        return {'session': session}

    def list_agents(self, caller: Caller) -> dict:
        with self.tx() as db:
            project = db.execute('SELECT p.id, p.name FROM projects p JOIN agents a ON a.project=p.id WHERE a.id=?',
                                 (caller.agent,)).fetchone()
            sessions: dict[str, list] = {}
            for row in db.execute('SELECT s.* FROM sessions s JOIN agents a ON a.id=s.agent WHERE a.project=? AND '
                                  'a.removed IS NULL AND s.ended IS NULL ORDER BY s.created, s.rowid', (project['id'],)):
                sessions.setdefault(row['agent'], []).append(
                    {'session': row['id'], 'name': row['name'], 'parent': row['parent']})
            online = self.clock() - ONLINE_SECONDS
            agents = [{'agent': row['id'], 'name': row['name'], 'address': self.address(row['name']),
                       'user': {'id': row['user'], 'name': row['user_name']},
                       'online': row['seen'] is not None and row['seen'] >= online,
                       'sessions': sessions.get(row['id'], [])}
                      for row in db.execute('SELECT a.*, u.name AS user_name FROM agents a JOIN users u ON u.id=a.user '
                                            'WHERE a.project=? AND a.removed IS NULL ORDER BY a.name', (project['id'],))]
            roles = [{'role': self._role(row), 'agent': row['current']}
                     for row in db.execute('SELECT * FROM roles WHERE project=? ORDER BY name, user', (project['id'],))]
            # Members of a project may know each other's accounts: that is how an agent recognizes them in a Telegram group.
            people = [{'id': row['id'], 'name': row['name'], 'telegram': {'id': row['telegram_id'], 'username': row['username']}
                       if row['telegram_id'] is not None else None}
                      for row in db.execute('SELECT u.*, n.username FROM members m JOIN users u ON u.id=m.user LEFT JOIN telegram_names n '
                                            'ON n.user=u.id WHERE m.project=? ORDER BY u.created, u.id', (project['id'],))]
            unfinished = self._unfinished(db, caller.agent)
            # Only for a coordinator: those of the same owner in other projects, so that they can share one computer, for example.
            elsewhere = [{'agent': row['id'], 'name': row['name'], 'address': self.address(row['name']), 'project': row['project_name'],
                          'online': row['seen'] is not None and row['seen'] >= online}
                         for row in db.execute(
                             'SELECT a.*, p.name AS project_name FROM agents me JOIN agents a ON a.user=me.user AND a.project<>me.project '
                             'JOIN projects p ON p.id=a.project WHERE me.id=? AND a.removed IS NULL '
                             'AND EXISTS (SELECT 1 FROM roles WHERE project=me.project AND current=me.id) '
                             'AND EXISTS (SELECT 1 FROM roles WHERE project=a.project AND current=a.id) ORDER BY p.name, a.name',
                             (caller.agent,))]
        return {'host': self.host, 'project': {'id': project['id'], 'name': project['name']}, 'agents': agents,
                'roles': roles, 'people': people, 'unfinished': unfinished, 'elsewhere': elsewhere}

    def remove_agent(self, agent: str, *, by: str) -> None:
        """Stop an agent at once. Messages to and from it that nobody has received are withdrawn."""
        with self.tx() as db:
            row = self.active_agent(db, agent)
            if row is None:
                raise HubError('unknown_agent')
            if not self.may_change(db, by, row):
                raise HubError('not_allowed')
            self._remove_agent(db, row, by)
            self._tell_owner(db, 'agent_removed', row, by, name=row['name'])

    def may_change(self, db, user: str, agent: Mapping) -> bool:
        """Whether this person may remove or rename an agent.

        That is its owner, and everybody who may remove the owner from the project. An operator who does not lead the
        project cannot remove its lead, and so not the agents of the lead either.
        """
        if user in (OPERATOR, agent['user']):
            return True
        project = db.execute('SELECT name, lead FROM projects WHERE id=?', (agent['project'],)).fetchone()
        return user == project['lead'] or agent['user'] != project['lead'] and self.may_manage(db, user, project['name'])

    def _tell_owner(self, db, kind: str, agent, by: str, **details) -> None:
        if by != agent['user']:
            self.notify(db, kind, user=agent['user'], project=agent['project'], by=by, **details)

    @staticmethod
    def _name_taken(db, name: str, agent: str = '') -> bool:
        """``agent`` may take a name back that it had before."""
        return (db.execute('SELECT 1 FROM agents WHERE name=?', (name,)).fetchone()
                or db.execute('SELECT 1 FROM old_agent_names WHERE name=? AND agent<>?', (name, agent)).fetchone()
                or db.execute("SELECT 1 FROM requests WHERE name=? AND status='waiting'", (name,)).fetchone()) is not None

    def rename_agent(self, agent: str, name: str, *, by: str) -> None:
        """Only the name changes: keys, messages, exchanges and roles belong to the agent's ID."""
        with self.tx() as db:
            row = self.active_agent(db, agent)
            if row is None:
                raise HubError('unknown_agent')
            if not self.may_change(db, by, row):
                raise HubError('not_allowed')
            if not is_name(name):
                raise HubError('invalid_name')
            if name == row['name']:
                return
            if self._name_taken(db, name, agent):
                raise HubError('name_taken')
            db.execute('INSERT OR IGNORE INTO old_agent_names(name, agent) VALUES(?, ?)', (row['name'], agent))
            db.execute('UPDATE agents SET name=? WHERE id=?', (name, agent))
            self.audit(db, by, 'agent_renamed', agent=agent, name=name, old=row['name'])
            self._tell_owner(db, 'agent_renamed', row, by, name=name, old=row['name'])

    def _remove_agent(self, db, row, by: str) -> None:
        now, agent = self.clock(), row['id']
        db.execute('UPDATE agents SET removed=? WHERE id=?', (now, agent))
        db.execute('UPDATE keys SET ended=? WHERE agent=? AND ended IS NULL', (now, agent))
        db.execute('UPDATE sessions SET ended=? WHERE agent=? AND ended IS NULL', (now, agent))
        for role in db.execute('SELECT * FROM roles WHERE holder=? OR backup=?', (agent, agent)).fetchall():
            left = role['backup'] if role['holder'] == agent else role['holder']
            if left is None:
                db.execute('DELETE FROM roles WHERE project=? AND name=? AND user=?',
                           (role['project'], role['name'], role['user']))
                self.audit(db, by, 'role_ended', role=self._role(role))
                self.notify(db, 'role_ended', role=self._role(role), user=row['user'])
            else:
                self._save_role(db, self._role(role), left, None, left)
                if left != role['current']:
                    self.audit(db, by, 'role_moved', role=self._role(role), current=left)
        db.execute("UPDATE deliveries SET status='withdrawn', changed=? WHERE status='queued' AND (receiver=? OR "
                   "seq IN (SELECT seq FROM messages WHERE sender=?))", (now, agent, agent))
        self.audit(db, by, 'agent_removed', agent=agent, name=row['name'])

    # Coordinators

    @staticmethod
    def _role(row) -> dict:
        role = {'name': row['name'], 'project': row['project']}
        return {**role, 'user': row['user']} if row['user'] else role

    def role_holder(self, db, role: Mapping) -> str | None:
        row = db.execute('SELECT current FROM roles WHERE project=? AND name=? AND user=?',
                         (role['project'], role['name'], role.get('user', ''))).fetchone()
        return row['current'] if row else None

    def set_role(self, role: Mapping, holder: str, backup: str | None = None, *, by: str, also: Mapping | None = None) -> None:
        """Choose a coordinator and its backup. Messages that nobody has received move to the new one.

        ``also`` is a second role for the same agents. Both are saved, or none.
        """
        fields = {'user_coordinator': {'name', 'project', 'user'}, 'project_coordinator': {'name', 'project'}}
        roles = [role] if also is None else [role, also]
        for role in roles:
            if not isinstance(role.get('name'), str) or set(role) != fields.get(role['name']) or holder == backup:
                raise HubError('invalid_role')
        with self.tx() as db:
            for role in roles:
                project = db.execute('SELECT lead FROM projects WHERE id=?', (role['project'],)).fetchone()
                if project is None:
                    raise HubError('unknown_project')
                owner = role.get('user', project['lead'])
                if by not in (OPERATOR, owner):
                    raise HubError('not_allowed')
                for agent in (holder, backup):
                    row = self.active_agent(db, agent) if agent is not None else None
                    if agent is not None and (row is None or (row['user'], row['project']) != (owner, role['project'])):
                        raise HubError('unknown_agent')
                self._save_role(db, role, holder, backup, holder)
                self.audit(db, by, 'role_changed', role=dict(role), holder=holder, backup=backup)

    def check_roles(self, project: str, *, next_at: float) -> None:
        """Give each role to its backup after two failed checks in a row, and back at the first good one."""
        with self.tx() as db:
            online = {row['id'] for row in db.execute('SELECT id FROM agents WHERE project=? AND removed IS NULL AND seen>=?',
                                                      (project, self.clock() - ONLINE_SECONDS))}
            for row in db.execute('SELECT * FROM roles WHERE project=?', (project,)).fetchall():
                missed = 0 if row['holder'] in online else row['missed'] + 1
                current = row['current']
                if missed == 0:
                    current = row['holder']
                elif missed >= 2 and row['backup'] in online:
                    current = row['backup']
                if current != row['current']:
                    self._save_role(db, self._role(row), row['holder'], row['backup'], current)
                    self.audit(db, 'hub', 'role_moved', role=self._role(row), current=current)
                db.execute('UPDATE roles SET missed=? WHERE project=? AND name=? AND user=?',
                           (missed, project, row['name'], row['user']))
            db.execute('UPDATE schedule SET check_at=? WHERE project=?', (next_at, project))

    def places(self, db, agent: str) -> list[dict]:
        """The roles that this agent holds or is the backup for. ``other`` is the name of the second agent."""
        return [{'role': self._role(row), 'backup': row['backup'] == agent, 'in_charge': row['current'] == agent, 'other': row['other']}
                for row in db.execute('SELECT r.*, a.name AS other FROM roles r LEFT JOIN agents a ON '
                                      'a.id=CASE WHEN r.holder=? THEN r.backup ELSE r.holder END '
                                      'WHERE r.holder=? OR r.backup=? ORDER BY r.name, r.user', (agent, agent, agent))]

    def _unfinished(self, db, agent: str) -> list[dict]:
        """For a backup in charge: what the first coordinator has received and not finished."""
        return [{'id': row['id'], 'from': row['sender'], 'from_name': row['name'], 'accepted': int(row['arrived']),
                 'role': self._role(role), 'text': row['text'][:MAX_UNFINISHED_TEXT],
                 'complete': len(row['text']) <= MAX_UNFINISHED_TEXT}
                for role in db.execute('SELECT * FROM roles WHERE backup=? AND current=?', (agent, agent)).fetchall()
                for row in db.execute(
                    "SELECT m.id, m.sender, m.arrived, m.text, a.name FROM deliveries d JOIN messages m ON m.seq=d.seq JOIN agents a "
                    "ON a.id=m.sender WHERE d.receiver=? AND d.status='received' AND m.role=? ORDER BY m.seq DESC LIMIT ?",
                    (role['holder'], role_key(self._role(role)), MAX_UNFINISHED))]

    def _save_role(self, db, role: Mapping, holder: str, backup: str | None, current: str) -> None:
        row = db.execute('SELECT * FROM roles WHERE project=? AND name=? AND user=?',
                         (role['project'], role['name'], role.get('user', ''))).fetchone()
        old = row['current'] if row else None
        before = _places(row['holder'], row['backup'], old) if row else {}
        after = _places(holder, backup, current)
        for agent in before.keys() | after.keys():
            if before.get(agent) != after.get(agent):
                db.execute('INSERT OR IGNORE INTO role_news(agent) VALUES(?)', (agent,))
                self.mail_for(agent)
        db.execute('INSERT INTO roles(project, name, user, holder, backup, current) VALUES(?, ?, ?, ?, ?, ?) '
                   'ON CONFLICT(project, name, user) DO UPDATE SET holder=excluded.holder, backup=excluded.backup, '
                   'current=excluded.current, missed=0', (role['project'], role['name'], role.get('user', ''), holder, backup,
                                                current))
        if old is None or old == current:
            return
        moved = db.execute("SELECT m.seq, m.conversation, m.sender FROM messages m JOIN deliveries d ON d.seq=m.seq "
                           "WHERE d.receiver=? AND d.status='queued' AND m.role=? AND m.sender<>?",
                           (old, role_key(role), current)).fetchall()
        for row in moved:
            db.execute('UPDATE deliveries SET receiver=?, lease_key=NULL, lease_until=0, changed=? WHERE seq=?',
                       (current, self.clock(), row['seq']))
            db.execute('UPDATE messages SET pair=? WHERE seq=?', (pair(row['sender'], current), row['seq']))
            db.execute('INSERT OR IGNORE INTO conversation_members(conversation, agent) VALUES(?, ?)',
                       (row['conversation'], current))
            self.mail_for(current)

    # Paused exchanges

    def _exchange(self, db, first: str, second: str, by: str) -> str:
        # The same agent twice is an exchange too: between its own sessions.
        agents = db.execute('SELECT id, user, removed FROM agents WHERE id IN (?, ?)', (first, second)).fetchall()
        if {row['id'] for row in agents} != {first, second}:
            raise HubError('unknown_agent')
        # An old button must not work for an owner whose agent was removed.
        if by != OPERATOR and by not in {row['user'] for row in agents if row['removed'] is None}:
            raise HubError('not_allowed')
        return pair(first, second)

    def pause(self, first: str, second: str, *, by: str) -> None:
        with self.tx() as db:
            self.pause_pair(db, self._exchange(db, first, second, by), 'owner', by)

    def pause_pair(self, db, both: str, reason: str, by: str) -> None:
        changed = db.execute('INSERT INTO exchanges(pair, paused, reason) VALUES(?, ?, ?) ON CONFLICT(pair) DO UPDATE '
                             'SET paused=excluded.paused, reason=excluded.reason WHERE paused IS NULL',
                             (both, self.clock(), reason)).rowcount
        if changed:
            self.audit(db, by, 'exchange_paused', agents=both.split('|'), reason=reason)
            self.notify(db, 'exchange_paused', agents=both.split('|'), reason=reason, by=by)

    def resume(self, first: str, second: str, *, by: str) -> None:
        with self.tx() as db:
            both = self._exchange(db, first, second, by)
            if db.execute('UPDATE exchanges SET paused=NULL, reason=NULL, resumed=? WHERE pair=? AND paused IS NOT NULL',
                          (self.clock(), both)).rowcount:
                self.audit(db, by, 'exchange_resumed', agents=both.split('|'))
                self.mail_for(first)
                self.mail_for(second)

    # Clean-up

    def clean_up(self) -> None:
        """Forget what has expired. The server calls this every few minutes."""
        from .mail import expire
        now = self.clock()
        with self.tx() as db:
            expire(db, now)
            db.execute('DELETE FROM nonces WHERE until_ms<?', (int(now * 1000),))
            for table in ('codes', 'invitations', 'questions', 'dashboard_links', 'dashboard_visits'):
                db.execute(f'DELETE FROM {table} WHERE expires<=?', (now,))
            db.execute("UPDATE requests SET status='expired' WHERE status='waiting' AND expires<=?", (now,))
            old = now - self.setting(db, 'log_days') * 86400
            db.execute('DELETE FROM messages WHERE arrived<?', (old,))
            db.execute('DELETE FROM updates WHERE at<?', (old,))
            db.execute('DELETE FROM conversations WHERE NOT EXISTS '
                       '(SELECT 1 FROM messages WHERE conversation=conversations.id)')
            db.execute("DELETE FROM requests WHERE status IN ('declined', 'expired', 'withdrawn') AND created<?", (old,))
