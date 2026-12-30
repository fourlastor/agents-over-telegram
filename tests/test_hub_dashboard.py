"""The dashboard, over real connections."""
import html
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
from test_hub_store import close_stores, code, commitment, confirm, coordinators, elsewhere, enroll, hub, join, send  # noqa: F401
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
    assert 'c1 and c2 are paused' in carla.get('/dashboard/problems')


def test_only_the_owner_sees_a_message_between_two_projects(web, elsewhere):
    hub = elsewhere
    sent = send(hub.store, hub.a1, hub.c1, 'may I use the desktop?')['id']
    send(hub.store, hub.a1, hub.b1, 'for the project')
    both = '|'.join(sorted((hub.a1.id, hub.c1.id)))
    anna, bruno = Browser(web, hub.anna), Browser(web, hub.bruno)  # Bruno is in both projects too.
    for project in (hub.project, hub.other):
        for path in (f'/project/{project}/messages', f'/project/{project}/messages?search=desktop',
                     f'/project/{project}/messages?agent={hub.c1.id if project == hub.other else hub.a1.id}'):
            assert 'use the desktop' in anna.get('/dashboard' + path) and 'only for you' in anna.get('/dashboard' + path)
            assert 'use the desktop' not in bruno.get('/dashboard' + path)
        assert 'use the desktop' in anna.get(f'/dashboard/project/{project}/messages?pair={both}')
        bruno.get(f'/dashboard/project/{project}/messages?pair={both}', 404)
        assert 'only for you' in anna.get(f'/dashboard/project/{project}')
        assert 'only for you' not in bruno.get(f'/dashboard/project/{project}')
    assert 'use the desktop' in anna.get(f'/dashboard/message/{sent}')
    bruno.get(f'/dashboard/message/{sent}', 404)

    # It never arrives.
    hub.clock.now += 2 * 3600
    assert 'c1 did not get 1 message' in anna.get('/dashboard/problems')
    assert 'c1 did not get' not in bruno.get('/dashboard/problems')
    assert 'oldest open message' in anna.get(f'/dashboard/project/{hub.other}')
    assert 'oldest open message' not in bruno.get(f'/dashboard/project/{hub.other}')

    assert anna.post('/dashboard/pause', token=anna.token(), first=hub.a1.id, second=hub.c1.id).status == 303
    assert 'a1 and c1 are paused' in anna.get(f'/dashboard/project/{hub.project}?done=paused&pair={both}')
    for path in ('/problems', '', f'/project/{hub.project}', f'/project/{hub.other}'):
        assert 'a1 and c1' not in bruno.get('/dashboard' + path)
    assert 'a1 and c1 are paused' in anna.get('/dashboard/problems')


def test_a_message_between_two_projects_stays_readable_after_leaving_one(web, elsewhere):
    hub = elsewhere
    sent = send(hub.store, hub.b1, hub.d1, 'only for Bruno')['id']
    browser = Browser(web, hub.bruno)
    hub.store.remove_member(hub.project, hub.bruno, by=hub.anna)
    assert 'only for Bruno' in browser.get(f'/dashboard/message/{sent}')
    assert 'only for Bruno' in browser.get(f'/dashboard/project/{hub.other}/messages')
    hub.store.remove_member(hub.other, hub.bruno, by=hub.anna)
    browser.get(f'/dashboard/message/{sent}', 404)


def test_a_person_who_leaves_a_project_loses_it_at_once(web, hub):
    browser = Browser(web, hub.bruno)
    browser.get(f'/dashboard/project/{hub.project}')
    with hub.store.tx() as db:
        db.execute('DELETE FROM members WHERE user=?', (hub.bruno,))
    browser.get(f'/dashboard/project/{hub.project}', 404)
    assert 'not in a project' in browser.get('/dashboard') and '/invite' in browser.get('/dashboard')
    with hub.store.tx() as db:
        db.execute('UPDATE users SET operator=1 WHERE id=?', (hub.bruno,))
    assert '/dashboard/settings' in browser.get('/dashboard')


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
        assert answer.count('<script') == 1 and '&lt;script&gt;alert(1)' in answer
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
    assert 'finish' not in listed.replace(pages.SCRIPT, '') and 'Show all 5,013 characters' in listed
    assert 'finish' in browser.get(f'/dashboard/message/{sent}')


