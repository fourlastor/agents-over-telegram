"""The hub's web interface, over real connections."""
import http.client
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agents_over_telegram.hub import mail, request, server
from agents_over_telegram.hub.identity import SigningKey, encode, new_id
from agents_over_telegram.hub.store import Store
from test_hub_store import close_stores, hub, join, write  # noqa: F401

PATHS = ['/v1/sessions', '/v1/sessions/update', '/v1/agents/list', '/v1/messages', '/v1/messages/status',
         '/v1/inbox/fetch', '/v1/inbox/confirm', '/v1/inbox/wait']


class Web:
    """The hub on a free port, in a thread."""

    def __init__(self, hub):
        import uvicorn
        self.world, self.app = hub, server.Hub(hub.store)
        self.uvicorn = uvicorn.Server(server.config(self.app, host='127.0.0.1', port=0))
        self.uvicorn.install_signal_handlers = lambda: None
        self.thread = threading.Thread(target=self.uvicorn.run)
        self.thread.start()
        while not self.uvicorn.started:
            assert self.thread.is_alive()
            time.sleep(0.01)
        self.port = self.uvicorn.servers[0].sockets[0].getsockname()[1]

    def stop(self):
        self.app.stop_waiting()
        self.uvicorn.should_exit = True
        self.thread.join(20)
        assert not self.thread.is_alive()

    def raw(self, path, body=b'', headers=(), method='POST'):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=20)
        try:
            connection.putrequest(method, path)
            connection.putheader('content-length', str(len(body)))
            for name, value in dict(headers).items() if isinstance(headers, dict) else headers:
                connection.putheader(name, value)
            connection.endheaders(body)
            answer = connection.getresponse()
            return answer.status, json.loads(answer.read() or b'null')
        finally:
            connection.close()

    def sign(self, agent, path, body, **kwargs):
        return request.sign(agent.key, hub=self.world.store.hub, path=path, body=body,
                            now_ms=int(self.world.clock() * 1000), **kwargs)

    def call(self, agent, path, fields):
        body = fields if isinstance(fields, bytes) else json.dumps(fields).encode()
        return self.raw(path, body, self.sign(agent, path, body))


@pytest.fixture
def web(hub):
    web = Web(hub)
    yield web
    web.stop()


def error(answer):
    status, body = answer
    assert set(body) == {'error'} and set(body['error']) == {'code', 'details'}
    return status, body['error']['code']


def test_a_complete_exchange(web, hub):
    key = SigningKey.create()
    new = type('New', (), {'key': key})
    fields = {'public_key': encode(key.public), 'name': 'new', 'project': 'project',
              'code': hub.store.setup_code(hub.anna)}
    status, wanted = web.call(new, '/v1/enroll', fields)
    assert (status, wanted['status']) == (200, 'waiting')
    hub.store.answer_request(wanted['request'], approve=True, by=hub.anna)
    status, me = web.call(new, '/v1/enroll/status', {})
    assert (status, me['status'], me['max_text']) == (200, 'approved', 32768)
    new.id, new.session = me['agent'], new_id('session')
    assert web.call(new, '/v1/sessions', {'session': new.session, 'name': 'main'}) == (
        200, {'session': new.session, 'max_text': 32768, 'bot': None})
    signed = write(hub.store, new, hub.a1, 'ciao 👋')
    status, sent = web.call(new, '/v1/messages', signed)
    assert (status, sent['status']) == (200, 'queued')
    assert web.call(hub.a1, '/v1/inbox/wait', {'seconds': 0}) == (200, {'waiting': True})
    status, fetched = web.call(hub.a1, '/v1/inbox/fetch', {'limit': 20})
    assert [item['signed'] for item in fetched['messages']] == [signed]
    # Fetched messages do not count as waiting.
    assert web.call(hub.a1, '/v1/inbox/wait', {'seconds': 0}) == (200, {'waiting': False})
    assert web.call(hub.a1, '/v1/inbox/confirm', {'messages': [{'id': sent['id'], 'state': 'received'}]}) == (
        200, {'messages': [{'id': sent['id'], 'result': 'accepted'}]})
    status, answer = web.call(new, '/v1/messages/status', {'ids': [sent['id']]})
    assert answer['messages'][0]['status'] == 'received'
    status, answer = web.call(new, '/v1/agents/list', {})
    assert [agent['name'] for agent in answer['agents'] if agent['online']] == ['a1', 'new']
    assert web.call(new, '/v1/sessions/update', {'session': new.session, 'end': True})[0] == 200


