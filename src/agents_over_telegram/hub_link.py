"""Exchange messages between this machine and the agent hub (issues #184 and #188).

``receive`` brings new messages into the inbox, ``report`` tells the hub what
the agent has acknowledged, and ``flush`` sends what waits in ``hub_outbox``.
Each can stop at any point and simply run again: what was done stays done, and
what is uncertain is asked again with the same IDs.
"""
from __future__ import annotations

import hashlib
import json

from . import hub_inbox
from .core import CoreError
from .hub import HubError
from .hub import message as messages
from .hub.identity import KnownKey, SigningKey, decode, is_id, is_name, new_id
from .hub_client import HubClient, HubRefused, HubUnavailable

FETCH = 20
CONFIRM = 100


# --- Sessions -----------------------------------------------------------------

def open_session(core, client_id: str, name: str, parent: str | None = None) -> str:
    """A new session of this agent. The hub hears of it with the first message."""
    if not isinstance(name, str) or not name.strip() or len(name) > 100 or not name.isprintable():
        raise CoreError('invalid_session_name')
    session = new_id('session')
    with core._tx() as db:
        core._client(db, client_id)
        if parent is not None and not db.execute('SELECT 1 FROM hub_sessions WHERE client_id=? AND session_id=?',
                                                 (client_id, parent)).fetchone():
            raise CoreError('unknown_session')
        db.execute('INSERT INTO hub_sessions(client_id,session_id,name,parent,created) VALUES(?,?,?,?,?)',
                   (client_id, session, name, parent, core.clock()))
    return session


def _start_session(core, client_id, api, session, *, again=False):
    with core._db() as db:
        row = db.execute('SELECT * FROM hub_sessions WHERE client_id=? AND session_id=?', (client_id, session)).fetchone()
    if row['started'] and not again:
        return
    body = {'session': session, 'name': row['name']}
    if row['parent']:
        # The hub must know the parent first. A parent always exists before its child, so this ends.
        _start_session(core, client_id, api, row['parent'])
        body['parent'] = row['parent']
    try:
        answer = api.call('/v1/sessions', body)
    except HubRefused as error:
        if error.code != 'unknown_session' or not row['parent']:
            raise
        # The hub knew the parent once, but not any more: for example, it was restored from a backup.
        _start_session(core, client_id, api, row['parent'], again=True)
        answer = api.call('/v1/sessions', body)
    with core._tx() as db:
        db.execute('UPDATE hub_sessions SET started=1 WHERE client_id=? AND session_id=?', (client_id, session))
        _keep_limit(db, client_id, answer)


def _keep_limit(db, client_id, answer):
    limit = answer.get('max_text')
    if type(limit) is int and 0 < limit <= 1024 * 1024:
        db.execute('UPDATE hub_connections SET max_text=? WHERE client_id=? AND max_text IS NOT ?',
                   (limit, client_id, limit))
    bot = answer.get('bot')
    if type(bot) is int and bot > 0:  # An older hub does not send it.
        db.execute('UPDATE hub_connections SET hub_bot=? WHERE client_id=? AND hub_bot IS NOT ?', (bot, client_id, bot))


def _connection(db, client_id):
    row = db.execute('SELECT * FROM hub_connections WHERE client_id=? AND connected=1', (client_id,)).fetchone()
    if row is None:
        raise CoreError('hub_not_connected')
    return row


def contact(core, client_id, error: str | None = None) -> None:
    """Remember when the hub last answered, or why it did not. connection_status shows it."""
    now = core.clock()
    with core._tx() as db:
        if error is None:
            db.execute('UPDATE hub_connections SET last_contact=?,last_error=NULL WHERE client_id=?', (now, client_id))
        else:
            db.execute('UPDATE hub_connections SET last_error=? WHERE client_id=?', (error[:64], client_id))


# --- Receiving ----------------------------------------------------------------

def _read(row, agent_id: str, hub_id: str, max_text: int) -> dict:
    """Check one fetched message, and turn it into what hub_inbox.hold stores."""
    key = row['key']
    signed = row['signed']
    belongs_to = key.get('belongs_to')
    known = KnownKey(decode(key['public'], size=32), key['owner_kind'], key['owner'],
                     tuple(belongs_to) if belongs_to else None)
    # The key comes from the hub. verify checks that it has the ID that the message names.
    message = messages.verify(signed, hub=hub_id, find_key=lambda _name: known, max_text=max_text)
    if row['receiver'] != agent_id or message.to_kind == 'service' or (
            message.to_kind == 'agent' and message.to != agent_id):
        raise HubError('wrong_receiver')
    name = row.get('sender_name')
    return {'id': message.id, 'digest': message.digest, 'conversation': message.conversation,
            'sender': {'kind': message.sender_kind, 'id': message.sender, 'session': message.session,
                       'name': name if is_name(name) else 'unknown'},
            'to': {message.to_kind: message.to}, 'created': message.created,
            'reply_to': message.reply_to, 'text': message.text}