def test_one_conversation_can_be_shown_alone(web, hub):
    first = send(hub.store, hub.a1, hub.a2, 'first topic')['id']
    send(hub.store, hub.a1, hub.a2, 'second topic')
    browser = Browser(web, hub.anna)
    target = re.search(r'href="([^"]*conversation=[^"]*)"', browser.get(f'/dashboard/message/{first}')).group(1)
    answer = browser.get(target)
    assert 'first topic' in answer and 'second topic' not in answer


# Agents, sessions and problems

def test_the_messages_of_one_exchange_can_be_shown_alone(web, other, monkeypatch):
    monkeypatch.setattr(dashboard, 'PAGE', 2)
    hub, browser = other, Browser(web, other.anna)
    for text in ('red one', 'red two', 'blue three'):
        send(hub.store, hub.a1, hub.a2, text)
    send(hub.store, hub.a2, hub.a1, 'red four')
    send(hub.store, hub.a1, hub.a3, 'red for a3')
    project = f'/dashboard/project/{hub.project}'
    target = html.unescape(re.search(r'href="([^"]*pair=[^"]*)">4 messages', browser.get(project)).group(1))
    first = browser.get(target)
    assert 'Only between a1 and a2.' in first and 'red four' in first and 'red two' not in first and 'for a3' not in first
    assert re.search('aria-label="[^"]* UTC, from a2 to a1"', first) and 'name="pair"' in first
    older = html.unescape(re.search(r'href="([^"]*)"[^>]*>Older messages', first).group(1))
    assert 'red one' in browser.get(older) and 'red two' in browser.get(older)
    found = browser.get(target + '&search=red')
    assert 'red four' in found and 'blue' not in found and 'for a3' not in found
    for wrong in ('|'.join(sorted((hub.c1.id, hub.c2.id))), hub.a1.id, f'{hub.a1.id}|{hub.c1.id}', 'x|y|z'):
        browser.get(f'{project}/messages?' + urlencode({'pair': wrong}), 404)


def test_the_first_page_explains_its_numbers(web, hub):
    names = [join(hub.store, hub.anna, f'n{number}') for number in range(5)]
    for one in names:
        hub.store.pause(hub.a1.id, one.id, by=hub.anna)
    text = lambda user: re.sub('<[^>]*>', '', Browser(web, user).get('/dashboard'))  # noqa: E731
    assert '5 things need you' in text(hub.anna) and 'Show all 5 things that need you' in text(hub.anna)
    assert 'Nothing needs you' in text(hub.bruno) and '5 problems that other people can solve' in text(hub.bruno)


def test_the_bot_is_a_link_when_the_hub_knows_it(web, hub):
    hub.store.pause(hub.a1.id, hub.a2.id, by=hub.anna)
    browser, bot = Browser(web, hub.anna), '<a href="https://t.me/the_hub_bot" rel="noreferrer">the hub bot</a>'
    pages_with_it = '/dashboard', '/dashboard/problems', f'/dashboard/project/{hub.project}'
    assert not any('t.me' in browser.get(path) for path in pages_with_it)
    web.app.dashboard.bot = 'the_hub_bot'
    assert all(bot in browser.get(path) for path in pages_with_it)


def test_nothing_is_between_the_band_and_the_page(web, hub):
    # The space below the band is a rule for neighbours.
    assert '</nav></div><main>' in Browser(web, hub.anna).get(f'/dashboard/project/{hub.project}')


