"""Signed HTTP requests from this machine to the agent hub (issues #184 and #188)."""
from __future__ import annotations

import http.client
import ipaddress
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__
from .hub import HubError, request
from .hub.identity import SigningKey, is_id
from .net import RacingHTTPSHandler

# The hub holds a wait open for at most this long; the answer needs a little more.
WAIT_SECONDS = 50
_WAIT_MARGIN = 15
# 20 messages of the largest size, with room for their other fields.
MAX_ANSWER = 16 * 1024 * 1024
_CODE = re.compile(r'[a-z][a-z0-9_]{0,63}')
# The request itself was refused, so the same request would be refused again.
FINAL = {400, 403, 409, 413, 429}


class HubUnavailable(Exception):
    """No usable answer. The hub may have done the work or not: try again with the same content."""


class HubRefused(HubError):
    """The hub answered with an error. ``final`` is False when the connection is the problem, not the content."""

    def __init__(self, status: int, code: str, details: dict):
        super().__init__(code, details=details)
        self.status = status
        self.final = status in FINAL


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def check_url(value: str) -> str:
    """The hub's address: https, or http on this computer only. Without a path."""
    try:
        parts = urllib.parse.urlsplit(value)
        host, _port = parts.hostname, parts.port
    except (ValueError, TypeError, AttributeError):
        raise HubError('invalid_hub_url') from None
    if not host or parts.path not in ('', '/') or parts.query or parts.fragment or '@' in parts.netloc:
        raise HubError('invalid_hub_url')
    if parts.scheme != 'https' and not (parts.scheme == 'http' and _is_local(host)):
        raise HubError('invalid_hub_url')
    return f'{parts.scheme}://{parts.netloc}'


def _is_local(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == 'localhost'


class HubClient:
    def __init__(self, url: str, hub_id: str, key: SigningKey, *, timeout: float = 20, clock=time.time, opener=None):
        if not is_id(hub_id, 'hub'):
            raise HubError('invalid_hub_id')
        self.url = check_url(url)
        self.hub_id = hub_id
        self.key = key
        self.timeout = timeout
        self.clock = clock
        self._opener = opener or urllib.request.build_opener(
            _NoRedirect(), urllib.request.ProxyHandler({}), RacingHTTPSHandler())

    def call(self, path: str, body: dict | None = None, *, timeout: float | None = None) -> dict:
        """Send one request. Every attempt has its own signature, so a caller can simply call again."""
        data = json.dumps(body or {}, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        headers = request.sign(self.key, hub=self.hub_id, path=path, body=data, now_ms=int(self.clock() * 1000))
        call = urllib.request.Request(self.url + path, data=data, method='POST',
                                      headers={**headers, 'Content-Type': 'application/json',
                                               # Cloudflare refuses the default name of Python's library (error 1010).
                                               'User-Agent': f'agents-over-telegram/{__version__}'})
        try:
            with self._opener.open(call, timeout=timeout or self.timeout) as answer:
                status, raw = answer.status, answer.read(MAX_ANSWER + 1)
        except urllib.error.HTTPError as error:
            with error:
                status = error.code
                try:
                    raw = error.read(MAX_ANSWER + 1)
                except (OSError, http.client.HTTPException):
                    raw = b''
        except (OSError, http.client.HTTPException) as error:
            raise HubUnavailable(type(error).__name__) from None
        try:
            value = json.loads(raw) if len(raw) <= MAX_ANSWER else None
        except (ValueError, RecursionError):
            value = None
        if status == 200 and isinstance(value, dict):
            return value
        error = value.get('error') if isinstance(value, dict) else None
        code = error.get('code') if isinstance(error, dict) else None
        if not 400 <= status < 500 or not isinstance(code, str) or not _CODE.fullmatch(code):
            # A proxy in between can answer with its own page: that says nothing about the request.
            raise HubUnavailable(f'http_{status}')
        details = error.get('details')
        raise HubRefused(status, code, details if isinstance(details, dict) else {})

    def wait(self, seconds: int = WAIT_SECONDS) -> bool:
        """Block until a message can be fetched, or the time has passed."""
        return self.call('/v1/inbox/wait', {'seconds': seconds}, timeout=seconds + _WAIT_MARGIN).get('waiting') is True