def test_a_request_is_withdrawn_over_the_web(web, hub):
    new = type('New', (), {'key': SigningKey.create()})
    fields = {'public_key': encode(new.key.public), 'name': 'new', 'project': 'project',
              'code': hub.store.setup_code(hub.anna)}
    web.call(new, '/v1/enroll', fields)
    assert error(web.call(new, '/v1/enroll/withdraw', {'more': 1})) == (400, 'invalid_request')
    assert web.call(new, '/v1/enroll/status', {})[1]['status'] == 'waiting'
    status, answer = web.call(new, '/v1/enroll/withdraw', {})
    assert (status, answer['status']) == (200, 'withdrawn')


@pytest.mark.parametrize('path', PATHS)
def test_every_path_needs_a_correct_signature(web, hub, path):
    body = b'{}'
    good = web.sign(hub.a1, path, body)
    stranger = type('Stranger', (), {'key': SigningKey.create()})
    for headers in ({}, {k: v for k, v in good.items() if k != request.NONCE_HEADER}, web.sign(stranger, path, body),
                    web.sign(hub.a1, '/v1/other', body), {**good, request.KEY_HEADER: hub.a2.key.id},
                    {**good, request.SIGNATURE_HEADER: 'x'}):
        assert error(web.raw(path, body, headers)) == (401, 'sign_in_failed')
    assert error(web.raw(path, b'{} ', good)) == (401, 'sign_in_failed')


def test_a_request_works_only_once(web, hub):
    body = b'{}'
    headers = web.sign(hub.a1, '/v1/agents/list', body)
    assert web.raw('/v1/agents/list', body, headers)[0] == 200
    assert error(web.raw('/v1/agents/list', body, headers)) == (401, 'sign_in_failed')


@pytest.mark.parametrize('name', [request.KEY_HEADER, request.TIME_HEADER, request.NONCE_HEADER,
                                  request.SIGNATURE_HEADER])
def test_a_repeated_sign_in_header_is_refused(web, hub, name):
    headers = web.sign(hub.a1, '/v1/agents/list', b'{}')
    assert error(web.raw('/v1/agents/list', b'{}', [*headers.items(), (name.upper(), headers[name])])) == (
        401, 'sign_in_failed')


def test_a_wrong_clock_is_reported_only_with_a_correct_signature(web, hub):
    headers = web.sign(hub.a1, '/v1/agents/list', b'{}')
    hub.clock.now += 301
    status, answer = web.raw('/v1/agents/list', b'{}', headers)
    assert (status, answer['error']) == (401, {'code': 'clock_wrong',
                                               'details': {'hub_time_ms': int(hub.clock.now * 1000)}})
    assert error(web.raw('/v1/agents/list', b'{ }', headers)) == (401, 'sign_in_failed')


@pytest.mark.parametrize('path', ['/', '/v1', '/v1/', '/v1/agents/list/', '/v1//agents/list', '/v1/agents/%6cist',
                                  '/v1/agents/list?a=1', '/v1/agents/../agents/list', '/V1/agents/list', '/docs'])
def test_other_spellings_of_a_path_are_unknown(web, hub, path):
    headers = web.sign(hub.a1, '/v1/agents/list', b'{}')
    assert error(web.raw(path, b'{}', headers)) == (404, 'unknown_path')


@pytest.mark.parametrize('method', ['GET', 'PUT', 'DELETE', 'OPTIONS'])
def test_only_post_is_allowed(web, method):
    assert error(web.raw('/v1/agents/list', b'', {}, method)) == (405, 'wrong_method')


@pytest.mark.parametrize('body', [b'', b'[]', b'null', b'{', b'{"a":1}', b'{"seconds":1,"seconds":2}', b'\xff',
                                  b'[' * 5000])
@pytest.mark.parametrize('path', PATHS)
def test_wrong_and_unknown_fields_are_refused(web, hub, path, body):
    status, code = error(web.call(hub.a1, path, body))
    assert status == 400 and code in ('invalid_request', 'invalid_message')


@pytest.mark.parametrize('path, fields', [
    ('/v1/sessions', {'session': 'x', 'name': 'a'}), ('/v1/sessions', {'session': new_id('session'), 'name': ['a']}),
    ('/v1/messages/status', {'ids': []}), ('/v1/messages/status', {'ids': 'x'}),
    ('/v1/messages/status', {'ids': [new_id('message')] * 101}), ('/v1/inbox/fetch', {'limit': 21}),
    ('/v1/inbox/confirm', {'messages': [{'id': new_id('message'), 'state': 'received', 'more': 1}]}),
    ('/v1/inbox/wait', {'seconds': 51}), ('/v1/inbox/wait', {'seconds': -1}), ('/v1/inbox/wait', {'seconds': 1.5}),
    ('/v1/inbox/wait', {'seconds': True})])
def test_wrong_values_are_refused(web, hub, path, fields):
    assert error(web.call(hub.a1, path, fields)) == (400, 'invalid_request')


