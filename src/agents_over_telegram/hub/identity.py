"""IDs, names, addresses and keys of everyone who uses the hub.

Permissions, the log and signatures use IDs. Names only help people and agents
to find each other.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import re
import secrets
from dataclasses import dataclass
from typing import Any, Callable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from ..credentials import read_private_json, write_private_json
from . import HubError

ID_KINDS = {'hub': 'hub', 'user': 'usr', 'project': 'prj', 'agent': 'agt', 'service': 'svc',
            'session': 'ses', 'key': 'key', 'message': 'msg', 'conversation': 'cnv', 'request': 'req'}
# [0-9], not \d: \d also matches digits of other scripts.
_ID = re.compile(r'([a-z]{3})_[0-9a-f]{32}')
_NAME = re.compile(r'[a-z0-9][a-z0-9-]{0,62}')
_HOST_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')


def new_id(kind: str) -> str:
    return f'{ID_KINDS[kind]}_{secrets.token_hex(16)}'


def is_id(value: Any, kind: str) -> bool:
    match = _ID.fullmatch(value) if isinstance(value, str) else None
    return match is not None and match.group(1) == ID_KINDS[kind]


def is_name(value: Any) -> bool:
    return isinstance(value, str) and _NAME.fullmatch(value) is not None


def is_host(value: str) -> bool:
    return len(value) <= 253 and all(_HOST_LABEL.fullmatch(label) for label in value.split('.'))


@dataclass(frozen=True)
class Address:
    """``name@hub-host`` for an agent, ``name/ses_…@hub-host`` for one of its sessions."""

    name: str
    host: str
    session: str | None = None

    def __str__(self) -> str:
        return f'{self.name}{"/" + self.session if self.session else ""}@{self.host}'


def parse_address(value: Any) -> Address:
    if not isinstance(value, str) or value.count('@') != 1:
        raise HubError('invalid_address')
    local, host = value.split('@')
    name, slash, session = local.partition('/')
    if not is_name(name) or not is_host(host) or (slash and not is_id(session, 'session')):
        raise HubError('invalid_address')
    return Address(name, host, session or None)


def encode(data: bytes) -> str:
    """base64url without padding."""
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def decode(value: Any, *, size: int | None = None) -> bytes:
    """The bytes of ``encode``. Any other spelling of the same bytes is refused."""
    if not isinstance(value, str):
        raise HubError('invalid_encoding')
    try:
        data = base64.b64decode(value.encode('ascii') + b'=' * (-len(value) % 4), altchars=b'-_', validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        raise HubError('invalid_encoding') from None
    if encode(data) != value or (size is not None and len(data) != size):
        raise HubError('invalid_encoding')
    return data


def key_id(public_key: bytes) -> str:
    """A key's ID comes from the key itself, so nobody can give one key another key's ID."""
    return 'key_' + hashlib.sha256(public_key).hexdigest()[:32]


def fingerprint(public_key: bytes) -> str:
    """The start of the key's hash, in groups that a person can compare."""
    digest = hashlib.sha256(public_key).hexdigest()[:20]
    return '-'.join(digest[start:start + 4] for start in range(0, 20, 4))


# The 64 emoji that Matrix uses to compare keys: people tell them apart easily. The order is part of the format.
EMOJI = (
    ('🐶', 'Dog'), ('🐱', 'Cat'), ('🦁', 'Lion'), ('🐎', 'Horse'),
    ('🦄', 'Unicorn'), ('🐷', 'Pig'), ('🐘', 'Elephant'), ('🐰', 'Rabbit'),
    ('🐼', 'Panda'), ('🐓', 'Rooster'), ('🐧', 'Penguin'), ('🐢', 'Turtle'),
    ('🐟', 'Fish'), ('🐙', 'Octopus'), ('🦋', 'Butterfly'), ('🌷', 'Flower'),
    ('🌳', 'Tree'), ('🌵', 'Cactus'), ('🍄', 'Mushroom'), ('🌏', 'Globe'),
    ('🌙', 'Moon'), ('☁️', 'Cloud'), ('🔥', 'Fire'), ('🍌', 'Banana'),
    ('🍎', 'Apple'), ('🍓', 'Strawberry'), ('🌽', 'Corn'), ('🍕', 'Pizza'),
    ('🎂', 'Cake'), ('❤️', 'Heart'), ('😀', 'Smiley'), ('🤖', 'Robot'),
    ('🎩', 'Hat'), ('👓', 'Glasses'), ('🔧', 'Spanner'), ('🎅', 'Santa'),
    ('👍', 'Thumbs up'), ('☂️', 'Umbrella'), ('⌛', 'Hourglass'), ('⏰', 'Clock'),
    ('🎁', 'Gift'), ('💡', 'Light bulb'), ('📕', 'Book'), ('✏️', 'Pencil'),
    ('📎', 'Paperclip'), ('✂️', 'Scissors'), ('🔒', 'Lock'), ('🔑', 'Key'),
    ('🔨', 'Hammer'), ('☎️', 'Telephone'), ('🏁', 'Flag'), ('🚂', 'Train'),
    ('🚲', 'Bicycle'), ('✈️', 'Aeroplane'), ('🚀', 'Rocket'), ('🏆', 'Trophy'),
    ('⚽', 'Ball'), ('🎸', 'Guitar'), ('🎺', 'Trumpet'), ('🔔', 'Bell'),
    ('⚓', 'Anchor'), ('🎧', 'Headphones'), ('📁', 'Folder'), ('📌', 'Pin'),
)
CHECK_SIZE = 32