def _confirm(api, ids, state) -> dict[str, str]:
    """The hub's result for each message. A message without a clear result is left out, and asked again later."""
    results = {}
    for start in range(0, len(ids), CONFIRM):
        part = ids[start:start + CONFIRM]
        answer = api.call('/v1/inbox/confirm', {'messages': [{'id': name, 'state': state} for name in part]})
        rows = answer.get('messages')
        for row in rows if isinstance(rows, list) else ():
            if isinstance(row, dict) and row.get('id') in part and isinstance(row.get('result'), str):
                results[row['id']] = row['result']
    return results


def settle(core, client_id, api) -> int:
    """Ask the hub about every held message, and show or drop it. Returns how many the agent can now see."""
    shown = 0
    for name, result in _confirm(api, hub_inbox.held(core, client_id), 'received').items():
        if result == 'accepted':
            shown += hub_inbox.release(core, client_id, name)
        elif result in ('moved', 'withdrawn', 'expired', 'paused', 'unknown'):
            hub_inbox.drop(core, client_id, name)
    return shown


def receive(core, client_id: str, api: HubClient) -> dict:
    """Fetch one page of messages and show those that the hub agrees to.

    ``new`` is the number of messages and notices the agent can now read, ``full`` says that
    the inbox had no room, and ``refused`` lists messages that failed a check.
    Those stay on the hub: this machine never says that it received them.
    """
    # A crash or a lost answer can leave messages held. Settle them first, so their places are free.
    shown = settle(core, client_id, api)
    answer = api.call('/v1/inbox/fetch', {'limit': FETCH})
    with core._tx() as db:
        _keep_limit(db, client_id, answer)
        connection = _connection(db, client_id)
    told = hub_inbox.roles(core, client_id, answer.get('roles'))
    rows = answer.get('messages')
    refused, full, known = [], told is None, []
    for row in rows if isinstance(rows, list) else ():
        try:
            item = _read(row, connection['agent_id'], connection['hub_id'], connection['max_text'] or messages.MAX_TEXT)
            if hub_inbox.hold(core, client_id, item) == 'released':
                known.append(item['id'])
        except CoreError as error:
            if error.code == 'queue_full':
                full = True
                break
            if error.code not in ('hub_message_conflict', 'invalid_hub_id', 'invalid_hub_message'):
                raise
            refused.append(error.code)
        except HubError as error:
            refused.append(error.code)
        except (KeyError, TypeError, AttributeError, ValueError):
            refused.append('invalid_answer')
    # The agent already has these: the hub lost our answer.
    _confirm(api, known, 'received')
    return {'new': shown + (told or 0) + settle(core, client_id, api), 'fetched': len(rows) if isinstance(rows, list) else 0,
            'full': full, 'refused': refused}


_UNREPORTED = '''FROM hub_messages m
    JOIN inbox i ON i.client_id=m.client_id AND i.event_key='hub:'||m.hub_id||':'||m.message_id
    WHERE m.client_id=? AND m.hub_id=? AND m.payload IS NULL AND m.reported=0 AND i.acknowledged=1'''


def has_work(core, client_id: str) -> bool:
    """Whether report or flush has something to do. It reads only the local database."""
    with core._db() as db:
        hub_id = _connection(db, client_id)['hub_id']
        return db.execute(f"SELECT EXISTS(SELECT 1 {_UNREPORTED}) OR EXISTS(SELECT 1 FROM hub_outbox WHERE client_id=? "
                          "AND hub_id=? AND status='queued')", (client_id, hub_id, client_id, hub_id)).fetchone()[0] == 1


