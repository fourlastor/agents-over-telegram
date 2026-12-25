"""Backups of the hub's database, and what a restore may not bring back."""
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from agents_over_telegram.hub import backup, command, people, server
from agents_over_telegram.hub.bot import Bot
from agents_over_telegram.hub.store import DATABASE, Store
from agents_over_telegram.transport import FakeTransport
from test_hub_server import Web
from test_hub_store import STORES, close_stores, code, enroll, enroll_status, hub, join, send  # noqa: F401
from agents_over_telegram.hub.identity import SigningKey

DAY = 86400


def run(hub, action, **options):
    options = {'remove': None, 'accept': False, 'file': None, **options}
    return command.run(SimpleNamespace(action=action, directory=hub.directory, **options))


def reopen(hub):
    hub.store = Store(hub.directory, clock=hub.clock)
    STORES.append(hub.store)
    return hub.store


def names(hub):
    return [path.name for path in backup.files(hub.directory)]


def test_a_copy_every_day_and_only_for_seven_days(hub):
    app = server.Hub(hub.store)
    for _ in range(12):
        app._back_up()
        app._back_up()
        hub.clock.now += DAY
    assert len(names(hub)) == 7
    newest = backup.files(hub.directory)[-1]
    assert not [name for name in os.listdir(newest.parent) if not name.endswith('.sqlite3')]
    if os.name != 'nt':
        assert newest.stat().st_mode & 0o077 == 0
    # After a long stop, the only copy is not deleted before there is a new one.
    hub.clock.now += 100 * DAY
    app._back_up()
    assert len(names(hub)) == 1 and names(hub)[0] != newest.name


def test_a_copy_is_complete_while_agents_write(hub):
    hub.store.change_setting('pair_hour', 10_000)
    hub.store.change_setting('agent_hour', 10_000)
    hub.store.change_setting('conversation_hour', 10_000)
    hub.store.change_setting('pair_day', 10_000)
    stop, errors = threading.Event(), []

    def write():
        while not stop.is_set():
            try:
                send(hub.store, hub.a1, hub.a2, 'x' * 2000)
            except Exception as error:
                errors.append(error)
                return
    thread = threading.Thread(target=write)
    thread.start()
    try:
        for number in range(5):
            time.sleep(0.05)
            path = backup.make(hub.directory, hub.clock.now + number)
            with sqlite3.connect(path) as db:
                assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
                assert db.execute('SELECT count(*) FROM messages').fetchone() == db.execute(
                    'SELECT count(*) FROM deliveries').fetchone()
            db.close()
    finally:
        stop.set()
        thread.join()
    assert errors == []


def test_a_failed_backup_is_told_once_and_tried_again(hub, monkeypatch):
    people.invite(hub.store, 'Olga', 'project', operator=True)
    with hub.store.tx() as db:
        db.execute('UPDATE users SET operator=1, telegram_id=77 WHERE id=?', (hub.anna,))
        db.execute('DELETE FROM notices')
    app, real = server.Hub(hub.store), backup._copy

    def full(*_):
        raise OSError('disk full')
    monkeypatch.setattr(backup, '_copy', full)
    app._back_up()
    app._back_up()
    assert [notice['kind'] for notice in hub.store.notices()] == ['backup_failed']
    telegram = FakeTransport()
    Bot(hub.store, telegram, bot_id=1, username='b').tell()
    assert telegram.sent[0]['chat']['id'] == 77 and 'daily backup' in telegram.sent[0]['text']
    monkeypatch.setattr(backup, '_copy', real)
    app._back_up()
    assert len(names(hub)) == 1


def test_after_a_restore_no_agent_is_accepted_until_the_operator_looked(hub):
    waiting = SigningKey.create()
    enroll(hub.store, waiting, 'waiting', code=hub.store.setup_code(hub.anna))
    hub.store.setup_code(hub.bruno)
    people.ask(hub.store, 5, 'request', {})
    lee = hub.store.add_user('Lee', telegram_id=77)
    with hub.store.tx() as db:
        project = db.execute('SELECT id FROM projects').fetchone()[0]
    hub.store.add_member(project, lee)
    copy = run(hub, 'backup')['backup']
    hub.store.remove_member(project, lee, by=hub.anna)
    # Later: an agent is removed, an exchange is paused, and somebody new joins.
    hub.store.remove_agent(hub.a2.id, by=hub.anna)
    hub.store.pause(hub.a1.id, hub.b1.id, by=hub.anna)
    late = join(hub.store, hub.anna, 'late')
    hub.store.close()

    result = run(hub, 'restore', file=copy)
    told = [(change['what'], change['agents']) for change in result['changes_after_the_backup']]
    assert ('agent_removed', ['a2']) in told and ('agent_approved', ['late']) in told
    assert ('exchange_paused', sorted(('a1', 'b1'))) in told
    [gone] = [change['details'] for change in result['changes_after_the_backup'] if change['what'] == 'member_removed']
    assert (gone['name'], gone['telegram_id'], gone['project_name']) == ('Lee', 77, 'project')
    assert names(hub)[-1].startswith('replaced-')

    store = reopen(hub)
    web = Web(hub)
    try:
        for path, fields in (('/v1/agents/list', {}), ('/v1/enroll/status', {}), ('/v1/inbox/wait', {'seconds': 0})):
            status, answer = web.call(hub.a1, path, fields)
            assert (status, answer['error']['code']) == (503, 'hub_in_review')
        with store.tx() as db:
            for table in backup._FORGET:
                assert db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0
        assert enroll_status(store, waiting)['status'] == 'expired'
        # The removed agent is back, and the operator sees it.
        shown = run(hub, 'review')
        assert shown['waits_for_review'] and 'a2' in [agent['name'] for agent in shown['agents']]
        assert {'project': 'project', 'name': 'Lee', 'telegram_id': 77} in shown['members']
        assert shown['paused'] == [] and 'next_step' in shown
        shown = run(hub, 'review', remove='a2', accept=True)
        assert not shown['waits_for_review'] and 'a2' not in [agent['name'] for agent in shown['agents']]
        # The running hub notices it.
        assert web.call(hub.a1, '/v1/agents/list', {})[0] == 200
        assert web.call(hub.a2, '/v1/agents/list', {})[0] == 401
        assert web.call(late, '/v1/agents/list', {})[0] == 401
        send(store, hub.a1, hub.a3)
    finally:
        web.stop()