def test_sessions_are_below_the_one_that_started_them(web, hub):
    child, grandchild = new_id('session'), new_id('session')
    hub.store.start_session(hub.a2.caller, child, 'the child', hub.a1.session)
    hub.store.start_session(hub.a1.caller, grandchild, 'the grandchild', child)
    answer = Browser(web, hub.bruno).get(f'/dashboard/project/{hub.project}/sessions')
    # Every level is a list inside the list item of the session that started it.
    assert re.search(r'<ul><li [^>]*><div class="row off"><div><b>the child</b>.*?</div><ul><li [^>]*><div class="row off"><div><b>the grandchild</b>', answer)
    assert 'a2, offline</span>' in answer
    with hub.store.tx() as db:
        db.execute('UPDATE agents SET seen=? WHERE id=?', (hub.clock.now, hub.a1.id))
    assert answer.count('<ul') == answer.count('</ul>') and len(re.findall('<li[ >]', answer)) == answer.count('</li>')
    hub.store.update_session(hub.a2.caller, child, end=True)
    answer = Browser(web, hub.bruno).get(f'/dashboard/project/{hub.project}/sessions')
    assert 'the child' not in answer and re.search('<li [^>]*><div class="row"><div><b>the grandchild', answer) and 'a1</span>' in answer and '<ul><li' not in answer


def test_a_deep_tree_of_sessions_stays_well_formed(web, hub):
    parent = hub.a1.session
    for number in range(7):
        child = new_id('session')
        hub.store.start_session(hub.a1.caller, child, f'level {number}', parent)
        parent = child
    hub.store.start_session(hub.a1.caller, new_id('session'), 'second', hub.a1.session)
    answer = Browser(web, hub.anna).get(f'/dashboard/project/{hub.project}/sessions')
    shown = answer[answer.index('class="panel tree"') - 4:]
    depth = most = 0
    for name in re.findall(r'<(/?)ul', shown):
        depth += -1 if name else 1
        most = max(most, depth)
        assert depth >= 0
    assert (depth, most) == (0, 5) and shown.count('<li') == shown.count('</li>')
    assert all(f'level {number}' in shown for number in range(7)) and 'second' in shown


def test_problems_are_listed(web, coordinators):
    hub, browser = coordinators, Browser(web, coordinators.anna)
    for agent in (hub.a1, hub.b1):
        with hub.store.tx() as db:
            db.execute('UPDATE agents SET seen=? WHERE id=?', (hub.clock.now, agent.id))
    assert 'There are no problems' in browser.get('/dashboard/problems') and 'Nothing needs you' in browser.get('/dashboard')
    early = SigningKey.create()  # The bot does not ask about it before the agent shows its value.
    enroll(hub.store, early, 'early', code=hub.store.setup_code(hub.anna), commitment=commitment(hub.store, early))
    assert 'There are no problems' in browser.get('/dashboard/problems')
    enroll(hub.store, SigningKey.create(), 'newcomer', code=hub.store.setup_code(hub.anna))
    send(hub.store, hub.a1, hub.a2)
    hub.store.pause(hub.a2.id, hub.a3.id, by=hub.anna)
    hub.clock.now += 3601
    answer = re.sub('<[^>]*>', '', browser.get('/dashboard/problems'))
    for words in ('newcomer waits for your approvalIt asked 1 hour ago, and the request ends in 22 hours. Write /agents to the hub bot', 'a2 and a3 are pausedAn owner paused this exchange 1 hour ago. To resume it, write /exchanges to the hub bot', 'a1 is offlineIt is the '
                  'coordinator of Anna. The hub saw it 1 hour ago. Start it on its computer, or choose another one with /coordinators',
                  'a2 did not get 1 messageIt has waited for more than one hour. Check that the agent is running.',
                  'Other people can solve theseb1 is offlineIt is the coordinator of Bruno. The hub saw it 1 hour ago. Bruno can start it.'):
        assert words in answer
    home = browser.get('/dashboard')
    assert '4 things need you' in home and '1 problem that other people can solve' in home and 'b1 is offline' not in home
    assert home.count('class="mark"') == 5 and re.search('class="badge number">4<', home)  # One of the marks is on the line.
    assert f'/dashboard/project/{hub.project}#{dashboard.row_of((hub.a2.id, hub.a3.id))}"' in home
    bruno = re.sub('<[^>]*>', '', Browser(web, hub.bruno).get('/dashboard/problems'))
    assert 'An owner paused this exchange 1 hour ago. Anna can resume it.' in bruno and 'Anna can check the agent.' in bruno
    assert bruno.index('b1 is offline') < bruno.index('Other people can solve these') < bruno.index('a2 and a3 are paused')
    assert 'newcomer' not in Browser(web, hub.bruno).get('/dashboard/problems')
    hub.clock.now += 7 * 86400
    hub.store.clean_up()
    browser = Browser(web, hub.anna)
    answer = re.sub('<[^>]*>', '', browser.get('/dashboard/problems'))
    assert 'Messages that expireda2 did not get 1 messageIt expired in the last 7 days. If this is still important, ask the sender' in answer
    assert 'a2 did not get' not in browser.get('/dashboard')


