"""Settings, projects and Pi: only for the operator, in the bot and on the dashboard."""
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import threading
import time

import pytest

from agents_over_telegram.hub import HubError, pages, people, pi, updates
from test_hub_bot import KIM, OPERATOR, Chat, chat, labels, new  # noqa: F401
from test_hub_dashboard import Browser, web  # noqa: F401
from test_hub_store import close_stores, code, confirm, coordinators, hub, join, send  # noqa: F401
from test_hub_updates import FakeModel

needs_scripts = pytest.mark.skipif(os.name == 'nt', reason='a script with #! does not start on Windows')
FAKE = f'''#!{sys.executable}
import json, os, sys
from pathlib import Path
home = Path(os.environ['PI_CODING_AGENT_DIR'])
auth = home / 'auth.json'
known = json.loads(auth.read_text()) if auth.exists() else {{}}
words = sys.argv[1:]
if words == ['--version']:
    print('VERSION')
elif words[:2] == ['auth', 'login']:
    if words[2] == 'unknown-provider-name':
        sys.exit(print('Providers: google, openai-codex', file=sys.stderr) or 1)
    if '--api-key' in words and words[2] == 'openai-codex':
        sys.exit(print('OpenAI Codex has no API key login. Omit --api-key to sign in.') or 1)
    if '--api-key' in words:
        value = {{'type': 'api_key', 'key': input('Enter API key: ')}}
    else:
        print('Open \\x1b[1mhttps://example.com/device?a=1\\x1b[0m and enter code: AB-CD', flush=True)
        value = {{'type': 'oauth', 'access': input('Paste the address: ')}}
    auth.write_text(json.dumps({{**known, words[2]: value}}))
    print('Saved.')
elif words[:2] == ['auth', 'logout']:
    known.pop(words[2])
    auth.write_text(json.dumps(known))
elif '--list-models' in words:
    if not known:
        print('No models available. Use /login to log into a provider')
    else:
        print('provider  model   context  max-out  thinking  images')
        for name in known:
            print(name, 'small', '1M', '1K', 'yes', 'no')
'''


def eventually(check, seconds=10):
    end = time.monotonic() + seconds
    while not (found := check()):
        assert time.monotonic() < end
        time.sleep(0.02)
    return found


def archive(version='1.0.0', *, name='pi/pi', extra=None):
    data, body = io.BytesIO(), FAKE.replace('VERSION', version).encode()
    with tarfile.open(fileobj=data, mode='w:gz') as tar:
        member = tarfile.TarInfo(name)
        member.size, member.mode = len(body), 0o755
        tar.addfile(member, io.BytesIO(body))
        if extra:
            tar.addfile(extra)
    return data.getvalue()


@pytest.fixture
def release(monkeypatch):
    """The releases of Pi, without the internet."""
    files = {}

    def publish(content, digest=None):
        files['pi-linux-x64.tar.gz'] = content
        files['SHA256SUMS'] = f"{digest or hashlib.sha256(content).hexdigest()}  pi-linux-x64.tar.gz\n".encode()

    def download(name, target):
        target.write(files[name])
        return hashlib.sha256(files[name]).hexdigest()
    monkeypatch.setattr(pi, '_asset', lambda: 'pi-linux-x64.tar.gz')
    monkeypatch.setattr(pi, '_download', download)
    publish(archive())
    return publish


@pytest.fixture
def operator(web, coordinators):
    with web.world.store.tx() as db:
        db.execute('UPDATE users SET operator=1 WHERE id=?', (web.world.anna,))
    web.app.dashboard.bot = 'hub_bot'
    web.app.dashboard.chooser.model = FakeModel()
    browser = Browser(web, web.world.anna)
    browser.chooser, browser.world = web.app.dashboard.chooser, web.world
    yield browser
    browser.chooser.stop()


# Who may do it

CHANGES = [('/settings', {'hours': '3'}), ('/project-new', {'name': 'mine'}), ('/pi-install', {}), ('/pi-sign-in', {'how': 'key:google'}),
           ('/person', {'user': 'x'}), ('/invitation-cancel', {'invitation': 'x'}), ('/invitation-refuse', {'invitation': 'x'}),
           ('/pi-answer', {'answer': 'x'}), ('/pi-sign-out', {'provider': 'google'}), ('/pi-cancel', {})]


