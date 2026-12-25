"""The hub's message format, keys and signed requests, against fixed examples."""
import json
import os
import stat

import pytest

from agents_over_telegram.credentials import CredentialError
from agents_over_telegram.hub import HubError, identity, message, request
from make_hub_vectors import ALICE, ALICE_SESSION, BOB, HUB, PATH, build

VECTORS = json.loads(PATH.read_text(encoding='utf-8'))
NOW = VECTORS['now']
KNOWN = {key['key_id']: identity.KnownKey(identity.decode(key['public']), key['owner_kind'], key['owner'],
                                           tuple(key['belongs_to']) if key['belongs_to'] else None)
         for key in VECTORS['keys'] if key['owner']}
KEY = identity.SigningKey.from_seed(bytes([1]) * 32)


def names(cases):
    return [case['name'] for case in cases]


def write(text='hello', **changes):
    values = {'hub': HUB, 'sender': {'agent': ALICE, 'session': ALICE_SESSION}, 'to': {'agent': BOB},
              'text': text, 'created': NOW, **changes}
    return message.create(KEY, **values)


def read(signed, **options):
    return message.verify(signed, hub=HUB, find_key=KNOWN.get, **options)


def code(call, *args, **kwargs):
    with pytest.raises(HubError) as error:
        call(*args, **kwargs)
    return error.value.code


def test_the_examples_did_not_change():
    assert build() == VECTORS


@pytest.mark.parametrize('case', VECTORS['messages'], ids=names(VECTORS['messages']))
def test_message_examples(case):
    if case['error']:
        assert code(read, case['signed']) == case['error']
    else:
        assert read(case['signed']).hub == HUB


@pytest.mark.parametrize('case', VECTORS['requests'], ids=names(VECTORS['requests']))
def test_request_examples(case):
    used = []

    def check():
        return request.verify(case['headers'], hub=HUB, method=case['method'], target=case['target'],
                              body=case['body'].encode(), now_ms=NOW * 1000, find_key=KNOWN.get,
                              use_nonce=lambda *nonce: used.append(nonce) or True)

    if case['error']:
        assert code(check) == case['error']
        # A refused request never uses up a nonce.
        assert not used
    else:
        assert check().owner == ALICE
        assert len(used) == 1


def test_a_created_message_reads_back():
    signed = write('Perché no? 👋\x01', reply_to=identity.new_id('message'))
    result = read(signed)
    assert (result.sender_kind, result.sender, result.session) == ('agent', ALICE, ALICE_SESSION)
    assert (result.to_kind, result.to, result.created) == ('agent', BOB, NOW)
    assert result.text == 'Perché no? 👋\x01'
    assert identity.is_id(result.reply_to, 'message')


def test_the_digest_shows_whether_a_repeated_id_is_the_same_message():
    same = {'message_id': identity.new_id('message'), 'conversation': identity.new_id('conversation')}
    assert write(**same) == write(**same)
    assert read(write(**same)).digest == read(write(**same)).digest
    assert read(write(**same)).digest != read(write('other', **same)).digest