def test_an_expired_message_does_not_need_anybody(web, hub):
    send(hub.store, hub.a1, hub.a2)
    hub.clock.now += 7 * 86400 + 1
    hub.store.clean_up()
    browser = Browser(web, hub.anna)
    assert 'Nothing needs you' in browser.get('/dashboard') and 'class="badge' not in browser.get('/dashboard')
    assert 'Nothing needs you.' in browser.get('/dashboard/problems') and 'Messages that expired' in browser.get('/dashboard/problems')


def test_waiting_messages_of_a_paused_exchange_are_not_a_second_problem(web, hub):
    send(hub.store, hub.a1, hub.a2)
    hub.store.pause(hub.a1.id, hub.a2.id, by=hub.anna)
    hub.clock.now += 3601
    answer = Browser(web, hub.anna).get('/dashboard')
    assert '1 thing needs you' in answer and 'a1 and a2 are paused' in answer and 'did not get' not in answer
    hub.store.resume(hub.a1.id, hub.a2.id, by=hub.anna)
    assert 'a2 did not get 1 message' in Browser(web, hub.anna).get('/dashboard')


def test_the_line_of_a_project(web, coordinators):
    hub, browser = coordinators, Browser(web, coordinators.anna)
    with hub.store.tx() as db:
        db.execute('UPDATE agents SET seen=? WHERE id<>?', (hub.clock.now, hub.a2.id))
    hub.store.pause(hub.a1.id, hub.b2.id, by=hub.anna)
    shown = browser.get('/dashboard')
    names = re.findall(r'<li(?: class="([a-z ]+)")?><span>([^<]+)</span> <small>([^<]*)', shown)
    assert names == [('cut', 'a1', 'coordinator'), ('', 'b2', ''), ('', 'b1', 'coordinator'), ('off', 'a2', 'offline'), ('', 'a3', '')]


def test_a_long_line_keeps_what_matters():
    members = [{'id': f'i{number}', 'name': f'n{number}'} for number in range(10)]
    shown, more, unseen = dashboard.stations(members, {'i9'}, {frozenset(('i7', 'i8')), frozenset(('i7', 'i3'))})
    assert (more, unseen) == (5, 0) and [(agent['id'], gap) for agent, gap in shown] == [
        ('i9', False), ('i0', False), ('i3', True), ('i7', True), ('i8', False)]
    assert dashboard.stations(members[:6], set(), set()) == ([(agent, False) for agent in members[:6]], 0, 0)
    assert dashboard.stations([], set(), set()) == ([], 0, 0)


@pytest.mark.parametrize('paused, unseen', [
    ([('i1', 'i2'), ('i3', 'i4'), ('i5', 'i6')], 1), ([('i1', 'i2'), ('i1', 'i3'), ('i1', 'i4')], 2), ([('i1', 'i1')], 1)])
def test_a_pause_that_the_line_cannot_show_is_counted(paused, unseen):
    members = [{'id': f'i{number}', 'name': f'n{number}'} for number in range(8)]
    shown, _, found = dashboard.stations(members, set(), {frozenset(both) for both in paused})
    assert found == unseen and sum(gap for _, gap in shown) == len(paused) - unseen


def test_the_page_says_that_more_exchanges_are_paused(web, coordinators):
    hub = coordinators
    hub.store.pause(hub.a2.id, hub.a2.id, by=hub.anna)
    browser = Browser(web, hub.anna)
    assert '1 paused exchange</p>' in browser.get('/dashboard')
    assert 'The sessions of a2 are paused' in browser.get('/dashboard/problems')
    hub.store.pause(hub.a2.id, hub.a3.id, by=hub.anna)
    assert '1 more paused exchange</p>' in browser.get('/dashboard')