def test_only_an_operator_sees_and_uses_the_settings(web, hub, operator):
    bruno, project = Browser(web, hub.bruno), hub.project
    for page in ('/people', f'/people/{hub.anna}', '/settings', '/settings/sign-in', f'/project/{project}/manage', f'/project/{project}/remove',
                 f'/project/{project}/remove-person/{hub.bruno}'):
        bruno.get('/dashboard' + page, 404)
    assert '/dashboard/settings' not in bruno.get('/dashboard') and '/manage' not in bruno.get(f'/dashboard/project/{project}')
    token = bruno.token()
    for path, fields in [*CHANGES, ('/settings', {'project': project, 'hours': '3'}), ('/project-remove', {'project': project}),
                         ('/person-remove', {'project': project, 'user': hub.anna}), ('/invite', {'project': project, 'name': 'Eve'})]:
        assert bruno.post('/dashboard' + path, token=token, **fields).status == 404, path
    # An operator needs a form of the own visit, from the same address.
    for path, fields in CHANGES:
        assert operator.post('/dashboard' + path, token=token, **fields).status == 403
        assert operator.post('/dashboard' + path, origin='https://example.com', token=operator.token(), **fields).status == 403
        assert Browser(web).post('/dashboard' + path, token=token, **fields).status == 401
    assert '/dashboard/settings' in operator.get('/dashboard') and '/manage' in operator.get(f'/dashboard/project/{project}')
    with hub.store.tx() as db:
        assert db.execute('SELECT count(*) FROM watcher').fetchone()[0] == 0
    # An operator who is not in a project, and everybody during a review.
    other = hub.store.add_project('other', hub.bruno)
    operator.get(f'/dashboard/project/{other}/manage', 404)
    assert operator.post('/dashboard/project-remove', token=operator.token(), project=other).status == 404
    token = operator.token()
    with hub.store.tx() as db:
        db.execute('UPDATE hub SET review=1')
    assert operator.post('/dashboard/settings', token=token, hours='3').status == 404


# Projects on the dashboard

def test_projects_and_people_on_the_dashboard(web, hub, operator):
    token = operator.token()
    made = operator.post('/dashboard/project-new', token=token, name='website')
    place = made.getheader('location')
    assert made.status == 303 and 'is ready' in operator.get(place)
    assert operator.post('/dashboard/project-new', token=token, name='website').status == 409
    assert operator.post('/dashboard/project-new', token=token, name='My Site').status == 400
    invited = operator.post('/dashboard/invite', token=token, project=hub.project, name='Eve <b>')
    link = re.search(r'https://t\.me/hub_bot\?start=([\w-]+)', invited.text).group(1)
    assert invited.status == 200 and 'Eve &lt;b&gt;' in invited.text and '<b>' not in invited.text.partition('Invitation for')[2][:20]
    assert people.open_invitation(hub.store, link, 99, 'Telegram ID: 99')['joined'] is False
    manage = operator.get(f'/dashboard/project/{hub.project}/manage')
    assert f'/remove-person/{hub.bruno}' in manage and f'/remove-person/{hub.anna}' not in manage
    assert 'Remove Bruno from' in operator.get(f'/dashboard/project/{hub.project}/remove-person/{hub.bruno}')
    assert operator.post('/dashboard/person-remove', token=token, project=hub.project, user=hub.bruno).status == 303
    assert [person['id'] for person in people.members_of(hub.store, hub.project)] == [hub.anna]
    assert 'cannot be undone' in operator.get(f'/dashboard/project/{hub.project}/remove')
    assert operator.post('/dashboard/project-remove', token=token, project=hub.project).getheader('location') == '/dashboard?done=project'
    operator.get(f'/dashboard/project/{hub.project}', 404)


