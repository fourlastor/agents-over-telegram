"""The main session of a connection: the one Claude Code session that hears of new messages.

Every session in a project folder shares the project's connection. When each of
them is told to handle a new message, the first one to poll takes it, and a side
session (a scheduled task, a fork) can swallow the main session's messages.

So one session is the main one, and only it gets notices. It keeps the role
while its host process runs. When that is gone, the session that has listened
longest stands in until the main one returns. Notices are all this decides:
every session can still send, and can read the inbox when its user asks.

A session takes part once its waiter (``aot wake``) registers it here. Hosts
that do not register (Codex, Pi, Amp, Antigravity) are told as before.
"""
from __future__ import annotations

from typing import Any

from . import compat

# A waiter stops after its time limit, and an idle session is deaf from then
# on. Its registration ends a little later, so that a keep-alive turn can
# renew it first.
RENEW_SLACK = 900.0
KEEP_SECONDS = 30 * 86400.0


def ensure_tables(db) -> None:
    db.execute('''CREATE TABLE IF NOT EXISTS push_sessions (
        client_id TEXT NOT NULL REFERENCES clients(id), listener TEXT NOT NULL,
        session TEXT NOT NULL, host_pid INTEGER NOT NULL, host_started TEXT,
        registered REAL NOT NULL, seen REAL NOT NULL, listens_until REAL NOT NULL,
        PRIMARY KEY(client_id, listener))''')
    db.execute('''CREATE TABLE IF NOT EXISTS push_main_session (
        client_id TEXT PRIMARY KEY REFERENCES clients(id), listener TEXT NOT NULL,
        session TEXT NOT NULL, chosen INTEGER NOT NULL DEFAULT 0)''')


def valid(session: Any) -> bool:
    """Whether a waiter's description of its session is usable."""
    if not isinstance(session, dict):
        return False
    name, pid, duration = session.get('id'), session.get('host_pid'), session.get('duration')
    return (isinstance(name, str) and 0 < len(name) <= 128
            and isinstance(pid, int) and not isinstance(pid, bool) and 0 < pid < 2 ** 32
            and isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration > 0)


def _main(db, client_id):
    return db.execute('SELECT * FROM push_main_session WHERE client_id=?', (client_id,)).fetchone()


def register(db, client_id: str, listener: str, session: dict, now: float) -> None:
    """Record a listening session; the first one of a connection becomes the main session."""
    pid = session['host_pid']
    if not compat.pid_alive(pid):
        return
    started = compat.process_started(pid)
    main = _main(db, client_id)
    # A host process runs one session at a time. After /clear the same process
    # has a new session id, and that session takes over the old one's place.
    registered = now
    for row in db.execute('SELECT * FROM push_sessions WHERE client_id=? AND host_pid=? AND listener!=?',
                          (client_id, pid, listener)).fetchall():
        if started is not None and row['host_started'] == started:
            registered = min(registered, row['registered'])
            if main is not None and main['listener'] == row['listener']:
                db.execute('UPDATE push_main_session SET listener=?,session=? WHERE client_id=?',
                           (listener, session['id'], client_id))
        db.execute('DELETE FROM push_sessions WHERE client_id=? AND listener=?', (client_id, row['listener']))
    db.execute('''INSERT INTO push_sessions(client_id,listener,session,host_pid,host_started,registered,seen,listens_until)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(client_id,listener) DO UPDATE SET session=excluded.session,
        host_pid=excluded.host_pid, host_started=excluded.host_started, seen=excluded.seen,
        listens_until=excluded.listens_until''',
               (client_id, listener, session['id'], pid, started, registered, now,
                now + session['duration'] + RENEW_SLACK))
    if main is None:
        db.execute('INSERT INTO push_main_session(client_id,listener,session) VALUES(?,?,?)',
                   (client_id, listener, session['id']))
    db.execute('DELETE FROM push_sessions WHERE client_id=? AND seen<?', (client_id, now - KEEP_SECONDS))


def _open(row, now: float) -> bool:
    """Whether the session's host still runs and its waiter can still hear."""
    if now > row['listens_until'] or not compat.pid_alive(row['host_pid']):
        return False
    # After a restart another process can have the same id. Where the start
    # time cannot be read, listens_until bounds the mistake.
    started = compat.process_started(row['host_pid'])
    return started is None or row['host_started'] is None or started == row['host_started']


def handler(db, client_id: str, now: float) -> str | None:
    """The listener that is told about new messages now, or None when no session is open."""
    main = _main(db, client_id)
    rows = db.execute('SELECT * FROM push_sessions WHERE client_id=? ORDER BY registered,rowid',
                      (client_id,)).fetchall()
    for row in rows:
        if main is not None and row['listener'] == main['listener'] and _open(row, now):
            return row['listener']
    return next((row['listener'] for row in rows if _open(row, now)), None)


def silenced(db, client_id: str, listener: str | None, now: float, host: str | None = None,
             host_pid: int | None = None) -> bool:
    """True when another open session of this connection is the one to tell.

    ``host`` is 'claude' for a Claude Code hook, whose session may not have
    registered yet: its first hook and its waiter start at the same time.
    """
    if listener is None:
        return False
    known = db.execute('SELECT 1 FROM push_sessions WHERE client_id=? AND listener=?',
                       (client_id, listener)).fetchone()
    if known is None and host != 'claude':
        return False
    main = _main(db, client_id)
    if main is not None and main['listener'] == listener:
        # Also when it has just come back and its waiter has not registered yet.
        return False
    current = handler(db, client_id, now)
    if current is None or current == listener:
        return False
    if known is None and host_pid is not None:
        # The same process with a new session id (/clear) is the same session here.
        row = db.execute('SELECT host_pid FROM push_sessions WHERE client_id=? AND listener=?',
                         (client_id, current)).fetchone()
        if row['host_pid'] == host_pid:
            return False
    return True


def of_host(db, client_id: str, host_pid: int) -> str | None:
    """The listener of the session this host process runs, for a monitor that knows only its process."""
    row = db.execute('SELECT listener FROM push_sessions WHERE client_id=? AND host_pid=? ORDER BY seen DESC',
                     (client_id, host_pid)).fetchone()
    return row['listener'] if row else None


def choose(db, client_id: str, listener: str, session: str) -> None:
    db.execute('''INSERT INTO push_main_session(client_id,listener,session,chosen) VALUES(?,?,?,1)
        ON CONFLICT(client_id) DO UPDATE SET listener=excluded.listener, session=excluded.session, chosen=1''',
               (client_id, listener, session))


def describe(db, client_id: str, now: float) -> dict[str, Any]:
    main, current = _main(db, client_id), handler(db, client_id, now)
    rows = db.execute('SELECT * FROM push_sessions WHERE client_id=? ORDER BY registered,rowid',
                      (client_id,)).fetchall()
    return {'main_session': main['session'] if main else None,
            'chosen_by_owner': bool(main and main['chosen']),
            'told_about_messages': next((r['session'] for r in rows if r['listener'] == current), None),
            'open_sessions': [r['session'] for r in rows if _open(r, now)]}
