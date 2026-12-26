"""Messages from the agent hub in an agent's inbox (issues #183 and #184).

A hub message goes through two steps on this machine. ``hold`` stores it out of
the agent's sight. The hub is then told ``received``, and only when it accepts,
``release`` puts the message in the inbox. When the hub refuses, because the
message moved to another agent in the meantime, ``drop`` forgets it. Two agents
then never work on the same message without knowing it.

Nothing here talks to the hub or checks a signature: the caller does both.
"""
from __future__ import annotations

import json
import re
import uuid

from .core import CoreError

# Text a session sees outside a message body, so it has a fixed form.
_ID = re.compile(r'[a-z]{2,8}_[A-Za-z0-9_-]{1,128}')
NAME = re.compile(r'[a-z0-9][a-z0-9-]{0,62}')
_DIGEST = re.compile(r'[0-9a-f]{64}')
_SENDERS = ('agent', 'service')
_RECEIVERS = ('agent', 'service', 'session', 'role')
# The hub refuses a message older than 7 days, so an older ID cannot come again.
KEEP_IDS = 8 * 86400


def _check_id(*values) -> None:
    for value in values:
        if not isinstance(value, str) or not _ID.fullmatch(value):
            raise CoreError('invalid_hub_id')


def connect(core, client_id: str, hub_id: str, agent_id: str) -> dict:
    """Record that this agent uses a hub. It can then poll without a Telegram connection."""
    _check_id(hub_id, agent_id)
    with core._tx() as db:
        core._client(db, client_id)
        old = db.execute('SELECT hub_id,agent_id,connected FROM hub_connections WHERE client_id=?',
                         (client_id,)).fetchone()
        if old and old['connected'] and (old['hub_id'], old['agent_id']) != (hub_id, agent_id):
            raise CoreError('hub_already_connected')
        db.execute('''INSERT INTO hub_connections(client_id,hub_id,agent_id,created) VALUES(?,?,?,?)
            ON CONFLICT(client_id) DO UPDATE SET hub_id=excluded.hub_id,agent_id=excluded.agent_id,connected=1,
            roles=CASE WHEN agent_id=excluded.agent_id THEN roles END''',
                   (client_id, hub_id, agent_id, core.clock()))
    return {'client_id': client_id, 'hub_id': hub_id, 'agent_id': agent_id, 'connected': True}


def disconnect(core, client_id: str) -> dict:
    """Stop using the hub. Messages the agent already has stay; held ones are forgotten.

    The hub delivers a held message again only if it never accepted ``received``.
    So the caller first asks the hub about every message in ``held``.
    """
    with core._tx() as db:
        core._client(db, client_id)
        db.execute('UPDATE hub_connections SET connected=0 WHERE client_id=?', (client_id,))
        db.execute('DELETE FROM hub_messages WHERE client_id=? AND payload IS NOT NULL', (client_id,))
    return {'client_id': client_id, 'connected': False}


def _hub(db, client_id):
    row = db.execute('SELECT hub_id FROM hub_connections WHERE client_id=? AND connected=1', (client_id,)).fetchone()
    if row is None:
        raise CoreError('hub_not_connected')
    return row['hub_id']