def test_a_person_who_is_on_the_hub_is_suggested_and_added_without_a_link(hub, operator, tmp_path):
    chat = Chat(tmp_path / 'other')
    store, token = hub.store, operator.token()
    chat.store, chat.bot.store = store, store
    with store.tx() as db:
        db.execute('UPDATE users SET telegram_id=? WHERE id=?', (OPERATOR, hub.anna))
        db.execute('UPDATE users SET telegram_id=? WHERE id=?', (KIM, hub.bruno))
    chat.tell()
    other = store.add_project('website', hub.anna)
    people.saw_account(store, {'id': KIM, 'username': 'bruno_b'})
    page = operator.get(f'/dashboard/project/{other}/manage')
    assert '<option value="Bruno">@bruno_b, in project</option>' in page and 'value="Anna"' not in page
    assert '<option' not in operator.get(f'/dashboard/project/{hub.project}/manage').partition('<datalist')[2].partition('</datalist>')[0]

    same = operator.post('/dashboard/invite', token=token, project=other, name=' bruno ')
    assert same.status == 200 and 'is on this hub already' in same.text and '@bruno_b, in project' in same.text and 'start=' not in same.text
    fields = dict(re.findall(r'name="(user|sure|project-page|add:[^"]+)" value="([^"]+)"', same.text))
    assert fields == {'user': hub.bruno, 'sure': '1', 'project-page': other, f'add:{other}': '1'}
    assert operator.post('/dashboard/person', token=token, **fields).getheader('location') == f'/dashboard/project/{other}/manage?done=asked'
    assert people.open_invitations(store, hub.anna) == [] and len(people.members_of(store, other)) == 1
    [asked] = chat.tell()
    chat.press(OPERATOR, asked, 'Add Bruno')
    assert {person['id'] for person in people.members_of(store, other)} == {hub.anna, hub.bruno}

    # Already in the project, or another person with the same name.
    same = operator.post('/dashboard/invite', token=token, project=other, name='Bruno')
    assert 'This person is in website already.' in same.text and 'Already there' in same.text and 'add:' not in same.text
    store.add_member(other, store.add_user('Bruno', telegram_id=77))
    same = operator.post('/dashboard/invite', token=token, project=other, name='Bruno')
    assert 'These people are in website already.' in same.text and same.text.count('Already there') == 2 and 'add:' not in same.text
    new = operator.post('/dashboard/invite', token=token, project=other, name='Bruno', new='1')
    assert 'start=' in new.text and 'data-copy="link"' in new.text and f'<script>{pages.COPY}</script>' in new.text


def test_invitations_on_the_dashboard(web, hub, operator):
    token, other = operator.token(), hub.store.add_project('website', hub.anna)
    hidden = hub.store.add_project('private', hub.bruno)
    assert operator.post('/dashboard/invite', token=token, name='Eve').status == 400
    assert operator.post('/dashboard/invite', token=token, name='Eve', **{f'in:{hidden}': '1'}).status == 404
    boxes = {f'in:{hub.project}': '1', f'in:{other}': '1'}
    links = [re.search(r'start=([\w-]+)', operator.post('/dashboard/invite', token=token, name=name, **boxes).text).group(1)
             for name in ('Eve', 'Zoe <b>')]
    shown = operator.get('/dashboard/people')
    assert 'Zoe &lt;b&gt;' in shown and 'project, website' in shown and 'private' not in shown
    eve, zoe = (hashlib.sha256(link.encode()).hexdigest() for link in links)
    done = operator.post('/dashboard/invitation-cancel', token=token, invitation=eve)
    assert done.getheader('location') == '/dashboard/people?done=cancelled'
    assert operator.post('/dashboard/invitation-cancel', token=token, invitation=eve).status == 409
    assert code(people.open_invitation, hub.store, links[0], 99, 'x') == 'invalid_invitation'
    people.open_invitation(hub.store, links[1], 99, 'Telegram ID: 99')
    assert operator.post('/dashboard/invitation-cancel', token=token, invitation=zoe).status == 409
    shown = operator.get('/dashboard/people')
    assert 'Waiting for you' in shown and 'Telegram ID: 99' in shown and 'Confirm</button>' not in shown
    assert operator.post('/dashboard/invitation-refuse', token=token, invitation=zoe).status == 303
    assert people.linked_user(hub.store, 99) is None and 'Zoe' not in operator.get('/dashboard/people')


