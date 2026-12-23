"""Signed requests to the hub (docs/HUB_FORMAT.md).

Every request is signed, so no secret is ever sent. The signature covers the
hub, the method, the path and the body, and a request works only once.
"""
from __future__ import annotations

import hashlib
import re
import secrets
from typing import Callable, Mapping

from . import HubError
from .identity import FindKey, KnownKey, SigningKey, decode, encode, is_id, signed_by

DOMAIN = 'aot-hub-request-v1'
MAX_CLOCK_DIFFERENCE_MS = 5 * 60 * 1000
KEY_HEADER = 'x-aot-hub-key'
TIME_HEADER = 'x-aot-hub-time'
NONCE_HEADER = 'x-aot-hub-nonce'
SIGNATURE_HEADER = 'x-aot-hub-signature'
# One spelling per path: no query, no percent signs, no dots, no repeated or final slash.
_PATH = re.compile(r'/v1(?:/[a-z]+(?:-[a-z]+)*)+')
_TIME = re.compile(r'[1-9][0-9]{0,15}')

# (key ID, nonce, last valid time in ms) -> False if this nonce was used before.
# It must store the nonce until after that time, also across a restart.
UseNonce = Callable[[str, str, int], bool]


def _signed_bytes(hub: str, key: str, method: str, path: str, body: bytes, time_ms: str, nonce: str) -> bytes:
    return '\n'.join((DOMAIN, hub, key, method, path, hashlib.sha256(body).hexdigest(), time_ms, nonce)).encode('ascii')


def sign(key: SigningKey, *, hub: str, path: str, body: bytes, now_ms: int, nonce: str | None = None) -> dict[str, str]:
    """The headers for one POST request. A new attempt needs new headers."""
    if not is_id(hub, 'hub') or not _PATH.fullmatch(path):
        raise HubError('invalid_request')
    nonce = encode(secrets.token_bytes(16)) if nonce is None else nonce
    data = _signed_bytes(hub, key.id, 'POST', path, body, str(now_ms), nonce)
    return {KEY_HEADER: key.id, TIME_HEADER: str(now_ms), NONCE_HEADER: nonce, SIGNATURE_HEADER: encode(key.sign(data))}


def verify(headers: Mapping[str, str], *, hub: str, method: str, target: str, body: bytes, now_ms: int,
           find_key: FindKey, use_nonce: UseNonce) -> KnownKey:
    """Check one request and return the key that signed it.

    ``headers`` has lowercase names. ``target`` is the request target exactly as
    it arrived, with any query. Every failure is ``sign_in_failed``, except for
    a wrong clock, which only a request with a correct signature can learn.
    The caller must allow a service account's key only for starting a session.
    """
    name, time_ms = headers.get(KEY_HEADER), headers.get(TIME_HEADER)
    nonce = headers.get(NONCE_HEADER)
    if (method != 'POST' or not isinstance(target, str) or not _PATH.fullmatch(target) or not is_id(name, 'key')
            or not isinstance(time_ms, str) or not _TIME.fullmatch(time_ms)):
        raise HubError('sign_in_failed')
    try:
        decode(nonce, size=16)
        signature = decode(headers.get(SIGNATURE_HEADER), size=64)
    except HubError:
        raise HubError('sign_in_failed') from None
    known = signed_by(find_key, name, signature, _signed_bytes(hub, name, method, target, body, time_ms, nonce))
    if known is None:
        raise HubError('sign_in_failed')
    sent = int(time_ms)
    if abs(now_ms - sent) > MAX_CLOCK_DIFFERENCE_MS:
        raise HubError('clock_wrong', details={'hub_time_ms': now_ms})
    if not use_nonce(name, nonce, sent + MAX_CLOCK_DIFFERENCE_MS):
        raise HubError('sign_in_failed')
    return known