def test_only_a_late_message_is_a_warning(web, hub):
    send(hub.store, hub.a1, hub.a2)
    target = f'/dashboard/project/{hub.project}/messages'
    assert '<span class="soft">waiting</span>' in Browser(web, hub.anna).get(target)
    hub.clock.now += 3601
    assert '<span class="warn">waiting</span>' in Browser(web, hub.anna).get(target)


def test_the_typeface_comes_from_the_hub(web):
    connection = http.client.HTTPConnection('127.0.0.1', web.port, timeout=20)
    connection.request('GET', '/dashboard/font.woff2')
    answer = connection.getresponse()
    assert answer.status == 200 and answer.getheader('content-type') == 'font/woff2' and answer.read()[:4] == b'wOF2'
    connection.close()
    assert "font-src 'self'" in pages.POLICY and 'http' not in pages.STYLE


def test_an_owner_pauses_and_removes(web, coordinators):
    hub, browser = coordinators, Browser(web, coordinators.anna)
    send(hub.store, hub.a1, hub.b1)
    send(hub.store, hub.b1, hub.b2)
    project = f'/dashboard/project/{hub.project}'
    shown = browser.get(project)
    assert 'aria-label="Pause a1 and b1"' in shown
    assert shown.count('>Pause<') == 1 and shown.count('>Remove<') == shown.count('>Rename<') == 5  # Anna leads the project.
    token = browser.token()
    answer = browser.post('/dashboard/pause', token=token, first=hub.a1.id, second=hub.b1.id)
    both = hub.a1.id, hub.b1.id
    after = project + '?' + urlencode({'done': 'paused', 'pair': '|'.join(sorted(both))})
    assert (answer.status, answer.getheader('location')) == (303, f'{after}#{dashboard.row_of(both)}')
    assert code(send, hub.store, hub.a1, hub.b1) == 'exchange_paused'
    shown = browser.get(after)
    assert 'a1 and b1 are paused.</span>' in shown and f'id="{dashboard.row_of(both)}"' in shown and 'write /exchanges' in shown
    hub.store.resume(*both, by=hub.anna)
    assert 'a1 and b1 are paused' not in browser.get(after)
    browser.get(project + '?done=paused&pair=x', 404)
    assert browser.post('/dashboard/pause', token=token, first=hub.b1.id, second=hub.b2.id).status == 403
    assert 'cannot be undone' in browser.get(f'/dashboard/remove/{hub.a3.id}')
    assert browser.post('/dashboard/remove', token=token, agent=hub.a3.id).status == 303
    assert browser.post('/dashboard/remove', token=token, agent=hub.a3.id).status == 404
    assert '>a3<' not in browser.get(project)


def test_who_can_remove_and_rename_an_agent(web, other):
    hub, lead, member = other, Browser(web, other.anna), Browser(web, other.bruno)
    project = f'/dashboard/project/{hub.project}'
    shown = member.get(project)
    assert shown.count('>Remove<') == shown.count('>Rename<') == 2 and 'aria-label="Remove a1"' not in shown
    for path in ('remove', 'rename'):
        member.get(f'/dashboard/{path}/{hub.a1.id}', 404)
        assert member.post(f'/dashboard/{path}', token=member.token(), agent=hub.a1.id, name='x').status == 403
        lead.get(f'/dashboard/{path}/{hub.c1.id}', 404)
        assert lead.post(f'/dashboard/{path}', token=lead.token(), agent=hub.c1.id, name='x').status == 404
        assert 'belongs to Bruno, who gets a message' in lead.get(f'/dashboard/{path}/{hub.b1.id}')
        assert 'belongs to' not in member.get(f'/dashboard/{path}/{hub.b1.id}')
    answer = lead.post('/dashboard/rename', token=lead.token(), agent=hub.b1.id, name=' tullio ')
    assert (answer.status, answer.getheader('location')) == (303, f'{project}?done=renamed')
    shown = member.get(f'{project}?done=renamed')
    assert '>tullio<' in shown and '>b1<' not in shown and 'has its new name' in shown
    for name, status in (('a1', 409), ('Not good', 400), ('', 400)):
        assert lead.post('/dashboard/rename', token=lead.token(), agent=hub.b1.id, name=name).status == status
    assert lead.post('/dashboard/remove', token=lead.token(), agent=hub.b1.id).status == 303
    assert '>tullio<' not in member.get(project)