def test_the_projects_of_a_person_are_changed_on_the_dashboard(web, hub, operator, tmp_path):
    chat = Chat(tmp_path / 'other')
    store, token = hub.store, operator.token()
    other, third = store.add_project('website', hub.anna), store.add_project('app', hub.anna)
    store.add_project('private', hub.bruno)
    chat.store, chat.bot.store = store, store
    with store.tx() as db:
        db.execute('UPDATE users SET telegram_id=? WHERE id=?', (OPERATOR, hub.anna))
        db.execute('UPDATE users SET telegram_id=? WHERE id=?', (KIM, hub.bruno))
    chat.tell()

    def here():
        return {row['name'] for row in people.projects_of(store, hub.bruno)}

    def save(*projects, **more):
        return operator.post('/dashboard/person', token=token, user=hub.bruno, **{f'in:{one}': '1' for one in projects}, **more)
    page = operator.get(f'/dashboard/people/{hub.bruno}')
    assert f'name="in:{hub.project}" value="1" checked' in page and f'name="in:{other}" value="1">' in page and 'private' not in page
    operator.get(f'/dashboard/people/{hub.anna}', 404)  # Not for yourself.
    assert save(hub.project).getheader('location').endswith('=same')

    # More access: only after a button in Telegram.
    assert save(hub.project, other, third).getheader('location').endswith('=asked') and here() == {'project', 'private'}
    [asked] = chat.tell()
    assert asked['chat']['id'] == OPERATOR and 'Projects: app, website\n' in asked['text'] and f'Telegram ID: {KIM}' in asked['text']
    assert chat.press(KIM, asked, 'Add Bruno', chat=KIM) is None and here() == {'project', 'private'}
    assert 'was added' in chat.press(OPERATOR, asked, 'Add Bruno')['text'] and here() == {'app', 'private', 'project', 'website'}
    [told] = chat.tell()
    assert told['chat']['id'] == KIM and 'Projects: app, website.' in told['text']

    # Less access: only after a second page.
    sure = save(hub.project)
    assert sure.status == 200 and 'from 2 projects?' in sure.text and here() == {'app', 'private', 'project', 'website'}
    fields = dict(re.findall(r'name="(out:[^"]+)" value="(1)"', sure.text))
    assert set(fields) == {f'out:{other}', f'out:{third}'}
    assert save(sure='1', **fields).getheader('location').endswith('=access') and here() == {'private', 'project'}
    chat.tell()

    # From one project to another one, so that the person is in none of them for a moment.
    sure = save(other)
    fields = dict(re.findall(r'name="((?:out|add):[^"]+)" value="(1)"', sure.text))
    assert save(sure='1', **fields).getheader('location').endswith('=asked') and here() == {'private'}
    asked = next(message for message in chat.tell() if message['chat']['id'] == OPERATOR)
    assert 'was added' in chat.press(OPERATOR, asked, 'Add Bruno')['text'] and here() == {'private', 'website'}

    # A question that was open during a removal does not bring the person back.
    save(other, third)
    [asked] = [message for message in chat.tell() if message['chat']['id'] == OPERATOR]
    store.remove_member(other, hub.bruno, by=hub.anna)
    store.add_member(third, hub.bruno)
    store.remove_member(third, hub.bruno, by=hub.anna)
    assert chat.press(OPERATOR, asked, 'Add Bruno') is None and here() == {'private'}

    # The same when the bot had not asked yet.
    store.add_member(hub.project, hub.bruno)
    save(hub.project, third)
    store.add_member(third, hub.bruno)
    store.remove_member(third, hub.bruno, by=hub.anna)
    assert {message['chat']['id'] for message in chat.tell()} == {KIM}  # Nobody asks the operator.


# The model and the time

