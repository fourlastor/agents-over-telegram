"""A small hub for tests, with the requests and answers agreed in issue 188.

It keeps everything in memory and has no permissions or limits. ``lose`` does
the work of a request and then closes the connection without an answer.
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agents_over_telegram.hub import HubError, identity, message, request

LEASE = 300
PATHS = {'/v1/sessions': 'start_session', '/v1/messages': 'accept_message', '/v1/inbox/fetch': 'fetch',
         '/v1/inbox/confirm': 'confirm', '/v1/inbox/wait': 'wait'}


class Refuse(Exception):
    def __init__(self, status, code, **details):
        self.status, self.code, self.details = status, code, details


class FakeHub:
    def __init__(self):
        self.id = identity.new_id('hub')
        self.keys, self.names, self.sessions = {}, {}, {}
        self.messages, self.deliveries, self.nonces = {}, {}, set()
        self.roles = {}
        self.calls = []
        self.lose, self.refuse, self.raw = [], {}, {}
        self.max_text, self.bot = message.MAX_TEXT, None
        self.now = time.time
        self.lock = threading.Condition()
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                status, answer = hub.handle(self.path, {k.lower(): v for k, v in self.headers.items()}, body)
                if self.path in hub.lose:
                    hub.lose.remove(self.path)
                    self.close_connection = True
                    return
                data = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
                self.send_response(status)
                if status in (301, 302, 307):
                    self.send_header('Location', '/v1/elsewhere')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def add_agent(self, name):
        key, agent = identity.SigningKey.create(), identity.new_id('agent')
        self.keys[key.id] = identity.KnownKey(key.public, 'agent', agent)
        self.names[agent] = name
        return key, agent

    def handle(self, path, headers, body):
        if headers.get('user-agent', '').lower().startswith('python-urllib'):
            return 403, {}  # As Cloudflare does.
        self.calls.append(path)
        if path in self.raw:
            return self.raw.pop(path)
        try:
            if path in self.refuse:
                raise self.refuse.pop(path)
            key = request.verify(headers, hub=self.id, method='POST', target=path, body=body,
                                 now_ms=int(self.now() * 1000), find_key=self.keys.get, use_nonce=self._use_nonce)
            with self.lock:
                return 200, getattr(self, PATHS[path])(key.owner, json.loads(body))
        except Refuse as error:
            return error.status, {'error': {'code': error.code, 'details': error.details}}
        except HubError as error:
            status = 401 if error.code in ('sign_in_failed', 'clock_wrong') else 400
            return status, {'error': {'code': error.code, 'details': error.details}}

    def _use_nonce(self, key, nonce, _until):
        if (key, nonce) in self.nonces:
            return False
        self.nonces.add((key, nonce))
        return True

    def end_session(self, session):
        self.sessions[session]['ended'] = True

    def put(self, signed, receiver, accepted=None):
        """Store a message as if its sender had sent it."""
        content = json.loads(identity.decode(signed['envelope']))
        self.messages[content['id']] = signed
        self.deliveries[content['id']] = {'receiver': receiver, 'status': 'queued', 'lease': 0,
                                          'key': self.keys.get(signed['key_id']), 'order': len(self.messages),
                                          'accepted': int(accepted or self.now()), 'sender': content['from'].get('agent')}
        with self.lock:
            self.lock.notify_all()
        return content['id']

    # The requests, by path.

    def start_session(self, agent, body):
        old = self.sessions.get(body['session'])
        if old and old['agent'] != agent:
            raise Refuse(409, 'session_conflict')
        if 'parent' in body and body['parent'] not in self.sessions:
            raise Refuse(400, 'unknown_session')
        self.sessions[body['session']] = {'agent': agent, 'name': body['name'], 'ended': False}
        return {'session': body['session'], 'max_text': self.max_text, 'bot': self.bot}

    def accept_message(self, agent, signed):
        content = json.loads(identity.decode(signed['envelope']))
        old = self.messages.get(content['id'])
        if old is not None and old != signed:
            raise Refuse(409, 'message_conflict')
        if old is None:
            checked = message.verify(signed, hub=self.id, find_key=self.keys.get, max_text=self.max_text)
            message.check_age(checked, self.now())
            session = self.sessions.get(checked.session)
            if session is None or session['ended'] or session['agent'] != agent:
                raise Refuse(400, 'unknown_session')
            receiver = checked.to if checked.to_kind == 'agent' else self.roles[checked.to['name']]
            self.put(signed, receiver)
        delivery = self.deliveries[content['id']]
        return {'id': content['id'], 'status': delivery['status'], 'order': delivery['order']}

    def _waiting(self, agent):
        return [name for name, d in self.deliveries.items()
                if d['receiver'] == agent and d['status'] == 'queued' and d['lease'] <= self.now()]

    def fetch(self, agent, body):
        rows = []
        for name in self._waiting(agent)[:body['limit']]:
            delivery = self.deliveries[name]
            delivery['lease'] = self.now() + LEASE
            key = delivery['key']
            rows.append({'signed': self.messages[name], 'order': delivery['order'], 'accepted': delivery['accepted'],
                         'receiver': agent, 'sender_name': self.names.get(delivery['sender']),
                         'key': {'public': identity.encode(key.public), 'owner_kind': key.owner_kind,
                                 'owner': key.owner, 'belongs_to': key.belongs_to}})
        return {'messages': rows, 'max_text': self.max_text, 'bot': self.bot}

    def confirm(self, agent, body):
        results = []
        for item in body['messages']:
            delivery = self.deliveries.get(item['id'])
            if delivery is None:
                result = 'unknown'
            elif delivery['receiver'] != agent:
                result = 'moved'
            elif delivery['status'] in ('withdrawn', 'expired'):
                result = delivery['status']
            else:
                result = 'accepted'
                if delivery['status'] != 'handled':
                    delivery['status'] = item['state']
            results.append({'id': item['id'], 'result': result})
        return {'messages': results}

    def wait(self, agent, body):
        self.lock.wait_for(lambda: self._waiting(agent), body['seconds'])
        return {'waiting': bool(self._waiting(agent))}