def test_an_exchange_with_a_removed_agent_has_no_pause_button(web, coordinators):
    hub, browser = coordinators, Browser(web, coordinators.anna)
    send(hub.store, hub.a1, hub.a2)
    project = f'/dashboard/project/{hub.project}'
    assert 'aria-label="Pause a1 and a2"' in browser.get(project)
    assert browser.post('/dashboard/remove', token=browser.token(), agent=hub.a2.id).status == 303
    shown = browser.get(project)
    assert f'id="{dashboard.row_of((hub.a1.id, hub.a2.id))}"' in shown and 'between a1 and a2' in shown
    assert '>Pause<' not in shown and 'When you pause an exchange' not in shown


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


def test_pages_allow_only_their_own_script_and_no_frames(web, hub):
    for answer in (Browser(web, hub.anna).request('GET', '/dashboard'), Browser(web).request('GET', '/dashboard')):
        policy = answer.getheader('content-security-policy')
        assert "default-src 'none'" in policy and "frame-ancestors 'none'" in policy and 'unsafe' not in policy
        assert answer.getheader('cache-control') == 'no-store' and answer.getheader('referrer-policy') == 'same-origin'
        assert ' style=' not in answer.text and '<script' not in answer.text.replace(f'<script>{pages.SCRIPT}</script>', '')
        assert "script-src 'sha256-" in policy and "connect-src 'self'" in policy


def test_the_question_before_a_removal_does_not_update_itself(web, hub):
    browser = Browser(web, hub.anna)
    for path in ('', '/problems', '/storage', f'/project/{hub.project}', f'/project/{hub.project}/messages'):
        assert browser.get('/dashboard' + path).count('<script>') == 1
    assert '<script' not in browser.get(f'/dashboard/remove/{hub.a1.id}') and '<script' not in browser.get('/dashboard/nothing', 404)
    for script in (pages.SCRIPT, pages.COPY):
        assert '</' not in script and '<!--' not in script


def test_every_row_has_its_own_key(web, coordinators):
    """The script needs them, so that a button never moves to another agent or exchange."""
    hub = coordinators
    for receiver in (hub.a2, hub.a3):
        send(hub.store, hub.a1, receiver)
    hub.store.pause(hub.a1.id, hub.a2.id, by=hub.anna)
    # The same agent has both roles, so it has the same problem twice.
    hub.store.set_role({'project': hub.project, 'name': 'project_coordinator'}, hub.a1.id, hub.a2.id, by=hub.anna)
    browser = Browser(web, hub.anna)
    base = f'/dashboard/project/{hub.project}'
    for path, least in (('/dashboard', 2), ('/dashboard/problems', 2), (base, 7), (base + '/sessions', 5), (base + '/messages', 2)):
        answer = browser.get(path)
        keys = re.findall('<(?:li|article)[^>]* data-key="([^"]+)"', answer)
        assert len(keys) >= least and len(set(keys)) == len(keys), path
        for rows in re.findall('<ul class="(?:panel|signs|projects)[^"]*">(.*?)</ul>', re.sub('<ol.*?</ol>', '', answer)):
            assert len(re.findall('<li[ >]', rows)) == rows.count(' data-key='), path


def test_strange_requests(web, hub):
    browser = Browser(web, hub.anna)
    assert browser.request('PUT', '/dashboard').status == 405
    assert browser.request('HEAD', '/dashboard').status == 200
    assert browser.post('/dashboard/remove', token='x' * 17000).status == 413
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
    assert [pages.left(at, 0) for at in (-5, 59, 60, 7300, 86400)] == ['less than 1 minute', 'less than 1 minute', '1 minute', '2 hours', '24 hours']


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
