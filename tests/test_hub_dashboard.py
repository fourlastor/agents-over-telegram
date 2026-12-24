"""The dashboard, over real connections."""
import http.client
import re
import sqlite3
import threading
import time
from urllib.parse import urlencode

import pytest

from agents_over_telegram.hub import HubError, dashboard, pages
from agents_over_telegram.hub.identity import new_id
from test_hub_bot import KIM, OPERATOR, STRANGER, chat, new  # noqa: F401
from test_hub_server import Web
from test_hub_store import close_stores, code, confirm, coordinators, enroll, hub, join, send  # noqa: F401
from agents_over_telegram.hub.identity import SigningKey

ORIGIN = 'https://hub.example.com'


class Browser:
    def __init__(self, web, user=None):
        self.web, self.cookie = web, None
        if user:
            answer = self.post('/dashboard/sign-in', code=link_code(web.world.store, user))
            assert (answer.status, answer.getheader('location')) == (303, '/dashboard')

    def request(self, method, path, body=None, headers=()):
        connection = http.client.HTTPConnection('127.0.0.1', self.web.port, timeout=20)
        try:
            connection.request(method, path, body, {**({'Cookie': self.cookie} if self.cookie else {}), **dict(headers)})
            answer = connection.getresponse()
            answer.text = answer.read().decode()
            if answer.getheader('set-cookie'):
                self.cookie = answer.getheader('set-cookie').partition(';')[0]
            return answer
        finally:
            connection.close()

    def get(self, path, status=200):
        answer = self.request('GET', path)
        assert answer.status == status, answer.text
        return answer.text

    def post(self, path, *, origin=ORIGIN, **fields):
        return self.request('POST', path, urlencode(fields), {'Origin': origin} if origin else {})

    def token(self):
        return re.search(r'name="token" value="(\w+)"', self.get('/dashboard')).group(1)


def link_code(store, user):
    return dashboard.create_link(store, user).partition('?code=')[2]


@pytest.fixture
def web(hub):
    web = Web(hub)
    yield web
    web.stop()


@pytest.fixture
def other(hub):
    """Carla has a project of her own. Anna and Bruno are not in it."""
    hub.carla = hub.store.add_user('Carla', telegram_id=3)
    hub.other = hub.store.add_project('secret-project', hub.carla)
    hub.c1, hub.c2 = join(hub.store, hub.carla, 'c1', 'secret-project'), join(hub.store, hub.carla, 'c2', 'secret-project')
    hub.secret = send(hub.store, hub.c1, hub.c2, 'the hidden words')['id']
    hub.store.pause(hub.c1.id, hub.c2.id, by=hub.carla)
    return hub


# Sign-in

def test_a_hub_on_localhost_works_without_https(hub):
    hub.store.host = 'localhost'
    hub.store.use_port(8790)
    web = Web(hub)
    try:
        browser = Browser(web)
        link = dashboard.create_link(hub.store, hub.anna)
        assert link.startswith('http://localhost:8790/dashboard/sign-in?code=')
        answer = browser.post('/dashboard/sign-in', origin='http://localhost:8790', code=link.partition('?code=')[2])
        cookie = answer.getheader('set-cookie')
        assert answer.status == 303 and 'Secure' not in cookie and '__Host-' not in cookie and 'HttpOnly' in cookie
        browser.get('/dashboard')
        for origin in ('https://localhost', 'http://localhost:1', 'http://127.0.0.1:8790', None):
            assert browser.post('/dashboard/sign-out', origin=origin, token=browser.token()).status == 403
    finally:
        web.stop()


def test_only_localhost_does_without_https(hub):
    hub.store.use_port(8790)
    assert dashboard.create_link(hub.store, hub.anna).startswith(ORIGIN + '/dashboard/')

def test_a_link_works_once_and_only_with_the_button(web, hub):
    browser, secret = Browser(web), link_code(hub.store, hub.anna)
    for _ in range(3):  # For example a preview of the link.
        assert 'Sign in as <b>Anna</b>' in browser.get('/dashboard/sign-in?code=' + secret)
    assert browser.cookie is None
    answer = browser.post('/dashboard/sign-in', code=secret)
    assert answer.status == 303
    for part in ('__Host-', 'Secure', 'HttpOnly', 'SameSite=Strict', 'Path=/', 'Max-Age=43200'):
        assert part in answer.getheader('set-cookie')
    assert 'project' in browser.get('/dashboard')
    again = Browser(web)
    assert again.post('/dashboard/sign-in', code=secret).status == 403 and again.cookie is None
    again.get('/dashboard/sign-in?code=' + secret, 403)