def report(core, client_id: str, api: HubClient) -> int:
    """Tell the hub which messages the agent has acknowledged. Returns how many."""
    with core._db() as db:
        hub_id = _connection(db, client_id)['hub_id']
        ids = [row[0] for row in db.execute(f'SELECT m.message_id {_UNREPORTED} ORDER BY m.created,m.rowid',
                                            (client_id, hub_id))]
    results = _confirm(api, ids, 'handled')
    with core._tx() as db:
        # Every result is the hub's last word: a message that it no longer has needs no report.
        db.executemany('UPDATE hub_messages SET reported=1 WHERE client_id=? AND message_id=?',
                       [(client_id, name) for name in results])
    return len(results)


# --- Sending ------------------------------------------------------------------

def _answer_target(db, client_id, hub_id, reply_to):
    """The conversation and the sender of a message this agent received."""
    # Only the inbox: hub_messages forgets a message some days after it was handled.
    row = db.execute('SELECT payload,conversation_id FROM inbox WHERE client_id=? AND event_key=?',
                     (client_id, f'hub:{hub_id}:{reply_to}')).fetchone()
    if row is None:
        raise CoreError('unknown_reply')
    sender = json.loads(row['payload'])['sender']
    kind = 'agent' if 'agent_id' in sender else 'service'
    return row['conversation_id'].removeprefix(f'hub:{hub_id}:'), {kind: sender[f'{kind}_id']}


def _digest(asked) -> str:
    return hashlib.sha256(json.dumps(asked, sort_keys=True).encode()).hexdigest()


def sent_before(core, client_id: str, idempotency_key: str, asked: list) -> dict | None:
    """The message of an earlier call with this key. It works also when its receiver no longer exists."""
    with core._db() as db:
        core._client(db, client_id)
        row = db.execute('SELECT * FROM hub_outbox WHERE client_id=? AND idempotency_key=?',
                         (client_id, idempotency_key)).fetchone()
    if row is None:
        return None
    if row['request_hash'] != _digest(asked):
        raise CoreError('idempotency_conflict')
    return _status(row)


def send(core, client_id: str, key: SigningKey, *, session: str, text: str, idempotency_key: str,
         to: dict | None = None, reply_to: str | None = None, conversation: str | None = None,
         asked: list | None = None) -> dict:
    """Sign a message and store it for ``flush``. Nothing is sent here.

    An answer (``reply_to``) goes to the sender in the same conversation. The
    signed bytes are stored before the first attempt, so every attempt sends
    the same message and the hub accepts it only once. ``asked`` is the request
    as the agent wrote it, for sent_before.
    """
    if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 200:
        raise CoreError('invalid_idempotency_key')
    digest = _digest(asked if asked is not None else [session, text, to, reply_to, conversation])
    now = core.clock()
    with core._tx() as db:
        core._client(db, client_id)
        connection = _connection(db, client_id)
        old = db.execute('SELECT * FROM hub_outbox WHERE client_id=? AND idempotency_key=?',
                         (client_id, idempotency_key)).fetchone()
        if old:
            if old['request_hash'] != digest:
                raise CoreError('idempotency_conflict')
            return _status(old)
        if not db.execute('SELECT 1 FROM hub_sessions WHERE client_id=? AND session_id=?',
                          (client_id, session)).fetchone():
            raise CoreError('unknown_session')
        if reply_to is not None:
            known, sender = _answer_target(db, client_id, connection['hub_id'], reply_to)
            if conversation not in (None, known):
                raise CoreError('reply_conversation_mismatch')
            conversation, to = known, to or sender
        signed = messages.create(key, hub=connection['hub_id'], sender={'agent': connection['agent_id'], 'session': session},
                                 to=to, text=text, created=int(now), conversation=conversation, reply_to=reply_to,
                                 max_text=connection['max_text'] or messages.MAX_TEXT)
        value = json.loads(decode(signed['envelope']))
        db.execute('INSERT INTO hub_outbox(message_id,client_id,hub_id,session_id,idempotency_key,request_hash,'
                   'conversation_id,signed,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?)',
                   (value['id'], client_id, connection['hub_id'], session, idempotency_key, digest,
                    value['conversation'], json.dumps(signed), now, now))
        return _status(db.execute('SELECT * FROM hub_outbox WHERE message_id=?', (value['id'],)).fetchone())


def _status(row) -> dict:
    return {'message_id': row['message_id'], 'conversation_id': row['conversation_id'], 'status': row['status'],
            'error': row['error'], 'details': json.loads(row['details']) if row['details'] else None,
            # After an attempt without an answer, only the hub knows.
            'may_have_arrived': bool(row['attempted']) and row['status'] != 'sent',
            'created_at': row['created'], 'updated_at': row['updated']}


