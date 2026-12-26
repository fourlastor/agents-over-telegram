"""Messages between agents: who may write to whom, the limits, and delivery.

A message goes from queued to received (stored on the agent's machine) to
handled. It can also end as expired or withdrawn. A machine shows a message to
its agent only after the hub has accepted received.
"""
from __future__ import annotations

import math

from . import HubError, message
from .identity import encode, is_id
from .message import MAX_AGE, Message
from .store import BETWEEN, Caller, Store, pair, role_key

HOUR = 3600
DAY = 86400
LEASE_SECONDS = 300
MAX_FETCH = 20
MAX_IDS = 100
# A fetch stops before this many characters of messages, but always returns at least one.
FETCH_SIZE = 1_000_000

NOT_PAUSED = 'NOT EXISTS (SELECT 1 FROM exchanges e WHERE e.pair=m.pair AND e.paused IS NOT NULL)'
_WAITING = ("FROM deliveries d JOIN messages m ON m.seq=d.seq WHERE d.receiver=? AND d.status='queued' "
            f'AND d.created>=? AND d.lease_until<=? AND {NOT_PAUSED}')


def expire(db, now: float) -> None:
    db.execute("UPDATE deliveries SET status='expired', changed=? WHERE status='queued' AND created<?",
               (now, now - MAX_AGE))


# Access rules

def _is_paused(db, both: str) -> bool:
    return db.execute('SELECT 1 FROM exchanges WHERE pair=? AND paused IS NOT NULL', (both,)).fetchone() is not None


def _is_coordinator(db, agent: str, project: str) -> bool:
    return db.execute('SELECT 1 FROM roles WHERE project=? AND current=?', (project, agent)).fetchone() is not None


def _coordinator_to_ask(store: Store, db, sender, receiver) -> dict:
    """Whom the sender can ask instead: its own coordinator, or the receiver's when it is one itself."""
    project = sender['project']
    for role in ({'name': 'user_coordinator', 'project': project, 'user': sender['user']},
                 {'name': 'user_coordinator', 'project': project, 'user': receiver['user']},
                 {'name': 'project_coordinator', 'project': project}):
        agent = store.role_holder(db, role)
        # The receiver's coordinator is of use only to another coordinator.
        if role.get('user') == receiver['user'] and not _is_coordinator(db, sender['id'], project):
            continue
        if agent is not None and agent not in (sender['id'], receiver['id']):
            name = store.active_agent(db, agent)['name']
            return {'coordinator': {'role': role, 'agent': agent, 'address': store.address(name)}}
    return {}


def check_access(store: Store, db, sent: Message, receiver: str) -> None:
    """The one place that decides who may write to whom. The first rule that matches wins."""
    sender, target = store.active_agent(db, sent.sender), store.active_agent(db, receiver)
    # 1. Removed or paused.
    if sender is None or target is None:
        raise HubError('agent_removed')
    if _is_paused(db, pair(sent.sender, receiver)):
        raise HubError('exchange_paused')
    if sender['project'] == target['project']:
        # 2. The same owner.
        if sender['user'] == target['user']:
            return
    # 3. An answer to a message that this agent received, to its sender, in the same conversation.
    if sent.reply_to is not None and db.execute(
            "SELECT 1 FROM messages m JOIN deliveries d ON d.seq=m.seq WHERE m.id=? AND m.sender=? AND m.conversation=? "
            "AND d.receiver=? AND d.status IN ('received', 'handled')",
            (sent.reply_to, receiver, sent.conversation, sent.sender)).fetchone():
        return
    # 4. Two coordinators of the same project.
    if (sender['project'] == target['project'] and _is_coordinator(db, sent.sender, sender['project'])
            and _is_coordinator(db, receiver, sender['project'])):
        return
    # 5. Two coordinators of the same owner, in different projects.
    if (sender['project'] != target['project'] and sender['user'] == target['user']
            and _is_coordinator(db, sent.sender, sender['project']) and _is_coordinator(db, receiver, target['project'])):
        return
    # 6 will be approved contacts. 7. Anything else.
    raise HubError('not_allowed', details=_coordinator_to_ask(store, db, sender, target)
                   if sender['project'] == target['project'] else {})


def _check_limits(store: Store, db, sent: Message, both: str, now: float) -> None:
    for name, where, values in (
            ('conversation_hour', 'conversation=? AND sender=?', (sent.conversation, sent.sender)),
            ('pair_hour', 'pair=? AND sender=?', (both, sent.sender)),
            ('agent_hour', 'sender=?', (sent.sender,))):
        limit = store.setting(db, name)
        # The message whose hour must end before one more fits.
        row = db.execute(f'SELECT arrived FROM messages WHERE {where} AND arrived>? ORDER BY arrived DESC '
                         'LIMIT 1 OFFSET ?', (*values, now - HOUR, limit - 1)).fetchone()
        if row is not None:
            raise HubError('limit_reached', details={'name': name, 'limit': limit,
                                                     'retry_at': math.ceil(row['arrived'] + HOUR)})
    row = db.execute('SELECT resumed FROM exchanges WHERE pair=?', (both,)).fetchone()
    since = max(now - DAY, (row['resumed'] or 0) if row else 0)
    if db.execute('SELECT count(*) FROM messages WHERE pair=? AND arrived>?',
                  (both, since)).fetchone()[0] >= store.setting(db, 'pair_day'):
        store.pause_pair(db, both, 'daily_limit', 'hub')
        raise HubError('exchange_paused')


