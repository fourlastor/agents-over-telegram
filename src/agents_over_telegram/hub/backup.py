"""Daily copies of the hub's database, and how to go back to one (issue #186).

An old copy can bring back an agent, a role or an exchange that was removed or
paused later. So after a restore the hub accepts no agent until the operator
has looked at them in the hub's own terminal.
"""
from __future__ import annotations

import calendar
import contextlib
import json
import os
import re
import sqlite3
import time
from pathlib import Path

from .. import compat
from ..credentials import private_directory
from . import HubError
from .store import CHECKS, DATABASE, GROUPS, OLD_NAMES, OPERATOR, SCHEMA_VERSION, TELEGRAM_NAMES, Store

FOLDER = 'backups'
LOCK = 'hub.lock'
DAY = 86400
# A message that the hub deleted can stay in a copy for this long.
KEEP_SECONDS = 7 * DAY
_NAME = re.compile(r'(?:hub|replaced)-([0-9]{8}-[0-9]{6})\.sqlite3')
_SIDE_FILES = ('-wal', '-shm', '-journal')
# These could let somebody in, or ask an old question again. Somebody else can have an old username by now.
_FORGET = ('telegram_names', 'summary_groups', 'codes', 'invitations', 'questions', 'notices', 'dashboard_links', 'dashboard_visits')


def _stamp(now: float) -> str:
    return time.strftime('%Y%m%d-%H%M%S', time.gmtime(now))


def _made(path: Path) -> float:
    try:
        return calendar.timegm(time.strptime(_NAME.fullmatch(path.name).group(1), '%Y%m%d-%H%M%S'))
    except ValueError:
        return 0.0


def files(directory) -> list[Path]:
    """Every copy, the oldest first. The names contain the time in UTC."""
    try:
        found = [path for path in (Path(directory) / FOLDER).iterdir() if _NAME.fullmatch(path.name)]
    except FileNotFoundError:
        return []
    except OSError:
        raise HubError('storage_error') from None
    return sorted(found, key=lambda path: (_made(path), path.name))


def _daily(directory) -> list[Path]:
    return [path for path in files(directory) if path.name.startswith('hub-')]


def due(directory, now: float) -> bool:
    copies = _daily(directory)
    # A copy "from the future" means that the clock was wrong, so it says nothing.
    return not copies or not 0 <= now - _made(copies[-1]) < DAY


def _clear(path: Path) -> None:
    """Delete a work file and what SQLite left next to it. An old journal would be applied to a new file."""
    # The journal goes first: when this stops halfway, no journal is left without its own file.
    for name in (*_SIDE_FILES, ''):
        path.with_name(path.name + name).unlink(missing_ok=True)


def _copy(source: Path, target: Path) -> None:
    """A complete copy at one moment, also while the hub writes. The file appears only when it is complete."""
    part = target.with_name(target.name + '.part')
    _clear(part)
    os.close(os.open(part, os.O_CREAT | os.O_EXCL | os.O_RDWR | compat.O_BINARY, 0o600))
    try:
        with contextlib.closing(sqlite3.connect(f'{source.absolute().as_uri()}?mode=ro', uri=True, timeout=30)) as old, \
                contextlib.closing(sqlite3.connect(part, isolation_level=None)) as new:
            old.backup(new)
            new.execute('PRAGMA journal_mode=DELETE')
            _check(new)
        with open(part, 'rb+') as stream:
            os.fsync(stream.fileno())
        os.replace(part, target)
    finally:
        with contextlib.suppress(OSError):
            _clear(part)


def _check(db) -> None:
    if [row[0] for row in db.execute('PRAGMA quick_check')] != ['ok']:
        raise HubError('backup_damaged')
    if db.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION:
        raise HubError('unsupported_database')
    if db.execute('SELECT 1 FROM hub').fetchone() is None:
        raise HubError('backup_damaged')


def make(directory, now: float) -> Path:
    """Copy the database, then delete copies that are too old. The newest one always stays."""
    folder = private_directory(Path(directory) / FOLDER)
    target = folder / f'hub-{_stamp(now)}.sqlite3'
    if not target.exists():
        try:
            _copy(Path(directory) / DATABASE, target)
        except (sqlite3.Error, OSError):
            raise HubError('backup_failed') from None
    for path in files(directory):
        if path != target and now - _made(path) >= KEEP_SECONDS:
            for name in ('', *_SIDE_FILES):
                with contextlib.suppress(OSError):
                    path.with_name(path.name + name).unlink(missing_ok=True)
    return target


# --- Only one process ----------------------------------------------------------

@contextlib.contextmanager
def alone(directory):
    """Hold the hub's lock. The hub holds it while it runs, so a restore cannot replace a database in use."""
    try:
        file = os.open(private_directory(directory) / LOCK, os.O_RDWR | os.O_CREAT | compat.O_CLOEXEC, 0o600)
    except OSError:
        raise HubError('storage_error') from None
    try:
        try:
            compat.lock(file)
        except OSError:
            raise HubError('hub_is_running') from None
        yield
    finally:
        os.close(file)


# --- Restore -------------------------------------------------------------------