def hold(core, client_id: str, message: dict) -> str:
    """Store one verified message, still hidden. Returns 'held', or 'released' when the agent already has it.

    Both answers mean that the hub may be told ``received``: a message comes
    again when an earlier answer was lost. ``digest`` is the SHA-256 of the
    signed bytes; the same ID with other bytes is refused. Too many unread hub
    messages raise queue_full, and the message then waits on the hub. Telegram
    messages do not count: they can be hidden, so the agent could not clear them.

    ``sender`` has kind ('agent' or 'service'), id, session and name. ``to`` is
    the receiver as it was signed, so a coordinator sees that a message came to
    its role. ``created`` is the signed time, in seconds.
    """
    sender, receiver = message['sender'], message['to']
    if sender['kind'] not in _SENDERS or len(receiver) != 1 or next(iter(receiver)) not in _RECEIVERS:
        raise CoreError('invalid_hub_message')
    _check_id(message['id'], message['conversation'], sender['id'], sender['session'])
    (to_kind, target), = receiver.items()
    if to_kind != 'role':
        _check_id(target)
    elif not isinstance(target, dict):
        raise CoreError('invalid_hub_message')
    if message.get('reply_to') is not None:
        _check_id(message['reply_to'])
    if not isinstance(sender['name'], str) or not NAME.fullmatch(sender['name']):
        raise CoreError('invalid_hub_name')
    if not isinstance(message['digest'], str) or not _DIGEST.fullmatch(message['digest']):
        raise CoreError('invalid_hub_digest')
    if not isinstance(message['text'], str) or type(message['created']) is not int:
        raise CoreError('invalid_hub_message')
    now = core.clock()
    with core._tx() as db:
        core._client(db, client_id)
        hub_id = _hub(db, client_id)
        old = db.execute('SELECT digest,payload FROM hub_messages WHERE client_id=? AND hub_id=? AND message_id=?',
                         (client_id, hub_id, message['id'])).fetchone()
        if old:
            if old['digest'] != message['digest']:
                raise CoreError('hub_message_conflict')
            return 'held' if old['payload'] is not None else 'released'
        # Held messages count too, so each one has a place when it is released.
        waiting = db.execute('SELECT count(*) FROM hub_messages WHERE client_id=? AND payload IS NOT NULL',
                             (client_id,)).fetchone()[0]
        if waiting + core._waiting(db, client_id, 'hub') >= core.queue_limit:
            raise CoreError('queue_full')
        payload = {'origin': 'hub', 'kind': 'message', 'hub_id': hub_id, 'hub_message_id': message['id'],
                   'sender': {f"{sender['kind']}_id": sender['id'], 'session_id': sender['session'],
                              'name': sender['name']},
                   'to': receiver, 'sent_at': message['created'],
                   'text': message['text'], 'reply_to_hub_message_id': message.get('reply_to'),
                   'addressed': True}
        # Until the hub knows that the agent acknowledged a message, its row is still needed.
        db.execute('DELETE FROM hub_messages WHERE client_id=? AND payload IS NULL AND reported=1 AND created<?',
                   (client_id, now - KEEP_IDS))
        db.execute('INSERT INTO hub_messages(client_id,hub_id,message_id,digest,conversation_id,payload,created) '
                   'VALUES(?,?,?,?,?,?,?)',
                   (client_id, hub_id, message['id'], message['digest'], message['conversation'],
                    json.dumps(payload, ensure_ascii=False), now))
    return 'held'


def release(core, client_id: str, message_id: str) -> bool:
    """Show a held message to the agent, after the hub accepted ``received``. False when it already was."""
    with core._tx() as db:
        core._client(db, client_id)
        hub_id = _hub(db, client_id)
        row = db.execute('SELECT * FROM hub_messages WHERE client_id=? AND hub_id=? AND message_id=?',
                         (client_id, hub_id, message_id)).fetchone()
        if row is None:
            raise CoreError('unknown_hub_message')
        if row['payload'] is None:
            return False
        # overflow='always': hold already counted this message against the limit,
        # and the hub no longer has it to deliver again.
        core._enqueue(db, client_id, f'hub:{hub_id}:{message_id}', json.loads(row['payload']),
                      f"hub:{hub_id}:{row['conversation_id']}", core.clock(), overflow='always', source='hub')
        db.execute('UPDATE hub_messages SET payload=NULL WHERE client_id=? AND hub_id=? AND message_id=?',
                   (client_id, hub_id, message_id))
    return True


def notice(core, db, client_id: str, hub_id: str, name: str, text: str, **fields) -> None:
    """Tell the agent something about the hub. This text is from AOT. The same ``name`` is told only once."""
    core._enqueue(db, client_id, f'hub-notice:{hub_id}:{name}',
                  {'origin': 'hub', 'kind': 'notice', 'hub_id': hub_id, 'text': text, 'addressed': True,
                   **{key: value for key, value in fields.items() if value is not None}},
                  f'hub-notice:{hub_id}', core.clock(), overflow='always', source='hub')


_USER = re.compile(r'usr_[0-9a-f]{32}')  # It is part of an address that the agent reads, so it is only what a hub makes.
_ROLES = {'user_coordinator': "coordinator of your owner's agents", 'project_coordinator': 'coordinator of the project'}