def test_the_replaced_database_can_come_back(hub):
    copy = run(hub, 'backup')['backup']
    sent = send(hub.store, hub.a1, hub.a2, 'after the backup')['id']
    hub.store.close()
    replaced = run(hub, 'restore', file=copy)['replaced_database']
    hub.clock.now += 1
    run(hub, 'restore', file=replaced)
    with reopen(hub).tx() as db:
        assert db.execute('SELECT 1 FROM messages WHERE id=?', (sent,)).fetchone()


def test_a_damaged_database_is_replaced_and_kept(hub):
    copy = run(hub, 'backup')['backup']
    hub.store.close()
    (hub.directory / DATABASE).write_bytes(b'broken' * 1000)
    result = run(hub, 'restore', file=copy)
    assert result['changes_after_the_backup'] is None
    assert open(result['replaced_database'], 'rb').read(6) == b'broken'
    assert reopen(hub).in_review()


def test_a_wrong_file_changes_nothing(hub, tmp_path):
    sent = send(hub.store, hub.a1, hub.a2)['id']
    wrong = tmp_path / 'wrong.sqlite3'
    wrong.write_bytes(b'no database' * 500)
    other = tmp_path / 'other.sqlite3'
    sqlite3.connect(other).close()
    hub.store.close()
    for path, problem in ((wrong, 'backup_damaged'), (tmp_path / 'none', 'backup_not_found'), (other, None)):
        found = code(run, hub, 'restore', file=path)
        assert problem in (None, found)
    store = reopen(hub)
    assert not store.in_review()
    with store.tx() as db:
        assert db.execute('SELECT 1 FROM messages WHERE id=?', (sent,)).fetchone()
    assert sorted(os.listdir(hub.directory))[0] != DATABASE + '.new' and DATABASE + '.new' not in os.listdir(hub.directory)


@pytest.mark.parametrize('work_file', [DATABASE + '.new', DATABASE + '.new.part'])
def test_a_journal_from_a_power_loss_does_not_damage_a_restore(hub, work_file):
    for number in range(30):
        send(hub.store, hub.a1, hub.a2, str(number) * 3000)
        hub.clock.now += 3600
    first = run(hub, 'backup')['backup']
    hub.store.close()
    # A process that ended in the middle of a transaction, after SQLite had written a part of it.
    work = hub.directory / work_file
    work.write_bytes(open(first, 'rb').read())
    subprocess.run([sys.executable, '-c', '''
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute('PRAGMA cache_size=1')
db.execute('BEGIN')
db.execute("UPDATE messages SET envelope=upper(envelope) || 'x'")
db.execute('DELETE FROM audit')
os._exit(0)
''', str(work)], check=True)
    journal = work.with_name(work.name + '-journal')
    assert journal.stat().st_size > 0
    store = reopen(hub)
    with store.tx() as db:
        db.execute('DELETE FROM messages WHERE seq>5')
    second = backup.make(hub.directory, time.time() + 60)
    store.close()
    run(hub, 'restore', file=second)
    with reopen(hub).tx() as db:
        assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert db.execute('SELECT count(*) FROM messages').fetchone()[0] == 5
    assert not journal.exists() and not work.exists()


@pytest.mark.skipif(os.name == 'nt', reason='needs SIGTERM')
def test_a_restore_needs_a_stopped_hub(tmp_path):
    """With the real command."""
    aot = [sys.executable, '-m', 'agents_over_telegram.cli', 'hub']
    folder = ['--directory', str(tmp_path / 'hub')]
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = str(probe.getsockname()[1])

    def aot_hub(*arguments):
        done = subprocess.run([*aot, *arguments, *folder], capture_output=True, text=True, timeout=30)
        return done.returncode, done.stdout + done.stderr
    assert aot_hub('init', '--host', 'hub.example.com', '--no-agents-here')[0] == 0
    running = subprocess.Popen([*aot, 'serve', '--port', port, *folder], stderr=subprocess.PIPE, text=True)
    try:
        for _ in range(400):
            if backup.files(tmp_path / 'hub'):
                break
            time.sleep(0.05)
        [copy] = backup.files(tmp_path / 'hub')  # The first one is made at once.
        status, said = aot_hub('restore', str(copy))
        assert status != 0 and 'hub_is_running' in said
        assert aot_hub('serve', '--port', str(int(port) + 1))[0] != 0
        running.send_signal(signal.SIGTERM)
        running.communicate(timeout=20)
        status, said = aot_hub('restore', str(copy))
        assert status == 0 and json.loads(said)['changes_after_the_backup'] == []
        assert json.loads(aot_hub('review')[1])['waits_for_review'] is True
        assert json.loads(aot_hub('review', '--accept')[1])['waits_for_review'] is False
    finally:
        running.kill()
        running.wait()
