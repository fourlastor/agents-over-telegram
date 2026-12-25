"""Write tests/data/hub_vectors.json, the fixed examples of docs/HUB_FORMAT.md.

Run it only for a deliberate change of the format:
``python tests/make_hub_vectors.py``. The keys here are public test keys.
"""
import json
from pathlib import Path

from agents_over_telegram.hub import identity, message, request

PATH = Path(__file__).parent / 'data' / 'hub_vectors.json'
NOW = 1798050000


def an_id(kind, number):
    return f'{identity.ID_KINDS[kind]}_{number:032x}'


HUB, OTHER_HUB = an_id('hub', 1), an_id('hub', 2)
PROJECT, USER = an_id('project', 1), an_id('user', 1)
ALICE, BOB = an_id('agent', 1), an_id('agent', 2)
SERVICE = an_id('service', 1)
ALICE_SESSION, CLOUD_SESSION = an_id('session', 1), an_id('session', 2)
MESSAGE, CONVERSATION = an_id('message', 1), an_id('conversation', 1)
KEYS = {'alice': (identity.SigningKey.from_seed(bytes([1]) * 32), 'agent', ALICE),
        'bob': (identity.SigningKey.from_seed(bytes([2]) * 32), 'agent', BOB),
        'cloud': (identity.SigningKey.from_seed(bytes([3]) * 32), 'session', CLOUD_SESSION),
        'service': (identity.SigningKey.from_seed(bytes([4]) * 32), 'service', SERVICE),
        'unknown': (identity.SigningKey.from_seed(bytes([5]) * 32), None, None)}


def content(**changes):
    value = {'v': 1, 'hub': HUB, 'id': MESSAGE, 'from': {'agent': ALICE, 'session': ALICE_SESSION},
             'to': {'agent': BOB}, 'conversation': CONVERSATION, 'created': '2026-12-23T18:20:00Z',
             'body': {'type': 'text', 'text': 'Hello, Bob. Perché no? 👋'}, 'files': []}
    value.update(changes)
    return {name: item for name, item in value.items() if item is not None}


def signed(value, key='alice', domain=message.DOMAIN):
    data = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()
    key = KEYS[key][0]
    return {'envelope': identity.encode(data), 'key_id': key.id, 'signature': identity.encode(key.sign(domain + data))}


def messages():
    good = signed(content())
    text = json.dumps(content(), separators=(',', ':'))
    role = {'name': 'user_coordinator', 'project': PROJECT, 'user': USER}
    cases = [
        ('text to an agent', good, None),
        ('reply to an agent', signed(content(reply_to=an_id('message', 9))), None),
        ('to a session', signed(content(to={'session': ALICE_SESSION})), None),
        ('to a service account', signed(content(to={'service': SERVICE})), None),
        ('to a user coordinator', signed(content(to={'role': role})), None),
        ('to a project coordinator',
         signed(content(to={'role': {'name': 'project_coordinator', 'project': PROJECT}})), None),
        ('from a cloud session, signed with its own key',
         signed(content(**{'from': {'service': SERVICE, 'session': CLOUD_SESSION}}), 'cloud'), None),
        ('unknown field is ignored', signed(content(later='value')), None),
        ('spaces in the JSON are kept', signed(json.dumps(content(), indent=1).encode()), None),
        ('changed text', {**good, 'envelope': signed(content(body={'type': 'text', 'text': 'Hi'}))['envelope']},
         'bad_signature'),
        ('another key signed it', signed(content(), 'bob'), 'bad_signature'),
        ('key ID of another key', {**signed(content(), 'bob'), 'key_id': KEYS['alice'][0].id}, 'bad_signature'),
        ('unknown key', signed(content(), 'unknown'), 'bad_signature'),
        ('service account key signs a message',
         signed(content(**{'from': {'service': SERVICE, 'session': CLOUD_SESSION}}), 'service'), 'bad_signature'),
        ('cloud session names an agent',
         signed(content(**{'from': {'agent': ALICE, 'session': CLOUD_SESSION}}), 'cloud'), 'bad_signature'),
        ('cloud session names another service account',
         signed(content(**{'from': {'service': an_id('service', 2), 'session': CLOUD_SESSION}}), 'cloud'),
         'bad_signature'),
        ('cloud session names another session',
         signed(content(**{'from': {'service': SERVICE, 'session': ALICE_SESSION}}), 'cloud'), 'bad_signature'),
        ('signature made for a request', signed(content(), domain=b'aot-hub-request-v1\n'), 'bad_signature'),
        ('no first line in the signature', signed(content(), domain=b''), 'bad_signature'),
        ('message for another hub', signed(content(hub=OTHER_HUB)), 'wrong_hub'),
        ('newer version', signed(content(v=2)), 'unsupported_version'),
        ('version is true', signed(content(v=True)), 'invalid_message'),
        ('files', signed(content(files=[{'id': 'x'}])), 'unsupported_files'),
        ('another kind of body', signed(content(body={'type': 'encrypted'})), 'unsupported_body'),
        ('two receivers', signed(content(to={'agent': BOB, 'session': ALICE_SESSION})), 'invalid_message'),
        ('no receiver', signed(content(to={})), 'invalid_message'),
        ('unknown role', signed(content(to={'role': {**role, 'name': 'owner'}})), 'invalid_message'),
        ('user coordinator without a user',
         signed(content(to={'role': {'name': 'user_coordinator', 'project': PROJECT}})), 'invalid_message'),
        ('two senders', signed(content(**{'from': {'agent': ALICE, 'service': SERVICE, 'session': ALICE_SESSION}})),
         'invalid_message'),
        ('no session', signed(content(**{'from': {'agent': ALICE}})), 'invalid_message'),
        ('ID of the wrong kind', signed(content(id=CONVERSATION)), 'invalid_message'),
        ('ID in capital letters', signed(content(id=MESSAGE.replace('1', 'A'))), 'invalid_message'),
        ('reply_to is null', signed(text[:-1].encode() + b',"reply_to":null}'), 'invalid_message'),
        ('time without a time zone', signed(content(created='2026-12-23T18:20:00')), 'invalid_message'),
        ('date that does not exist', signed(content(created='2026-02-30T18:20:00Z')), 'invalid_message'),
        ('empty text', signed(content(body={'type': 'text', 'text': ''})), 'invalid_message'),
        ('NUL in the text', signed(content(body={'type': 'text', 'text': 'a\0b'})), 'invalid_message'),
        ('half of a character pair', signed(text.replace('Hello', '\\ud83d').encode()), 'invalid_message'),
        ('repeated field', signed(text[:-1].encode() + b',"v":1}'), 'invalid_message'),
        ('not a number', signed(text[:-1].encode() + b',"later":NaN}'), 'invalid_message'),
        ('not UTF-8', signed(b'\xff' + text.encode()), 'invalid_message'),
        ('not an object', signed(b'[]'), 'invalid_message'),
        ('extra field outside the envelope', {**good, 'from': ALICE}, 'invalid_message'),
        ('padded base64', {**good, 'signature': good['signature'] + '=='}, 'invalid_message'),
        ('short signature', {**good, 'signature': good['signature'][:40]}, 'invalid_message'),
    ]
    return [{'name': name, 'signed': value, 'error': error} for name, value, error in cases]