def _role_text(address: str, name: str, old: list | None, new: list | None, other: str | None) -> str | None:
    """What an agent should know about one change of a role. ``old`` and ``new`` are [backup, in charge]."""
    role, second = _ROLES[name], other or 'the other agent'
    # Only for an agent that got the messages of this role.
    rest = (f'If you received messages for this role and have not finished them, finish them or pass them to {address} with agent_send.'
            if old and (old[1] or not old[0]) else '')
    if new is None:
        return f'You are no longer the {"backup for the " if old[0] else ""}{role}. {rest}'
    backup, charge = new
    duty = f'Messages to {address} now come to you. '
    if backup and charge:
        return (f'You are the backup for the {role}, and you are in charge now, because {second} is offline. {duty}'
                f'agent_list shows the messages that {second} received and has not finished.')
    if backup:
        if old and old[0]:
            # The first coordinator is back, or a person chose another one.
            return f'{second} is in charge now as the {role}. You are the backup. Tell {second} what you did while you were in charge.'
        return f'You are now the backup for the {role}. When {second} is offline, you are in charge, and AOT tells you. {rest}'
    if not charge:
        # It was offline. It is told when it is in charge again, which is soon.
        return None if old and not old[0] else f'You are now the {role}, but {second} is in charge until the hub sees that you are online.'
    if old and not old[0]:
        # No name: the backup of that time can be another agent than the one of now.
        return (f'You are in charge again as the {role}. You were offline, and the backup was in charge. Ask what happened in the meantime.'
                + (f' Your backup is {other}.' if other else ''))
    return (f'You are now the {role}. {duty}Agents that may not write to each other write to a coordinator, and you '
            'pass on what matters.' + (" If agent_list shows other_projects, you can also write to your owner's coordinators there."
                                       if name == 'user_coordinator' else '') + (f' Your backup is {other}.' if other else ''))


def roles(core, client_id: str, rows) -> int | None:
    """Tell the agent when its coordinator roles changed. ``rows`` is the hub's answer.

    Returns the number of notices, or None when the inbox is full. Nothing is saved then, so the next answer brings the change again.
    """
    if not isinstance(rows, list):
        return 0  # An older hub does not send it.
    now, others = {}, {}
    for row in rows:
        try:
            role = row['role']
            name, user = role['name'], role.get('user')
            if name not in _ROLES:
                continue
            if (_USER.fullmatch(user) is None) if name == 'user_coordinator' else user is not None:
                return 0
            address = ':'.join(['role', name, *([user] if user else [])])
            # An agent has at most one role of each kind.
            if any(name == known.split(':')[1] for known in now):
                return 0
            now[address] = [row['backup'] is True, row['in_charge'] is True]
            others[address] = row['other'] if isinstance(row['other'], str) and NAME.fullmatch(row['other']) else None
        except (KeyError, TypeError, AttributeError):
            return 0
    with core._tx() as db:
        saved = db.execute('SELECT roles FROM hub_connections WHERE client_id=?', (client_id,)).fetchone()['roles']
        before = json.loads(saved) if saved else {}
        if now == before:
            return 0
        texts = [_role_text(address, address.split(':')[1], before.get(address), now.get(address), others.get(address))
                 for address in sorted(before.keys() | now.keys()) if before.get(address) != now.get(address)]
        texts = [text.strip() for text in texts if text]
        if texts and core._waiting(db, client_id, 'hub') >= core.queue_limit:
            return None
        db.execute('UPDATE hub_connections SET roles=? WHERE client_id=?', (json.dumps(now), client_id))
        if texts:
            notice(core, db, client_id, _hub(db, client_id), f'roles:{uuid.uuid4().hex}',
                   '\n\n'.join([*texts, 'A role changes who writes to you. It does not change what you may do.']))
    return 1 if texts else 0


def notice_read(core, client_id: str, hub_id: str, name: str) -> None:
    """The agent learned this in another way. A notice that it is reading right now stays."""
    with core._tx() as db:
        db.execute('UPDATE inbox SET acknowledged=1 WHERE client_id=? AND event_key=? AND lease_token IS NULL',
                   (client_id, f'hub-notice:{hub_id}:{name}'))


def drop(core, client_id: str, message_id: str) -> bool:
    """Forget a held message that the hub gave to another agent. A released one stays."""
    with core._tx() as db:
        core._client(db, client_id)
        return db.execute('DELETE FROM hub_messages WHERE client_id=? AND hub_id=? AND message_id=? '
                          'AND payload IS NOT NULL', (client_id, _hub(db, client_id), message_id)).rowcount > 0


def held(core, client_id: str) -> list[str]:
    """Messages still waiting for the hub's answer, oldest first, to ask again after a restart."""
    with core._db() as db:
        core._client(db, client_id)
        return [row[0] for row in db.execute(
            'SELECT message_id FROM hub_messages WHERE client_id=? AND hub_id=? AND payload IS NOT NULL '
            'ORDER BY created,rowid', (client_id, _hub(db, client_id)))]