def test_a_link_and_a_visit_end(web, hub):
    old, link = link_code(hub.store, hub.anna), link_code(hub.store, hub.anna)
    Browser(web).get('/dashboard/sign-in?code=' + old, 403)  # A new link replaces the old one.
    browser = Browser(web, hub.anna)
    link = link_code(hub.store, hub.anna)
    hub.clock.now += dashboard.LINK_SECONDS + 1
    assert Browser(web).post('/dashboard/sign-in', code=link).status == 403
    browser.get('/dashboard')
    hub.clock.now += dashboard.VISIT_SECONDS
    browser.get('/dashboard', 401)
    hub.store.clean_up()
    with hub.store.tx() as db:
        assert db.execute('SELECT (SELECT count(*) FROM dashboard_links) + (SELECT count(*) FROM dashboard_visits)').fetchone()[0] == 0


def test_two_presses_at_once_give_one_visit(hub):
    secret, got = link_code(hub.store, hub.anna), []

    def press():
        try:
            got.append(dashboard.sign_in(hub.store, secret))
        except HubError as error:
            got.append(error)
    threads = [threading.Thread(target=press) for _ in range(8)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert sum(isinstance(value, str) for value in got) == 1


def test_sign_out_ends_the_visit(web, hub):
    browser = Browser(web, hub.anna)
    old = browser.cookie
    assert browser.post('/dashboard/sign-out', token=browser.token()).status == 200
    browser.cookie = old
    browser.get('/dashboard', 401)


def test_nothing_is_stored_that_could_sign_in(web, hub):
    secret = link_code(hub.store, hub.anna)
    browser = Browser(web, hub.bruno)
    with hub.store.tx() as db:
        stored = repr([tuple(row) for name in ('dashboard_links', 'dashboard_visits', 'audit') for row in
                       db.execute(f'SELECT * FROM {name}')])
    assert secret not in stored and browser.cookie.partition('=')[2] not in stored


@pytest.mark.parametrize('path', ['', '/', '/problems', '/storage', '/project/x', '/message/x', '/remove/x', '/nothing'])
def test_a_stranger_sees_only_how_to_sign_in(web, path):
    answer = Browser(web).get('/dashboard' + path, 401)
    assert 'Write /dashboard' in answer and 'Projects' not in answer


# Who sees what

def test_an_owner_sees_nothing_of_other_projects(web, other):
    hub, browser = other, Browser(web, other.anna)
    pages_of = [f'/project/{hub.other}{part}' for part in ('', '/sessions', '/messages', '/messages?search=hidden')]
    for path in [*pages_of, f'/message/{hub.secret}', f'/remove/{hub.c1.id}']:
        assert 'does not exist' in browser.get('/dashboard' + path, 404)
    for path in ('', '/problems', '/storage', f'/project/{hub.project}', f'/project/{hub.project}/sessions',
                 f'/project/{hub.project}/messages', f'/project/{hub.project}/messages?search=hidden',
                 f'/project/{hub.project}/messages?agent={hub.c1.id}'):
        answer = browser.get('/dashboard' + path)
        assert not [word for word in ('secret-project', 'c1', 'c2', 'hidden words', 'Carla') if f'>{word}' in answer
                    or word in ('secret-project', 'hidden words') and word in answer]
    token = browser.token()
    assert browser.post('/dashboard/remove', token=token, agent=hub.c1.id).status == 404
    assert browser.post('/dashboard/pause', token=token, first=hub.c1.id, second=hub.c2.id).status == 404
    assert browser.post('/dashboard/pause', token=token, first=hub.a1.id, second=hub.c2.id).status == 404
    carla = Browser(web, hub.carla)
    assert 'hidden words' in carla.get(f'/dashboard/message/{hub.secret}')
    assert 'c1 and c2' in carla.get('/dashboard/problems')


def test_a_person_who_leaves_a_project_loses_it_at_once(web, hub):
    browser = Browser(web, hub.bruno)
    browser.get(f'/dashboard/project/{hub.project}')
    with hub.store.tx() as db:
        db.execute('DELETE FROM members WHERE user=?', (hub.bruno,))
    browser.get(f'/dashboard/project/{hub.project}', 404)
    assert 'not in a project' in browser.get('/dashboard')


def test_only_an_operator_sees_the_disk(web, hub):
    assert 'The disk has' not in Browser(web, hub.anna).get('/dashboard/storage')
    with hub.store.tx() as db:
        db.execute('UPDATE users SET operator=1 WHERE id=?', (hub.anna,))
    assert 'The disk has' in Browser(web, hub.anna).get('/dashboard/storage')


# The log

def test_messages_are_found_and_escaped(web, coordinators):
    hub, browser = coordinators, Browser(web, coordinators.bruno)
    nasty = '<script>alert(1)</script> "quoted" & \u202ereversed budget'
    sent = send(hub.store, hub.a1, hub.a2, nasty)['id']
    send(hub.store, hub.a1, hub.b1, 'something about lunch')
    base = f'/dashboard/project/{hub.project}/messages'
    for path in (base, f'/dashboard/message/{sent}', base + '?search=budget'):
        answer = browser.get(path)
        assert '<script' not in answer and '&lt;script&gt;alert(1)' in answer
    found = browser.get(base + '?search=LUN')  # Also the start of a word.
    assert 'about lunch' in found and 'budget' not in found
    assert '&quot;&gt;&lt;b&gt;' in browser.get(base + '?' + urlencode({'search': '"><b>'}))


@pytest.mark.parametrize('search', ['"', '""', 'a"b', 'NOT', 'OR AND', 'text:x', '*', '-', '(', 'NEAR(a b)', '\x00', 'é', '👋',
                                    '--', '^a', 'a* OR b', 'x' * 5000, ' '], ids=repr)
def test_no_search_is_an_error(web, hub, search):
    send(hub.store, hub.a1, hub.a2, 'plain words')
    Browser(web, hub.anna).get(f'/dashboard/project/{hub.project}/messages?' + urlencode({'search': search}))


def test_a_long_log_has_pages(web, hub, monkeypatch):
    monkeypatch.setattr(dashboard, 'PAGE', 3)
    for number in range(8):
        send(hub.store, hub.a1, hub.a2, f'word number-{number}')
    browser = Browser(web, hub.anna)
    for query in ('', '?search=word', f'?agent={hub.a2.id}'):
        path, seen = f'/dashboard/project/{hub.project}/messages{query}', []
        while path:
            answer = browser.get(path)
            seen += re.findall(r'number-(\d)', answer)
            older = re.search(r'href="([^"]*before=[^"]*)"', answer)
            path = older and older.group(1).replace('&amp;', '&')
        assert seen == list('76543210')
    assert 'No messages found' in browser.get(f'/dashboard/project/{hub.project}/messages?agent={hub.a2.id}&search=nothing')


def test_a_long_message_is_shortened_in_the_list_only(web, hub):
    sent = send(hub.store, hub.a1, hub.a2, 'start ' + 'x' * 5000 + ' finish')['id']
    browser = Browser(web, hub.anna)
    listed = browser.get(f'/dashboard/project/{hub.project}/messages')
    assert 'finish' not in listed and 'Show all 5,013 characters' in listed
    assert 'finish' in browser.get(f'/dashboard/message/{sent}')


def test_one_conversation_can_be_shown_alone(web, hub):
    first = send(hub.store, hub.a1, hub.a2, 'first topic')['id']
    send(hub.store, hub.a1, hub.a2, 'second topic')
    browser = Browser(web, hub.anna)
    target = re.search(r'href="([^"]*conversation=[^"]*)"', browser.get(f'/dashboard/message/{first}')).group(1)
    answer = browser.get(target)
    assert 'first topic' in answer and 'second topic' not in answer


# Agents, sessions and problems

def test_sessions_are_below_the_one_that_started_them(web, hub):
    child, grandchild = new_id('session'), new_id('session')
    hub.store.start_session(hub.a2.caller, child, 'the child', hub.a1.session)
    hub.store.start_session(hub.a1.caller, grandchild, 'the grandchild', child)
    answer = Browser(web, hub.bruno).get(f'/dashboard/project/{hub.project}/sessions')
    rows = re.findall(r'<tr><td( class="level-\d")?>([^<]*)', answer)
    start = rows.index((' class="level-1"', 'the child'))
    assert rows[start - 1] == ('', 'main') and rows[start + 1] == (' class="level-2"', 'the grandchild')
    hub.store.update_session(hub.a2.caller, child, end=True)
    answer = Browser(web, hub.bruno).get(f'/dashboard/project/{hub.project}/sessions')
    assert 'the child' not in answer and '<td>the grandchild' in answer


def test_problems_are_listed(web, coordinators):
    hub, browser = coordinators, Browser(web, coordinators.anna)
    for agent in (hub.a1, hub.b1):
        with hub.store.tx() as db:
            db.execute('UPDATE agents SET seen=? WHERE id=?', (hub.clock.now, agent.id))
    assert 'There are no problems' in browser.get('/dashboard/problems') and 'No problems' in browser.get('/dashboard')
    enroll(hub.store, SigningKey.create(), 'newcomer', code=hub.store.setup_code(hub.anna))
    send(hub.store, hub.a1, hub.a2)
    hub.store.pause(hub.a2.id, hub.a3.id, by=hub.anna)
    hub.clock.now += 3601
    answer = re.sub('<[^>]*>', '', browser.get('/dashboard/problems'))
    for words in ('newcomer waits for your approval', 'a2 and a3: the exchange was paused by an owner', 'a1 is the coordinator of Anna, but it is offline. '
                  'The hub saw it 1 hour ago', 'a2: 1 message waiting for more than one hour'):
        assert words in answer
    assert 'newcomer' not in Browser(web, hub.bruno).get('/dashboard/problems')
    hub.clock.now += 7 * 86400
    hub.store.clean_up()
    browser = Browser(web, hub.anna)
    assert 'a2</b>: 1 message expired in the last 7 days' in browser.get('/dashboard/problems')


def test_an_owner_pauses_and_removes(web, coordinators):
    hub, browser = coordinators, Browser(web, coordinators.anna)
    send(hub.store, hub.a1, hub.b1)
    send(hub.store, hub.b1, hub.b2)
    project = f'/dashboard/project/{hub.project}'
    shown = browser.get(project)
    assert shown.count('>Pause<') == 1 and shown.count('>Remove<') == 3  # Not for the agents of Bruno.
    token = browser.token()
    answer = browser.post('/dashboard/pause', token=token, first=hub.a1.id, second=hub.b1.id)
    assert (answer.status, answer.getheader('location')) == (303, project + '?done=paused')
    assert code(send, hub.store, hub.a1, hub.b1) == 'exchange_paused'
    assert 'write /exchanges' in browser.get(project + '?done=paused')
    assert browser.post('/dashboard/pause', token=token, first=hub.b1.id, second=hub.b2.id).status == 403
    assert 'cannot be undone' in browser.get(f'/dashboard/remove/{hub.a3.id}')
    browser.get(f'/dashboard/remove/{hub.b1.id}', 404)
    assert browser.post('/dashboard/remove', token=token, agent=hub.b1.id).status == 403
    assert browser.post('/dashboard/remove', token=token, agent=hub.a3.id).status == 303
    assert browser.post('/dashboard/remove', token=token, agent=hub.a3.id).status == 404
    assert '>a3<' not in browser.get(project)


# Requests from other pages

@pytest.mark.parametrize('origin', [None, 'null', 'https://evil.example', 'http://hub.example.com', ORIGIN + '.evil.example'])
def test_a_form_from_another_page_is_refused(web, hub, origin):
    browser = Browser(web, hub.anna)
    token, secret = browser.token(), link_code(hub.store, hub.anna)
    assert browser.post('/dashboard/remove', origin=origin, token=token, agent=hub.a1.id).status == 403
    assert Browser(web).post('/dashboard/sign-in', origin=origin, code=secret).status == 403
    with hub.store.tx() as db:
        assert hub.store.active_agent(db, hub.a1.id)


def test_a_form_needs_the_token_of_this_visit(web, hub):
    browser, second = Browser(web, hub.anna), Browser(web, hub.bruno)
    for token in ('', 'x', 'é', second.token()):
        assert browser.post('/dashboard/remove', token=token, agent=hub.a1.id).status == 403
    assert Browser(web).post('/dashboard/remove', token=browser.token(), agent=hub.a1.id).status == 401


def test_pages_forbid_scripts_and_frames(web, hub):
    for answer in (Browser(web, hub.anna).request('GET', '/dashboard'), Browser(web).request('GET', '/dashboard')):
        policy = answer.getheader('content-security-policy')
        assert "default-src 'none'" in policy and "frame-ancestors 'none'" in policy and 'unsafe' not in policy
        assert answer.getheader('cache-control') == 'no-store' and answer.getheader('referrer-policy') == 'same-origin'
        assert ' style=' not in answer.text and '<script' not in answer.text


def test_strange_requests(web, hub):
    browser = Browser(web, hub.anna)
    assert browser.request('PUT', '/dashboard').status == 405
    assert browser.request('HEAD', '/dashboard').status == 200
    assert browser.post('/dashboard/remove', token='x' * 5000).status == 413
    for path in ('/dashboard/project', '/dashboard/project/', f'/dashboard/project/{hub.project}/', '/dashboard/%2e%2e/v1',
                 '/dashboard//', '/dashboard/message/a%00b'):
        browser.get(path, 404)
    for query in ('before=x', 'before=99999999999999999999', 'before=%C2%B2', 'conversation=x', 'agent=%ff', '&'.join('a=1' for _ in range(19))):
        browser.get(f'/dashboard/project/{hub.project}/messages?{query}')
    # Other paths belong to the agents.
    assert 'unknown_path' in browser.get('/dashboards', 404)


def test_a_slow_page_does_not_stop_the_agents(hub):
    """Reading does not hold the lock of the database, and has an end."""
    with hub.store.read() as db:
        db.execute('SELECT * FROM agents').fetchone()
        send(hub.store, hub.a1, hub.a2)
        assert db.execute('SELECT count(*) FROM messages').fetchone()[0] == 0  # One page sees one moment.
        with pytest.raises(sqlite3.Error):
            db.execute('DELETE FROM agents')
    started = time.monotonic()
    with pytest.raises(HubError, match='search_too_slow'), hub.store.read(seconds=0.1) as db:
        db.execute('WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n) SELECT count(*) FROM n').fetchone()
    assert time.monotonic() - started < 3


# The link from the bot

def test_the_bot_gives_the_link(chat):
    [answer] = chat.write(KIM, '/dashboard')
    secret = re.search(r'https://hub\.example\.com/dashboard/sign-in\?code=(\S+)', answer['text']).group(1)
    assert dashboard.linked_name(chat.store, secret) == 'Kim'
    assert chat.write(STRANGER, '/dashboard') == []
    assert chat.write(OPERATOR, '/dashboard', id=-100, type='supergroup') == []


def test_tag_escapes_what_is_not_html():
    assert pages.tag('a', '<b>', pages.tag('i', '&'), href='"x"') == '<a href="&quot;x&quot;">&lt;b&gt;<i>&amp;</i></a>'
    assert pages.tag('p', 'a\x00\x1b[2J\n') == '<p>a\ufffd\ufffd[2J\n</p>'  # The message format refuses these too.
    assert [pages.size(n) for n in (0, 999, 1000, 123_456, 5_000_000_000)] == ['0 bytes', '999 bytes', '1.0 KB', '123 KB', '5.0 GB']
    assert [pages.ago(at, 100_000) for at in (None, 99_990, 99_940, 92_000, 0)] == [
        'never', 'just now', '1 minute ago', '2 hours ago', '1 day ago']


def test_a_paused_exchange_of_a_removed_agent_is_no_problem(web):
    hub = web.world
    hub.store.pause(hub.a1.id, hub.a2.id, by=hub.anna)
    browser = Browser(web, hub.anna)
    assert '/exchanges' in browser.get('/dashboard/problems')
    hub.store.remove_agent(hub.a1.id, by=hub.anna)
    hub.store.remove_agent(hub.a2.id, by=hub.anna)
    assert '/exchanges' not in browser.get('/dashboard/problems')


def test_a_search_with_a_nul_character(web):
    hub = web.world
    send(hub.store, hub.a1, hub.a2, 'red apple')
    assert 'red apple' in Browser(web, hub.anna).get(f'/dashboard/project/{hub.project}/messages?q=red%00apple')