def test_refusals_have_the_agreed_status(web, hub):
    signed = write(hub.store, hub.a1, hub.a2)
    changed = write(hub.store, hub.a1, hub.a2, 'other', message_id=web.call(hub.a1, '/v1/messages', signed)[1]['id'])
    assert error(web.call(hub.a1, '/v1/messages', changed)) == (409, 'message_conflict')
    assert error(web.call(hub.a1, '/v1/messages', write(hub.store, hub.a1, hub.b1))) == (403, 'not_allowed')
    assert error(web.call(hub.a1, '/v1/messages', write(hub.store, hub.a1, hub.a2, 'x' * 40000))) == (
        413, 'message_too_large')
    hub.store.change_setting('pair_hour', 1)
    assert error(web.call(hub.a1, '/v1/messages', write(hub.store, hub.a1, hub.a2))) == (429, 'limit_reached')
    hub.store.pause(hub.a1.id, hub.a2.id, by=hub.anna)
    assert error(web.call(hub.a1, '/v1/messages', write(hub.store, hub.a1, hub.a2))) == (403, 'exchange_paused')
    hub.a1.session = new_id('session')
    assert error(web.call(hub.a1, '/v1/messages', write(hub.store, hub.a1, hub.a2))) == (400, 'unknown_session')


def test_a_body_that_is_too_large_is_refused(web, hub, monkeypatch):
    monkeypatch.setattr(server, 'MAX_BODY', 100)
    assert error(web.call(hub.a1, '/v1/agents/list', b'x' * 101)) == (413, 'request_too_large')
    # The same without a length that says so.
    connection = http.client.HTTPConnection('127.0.0.1', web.port, timeout=20)
    connection.request('POST', '/v1/agents/list', iter([b'x' * 60, b'x' * 60]), encode_chunked=True,
                       headers={'transfer-encoding': 'chunked', request.KEY_HEADER: hub.a1.key.id})
    assert connection.getresponse().status == 413
    connection.close()


def test_a_stranger_is_refused_before_the_body_arrives(web, hub):
    for path in [*PATHS, '/v1/enroll/status', '/v1/enroll/withdraw']:
        for key in (SigningKey.create().id, 'x', None):
            connection = http.client.HTTPConnection('127.0.0.1', web.port, timeout=5)
            connection.putrequest('POST', path)
            connection.putheader('content-length', str(server.MAX_BODY))
            if key is not None:
                connection.putheader(request.KEY_HEADER, key)
            connection.endheaders()
            assert connection.getresponse().status == 401
            connection.close()
    large = b'x' * (server.MAX_JOIN_BODY + 1)
    assert error(web.raw('/v1/enroll', large)) == (413, 'request_too_large')


def test_a_slow_body_does_not_wait_forever(web, hub, monkeypatch):
    monkeypatch.setattr(server, 'BODY_SECONDS', 0.1)
    connection = http.client.HTTPConnection('127.0.0.1', web.port, timeout=20)
    connection.putrequest('POST', '/v1/agents/list')
    connection.putheader('content-length', '10')
    connection.putheader(request.KEY_HEADER, hub.a1.key.id)
    connection.endheaders(b'x')
    assert connection.getresponse().status == 408
    connection.close()


def test_an_unexpected_error_says_nothing_about_the_message(web, hub, monkeypatch, caplog):
    def fail(*_args):
        raise RuntimeError('secret text')
    monkeypatch.setattr(mail, 'fetch', fail)
    status, answer = web.call(hub.a1, '/v1/inbox/fetch', {'limit': 1})
    assert (status, answer) == (500, {'error': {'code': 'internal_error', 'details': {}}})
    assert 'secret text' not in caplog.text


# Waiting

def in_thread(function, *args):
    result = []
    thread = threading.Thread(target=lambda: result.append((function(*args), time.monotonic())))
    thread.start()
    return thread, result


def until(check):
    end = time.monotonic() + 10
    while not check():
        assert time.monotonic() < end
        time.sleep(0.01)


def test_a_waiting_agent_wakes_up_for_a_message_and_learns_nothing_else(web, hub):
    thread, result = in_thread(web.call, hub.a2, '/v1/inbox/wait', {'seconds': 20})
    until(lambda: web.app._waiting.get(hub.a2.id))
    web.call(hub.a1, '/v1/messages', write(hub.store, hub.a1, hub.a3))
    time.sleep(0.2)
    assert not result
    sent = time.monotonic()
    web.call(hub.a1, '/v1/messages', write(hub.store, hub.a1, hub.a2))
    thread.join(10)
    (answer, at), = result
    assert answer == (200, {'waiting': True}) and at - sent < 2
    assert not web.app._waiting


def test_waiting_ends_without_mail(web, hub):
    start = time.monotonic()
    assert web.call(hub.a2, '/v1/inbox/wait', {'seconds': 1}) == (200, {'waiting': False})
    assert 0.9 < time.monotonic() - start < 5


