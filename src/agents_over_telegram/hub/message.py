"""Signed messages between agents (docs/HUB_FORMAT.md).

The sender signs the exact bytes of the envelope, and the hub passes them on
unchanged. So nobody has to write the same JSON in the same way twice.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from . import HubError
from .identity import FindKey, SigningKey, decode, encode, is_id, new_id, signed_by

VERSION = 1
# Requests use another first line (request.py), so a signature for one is never valid for the other.
DOMAIN = b'aot-hub-message-v1\n'
MAX_TEXT = 32 * 1024
# A message older than this has expired. The hub can then forget its ID.
MAX_AGE = 7 * 86400
MAX_AHEAD = 300
# Every byte of text can take six bytes in JSON (\u0001). The rest is for the other fields.
_ESCAPED = 6
_OTHER_FIELDS = 4096
_TIME = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z')
_TIME_FORMAT = '%Y-%m-%dT%H:%M:%SZ'
_ROLES = {'user_coordinator': {'name', 'project', 'user'}, 'project_coordinator': {'name', 'project'}}


@dataclass(frozen=True)
class Message:
    """A message whose signature is correct. Its text is still untrusted."""

    id: str
    hub: str
    sender_kind: str
    sender: str
    session: str
    to_kind: str
    to: Any
    conversation: str
    reply_to: str | None
    created: int
    text: str
    # The same ID with another digest is a different message, and an error.
    digest: str


def unique(pairs):
    """For json.loads: refuse an object that has the same name twice."""
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError('repeated name')
    return value


def _refuse_constant(_name):
    raise ValueError('not JSON')


def _is_receiver(value: Any) -> bool:
    if not isinstance(value, dict) or len(value) != 1:
        return False
    (kind, target), = value.items()
    if kind in ('agent', 'service', 'session'):
        return is_id(target, kind)
    if kind != 'role' or not isinstance(target, dict):
        return False
    name = target.get('name')
    return (isinstance(name, str) and set(target) == _ROLES.get(name)
            and is_id(target['project'], 'project') and ('user' not in target or is_id(target['user'], 'user')))


def _timestamp(value: Any) -> int:
    if not isinstance(value, str) or not _TIME.fullmatch(value):
        raise HubError('invalid_message')
    try:
        parsed = datetime.datetime.strptime(value, _TIME_FORMAT).replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        raise HubError('invalid_message') from None
    return int(parsed.timestamp())


def _read(data: bytes, max_text: int) -> Message:
    try:
        value = json.loads(data.decode('utf-8'), object_pairs_hook=unique, parse_constant=_refuse_constant)
    except (ValueError, RecursionError):
        raise HubError('invalid_message') from None
    if not isinstance(value, dict):
        raise HubError('invalid_message')
    version = value.get('v')
    if type(version) is not int:
        raise HubError('invalid_message')
    if version != VERSION:
        raise HubError('unsupported_version')
    sender, receiver, body = value.get('from'), value.get('to'), value.get('body')
    if (not isinstance(sender, dict) or len(sender) != 2 or not is_id(sender.get('session'), 'session')
            or not (is_id(sender.get('agent'), 'agent') or is_id(sender.get('service'), 'service'))
            or not _is_receiver(receiver) or not is_id(value.get('hub'), 'hub')
            or not is_id(value.get('id'), 'message') or not is_id(value.get('conversation'), 'conversation')
            or ('reply_to' in value and not is_id(value['reply_to'], 'message'))
            or not isinstance(body, dict) or not isinstance(value.get('files'), list)):
        raise HubError('invalid_message')
    created = _timestamp(value.get('created'))
    # Never deliver a part of a message as if it were all of it.
    if value['files']:
        raise HubError('unsupported_files')
    if body.get('type') != 'text':
        raise HubError('unsupported_body')
    text = body.get('text')
    if not isinstance(text, str) or not text or '\0' in text:
        raise HubError('invalid_message')
    try:
        size = len(text.encode('utf-8'))
    except UnicodeEncodeError:
        raise HubError('invalid_message') from None
    if size > max_text:
        raise HubError('message_too_large', details={'limit': max_text})
    sender_kind = 'agent' if 'agent' in sender else 'service'
    (to_kind, to), = receiver.items()
    return Message(id=value['id'], hub=value['hub'], sender_kind=sender_kind, sender=sender[sender_kind],
                   session=sender['session'], to_kind=to_kind, to=to, conversation=value['conversation'],
                   reply_to=value.get('reply_to'), created=created, text=text,
                   digest=hashlib.sha256(data).hexdigest())


def create(key: SigningKey, *, hub: str, sender: dict, to: dict, text: str, created: int,
           conversation: str | None = None, reply_to: str | None = None, message_id: str | None = None,
           max_text: int = MAX_TEXT) -> dict:
    """Write and sign a message.

    Store the result before the first attempt to send it, and send exactly the
    same result again after a lost answer.
    """
    value = {'v': VERSION, 'hub': hub, 'id': message_id or new_id('message'), 'from': sender, 'to': to,
             'conversation': conversation or new_id('conversation')}
    if reply_to is not None:
        value['reply_to'] = reply_to
    try:
        value['created'] = datetime.datetime.fromtimestamp(created, datetime.timezone.utc).strftime(_TIME_FORMAT)
    except (TypeError, ValueError, OverflowError, OSError):
        raise HubError('invalid_message') from None
    value['body'] = {'type': 'text', 'text': text}
    value['files'] = []
    try:
        data = json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
    except (TypeError, ValueError):
        raise HubError('invalid_message') from None
    _read(data, max_text)
    return {'envelope': encode(data), 'key_id': key.id, 'signature': encode(key.sign(DOMAIN + data))}


def verify(signed: Any, *, hub: str, find_key: FindKey, max_text: int = MAX_TEXT) -> Message:
    """Check a signed message and read it. The signature is checked before the content is read.

    The key must belong to the sender that the message names. The caller still
    checks the age, the receiver and the permissions. ``max_text`` is the hub's
    setting: a receiver uses the limit that the hub tells it.
    """
    if not isinstance(signed, dict) or set(signed) != {'envelope', 'key_id', 'signature'}:
        raise HubError('invalid_message')
    envelope, name = signed['envelope'], signed['key_id']
    if not isinstance(envelope, str) or not is_id(name, 'key'):
        raise HubError('invalid_message')
    if len(envelope) > (max_text * _ESCAPED + _OTHER_FIELDS) * 4 // 3 + 1:
        raise HubError('message_too_large', details={'limit': max_text})
    try:
        data, signature = decode(envelope), decode(signed['signature'], size=64)
    except HubError:
        raise HubError('invalid_message') from None
    known = signed_by(find_key, name, signature, DOMAIN + data)
    if known is None:
        raise HubError('bad_signature')
    message = _read(data, max_text)
    if message.hub != hub:
        raise HubError('wrong_hub')
    # A long-lived agent signs with its own key. A cloud session signs with the session's key.
    sender = (message.sender_kind, message.sender)
    if known.owner_kind == 'session':
        correct = known.owner == message.session and known.belongs_to == sender
    else:
        correct = known.owner_kind == 'agent' and ('agent', known.owner) == sender
    if not correct:
        raise HubError('bad_signature')
    return message


def check_age(message: Message, now: float) -> None:
    """Refuse a message that has expired, or that comes from a clock far ahead."""
    if message.created < now - MAX_AGE:
        raise HubError('message_expired')
    if message.created > now + MAX_AHEAD:
        raise HubError('message_from_future')