def test_the_model_is_tested_and_then_saved(operator, hub):
    chooser, token = operator.chooser, operator.token()
    chooser.models = lambda: ['google/small', 'google/large']
    chooser._program = lambda project='': (sys.executable, None)
    assert 'value="google/large"' in operator.get('/dashboard/settings')

    def plan(project=''):
        with hub.store.tx() as db:
            return updates.plan(db, project)
    save = lambda **fields: operator.post('/dashboard/settings', token=token, **fields)  # noqa: E731
    assert save(model='google/small', hours='3').getheader('location') == '/dashboard/settings?done=testing'
    eventually(lambda: chooser.testing is None)
    assert (plan().model, plan().hours) == ('google/small', 3) and plan().program == sys.executable
    # A project with its own model, and back to the one of the hub.
    assert save(project=hub.project, model='google/large', hours='').status == 303
    eventually(lambda: chooser.testing is None)
    assert (plan(hub.project).model, plan(hub.project).hours, plan().model) == ('google/large', 3, 'google/small')
    assert save(project=hub.project, model='', hours='24').getheader('location').endswith('/manage?done=saved')
    assert (plan(hub.project).model, plan(hub.project).hours) == ('google/small', 24)
    # After a model stopped, Save tests it again.
    with hub.store.tx() as db:
        updates._note(hub.store, db, 'google/small', 'model_signed_out')
    assert 'google/small stopped working, because the provider did not accept' in operator.get('/dashboard/settings')
    assert save(model='google/small', hours='3').getheader('location').endswith('done=testing')
    eventually(lambda: chooser.testing is None)
    assert 'stopped working' not in operator.get('/dashboard/settings')
    # A model that does not work is not saved.
    chooser.model.answer = 'nonsense'
    save(model='google/large', hours='3')
    eventually(lambda: chooser.testing is None)
    assert plan().model == 'google/small' and 'google/large was not saved' in operator.get('/dashboard/settings')
    told = [(notice['model'], notice['error']) for notice in hub.store.notices() if notice['kind'] == 'model_tested']
    assert told == [('google/small', None), ('google/large', None), ('google/small', None), ('google/large', 'model_answer_invalid')]
    for bad in ({'model': '--api-key', 'hours': '3'}, {'hours': '-1'}, {'hours': '999'}, {'hours': 'x'}, {'hours': ''}):
        assert save(**bad).status == 400


def test_settings_in_the_bot(chat, release):
    chat.bot.chooser.model = FakeModel()
    assert chat.write(KIM, '/settings')[0]['text'] == 'Only an operator of this hub can use this command. /help shows what you can do.'
    chat.bot.chooser.models = lambda: ['google/small', 'zai/glm']
    chat.bot.chooser._program = lambda project='': (sys.executable, None)
    [settings] = chat.write(OPERATOR, '/settings')
    assert 'none yet' in settings['text'] and 'Install Pi' in labels(settings)
    provider = chat.press(OPERATOR, settings, 'Choose the AI model')
    assert labels(provider) == ['google', 'zai']
    chat.press(OPERATOR, chat.press(OPERATOR, provider, 'google'), 'small')
    eventually(lambda: chat.bot.chooser.testing is None)
    assert 'google/small works' in chat.tell()[0]['text']
    [settings] = chat.write(OPERATOR, '/settings')
    assert 'google/small' in settings['text']
    assert 'once a day' in chat.press(OPERATOR, chat.press(OPERATOR, settings, 'How often summaries come'), 'Once a day')['text']
    [mine] = chat.write(OPERATOR, '/project')
    manage = chat.press(OPERATOR, mine, 'project')
    assert labels(manage) == ['Choose the AI model', 'How often summaries come', 'People', 'Remove the project']
    hours = chat.press(OPERATOR, manage, 'How often summaries come')
    # The model stops, and works again.
    for reason, step in (('model_gone', 'Choose another model'), ('model_signed_out', 'Sign in to the provider again')):
        with chat.store.tx() as db:
            updates._note(chat.store, db, 'google/small', reason)
        [told] = chat.tell()
        assert 'google/small stopped working' in told['text'] and step in told['text'] and 'for: project.' in told['text']
    # An operator who is in none of the projects does not see their names.
    with chat.store.tx() as db:
        db.execute('UPDATE users SET operator=1 WHERE telegram_id=?', (KIM,))
        db.execute('DELETE FROM members WHERE user=(SELECT id FROM users WHERE telegram_id=?)', (KIM,))
        updates._note(chat.store, db, 'google/small', 'model_gone')
    texts = {message['chat']['id']: message['text'] for message in chat.tell()}
    assert 'for: project.' in texts[OPERATOR] and 'for: 1 project of other people.' in texts[KIM]
    with chat.store.tx() as db:
        db.execute('UPDATE users SET operator=0 WHERE telegram_id=?', (KIM,))
    with chat.store.tx() as db:
        updates._note(chat.store, db, 'google/small', None)
    assert 'google/small works again' in chat.tell()[0]['text']
    # Old buttons of a person who is no operator any more.
    with chat.store.tx() as db:
        db.execute('UPDATE users SET operator=0')
    assert 'Nothing was changed' in chat.press(OPERATOR, hours, 'Never')['text']


