"""The hub's web interface for agents (docs/HUB_API.md).

A small ASGI application without a framework: every request is a signed POST
with a JSON body, so there is nothing to route, parse or redirect beyond that.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging

from ..credentials import CredentialError
from . import HubError, backup, mail
from .dashboard import Dashboard
from .message import unique
from .request import KEY_HEADER, NONCE_HEADER, SIGNATURE_HEADER, TIME_HEADER
from .store import SETTINGS, Store

LOG = logging.getLogger(__name__)
MAX_WAIT = 50
MAX_WAITS_PER_AGENT = 4
# A waiting request looks again this often: a lease can end, or another process can change the database.
RECHECK = 5
CLEAN_UP_SECONDS = 300
BODY_SECONDS = 20
# The largest message, as message.verify allows it, and some space around it.
MAX_BODY = (SETTINGS['max_text'][2] * 6 + 4096) * 4 // 3 + 4096
# A request to join has only a few short fields, and it can come from a stranger.
MAX_JOIN_BODY = 16 * 1024
_SIGNED = {name.encode() for name in (KEY_HEADER, TIME_HEADER, NONCE_HEADER, SIGNATURE_HEADER)}
_STATUS = {
    'sign_in_failed': 401, 'clock_wrong': 401,
    'not_allowed': 403, 'exchange_paused': 403, 'agent_removed': 403, 'no_coordinator': 403, 'invalid_code': 403,
    'invalid_introduction': 403, 'unknown_project': 403,
    'unknown_path': 404, 'wrong_method': 405, 'request_too_slow': 408,
    'message_conflict': 409, 'session_conflict': 409, 'name_taken': 409, 'key_already_used': 409,
    'message_too_large': 413, 'request_too_large': 413,
    'limit_reached': 429, 'too_many_requests': 429,
    'storage_error': 500, 'internal_error': 500, 'storage_busy': 503,
    'hub_in_review': 503,  # 503, so that the agents keep their messages and try again.
}


def _fields(body: bytes) -> dict:
    try:
        value = json.loads(body.decode('utf-8'), object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise HubError('invalid_request') from None
    if not isinstance(value, dict):
        raise HubError('invalid_request')
    return value


def _only(fields: dict, required: set, optional: set = frozenset()) -> dict:
    if not required <= set(fields) <= required | optional:
        raise HubError('invalid_request')
    return fields


def _plain(scope) -> dict[str, str]:
    return {name.decode('latin-1'): value.decode('latin-1') for name, value in scope['headers']}


class _Wait(asyncio.Event):
    over = False

    def finish(self) -> None:
        self.over = True
        self.set()


class Hub:
    """The ASGI application. Run it in one process only: waiting requests live in its memory."""

    def __init__(self, store: Store):
        self.store = store
        self.dashboard = Dashboard(store)
        self._waiting: dict[str, list[_Wait]] = {}
        self._loop = None
        # Only a restore sets it, and that needs a stopped hub. So it can end while the hub runs, but not start.
        self._in_review = store.in_review()
        self._backup_failed = False
        store.on_mail = self._on_mail

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'lifespan':
            await self._lifespan(receive, send)
        elif scope['type'] == 'http' and self.dashboard.owns(scope):
            await self.dashboard(scope, lambda limit: asyncio.wait_for(
                self._body(_plain(scope), receive, limit), BODY_SECONDS), send)
        elif scope['type'] == 'http':
            await self._http(scope, receive, send)
        elif scope['type'] == 'websocket':
            await send({'type': 'websocket.close', 'code': 1000})

    async def _lifespan(self, receive, send):
        cleaner = None
        while True:
            event = await receive()
            if event['type'] == 'lifespan.startup':
                cleaner = asyncio.create_task(self._clean_up())
                await send({'type': 'lifespan.startup.complete'})
            else:
                if cleaner is not None:
                    cleaner.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await cleaner
                await send({'type': 'lifespan.shutdown.complete'})
                return

    async def _clean_up(self):
        while True:
            try:
                await asyncio.to_thread(self.store.clean_up)
            except HubError as error:
                LOG.error('clean-up failed: %s', error.code)
            await asyncio.to_thread(self._back_up)
            await asyncio.sleep(CLEAN_UP_SECONDS)

    def _back_up(self) -> None:
        """Once a day. After a failure, the next clean-up tries again, and the operators are told once."""
        directory, now = self.store.path.parent, self.store.clock()
        try:
            if backup.due(directory, now):
                backup.make(directory, now)
            self._backup_failed = False
        except (HubError, CredentialError) as error:
            LOG.error('backup failed: %s', getattr(error, 'code', error))
            if not self._backup_failed:
                self._backup_failed = True
                with contextlib.suppress(HubError), self.store.tx() as db:
                    self.store.notify(db, 'backup_failed')

    def stop_waiting(self) -> None:
        """Answer every waiting request now, so that a stop does not take up to 50 seconds."""
        for waits in self._waiting.values():
            for wait in waits:
                wait.finish()

    async def _http(self, scope, receive, send):
        try:
            status, answer = 200, await self._answer(scope, receive)
        except HubError as error:
            status, answer = _STATUS.get(error.code, 400), {'error': {'code': error.code, 'details': error.details}}
        except Exception:
            # The text of an unexpected error could contain a message, so log only where it happened.
            LOG.error('request failed', exc_info=LOG.isEnabledFor(logging.DEBUG))
            status, answer = 500, {'error': {'code': 'internal_error', 'details': {}}}
        if answer is None:
            return
        body = json.dumps(answer, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        await send({'type': 'http.response.start', 'status': status, 'headers': [
            (b'content-type', b'application/json'), (b'content-length', str(len(body)).encode()),
            (b'cache-control', b'no-store'), (b'x-content-type-options', b'nosniff')]})
        await send({'type': 'http.response.body', 'body': body})

    async def _body(self, headers, receive, limit: int) -> bytes | None:
        with contextlib.suppress(ValueError):
            if int(headers.get('content-length', '0')) > limit:
                raise HubError('request_too_large', details={'limit': limit})
        parts, size = [], 0
        while True:
            event = await receive()
            if event['type'] == 'http.disconnect':
                return None
            size += len(event.get('body', b''))
            if size > limit:
                raise HubError('request_too_large', details={'limit': limit})
            parts.append(event.get('body', b''))
            if not event.get('more_body'):
                return b''.join(parts)

    async def _answer(self, scope, receive):
        # The exact bytes that arrived: the signature covers one spelling of the path, without a query.
        target = scope['raw_path'].decode('latin-1')
        if scope['query_string']:
            target += '?' + scope['query_string'].decode('latin-1')
        headers: dict[str, str] = {}
        for name, value in scope['headers']:
            if name in _SIGNED and name.decode() in headers:
                raise HubError('sign_in_failed')
            headers[name.decode('latin-1')] = value.decode('latin-1')
        if target not in self._PATHS:
            raise HubError('unknown_path')
        if scope['method'] != 'POST':
            raise HubError('wrong_method')
        if self._in_review:
            self._in_review = await asyncio.to_thread(self.store.in_review)
            if self._in_review:
                raise HubError('hub_in_review')
        joining = target.startswith('/v1/enroll')
        # Before the body, so that a stranger cannot make the hub read a large one.
        if target != '/v1/enroll' and not await asyncio.to_thread(
                self.store.knows_key, headers.get(KEY_HEADER, ''), enrolling=joining):
            raise HubError('sign_in_failed')
        try:
            body = await asyncio.wait_for(self._body(headers, receive, MAX_JOIN_BODY if joining else MAX_BODY),
                                          BODY_SECONDS)
        except asyncio.TimeoutError:
            raise HubError('request_too_slow') from None
        if body is None:
            return None
        signed = {'target': target, 'method': scope['method'], 'body': body}
        store = self.store
        if target == '/v1/enroll':
            return await asyncio.to_thread(store.enroll, headers, fields=_fields(body), **signed)
        if target == '/v1/enroll/reveal':
            return await asyncio.to_thread(store.reveal, headers, fields=_only(_fields(body), {'value'}), **signed)
        if joining:
            _only(_fields(body), set())
            answer = store.enroll_status if target == '/v1/enroll/status' else store.withdraw_request
            return await asyncio.to_thread(answer, headers, **signed)
        caller = await asyncio.to_thread(store.sign_in, headers, **signed)
        fields = _fields(body)
        if target == '/v1/inbox/wait':
            return await self._wait(caller, _only(fields, {'seconds'})['seconds'])
        return await asyncio.to_thread(self._PATHS[target], self, caller, fields)

    def _start_session(self, caller, fields):
        return self.store.start_session(caller, **_only(fields, {'session', 'name'}, {'parent'}))

    def _update_session(self, caller, fields):
        return self.store.update_session(caller, **_only(fields, {'session'}, {'name', 'end'}))

    def _list_agents(self, caller, fields):
        _only(fields, set())
        return self.store.list_agents(caller)

    def _send(self, caller, fields):
        return mail.send(self.store, caller, fields)

    def _status(self, caller, fields):
        return {'messages': mail.status(self.store, caller, _only(fields, {'ids'})['ids'])}

    def _fetch(self, caller, fields):
        return mail.fetch(self.store, caller, _only(fields, {'limit'})['limit'])

    def _confirm(self, caller, fields):
        return {'messages': mail.confirm(self.store, caller, _only(fields, {'messages'})['messages'])}

    _PATHS = {
        '/v1/enroll': None, '/v1/enroll/status': None, '/v1/enroll/withdraw': None, '/v1/enroll/reveal': None, '/v1/inbox/wait': None,
        '/v1/sessions': _start_session, '/v1/sessions/update': _update_session, '/v1/agents/list': _list_agents,
        '/v1/messages': _send, '/v1/messages/status': _status, '/v1/inbox/fetch': _fetch,
        '/v1/inbox/confirm': _confirm,
    }

    # Waiting for mail

    def _on_mail(self, agent: str) -> None:
        """Called from a worker thread, after a commit."""
        if self._loop is not None:
            with contextlib.suppress(RuntimeError):  # The loop has just stopped.
                self._loop.call_soon_threadsafe(self._wake, agent)

    def _wake(self, agent: str) -> None:
        for wait in self._waiting.get(agent, ()):
            wait.set()

    async def _wait(self, caller, seconds) -> dict:
        if type(seconds) is not int or not 0 <= seconds <= MAX_WAIT:
            raise HubError('invalid_request')
        self._loop = asyncio.get_running_loop()
        waits = self._waiting.setdefault(caller.agent, [])
        if len(waits) >= MAX_WAITS_PER_AGENT:
            # Probably left over from a connection that broke.
            waits.pop(0).finish()
        wait = _Wait()
        waits.append(wait)
        end = self._loop.time() + seconds
        try:
            while True:
                # Clear first: mail that arrives during the check then ends the next wait at once.
                wait.clear()
                if await asyncio.to_thread(mail.is_waiting, self.store, caller.agent):
                    return {'waiting': True}
                left = end - self._loop.time()
                if left <= 0 or wait.over:
                    return {'waiting': False}
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(wait.wait(), min(left, RECHECK))
        finally:
            if wait in waits:
                waits.remove(wait)
            if not waits and self._waiting.get(caller.agent) is waits:
                del self._waiting[caller.agent]


def config(app, *, host: str = '127.0.0.1', port: int = 8790):
    import uvicorn
    # No access log and no headers from proxies: the hub trusts only signatures.
    return uvicorn.Config(app, host=host, port=port, access_log=False, server_header=False, date_header=False,
                          proxy_headers=False, ws='none', lifespan='on', log_level='warning', limit_concurrency=1000,
                          timeout_graceful_shutdown=10)


def serve(store: Store, *, port: int, bot=None) -> None:
    """Run until the process is told to stop. The bot and the watcher start only when this process has the port."""
    import uvicorn

    from .updates import Watcher

    store.use_port(port)
    hub = Hub(store)
    hub.dashboard.bot = bot and bot.username
    chooser = hub.dashboard.chooser
    if bot is not None:
        bot.chooser = chooser
    helpers = [chooser, Watcher(store, can_tell=bot is not None, repair=chooser.pi.repair), *([bot] if bot is not None else [])]

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            if self.started:
                for helper in helpers:
                    helper.start()

        def handle_exit(self, sig, frame):
            hub.stop_waiting()
            super().handle_exit(sig, frame)

    try:
        Server(config(hub, port=port)).run()
    finally:
        for helper in helpers:
            helper.stop()