def test_a_resumed_exchange_wakes_the_agent_up(web, hub):
    web.call(hub.a1, '/v1/messages', write(hub.store, hub.a1, hub.a2))
    hub.store.pause(hub.a1.id, hub.a2.id, by=hub.anna)
    thread, result = in_thread(web.call, hub.a2, '/v1/inbox/wait', {'seconds': 20})
    until(lambda: web.app._waiting.get(hub.a2.id))
    hub.store.resume(hub.a1.id, hub.a2.id, by=hub.anna)
    thread.join(4)
    assert result and result[0][0] == (200, {'waiting': True})


def test_too_many_waits_end_the_oldest_one(web, hub):
    first, result = in_thread(web.call, hub.a2, '/v1/inbox/wait', {'seconds': 20})
    until(lambda: len(web.app._waiting.get(hub.a2.id, ())) == 1)
    others = []
    for number in range(server.MAX_WAITS_PER_AGENT):
        assert not result
        others.append(in_thread(web.call, hub.a2, '/v1/inbox/wait', {'seconds': 20})[0])
        until(lambda: len(web.app._waiting[hub.a2.id]) == min(number + 2, server.MAX_WAITS_PER_AGENT))
    first.join(10)
    assert result[0][0] == (200, {'waiting': False})
    start = time.monotonic()
    web.app.stop_waiting()
    [thread.join(10) for thread in others]
    assert time.monotonic() - start < 5


# The command

def aot(*args, **kwargs):
    return subprocess.run([sys.executable, '-m', 'agents_over_telegram', 'hub', *args], capture_output=True, text=True,
                          timeout=60, **kwargs)


def test_init_asks_before_it_creates_anything(tmp_path):
    where = ['--directory', str(tmp_path / 'hub'), '--host', 'hub.example.com']
    refused = aot('init', *where, input='no\n')
    assert refused.returncode == 1 and 'no agent can use' in refused.stderr and '"cancelled"' in refused.stderr
    assert not (tmp_path / 'hub').exists()
    created = aot('init', *where, input='yes\n')
    assert created.returncode == 0 and json.loads(created.stdout)['host'] == 'hub.example.com'
    again = aot('init', *where, '--no-agents-here')
    assert again.returncode == 1 and 'hub_already_exists' in again.stderr


@pytest.mark.skipif(os.name == 'nt', reason='Windows ends a process without a signal')
def test_serve_stops_quickly_while_an_agent_waits(tmp_path):
    store = Store.create(tmp_path / 'hub', 'hub.example.com')
    user = store.add_user('Anna')
    store.add_project('project', user)
    agent = join(store, user, 'a1')
    store.close()
    import socket
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen([sys.executable, '-m', 'agents_over_telegram', 'hub', 'serve', '--directory',
                                str(tmp_path / 'hub'), '--port', str(port)], stderr=subprocess.PIPE, text=True)
    try:
        body = b'{"seconds":50}'

        def wait():
            connection = http.client.HTTPConnection('127.0.0.1', port, timeout=60)
            connection.request('POST', '/v1/inbox/wait', body, request.sign(
                agent.key, hub=store.hub, path='/v1/inbox/wait', body=body, now_ms=int(time.time() * 1000)))
            answer = connection.getresponse()
            return answer.status, json.loads(answer.read())

        def ready():
            with socket.socket() as probe:
                return probe.connect_ex(('127.0.0.1', port)) == 0

        until(ready)
        thread, result = in_thread(wait)
        time.sleep(1)
        assert not result
        start = time.monotonic()
        process.send_signal(signal.SIGTERM)
        process.wait(15)
        assert time.monotonic() - start < 5
        thread.join(5)
        assert result[0][0] == (200, {'waiting': False})
    finally:
        if process.poll() is None:
            process.kill()
        process.stderr.close()


def test_the_hub_listens_only_on_this_computer():
    assert server.config(None).host == '127.0.0.1' and server.config(None).proxy_headers is False


def test_commands_start_where_no_home_folder_is_known(monkeypatch, capsys, tmp_path):
    """The Windows installer checks a new runtime without one."""
    from agents_over_telegram import cli

    def unknown(cls):
        raise RuntimeError('Could not determine home directory.')

    monkeypatch.setattr(Path, 'home', classmethod(unknown))
    monkeypatch.setattr(sys, 'argv', ['aot', '--help'])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 0 and 'hub' in capsys.readouterr().out
    monkeypatch.setattr(sys, 'argv', ['aot', 'hub', 'init', '--host', 'hub.example.com', '--no-agents-here'])
    assert cli.main() != 0
    assert 'no_home_folder' in capsys.readouterr().err
    monkeypatch.setattr(sys, 'argv', [*sys.argv, '--directory', str(tmp_path / 'hub')])
    assert cli.main() == 0