# Pi

@needs_scripts
def test_pi_is_installed_updated_and_kept_when_a_new_one_is_damaged(hub, release):
    manager = pi.Pi(hub.store)
    assert manager.program is None and manager.update() is True
    program = manager.program
    assert manager.state()['version'] == '1.0.0' and manager.providers() == ['google', 'openai-codex'] and manager.update() is False
    assert stat.S_IMODE((manager.root / 'agent').stat().st_mode) == 0o700
    # It is damaged on the disk.
    manager.repair()
    eventually(lambda: not manager.working)
    os.truncate(program, 0)
    manager.repair()
    eventually(lambda: not manager.working)
    assert manager.error is None and manager._starts()
    release(archive('1.1.0'))
    assert manager.update() is True and manager.program == program and manager.state()['version'] == '1.1.0'
    release(archive('1.2.0'))
    manager.update()
    assert len(list(manager.root.glob('version-*'))) == 2 and not list(manager.root.glob('new-*'))
    link = tarfile.TarInfo('pi/link')
    link.type, link.linkname = tarfile.SYMTYPE, '/etc/passwd'
    release(archive('1.3.0'), digest='0' * 64)
    assert code(manager.update) == 'pi_download_damaged'
    for content in (archive('1.3.0', extra=link), archive('1.3.0', name='../pi'), b'no archive'):
        release(content)
        assert code(manager.update) == 'pi_download_damaged'
    release(archive('not a version'))
    assert code(manager.update) == 'pi_not_working'
    assert manager.state()['version'] == '1.2.0' and not (manager.root.parent / 'pi' / 'new-').exists()


@needs_scripts
def test_install_pi_and_sign_in_on_the_dashboard(operator, hub, release):
    chooser, token = operator.chooser, operator.token()
    post = lambda path, **fields: operator.post('/dashboard' + path, token=token, **fields)  # noqa: E731
    assert 'Install Pi' in operator.get('/dashboard/settings')
    chooser.pi.working = True
    assert 'data-soon>' in operator.get('/dashboard/settings')  # live.js asks again soon.
    chooser.pi.working = False
    assert post('/pi-install').status == 303
    eventually(lambda: not chooser.pi.working)
    [told] = [notice for notice in hub.store.notices() if notice['kind'] == 'pi_installed']
    assert (told['version'], told['error']) == ('1.0.0', None)
    page = operator.get('/dashboard/settings')
    assert 'not signed in to a provider' in page and 'value="account:openai-codex"' in page and 'value="key:openai-codex"' not in page and 'value="account:google"' not in page
    assert 'first add an AI provider' in page
    # With a key. It is never shown again, and never starts a command.
    assert post('/pi-sign-in', how='key:nobody').status == 404
    assert post('/pi-sign-in', how='key:google').getheader('location') == '/dashboard/settings/sign-in'
    assert '<label>Enter API key<input' in operator.get('/dashboard/settings/sign-in')
    assert post('/pi-answer', answer='!touch /tmp/x').status == 400
    # A question that does not look like one still has a field.
    chooser.pi.sign_in._text, asked = 'Paste it here', chooser.pi.sign_in._text
    assert '<label>Your answer<input' in operator.get('/dashboard/settings/sign-in')
    chooser.pi.sign_in._text = asked
    # Pi's own words are of no use to the operator when all went well.
    assert post('/pi-answer', answer='secret-key-123').getheader('location') == '/dashboard/settings?done=in'
    page = operator.get('/dashboard/settings/sign-in')
    assert 'Signed in to google' in page and 'Saved.' not in page and 'secret-key-123' not in page
    assert 'data-soon=' not in page and 'data-soon>' not in page
    assert 'choose a model' in operator.get('/dashboard/settings?done=in')
    page = operator.get('/dashboard/settings')
    assert 'value="google/small"' in page and 'secret-key-123' not in page
    # With an account.
    post('/pi-sign-in', how='account:openai-codex')
    page = operator.get('/dashboard/settings/sign-in')
    assert 'href="https://example.com/device?a=1"' in page and 'AB-CD' in page and '\x1b' not in page
    assert 'data-soon>' in page
    chooser.pi.sign_in._process.terminate()  # A sign-in that fails.
    eventually(lambda: chooser.pi.sign_in.ended is not None)
    page = operator.get('/dashboard/settings/sign-in')
    assert 'did not work' in page and 'Try again' in page and 'AB-CD' in page
    assert post('/pi-sign-in', how='account:openai-codex').status == 303
    first = chooser.pi.sign_in
    # A provider without keys gets the way that works.
    chooser.pi.begin('openai-codex', key=True)
    assert not chooser.pi.sign_in.key and 'AB-CD' in chooser.pi.sign_in.shown
    first = chooser.pi.sign_in
    post('/pi-cancel')
    eventually(lambda: first.ended is not None)
    operator.get('/dashboard/settings/sign-in', 404)
    assert chooser.pi.signed_in() == {'google': 'key'}
    assert post('/pi-sign-out', provider='google').status == 303 and chooser.pi.signed_in() == {}
    assert json.loads((chooser.pi.root / 'agent' / 'auth.json').read_text()) == {}