def requests():
    body = b'{"limit":20}'
    path, now = '/v1/inbox/fetch', NOW * 1000
    nonce = identity.encode(bytes(range(16)))

    def case(name, error=None, key='alice', change=None, hub=HUB, at=now, **sent):
        headers = request.sign(KEYS[key][0], hub=hub, path=path, body=body, now_ms=at, nonce=nonce)
        headers.update(change or {})
        return {'name': name, 'method': 'POST', 'target': path, 'body': body.decode(), 'headers': headers,
                'error': error, **sent}

    bob = request.sign(KEYS['bob'][0], hub=HUB, path=path, body=body, now_ms=now, nonce=nonce)
    failed = 'sign_in_failed'
    return [
        case('correct request'),
        case('5 minutes old', at=now - 300_000),
        case('5 minutes ahead', at=now + 300_000),
        case('too old', 'clock_wrong', at=now - 300_001),
        case('too far ahead', 'clock_wrong', at=now + 300_001),
        case('old, and changed', failed, at=now - 300_001, body='{}'),
        case('changed body', failed, body='{"limit":50}'),
        case('changed path', failed, target='/v1/inbox/wait'),
        case('query', failed, target=path + '?limit=50'),
        case('final slash', failed, target=path + '/'),
        case('repeated slash', failed, target='/v1//inbox/fetch'),
        case('percent sign in the path', failed, target='/v1/inbox/%66etch'),
        case('dots in the path', failed, target='/v1/agents/../inbox/fetch'),
        case('another method', failed, method='PUT'),
        case('another nonce', failed, change={request.NONCE_HEADER: identity.encode(bytes(16))}),
        case('short nonce', failed, change={request.NONCE_HEADER: 'AAAA'}),
        case('another time', failed, change={request.TIME_HEADER: str(now + 1)}),
        case('time with a sign', failed, change={request.TIME_HEADER: f'+{now}'}),
        case('for another hub', failed, hub=OTHER_HUB),
        case('unknown key', failed, key='unknown'),
        case('key ID of another key', failed, change={request.KEY_HEADER: KEYS['alice'][0].id,
                                                     request.SIGNATURE_HEADER: bob[request.SIGNATURE_HEADER]}),
        case('signature made for a message', failed, change={request.SIGNATURE_HEADER: signed(content())['signature']}),
    ]


def build():
    return {'note': 'Public test keys. Written by tests/make_hub_vectors.py.', 'hub': HUB, 'now': NOW,
            'keys': [{'name': name, 'seed': identity.encode(bytes([number]) * 32), 'public': identity.encode(key.public),
                      'key_id': key.id, 'fingerprint': identity.fingerprint(key.public),
                      'owner_kind': kind, 'owner': owner,
                      'belongs_to': ['service', SERVICE] if kind == 'session' else None}
                     for number, (name, (key, kind, owner)) in enumerate(KEYS.items(), 1)],
            'emoji': [{'public': identity.encode(key.public), 'agent_value': identity.encode(bytes([number]) * 32),
                       'hub_value': identity.encode(bytes([number + 100]) * 32),
                       'commitment': identity.encode(identity.check_commitment(HUB, key.public, bytes([number]) * 32)),
                       'emoji': identity.check_emoji(HUB, key.public, bytes([number]) * 32, bytes([number + 100]) * 32)}
                      for number, (key, _, _) in enumerate(KEYS.values(), 1)],
            'messages': messages(), 'requests': requests()}


if __name__ == '__main__':
    PATH.write_text(json.dumps(build(), indent=1, ensure_ascii=False) + '\n', encoding='utf-8', newline='\n')