# Sending

def _receiver(store: Store, db, sent: Message) -> str:
    if sent.to_kind == 'agent':
        row = db.execute('SELECT id FROM agents WHERE id=?', (sent.to,)).fetchone()
    elif sent.to_kind == 'session':
        row = db.execute('SELECT agent FROM sessions WHERE id=?', (sent.to,)).fetchone()
    elif sent.to_kind == 'role':
        holder = store.role_holder(db, sent.to)
        row = (holder,) if holder else None
        if row is None:
            raise HubError('no_coordinator')
    else:
        row = None
    if row is None:
        raise HubError('unknown_receiver')
    if row[0] == sent.sender and (sent.to_kind != 'session' or sent.to == sent.session):
        raise HubError('own_address')
    return row[0]


def _join_conversation(db, sent: Message, receiver: str, role: str | None) -> None:
    """A conversation belongs to the two agents of its first message, and to later holders of its role."""
    row = db.execute('SELECT starter, role FROM conversations WHERE id=?', (sent.conversation,)).fetchone()
    if row is None:
        if sent.reply_to is not None:
            raise HubError('unknown_reply')
        db.execute('INSERT INTO conversations(id, starter, role) VALUES(?, ?, ?)',
                   (sent.conversation, sent.sender, role))
        db.executemany('INSERT OR IGNORE INTO conversation_members(conversation, agent) VALUES(?, ?)',
                       [(sent.conversation, sent.sender), (sent.conversation, receiver)])
        return
    members = {member[0] for member in db.execute('SELECT agent FROM conversation_members WHERE conversation=?',
                                                  (sent.conversation,))}
    if row['starter'] == sent.sender and role is not None and role == row['role']:
        db.execute('INSERT OR IGNORE INTO conversation_members(conversation, agent) VALUES(?, ?)',
                   (sent.conversation, receiver))
    elif not {sent.sender, receiver} <= members or row['starter'] not in (sent.sender, receiver):
        raise HubError('wrong_conversation')
    if sent.reply_to is not None and not db.execute('SELECT 1 FROM messages WHERE id=? AND conversation=?',
                                                    (sent.reply_to, sent.conversation)).fetchone():
        raise HubError('unknown_reply')


def send(store: Store, caller: Caller, signed) -> dict:
    """Store one signed message. The same bytes again give the first result and count toward no limit."""
    now = store.clock()
    refusal = None
    with store.tx() as db:
        sent = message.verify(signed, hub=store.hub, find_key=lambda name: store.agent_key(db, name),
                              max_text=store.setting(db, 'max_text'))
        if sent.sender != caller.agent:
            raise HubError('bad_signature')
        old = db.execute('SELECT m.seq, m.digest, d.status FROM messages m JOIN deliveries d ON d.seq=m.seq '
                         'WHERE m.id=?', (sent.id,)).fetchone()
        if old is not None:
            if old['digest'] != sent.digest:
                raise HubError('message_conflict')
            return {'id': sent.id, 'status': old['status'], 'order': old['seq']}
        message.check_age(sent, now)
        store.use_session(db, sent.sender, sent.session)
        receiver = _receiver(store, db, sent)
        both = pair(sent.sender, receiver)
        check_access(store, db, sent, receiver)
        role = role_key(sent.to) if sent.to_kind == 'role' else None
        try:
            _check_limits(store, db, sent, both, now)
        except HubError as error:
            # The pause that the daily limit caused must be stored, so the transaction goes on.
            refusal = error
        else:
            _join_conversation(db, sent, receiver, role)
            projects = {row[0] for row in db.execute('SELECT project FROM agents WHERE id IN (?, ?)', (sent.sender, receiver))}
            # A message between two projects is in neither of them, so that nothing shows it to the other people there.
            project = projects.pop() if len(projects) == 1 else BETWEEN
            order = db.execute(
                'INSERT INTO messages(id, digest, envelope, key, signature, project, sender, session, pair, role, '
                'conversation, reply_to, arrived, text) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (sent.id, sent.digest, signed['envelope'], signed['key_id'], signed['signature'], project, sent.sender,
                 sent.session, both, role, sent.conversation, sent.reply_to, now, sent.text)).lastrowid
            db.execute("INSERT INTO deliveries(seq, receiver, status, created, changed) VALUES(?, ?, 'queued', ?, ?)",
                       (order, receiver, sent.created, now))
            store.mail_for(receiver)
    if refusal is not None:
        raise refusal
    return {'id': sent.id, 'status': 'queued', 'order': order}