@needs_scripts
def test_a_sign_in_that_ended_is_never_killed_and_a_key_in_pieces_stays_hidden(tmp_path, monkeypatch):
    program = tmp_path / 'pi'
    program.write_text(f'''#!{sys.executable}
import sys, time
key = input('Key: ')
for character in key:
    print(character, end='', flush=True)
    time.sleep(0.02)
print(' saved')
''')
    program.chmod(0o755)
    one = pi.SignIn(str(program), 'google', key=True)
    one.settle()
    seen = set()
    one.answer('sk-secret-0123456789')
    while one.ended is None:
        seen.add(one.shown)
        time.sleep(0.005)
    assert 'saved' in one.shown and not any('sk' in text for text in {*seen, one.shown})
    monkeypatch.setattr(pi.os, 'killpg', lambda *_: pytest.fail('the number can belong to another program'))
    one.stop()


@needs_scripts
def test_a_program_that_never_reads_cannot_block_the_dashboard(tmp_path):
    program = tmp_path / 'pi'
    program.write_text(f'''#!{sys.executable}
import time, tty
tty.setraw(0)
print('ready', flush=True)
time.sleep(60)
''')
    program.chmod(0o755)
    one, results = pi.SignIn(str(program), 'google', key=True), []
    eventually(lambda: 'ready' in one.shown)

    def answers():
        for _ in range(100):
            try:
                one.answer('k' * 3900)
            except HubError as error:
                results.append(error.code)
                return
    writer = threading.Thread(target=answers, daemon=True)
    writer.start()
    writer.join(40)
    assert results == ['pi_not_working']
    eventually(lambda: one.ended is not None)


@needs_scripts
def test_a_long_answer_arrives_complete(tmp_path):
    program = tmp_path / 'pi'
    program.write_text(f'''#!{sys.executable}
import os, time, tty
tty.setraw(0)
print('ready', flush=True)
time.sleep(0.5)
got = b''
while not got.endswith(b'\\r'):
    got += os.read(0, 100)
print(len(got))
''')
    program.chmod(0o755)
    one = pi.SignIn(str(program), 'google', key=False)
    eventually(lambda: 'ready' in one.shown)
    one.answer('https://example.com/' + 'a' * 3900)
    eventually(lambda: one.ended is not None)
    assert one.shown.endswith('3921')


def test_an_empty_list_of_models_is_kept_until_somebody_signs_in(hub, tmp_path, monkeypatch):
    chooser, runs = updates.Chooser(hub.store, FakeModel()), []
    chooser._program = lambda project='': (sys.executable, None)

    def run(command, **_):
        runs.append(command)
        return subprocess.CompletedProcess(command, 0, b'No models available.', b'')
    monkeypatch.setattr(updates.subprocess, 'run', run)
    assert [chooser.models() for _ in range(3)] == [[], [], []] and len(runs) == 1
    (chooser.pi.root / 'agent').mkdir(parents=True)
    (chooser.pi.root / 'agent' / 'auth.json').write_text('{"google": {"type": "api_key"}}')
    chooser.models()
    assert len(runs) == 2