@pytest.mark.parametrize('character', ['a', 'é', '👋', '\x01', '"'])
def test_the_size_limit_counts_bytes_of_text(character):
    fits = character * (message.MAX_TEXT // len(character.encode()))
    assert read(write(fits)).text == fits
    assert code(write, fits + character) == 'message_too_large'
    # The receiver checks it again, whatever the sender allowed.
    large = write(fits + character, max_text=message.MAX_TEXT * 2)
    assert code(read, large) == 'message_too_large'


def test_a_huge_envelope_is_refused_before_it_is_decoded(monkeypatch):
    monkeypatch.setattr(message, 'decode', lambda *_args, **_kwargs: pytest.fail('decoded'))
    assert code(read, {**write(), 'envelope': 'A' * 1_000_000}) == 'message_too_large'


def test_deep_json_is_refused():
    data = b'[' * 100_000
    signed = {'envelope': identity.encode(data), 'key_id': KEY.id,
              'signature': identity.encode(KEY.sign(message.DOMAIN + data))}
    assert code(read, signed) == 'invalid_message'


def test_the_sender_cannot_write_a_message_that_receivers_refuse():
    assert code(write, '') == 'invalid_message'
    assert code(write, 'half \ud83d') == 'invalid_message'
    assert code(write, to={'agent': 'bob'}) == 'invalid_message'
    for created in (-10 ** 20, 10 ** 20, float('nan'), None):
        assert code(write, created=created) == 'invalid_message'


def test_age():
    result = read(write())
    for now in (NOW, NOW + message.MAX_AGE, NOW - message.MAX_AHEAD):
        message.check_age(result, now)
    assert code(message.check_age, result, NOW + message.MAX_AGE + 1) == 'message_expired'
    assert code(message.check_age, result, NOW - message.MAX_AHEAD - 1) == 'message_from_future'


def test_a_request_works_only_once():
    used = {}

    def use_nonce(key, nonce, until):
        if (key, nonce) in used:
            return False
        used[(key, nonce)] = until
        return True

    headers = request.sign(KEY, hub=HUB, path='/v1/messages', body=b'{}', now_ms=NOW * 1000)

    def check():
        return request.verify(headers, hub=HUB, method='POST', target='/v1/messages', body=b'{}',
                              now_ms=NOW * 1000, find_key=KNOWN.get, use_nonce=use_nonce)

    assert check().owner == ALICE
    assert code(check) == 'sign_in_failed'
    # The nonce is kept until the request is too old to be accepted.
    assert used[(KEY.id, headers[request.NONCE_HEADER])] == NOW * 1000 + request.MAX_CLOCK_DIFFERENCE_MS


def test_a_wrong_clock_learns_the_hub_time():
    headers = request.sign(KEY, hub=HUB, path='/v1/messages', body=b'', now_ms=1)
    with pytest.raises(HubError) as error:
        request.verify(headers, hub=HUB, method='POST', target='/v1/messages', body=b'', now_ms=NOW * 1000,
                       find_key=KNOWN.get, use_nonce=lambda *_: True)
    assert (error.value.code, error.value.details) == ('clock_wrong', {'hub_time_ms': NOW * 1000})


def test_a_missing_header_fails_like_any_other():
    headers = request.sign(KEY, hub=HUB, path='/v1/messages', body=b'', now_ms=NOW * 1000)
    for name in headers:
        rest = {key: value for key, value in headers.items() if key != name}
        assert code(request.verify, rest, hub=HUB, method='POST', target='/v1/messages', body=b'', now_ms=NOW * 1000,
                    find_key=KNOWN.get, use_nonce=lambda *_: True) == 'sign_in_failed'


def test_a_session_key_without_an_owner_is_refused():
    case = next(case for case in VECTORS['messages'] if case['name'].startswith('from a cloud session'))
    known = KNOWN[case['signed']['key_id']]
    alone = identity.KnownKey(known.public, known.owner_kind, known.owner)
    assert code(message.verify, case['signed'], hub=HUB, find_key=lambda _name: alone) == 'bad_signature'


def test_a_key_store_that_returns_the_wrong_key_is_refused():
    other = identity.SigningKey.create()
    wrong = identity.KnownKey(other.public, 'agent', ALICE)
    assert code(message.verify, write(), hub=HUB, find_key=lambda _name: wrong) == 'bad_signature'


@pytest.mark.parametrize('value', ['reviewer@hub.example.com', f'reviewer/{ALICE_SESSION}@hub.example.com', 'a@localhost'])
def test_addresses(value):
    assert str(identity.parse_address(value)) == value


@pytest.mark.parametrize('value', [
    None, '', 'reviewer', '@hub.example.com', 'reviewer@', 'Reviewer@hub.example.com', '-a@hub.example.com',
    'a' * 64 + '@hub.example.com', 'a/b@hub.example.com', 'a/@hub.example.com', f'/{ALICE_SESSION}@hub.example.com',
    'a@b@hub.example.com', 'a@hub..com', 'a@-hub.com', 'a@hub.example.com\n', 'a@hub_1.com', 'а@hub.example.com'])
def test_wrong_addresses(value):
    assert code(identity.parse_address, value) == 'invalid_address'


def test_ids_are_ascii_and_have_the_right_kind():
    assert all(identity.is_id(identity.new_id(kind), kind) for kind in identity.ID_KINDS)
    assert not identity.is_id(BOB, 'user')
    assert not identity.is_id('agt_' + '٣' * 32, 'agent')
    assert not identity.is_id(BOB + '\n', 'agent')


def test_a_saved_key_is_private_and_never_replaced(tmp_path):
    path = tmp_path / 'hub' / 'key.json'
    key = identity.SigningKey.create()
    key.save(path)
    assert identity.SigningKey.load(path).id == key.id
    if os.name != 'nt':
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with pytest.raises(CredentialError):
        identity.SigningKey.create().save(path)
    assert json.loads(path.read_text())['seed'] not in repr(key)


def test_a_damaged_key_file_is_refused(tmp_path):
    path = tmp_path / 'hub' / 'key.json'
    identity.SigningKey.create().save(path)
    path.write_text('{"type":"aot-hub-key-v1","seed":"AAAA"}')
    assert code(identity.SigningKey.load, path) == 'invalid_key'


def test_the_emoji_can_be_told_apart():
    assert len(identity.EMOJI) == 64 == len({name for _, name in identity.EMOJI}) == len({sign for sign, _ in identity.EMOJI})
    one = VECTORS['emoji'][0]
    public, mine, theirs = (identity.decode(one[name], size=32) for name in ('public', 'agent_value', 'hub_value'))
    shown = {identity.check_emoji(hub, key, agent, other) for hub, key, agent, other in (
        (HUB, public, mine, theirs), ('hub_' + '9' * 32, public, mine, theirs), (HUB, bytes(32), mine, theirs),
        (HUB, public, bytes(32), theirs), (HUB, public, mine, bytes(32)))}
    assert len(shown) == 5 and one['emoji'] in shown