def _ids(value) -> list:
    if not isinstance(value, list) or not 0 < len(value) <= MAX_IDS or not all(is_id(v, 'message') for v in value):
        raise HubError('invalid_request')
    return value


def status(store: Store, caller: Caller, ids) -> list[dict]:
    """The status of messages that this agent sent."""
    answer = []
    with store.tx() as db:
        expire(db, store.clock())
        for name in _ids(ids):
            row = db.execute('SELECT d.status, d.changed FROM messages m JOIN deliveries d ON d.seq=m.seq '
                             'WHERE m.id=? AND m.sender=?', (name, caller.agent)).fetchone()
            answer.append({'id': name, 'status': row['status'] if row else 'unknown',
                           'changed': int(row['changed']) if row else None})
    return answer


# Receiving

def is_waiting(store: Store, agent: str) -> bool:
    """Whether a fetch would return something now."""
    now = store.clock()
    with store.tx() as db:
        return (db.execute(f'SELECT 1 {_WAITING} LIMIT 1', (agent, now - MAX_AGE, now)).fetchone()
                or db.execute('SELECT 1 FROM role_news WHERE agent=?', (agent,)).fetchone()) is not None


def fetch(store: Store, caller: Caller, limit) -> dict:
    """Waiting messages, oldest first. For five minutes, only the key that fetched them gets them.

    The agent's roles are in every answer, so a lost answer loses no change.
    """
    if type(limit) is not int or not 1 <= limit <= MAX_FETCH:
        raise HubError('invalid_request')
    now = store.clock()
    answer, size = [], 0
    with store.tx() as db:
        expire(db, now)
        rows = db.execute(f'SELECT m.*, d.receiver {_WAITING} ORDER BY m.seq LIMIT ?',
                          (caller.agent, now - MAX_AGE, now, limit)).fetchall()
        for row in rows:
            size += len(row['envelope'])
            if answer and size > FETCH_SIZE:
                break
            db.execute('UPDATE deliveries SET lease_key=?, lease_until=? WHERE seq=?',
                       (caller.key, now + LEASE_SECONDS, row['seq']))
            sender = db.execute('SELECT k.public, k.agent, a.name FROM keys k JOIN agents a ON a.id=k.agent '
                                'WHERE k.id=?', (row['key'],)).fetchone()
            answer.append({
                'signed': {'envelope': row['envelope'], 'key_id': row['key'], 'signature': row['signature']},
                'order': row['seq'], 'accepted': int(row['arrived']), 'receiver': row['receiver'],
                'sender_name': sender['name'],
                'key': {'public': encode(sender['public']), 'owner_kind': 'agent', 'owner': sender['agent'],
                        'belongs_to': None}})
        db.execute('DELETE FROM role_news WHERE agent=?', (caller.agent,))
        return {'messages': answer, 'max_text': store.setting(db, 'max_text'), 'bot': store.bot_id,
                'roles': store.places(db, caller.agent)}


def _confirm(db, caller: Caller, name: str, state: str, now: float) -> str:
    row = db.execute('SELECT m.seq, m.sender, m.pair, m.conversation, d.receiver, d.status, d.lease_key '
                     'FROM messages m JOIN deliveries d ON d.seq=m.seq WHERE m.id=?', (name,)).fetchone()
    if row is None:
        return 'unknown'
    if row['receiver'] != caller.agent:
        was_here = row['sender'] != caller.agent and db.execute(
            'SELECT 1 FROM conversation_members WHERE conversation=? AND agent=?',
            (row['conversation'], caller.agent)).fetchone()
        return 'moved' if was_here else 'unknown'
    if row['lease_key'] is None:
        if row['status'] == 'queued':
            return 'paused' if _is_paused(db, row['pair']) else 'unknown'
        return row['status']
    if row['lease_key'] != caller.key:
        return 'moved'
    if row['status'] in ('withdrawn', 'expired'):
        return row['status']
    if row['status'] == 'queued':
        if state != 'received':
            return 'unknown'
        if _is_paused(db, row['pair']):
            db.execute('UPDATE deliveries SET lease_key=NULL, lease_until=0 WHERE seq=?', (row['seq'],))
            return 'paused'
        db.execute("UPDATE deliveries SET status='received', changed=? WHERE seq=?", (now, row['seq']))
    elif state == 'handled' and row['status'] == 'received':
        db.execute("UPDATE deliveries SET status='handled', changed=? WHERE seq=?", (now, row['seq']))
    return 'accepted'


def confirm(store: Store, caller: Caller, items) -> list[dict]:
    """Mark messages as received or handled. The same confirmation again gives the same result."""
    if (not isinstance(items, list) or not 0 < len(items) <= MAX_IDS
            or not all(isinstance(item, dict) and set(item) == {'id', 'state'} and is_id(item['id'], 'message')
                       and item['state'] in ('received', 'handled') for item in items)):
        raise HubError('invalid_request')
    now = store.clock()
    with store.tx() as db:
        expire(db, now)
        return [{'id': item['id'], 'result': _confirm(db, caller, item['id'], item['state'], now)} for item in items]