def restore(directory, source, now: float) -> dict:
    """Put a copy in place of the database. The caller holds the lock. The replaced database is kept as a copy."""
    directory, source = private_directory(directory), Path(source)
    current, new = directory / DATABASE, directory / (DATABASE + '.new')
    if not source.is_file():
        raise HubError('backup_not_found')
    try:
        _clear(new)
        _copy(source, new)
        with contextlib.closing(sqlite3.connect(new, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            changes = _changes_since(current, db)
            db.execute('BEGIN')
            for table in (GROUPS, TELEGRAM_NAMES, CHECKS, OLD_NAMES):  # The backup can be older than these tables.
                db.execute(table)
            for table in _FORGET:
                db.execute(f'DELETE FROM {table}')
            db.execute("UPDATE requests SET status='expired' WHERE status='waiting'")
            db.execute('UPDATE hub SET review=?', (now,))
            db.execute('INSERT INTO audit(at, who, what, details) VALUES(?, ?, ?, ?)',
                       (now, OPERATOR, 'restored', json.dumps({'from': source.name})))
            db.execute('COMMIT')
            db.execute('PRAGMA journal_mode=WAL')
        # The finished file, before it replaces anything.
        with contextlib.closing(sqlite3.connect(new, isolation_level=None)) as db:
            _check(db)
        for name in _SIDE_FILES:
            new.with_name(new.name + name).unlink(missing_ok=True)
        kept = _set_aside(directory, current, now)
        os.replace(new, current)
    except sqlite3.Error:
        raise HubError('backup_damaged') from None
    except OSError:
        raise HubError('storage_error') from None
    finally:
        with contextlib.suppress(OSError):
            _clear(new)
    return {'restored': source.name, 'replaced_database': str(kept) if kept else None, 'changes_after_the_backup': changes}


def _set_aside(directory: Path, current: Path, now: float) -> Path | None:
    if not current.exists():
        for name in _SIDE_FILES:
            current.with_name(current.name + name).unlink(missing_ok=True)
        return None
    kept = private_directory(directory / FOLDER) / f'replaced-{_stamp(now)}.sqlite3'
    try:
        # The newest changes can still be in the -wal file.
        with contextlib.closing(sqlite3.connect(current, isolation_level=None)) as db:
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            db.execute('PRAGMA journal_mode=DELETE')
    except sqlite3.Error:
        pass  # It is damaged. Keep its files as they are, for a person to look at.
    for name in ('', *_SIDE_FILES):
        part = current.with_name(current.name + name)
        if part.exists():
            os.replace(part, kept.with_name(kept.name + name))
    return kept


_IMPORTANT = ('agent_removed', 'agent_renamed', 'exchange_paused', 'exchange_resumed', 'role_changed', 'role_ended', 'role_moved',
              'agent_approved', 'user_added', 'operator_added', 'member_added', 'member_removed', 'project_added', 'project_removed',
              'setting_changed')


def _changes_since(current: Path, copy) -> list[dict] | None:
    """What the replaced database knew and the copy does not. None when it cannot be read, or is another hub."""
    if not current.exists():
        return None
    last = copy.execute('SELECT coalesce(max(id), 0) FROM audit').fetchone()[0]
    try:
        with contextlib.closing(sqlite3.connect(f'{current.absolute().as_uri()}?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            if db.execute('SELECT id FROM hub').fetchone()[0] != copy.execute('SELECT id FROM hub').fetchone()[0]:
                return None
            names = dict(db.execute('SELECT id, name FROM agents').fetchall())
            return [{'at': row['at'], 'what': row['what'],
                     'agents': sorted({name for key, name in names.items() if key in row['details'] or key == row['who']}),
                     'details': json.loads(row['details'])}
                    for row in db.execute(f"SELECT * FROM audit WHERE id>? AND what IN ({','.join('?' * len(_IMPORTANT))}) "
                                          'ORDER BY id', (last, *_IMPORTANT))]
    except (sqlite3.Error, ValueError, TypeError):
        return None


# --- The operator's look after a restore ----------------------------------------

def review(store: Store) -> dict:
    """Everything that gives access, as the restored database has it."""
    with store.tx() as db:
        names = {row['id']: row['name'] for row in db.execute('SELECT id, name FROM agents')}
        users = {row['id']: row['name'] for row in db.execute('SELECT id, name FROM users')}
        return {
            'waits_for_review': store.in_review(db),
            'people': [{'name': row['name'], 'telegram_id': row['telegram_id'], 'operator': bool(row['operator'])}
                       for row in db.execute('SELECT * FROM users ORDER BY name')],
            'members': [{'project': row['project'], 'name': row['name'], 'telegram_id': row['telegram_id']} for row in db.execute(
                'SELECT p.name AS project, u.name, u.telegram_id FROM members m JOIN projects p ON p.id=m.project JOIN users u ON '
                'u.id=m.user ORDER BY p.name, u.name')],
            'agents': [{'name': row['name'], 'owner': row['owner'], 'project': row['project']} for row in db.execute(
                'SELECT a.name, u.name AS owner, p.name AS project FROM agents a JOIN users u ON u.id=a.user JOIN projects p '
                'ON p.id=a.project WHERE a.removed IS NULL ORDER BY a.name')],
            'coordinators': [{'role': row['name'], 'project': row['project'], 'of': users.get(row['user']),
                              'agent': names[row['holder']], 'backup': names.get(row['backup']), 'now': names[row['current']]}
                             for row in db.execute('SELECT r.name, r.user, r.holder, r.backup, r.current, p.name AS project '
                                                   'FROM roles r JOIN projects p ON p.id=r.project ORDER BY p.name, r.name')],
            'paused': [[names.get(agent, '?') for agent in row['pair'].split('|')] for row in db.execute(
                'SELECT pair FROM exchanges WHERE paused IS NOT NULL ORDER BY paused')],
        }


def agent_named(store: Store, name: str) -> str:
    with store.tx() as db:
        row = db.execute('SELECT id FROM agents WHERE name=? AND removed IS NULL', (name,)).fetchone()
    if row is None:
        raise HubError('unknown_agent')
    return row['id']


def accept(store: Store) -> None:
    """The operator has looked. The hub accepts agents again, also when it is already running."""
    with store.tx() as db:
        if store.in_review(db):
            db.execute('UPDATE hub SET review=NULL')
            store.audit(db, OPERATOR, 'review_accepted')