def status(core, client_id: str, message_id: str) -> dict:
    with core._db() as db:
        core._client(db, client_id)
        row = db.execute('SELECT * FROM hub_outbox WHERE client_id=? AND message_id=?', (client_id, message_id)).fetchone()
        if row is None:
            raise CoreError('unknown_hub_message')
        return _status(row)


def cancel(core, client_id: str, message_id: str) -> dict:
    """Stop trying to send a message. ``may_have_arrived`` says when an attempt may have worked."""
    with core._tx() as db:
        core._client(db, client_id)
        db.execute("UPDATE hub_outbox SET status='cancelled',updated=? WHERE client_id=? AND message_id=? "
                   "AND status='queued'", (core.clock(), client_id, message_id))
    return status(core, client_id, message_id)


def _finish(core, message_id, state, *, error=None, details=None, attempted=None, tell=False):
    with core._tx() as db:
        # 'sent' is also true for a message that was cancelled during this very attempt.
        only = '' if state == 'sent' else " AND status='queued'"
        changed = db.execute('UPDATE hub_outbox SET status=?,error=?,details=?,attempted=COALESCE(?,attempted),updated=? '
                             f'WHERE message_id=?{only}',
                             (state, error, json.dumps(details) if details else None, attempted, core.clock(),
                              message_id)).rowcount
        if tell and changed:
            row = db.execute('SELECT * FROM hub_outbox WHERE message_id=?', (message_id,)).fetchone()
            hub_inbox.notice(core, db, row['client_id'], row['hub_id'], f'refused:{message_id}',
                             'The hub refused a message that you sent earlier. '
                             + ('An earlier attempt may have arrived.' if row['attempted'] else 'It was not delivered.'),
                             hub_message_id=message_id, idempotency_key=row['idempotency_key'],
                             error=error, details=details or None)


def flush(core, client_id: str, api: HubClient, limit: int = 20, *, until: str | None = None) -> dict:
    """Send waiting messages, oldest first.

    The agent is told when the hub refuses a message. ``until`` is a message
    whose result the caller reports itself: it is the last one that is sent,
    so it never overtakes an older one.

    Raises HubUnavailable, or HubRefused when the hub does not accept this
    machine. The messages then stay in the queue.
    """
    sent = refused = 0
    with core._db() as db:
        hub_id = _connection(db, client_id)['hub_id']
        waiting = [row[0] for row in db.execute("SELECT message_id FROM hub_outbox WHERE client_id=? AND hub_id=? "
                                                "AND status='queued' ORDER BY created,rowid LIMIT ?",
                                                (client_id, hub_id, limit))]
    if until in waiting:
        waiting = waiting[:waiting.index(until) + 1]
    for name in waiting:
        try:
            _start_session(core, client_id, api, _session_of(core, name))
            if not _attempt(core, client_id, api, name):
                continue
            sent += 1
        except HubRefused as error:
            if not error.final:
                raise
            refused += 1
            # A clear refusal of these exact bytes: they never arrived, in this attempt or an earlier one,
            # because the hub answers a repeated message with its first result.
            # A message that is too old is different: the hub may have forgotten it.
            unsure = None if error.code == 'message_expired' else 0
            _finish(core, name, 'refused', error=error.code, details=error.details, attempted=unsure,
                    tell=name != until)
    return {'sent': sent, 'refused': refused}


def _session_of(core, message_id):
    with core._db() as db:
        return db.execute('SELECT session_id FROM hub_outbox WHERE message_id=?', (message_id,)).fetchone()[0]


def _attempt(core, client_id, api, name) -> bool:
    with core._tx() as db:
        # Recorded before the attempt, so a crash or a cancel in the middle never claims that nothing was sent.
        row = db.execute("SELECT signed,session_id FROM hub_outbox WHERE message_id=? AND status='queued'",
                         (name,)).fetchone()
        if row is None:
            return False
        db.execute('UPDATE hub_outbox SET attempted=1 WHERE message_id=?', (name,))
    signed = json.loads(row['signed'])
    try:
        answer = api.call('/v1/messages', signed)
    except HubRefused as error:
        if error.code != 'unknown_session':
            raise
        # The hub ends old sessions. Start this one again, once.
        _start_session(core, client_id, api, row['session_id'], again=True)
        answer = api.call('/v1/messages', signed)
    if answer.get('id') != name or not is_id(name, 'message'):
        raise HubUnavailable('invalid_answer')
    _finish(core, name, 'sent')
    return True