def check_commitment(hub: str, public_key: bytes, agent_value: bytes) -> bytes:
    """What the agent sends first. It fixes the agent's random value without showing it."""
    return _check_hash('aot-hub-check-v1', hub, public_key, agent_value)


def check_emoji(hub: str, public_key: bytes, agent_value: bytes, hub_value: bytes) -> str:
    """Four emoji with their names, for the owner to compare.

    They are only 24 bits, so nobody may be able to try many values. Therefore
    neither side can choose its value after it has seen the other one: the hub
    gets the agent's commitment first, and the agent shows its value last. Then
    somebody between the two has one guess, right once in 16.7 million times.
    """
    number = int.from_bytes(_check_hash('aot-hub-emoji-v1', hub, public_key, agent_value, hub_value)[:3], 'big')
    return ', '.join(' '.join(EMOJI[number >> shift & 63]) for shift in (18, 12, 6, 0))


def _check_hash(domain: str, hub: str, *values: bytes) -> bytes:
    return hashlib.sha256('\n'.join((domain, hub, *map(encode, values))).encode('ascii')).digest()


class SigningKey:
    """An agent's, session's or service account's private key. It never leaves its machine."""

    def __init__(self, private: Ed25519PrivateKey):
        self._private = private
        self.public = private.public_key().public_bytes_raw()
        self.id = key_id(self.public)

    def __repr__(self) -> str:
        return f'SigningKey({self.id})'

    @classmethod
    def create(cls) -> SigningKey:
        return cls(Ed25519PrivateKey.generate())

    @classmethod
    def from_seed(cls, seed: bytes) -> SigningKey:
        try:
            return cls(Ed25519PrivateKey.from_private_bytes(seed))
        except (ValueError, TypeError):
            raise HubError('invalid_key') from None

    @classmethod
    def load(cls, path) -> SigningKey:
        value = read_private_json(path)
        if value.get('type') != 'aot-hub-key-v1':
            raise HubError('invalid_key')
        try:
            return cls.from_seed(decode(value.get('seed'), size=32))
        except HubError:
            raise HubError('invalid_key') from None

    def save(self, path) -> None:
        """Write a private file. An existing file is never replaced."""
        write_private_json(path, {'type': 'aot-hub-key-v1', 'seed': encode(self._private.private_bytes_raw())})

    def sign(self, data: bytes) -> bytes:
        return self._private.sign(data)


@dataclass(frozen=True)
class KnownKey:
    """A public key, and the one agent, service account or session it belongs to.

    ``belongs_to`` is for a session's key: the ('agent' or 'service', ID) that
    the session works for. The session can write only in that name.
    """

    public: bytes
    owner_kind: str
    owner: str
    belongs_to: tuple[str, str] | None = None


# Returns None for a key that the caller must not accept. That depends on the caller:
# - The hub, for a request or a new message: any key that is not valid now.
# - A receiver: any key that was not valid when the hub accepted the message. A
#   message can wait for days after the key of a cloud session has ended, so the
#   hub still gives out the public keys of ended sessions.
FindKey = Callable[[str], 'KnownKey | None']


def signed_by(find_key: FindKey, name: str, signature: bytes, data: bytes) -> KnownKey | None:
    """The key that signed ``data``, or None."""
    known = find_key(name)
    if known is None or key_id(known.public) != name:
        return None
    try:
        Ed25519PublicKey.from_public_bytes(known.public).verify(signature, data)
    except (InvalidSignature, ValueError):
        return None
    return known
