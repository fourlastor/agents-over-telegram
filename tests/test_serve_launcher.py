"""The launcher the service manager starts: a broken runtime is reported once, and failed starts slow down."""
import ast
import http.server
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from agents_over_telegram import serve, serve_launcher as launcher
from agents_over_telegram.core import Core
from agents_over_telegram.credentials import write_private_json
from agents_over_telegram.transport import FakeTransport
from conftest import posix_only
from test_owner_notify import OWNER, bind

TOKEN = '123456:' + 'S3cretTokenForTests_' * 2


class Stop(Exception):
    pass


def make_runtime(root, python=None):
    """A runtime like bootstrap's: .venv/bin/aot next to .venv/bin/python, a link that may dangle."""
    scripts = root / '.venv' / 'bin'
    scripts.mkdir(parents=True)
    (root / '.venv' / 'pyvenv.cfg').write_text('home = /usr/bin\n', encoding='utf-8')
    (scripts / 'python').symlink_to(python or root / 'removed' / 'python3.13')
    aot = scripts / 'aot'
    # Long paths get this form from pip and uv: sh starts, and only then finds no Python.
    aot.write_text(f'#!/bin/sh\nexec "{scripts / "python"}" "$0" "$@"\n', encoding='utf-8')
    aot.chmod(0o700)
    return aot


@pytest.fixture
def account(tmp_path):
    transport = FakeTransport()
    core = Core(tmp_path / 'state', transport)
    core.register_account(transport.bot_id, transport.username)
    bind(core, transport)
    return core, transport


@pytest.fixture
def state(account):
    """A live state directory with one connected owner and a stored token."""
    core, _ = account
    write_private_json(core.state_dir / 'mode.json', {'mode': 'live'})
    write_private_json(core.state_dir / 'credentials.json', {'token': TOKEN})
    # As the launcher finds it while the collector is down: WAL (2 in the
    # header), closed, and so without the -wal and -shm files.
    assert (core.state_dir / 'state.sqlite3').read_bytes()[18:20] == b'\x02\x02'
    assert [path.name for path in core.state_dir.glob('state.sqlite3*')] == ['state.sqlite3']
    return core.state_dir


@pytest.fixture
def telegram():
    """A fake Bot API on this machine. ``answers`` holds (status, body) for the next requests, then 200."""
    requests, answers = [], []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append((self.path, json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
            status, body = answers.pop(0) if answers else (200, {'ok': True, 'result': {'message_id': 1}})
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    server.requests, server.answers = requests, answers
    server.url = f'http://127.0.0.1:{server.server_port}'
    yield server
    server.shutdown()
    server.server_close()


class Driver:
    """Runs the launcher in this process with a fake clock; ``turns`` is how many pauses until it stops."""

    def __init__(self, monkeypatch, state, api):
        self.now, self.pauses, self.starts, self.run = 1_000_000.0, [], [], None
        monkeypatch.setattr(launcher, 'STATE', str(state))
        monkeypatch.setattr(launcher, 'API', api)
        monkeypatch.setattr(launcher, 'unsaved', None)
        monkeypatch.setattr(launcher, 'pause', self.pause)
        monkeypatch.setattr(launcher, 'run', self.started)
        monkeypatch.setattr(launcher.time, 'time', lambda: self.now)

    def pause(self, seconds):
        self.pauses.append(seconds)
        self.now += seconds
        self.left -= 1
        if self.left <= 0:
            raise Stop

    def started(self, program):
        self.starts.append(program)
        if self.run is not None:
            return self.run(program)
        raise Stop  # like execv: this process is the collector now

    def go(self, turns=1):
        self.left = turns
        with pytest.raises(Stop):
            launcher.main()
        return self


@pytest.fixture
def drive(monkeypatch, state, telegram):
    return Driver(monkeypatch, state, telegram.url)


def point(state, aot):
    write_private_json(state / serve.POINTER, {'version': 1, 'executable': str(aot)},
                       overwrite=(state / serve.POINTER).exists())


@posix_only
def test_a_dangling_python_is_reported_once_and_the_pauses_grow(drive, state, telegram, tmp_path, capfd):
    point(state, make_runtime(tmp_path / 'runtime'))
    drive.go(turns=9)
    assert drive.starts == []
    assert drive.pauses == [5, 10, 20, 40, 80, 160, 320, 600, 600]
    # A restarted launcher remembers both.
    drive.go(turns=2)
    assert drive.pauses[-2:] == [600, 600]
    [(path, body)] = telegram.requests
    assert path == f'/bot{TOKEN}/sendMessage' and body['chat_id'] == OWNER
    assert body['text'].startswith('[Agents over Telegram]\n')
    assert str(tmp_path / 'runtime' / 'removed' / 'python3.13') in body['text']
    assert 'scripts/bootstrap_runtime.py' in body['text'] and 'setup' in body['text']
    out, err = capfd.readouterr()
    assert TOKEN not in out + err and 'python3.13 is missing' in out and 'notice to the owner: sent' in out
    assert TOKEN not in (state / serve.LAUNCHER_MEMORY).read_text(encoding='utf-8')
    assert (state / serve.LAUNCHER_MEMORY).stat().st_mode & 0o777 == 0o600


@posix_only
def test_a_python_that_returns_within_seconds_is_not_reported(drive, state, telegram, tmp_path):
    aot = make_runtime(tmp_path / 'runtime')
    point(state, aot)
    drive.go(turns=launcher.NOTICE_AT - 1)
    (aot.parent / 'python').unlink()
    (aot.parent / 'python').symlink_to(sys.executable)
    drive.go()
    assert drive.starts == [str(aot)] and telegram.requests == []


@posix_only
@pytest.mark.parametrize('answer, sent, pause', [
    ((429, {'ok': False, 'parameters': {'retry_after': 900}}), 2, 900),  # not sent: again, when Telegram allows
    ((403, {'ok': False}), 1, 40),  # the owner never started the bot
    ((502, {}), 1, 40),  # may have arrived
    ((302, {}), 1, 40),
])
def test_only_a_notice_that_was_not_sent_is_tried_again(drive, state, telegram, tmp_path, answer, sent, pause, capfd):
    point(state, make_runtime(tmp_path / 'runtime'))
    telegram.answers.append(answer)
    drive.go(turns=8)
    assert len(telegram.requests) == sent and drive.pauses[3] == pause
    assert TOKEN not in ''.join(capfd.readouterr())


@posix_only
def test_no_network_is_tried_again(drive, state, telegram, tmp_path, monkeypatch, capfd):
    point(state, make_runtime(tmp_path / 'runtime'))
    monkeypatch.setattr(launcher, 'API', 'http://127.0.0.1:1')
    drive.go(turns=5)
    monkeypatch.setattr(launcher, 'API', telegram.url)
    drive.go(turns=3)
    assert len(telegram.requests) == 1
    assert TOKEN not in ''.join(capfd.readouterr())


@posix_only
def test_a_launcher_stopped_while_sending_does_not_send_again(drive, state, telegram, tmp_path, monkeypatch):
    point(state, make_runtime(tmp_path / 'runtime'))
    real = launcher.send

    def killed(*args):
        real(*args)
        raise Stop
    monkeypatch.setattr(launcher, 'send', killed)
    drive.go(turns=9)
    monkeypatch.setattr(launcher, 'send', real)
    drive.go(turns=3)
    assert len(telegram.requests) == 1


@posix_only
def test_nothing_is_sent_when_it_could_not_be_remembered(drive, state, telegram, tmp_path, monkeypatch):
    point(state, make_runtime(tmp_path / 'runtime'))
    monkeypatch.setattr(launcher, 'remember', lambda memory: False)
    monkeypatch.setattr(launcher, 'NOTICE_AT', 1)
    drive.go()
    assert telegram.requests == []


@posix_only
@pytest.mark.parametrize('spoil', [
    lambda state: write_private_json(state / 'mode.json', {'mode': 'fake'}, overwrite=True),
    lambda state: (state / 'credentials.json').chmod(0o644),
    lambda state: (state / 'credentials.json').unlink(),
    lambda state: write_private_json(state / 'credentials.json', {'token': 'x/../y'}, overwrite=True),
    lambda state: (state / 'state.sqlite3').unlink(),
])
def test_no_notice_without_live_mode_a_safe_token_and_an_owner(drive, state, telegram, tmp_path, spoil):
    point(state, make_runtime(tmp_path / 'runtime'))
    spoil(state)
    drive.go(turns=6)
    assert telegram.requests == []


@posix_only
def test_every_owner_is_told_once_and_a_disconnected_one_is_not(drive, account, state, telegram, tmp_path):
    core, transport = account
    # The same owner again, another owner, and one whose agent is disconnected.
    bind(core, transport, label='Beta', chat=-200)
    bind(core, transport, label='Gamma', chat=-300, sender=202)
    core.disconnect(bind(core, transport, label='Delta', chat=-400, sender=303))
    point(state, make_runtime(tmp_path / 'runtime'))
    drive.go(turns=6)
    assert [body['chat_id'] for _, body in telegram.requests] == [OWNER, 202]


def test_owners_are_read_from_the_wal_a_killed_collector_left(state, tmp_path, monkeypatch):
    database = state / 'state.sqlite3'
    killed = tmp_path / 'killed'
    killed.mkdir(mode=0o700)
    db = sqlite3.connect(database)
    try:
        db.execute('UPDATE bindings SET owner_id=909')
        db.commit()
        # Copied while the connection is open: the change is only in the -wal file.
        for name in ('state.sqlite3', 'state.sqlite3-wal'):
            shutil.copy(state / name, killed / name)
    finally:
        db.close()
    monkeypatch.setattr(launcher, 'STATE', str(killed))
    assert launcher.owners() == [909]


@posix_only
def test_a_missing_database_is_not_created(drive, state, telegram, tmp_path, capfd):
    point(state, make_runtime(tmp_path / 'runtime'))
    (state / 'state.sqlite3').unlink()
    drive.go(turns=6)
    assert list(state.glob('state.sqlite3*')) == []
    assert telegram.requests == [] and capfd.readouterr().out.count('cannot tell the owner yet') == 3


@posix_only
def test_a_locked_database_only_delays_the_notice(drive, state, telegram, tmp_path, monkeypatch, capfd):
    point(state, make_runtime(tmp_path / 'runtime'))
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, 'connect', lambda *args, **kw: connect(*args, **{**kw, 'timeout': 0}))
    holder = connect(state / 'state.sqlite3', isolation_level=None)
    try:
        holder.execute('PRAGMA locking_mode=EXCLUSIVE')
        holder.execute('BEGIN IMMEDIATE')
        drive.go(turns=6)
    finally:
        holder.close()
    assert telegram.requests == [] and capfd.readouterr().out.count('cannot tell the owner yet') == 3
    drive.go()
    assert len(telegram.requests) == 1


@posix_only
@pytest.mark.skipif(os.name != 'nt' and os.geteuid() == 0, reason='root ignores file modes')
def test_a_read_only_state_directory_does_not_stop_the_launcher(drive, state, telegram, tmp_path, capfd):
    point(state, make_runtime(tmp_path / 'runtime'))
    (state / 'state.sqlite3').chmod(0o400)
    state.chmod(0o500)
    try:
        drive.go(turns=6)
    finally:
        state.chmod(0o700)
    # Nothing can be remembered there, so nothing is sent; the pauses grow all the same.
    assert drive.pauses == [5, 10, 20, 40, 80, 160]
    assert telegram.requests == [] and capfd.readouterr().out.count('cannot tell the owner yet') == 3
    # Writable again: the notice goes out.
    (state / 'state.sqlite3').chmod(0o600)
    drive.go()
    assert len(telegram.requests) == 1


@posix_only
def test_a_read_only_database_file_does_not_stop_the_launcher(drive, state, telegram, tmp_path):
    point(state, make_runtime(tmp_path / 'runtime'))
    (state / 'state.sqlite3').chmod(0o400)
    drive.go(turns=6)
    # Whether SQLite can still read it depends on its build; at most one notice either way.
    assert drive.pauses == [5, 10, 20, 40, 80, 160] and len(telegram.requests) <= 1


@posix_only
def test_a_later_break_is_reported_again(drive, state, telegram, tmp_path):
    aot = make_runtime(tmp_path / 'runtime')
    point(state, aot)
    drive.go(turns=5)
    python = aot.parent / 'python'
    python.unlink()
    python.symlink_to(sys.executable)
    drive.go()
    assert drive.starts == [str(aot)]
    drive.now += 3600
    python.unlink()
    python.symlink_to(tmp_path / 'gone')
    drive.go(turns=5)
    assert len(telegram.requests) == 2


@posix_only
def test_a_collector_that_keeps_stopping_is_started_ever_later(drive, state, telegram, tmp_path):
    aot = make_runtime(tmp_path / 'runtime', python=sys.executable)
    point(state, aot)
    for _ in range(12):
        drive.now += 5  # it stopped at once; the service manager starts the launcher again
        drive.go(turns=2)
    assert len(drive.starts) == 12
    assert drive.pauses == [10, 20, 40, 80, 160, 320, 600, 600, 600, 600]
    # One that ran for a while starts at once again, and so does another runtime.
    drive.now += launcher.HEALTHY
    drive.pauses.clear()
    drive.go(turns=2)
    drive.now += 5
    drive.go(turns=2)
    point(state, make_runtime(tmp_path / 'next', python=sys.executable))
    drive.now += 5
    drive.go(turns=2)
    assert drive.pauses == [] and telegram.requests == []


@posix_only
def test_a_runtime_repaired_in_place_starts_with_a_clean_count(drive, state, telegram, tmp_path, capfd):
    aot = make_runtime(tmp_path / 'runtime')
    python = aot.parent / 'python'
    point(state, aot)
    drive.go(turns=8)
    python.unlink()
    python.symlink_to(sys.executable)
    drive.go()
    drive.pauses.clear()
    # The first quick stop costs nothing; a collector that keeps stopping still slows down.
    for _ in range(4):
        drive.now += 5
        drive.go(turns=2)
    assert drive.pauses == [10, 20, 40] and len(drive.starts) == 5
    assert 'its start 9 times' not in capfd.readouterr().out
    # Gone again before it ever ran for a while: the pauses start over, but nobody is told twice.
    python.unlink()
    drive.pauses.clear()
    drive.now += 5
    drive.go(turns=6)
    assert drive.pauses == [5, 10, 20, 40, 80, 160] and len(telegram.requests) == 1


@posix_only
def test_a_script_whose_interpreter_is_gone_is_reported(drive, state, telegram, tmp_path):
    # Not in a virtual environment: only trying to start it shows that it cannot.
    aot = tmp_path / 'aot'
    aot.write_text('#!/nowhere/python3.13\n', encoding='utf-8')
    aot.chmod(0o700)
    point(state, aot)
    drive.run = lambda program: os.execv(program, [program])
    drive.go(turns=6)
    assert len(telegram.requests) == 1 and drive.pauses == [5, 10, 20, 40, 80, 160]


def test_an_unreadable_pointer_slows_down_too(drive, state, telegram):
    (state / serve.POINTER).write_text('{', encoding='utf-8')
    drive.go(turns=4)
    assert drive.pauses == [5, 10, 20, 40] and telegram.requests == []


def test_a_supervising_launcher_restarts_the_collector(drive, state, tmp_path, monkeypatch):
    # Windows: run() returns when the collector stops, and the launcher goes on.
    aot = tmp_path / 'aot'
    aot.write_text('', encoding='utf-8')
    point(state, aot)
    waits, codes = [], [3, 3, 3, 1, 1, 1]
    monkeypatch.setattr(launcher.time, 'sleep', waits.append)

    def run(program):
        if not codes:
            raise Stop
        return codes.pop(0)
    drive.run = run
    drive.go(turns=9)
    # A planned restart (3) is never a failure.
    assert waits == [1, 1, 1, 5, 5, 5] and drive.pauses == [10, 20]


def test_a_windows_venv_needs_the_python_in_its_home(tmp_path):
    config, home = tmp_path / 'pyvenv.cfg', tmp_path / 'Python313'
    assert launcher._missing_home(str(config)) is None
    config.write_text(f'home = {home}\nversion = 3.13.1\n', encoding='utf-8')
    assert launcher._missing_home(str(config)) == str(home)
    home.mkdir()
    assert launcher._missing_home(str(config)) == str(home)
    (home / 'python.exe').write_text('', encoding='utf-8')
    assert launcher._missing_home(str(config)) is None


def test_a_pause_ends_when_the_runtime_changes(state, tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(launcher, 'STATE', str(state))
    monkeypatch.setattr(launcher.time, 'monotonic', lambda: clock[0])
    point(state, tmp_path / 'aot')

    def sleep(seconds):
        clock[0] += seconds
        if clock[0] == 20 and change:
            change.pop()()
    monkeypatch.setattr(launcher.time, 'sleep', sleep)
    change = []
    launcher.pause(12)
    assert clock[0] == 12
    for step in (lambda: (tmp_path / 'aot').write_text('', encoding='utf-8'),  # repaired in place
                 lambda: point(state, tmp_path / 'other')):  # setup moved the service
        clock[0], change = 0.0, [step]
        launcher.pause(600)
        assert clock[0] == 20


@posix_only
def test_the_installed_launcher_reports_and_then_starts_the_repaired_runtime(state, telegram, tmp_path):
    """The real copy as its own isolated process, as the service manager runs it."""
    out = tmp_path / 'argv.json'
    source = serve.LAUNCHER_SOURCE
    for old, new in (('https://api.telegram.org', telegram.url), ('PAUSE = 5\n', 'PAUSE = 0.05\n'),
                     ('LOOK = 5\n', 'LOOK = 0.05\n')):
        assert source.count(old) == 1
        source = source.replace(old, new)
    (state / serve.LAUNCHER).write_text(source, encoding='utf-8')
    point(state, make_runtime(tmp_path / 'old'))
    log = tmp_path / 'log'
    with open(log, 'wb') as stream:
        # -I: nothing from this checkout's environment, so AOT cannot be imported.
        process = subprocess.Popen([sys.executable, '-I', '-S', str(state / serve.LAUNCHER)],
                                   stdout=stream, stderr=stream)
    try:
        deadline = time.monotonic() + 30
        while not telegram.requests and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(telegram.requests) == 1 and process.poll() is None
        fixed = make_runtime(tmp_path / 'new', python=sys.executable)
        fixed.write_text(f'#!{sys.executable}\nimport json, sys\n'
                         f'open({str(out)!r}, "w").write(json.dumps(sys.argv[1:]))\n', encoding='utf-8')
        point(state, fixed)
        assert process.wait(timeout=30) == 0
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGKILL)
            process.wait()
    assert json.loads(out.read_text(encoding='utf-8')) == ['--state-dir', str(state), 'serve']
    assert len(telegram.requests) == 1
    text = log.read_text(encoding='utf-8')
    assert TOKEN not in text and 'Traceback' not in text


def make_rebuildable(root, script, python=None):
    """A runtime folder with its own install script, replaced by a small one, and the script's receipt."""
    aot = make_runtime(root, python)
    (root / 'scripts').mkdir()
    (root / launcher.SCRIPT).write_text('import json, os, pathlib, sys\n'
                                        'root = pathlib.Path(__file__).resolve().parents[1]\n'
                                        'assert sys.argv[1:] == ["--repair"]\n'
                                        'with open(root / "runs", "a") as stream: stream.write("x")\n'
                                        'def fail(code, message):\n'
                                        '    print(json.dumps({"status": "error", "message": message}), file=sys.stderr)\n'
                                        '    sys.exit(code)\n' + script, encoding='utf-8')
    (root / launcher.RECEIPT).write_text('{}', encoding='utf-8')
    return aot


FIX = f'python = root / ".venv/bin/python"\npython.unlink()\npython.symlink_to({sys.executable!r})\n'


def runs(aot):
    path = Path(launcher.home_of(str(aot))) / 'runs'
    return len(path.read_text(encoding='utf-8')) if path.exists() else 0


@posix_only
def test_a_broken_runtime_is_rebuilt_and_started(drive, state, telegram, tmp_path, capfd):
    aot = make_rebuildable(tmp_path / 'runtime', FIX)
    point(state, aot)
    drive.go(turns=9)
    # Not before the check at 35 seconds, and it starts without another pause.
    assert drive.pauses == [5, 10, 20] and drive.starts == [str(aot)] and runs(aot) == 1
    [(_, body)] = telegram.requests
    assert body['chat_id'] == OWNER and 'I rebuilt its runtime' in body['text']
    # Gone again after it ran for a while: that is a new break, with its own rebuild and message.
    drive.now += 3600
    (aot.parent / 'python').unlink()
    (aot.parent / 'python').symlink_to(tmp_path / 'gone')
    drive.go(turns=9)
    assert runs(aot) == 2 and len(telegram.requests) == 2 and len(drive.starts) == 2


@posix_only
def test_a_failed_rebuild_is_reported_and_not_repeated(drive, state, telegram, tmp_path, capfd):
    aot = make_rebuildable(tmp_path / 'runtime', 'fail(2, "No free space.")')
    point(state, aot)
    drive.go(turns=6)
    drive.go(turns=3)  # nor by a restarted launcher
    assert runs(aot) == 1 and drive.starts == []
    [(_, body)] = telegram.requests
    assert 'could not. No free space.' in body['text'] and 'scripts/bootstrap_runtime.py' in body['text']


@posix_only
def test_a_failed_rebuild_still_explains_itself_when_the_notice_goes_out_later(drive, state, telegram, tmp_path):
    aot = make_rebuildable(tmp_path / 'runtime', 'fail(2, "No free space.")')
    point(state, aot)
    telegram.answers.append((429, {'ok': False, 'parameters': {'retry_after': 5}}))
    drive.go(turns=4)
    drive.go(turns=2)
    assert len(telegram.requests) == 2 and 'No free space.' in telegram.requests[1][1]['text']


@posix_only
def test_a_rebuild_without_network_is_tried_again(drive, state, telegram, tmp_path):
    aot = make_rebuildable(tmp_path / 'runtime', 'if not (root / "online").exists(): fail(75, "No network.")\n' + FIX)
    point(state, aot)
    drive.go(turns=launcher.WAIT_AT - 1)
    assert runs(aot) == 4 and telegram.requests == []
    # After about ten minutes the owner hears about it, once, and it goes on trying.
    drive.go(turns=3)
    assert runs(aot) == 7 and len(telegram.requests) == 1
    assert 'I keep trying. No network.' in telegram.requests[0][1]['text']
    (tmp_path / 'runtime' / 'online').touch()
    drive.go()
    assert drive.starts == [str(aot)] and len(telegram.requests) == 2
    assert 'I rebuilt its runtime' in telegram.requests[1][1]['text']


@posix_only
def test_a_rebuild_that_is_always_stopped_is_given_up(drive, state, telegram, tmp_path):
    aot = make_rebuildable(tmp_path / 'runtime', '(root / ".repairing").touch()\nos.kill(os.getpid(), 9)')
    point(state, aot)
    drive.go(turns=9)
    assert runs(aot) == launcher.REBUILDS and len(telegram.requests) == 1


@posix_only
def test_a_half_built_runtime_is_not_started(drive, state, telegram, tmp_path):
    # The launcher was stopped during a rebuild; the environment looks complete.
    aot = make_rebuildable(tmp_path / 'runtime', '(root / ".repairing").unlink()', python=sys.executable)
    (tmp_path / 'runtime' / launcher.REPAIRING).touch()
    point(state, aot)
    drive.go(turns=9)
    assert runs(aot) == 1 and drive.starts == [str(aot)]


@posix_only
def test_nothing_is_rebuilt_without_a_receipt_or_a_new_enough_python(drive, state, telegram, tmp_path, monkeypatch):
    aot = make_rebuildable(tmp_path / 'runtime', FIX)
    point(state, aot)
    monkeypatch.setattr(launcher, 'python', lambda path: None)
    drive.go(turns=6)
    assert len(telegram.requests) == 1 and 'rebuild it' not in telegram.requests[0][1]['text']
    monkeypatch.undo()
    # A developer's checkout has the script too, but no receipt.
    (tmp_path / 'runtime' / launcher.RECEIPT).unlink()
    assert launcher.rebuild({'rebuilds': 0}, str(aot)) is None and runs(aot) == 0


@posix_only
def test_the_python_for_a_rebuild(tmp_path, monkeypatch):
    def program(name, code):
        path = tmp_path / name
        path.write_text(f'#!/bin/sh\nexit {code}\n', encoding='utf-8')
        path.chmod(0o700)
        return str(path)
    # 1: too old. 3: new enough, but it cannot install pip. 0: good.
    monkeypatch.setattr(launcher.sys, 'executable', program('own', 1))
    program('python3', 1)
    assert launcher.python(str(tmp_path)) is None
    without_pip = program('python3.14', 3)
    assert launcher.python(str(tmp_path)) == without_pip
    good = program('python3.13', 0)
    assert launcher.python(str(tmp_path)) == good
    program('uv', 0)
    assert launcher.python(str(tmp_path)) == without_pip
    # The one that runs the launcher comes first.
    assert launcher.python(str(tmp_path)) != program('own', 0) == launcher.python(str(tmp_path))


@posix_only
def test_a_rebuild_also_looks_outside_the_service_managers_path(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('PATH', '/usr/bin:relative:/bin:/usr/bin')
    folders = launcher.search_path().split(os.pathsep)
    assert folders[:3] == ['/usr/bin', '/bin', str(tmp_path / '.local' / 'bin')]
    assert '/opt/homebrew/bin' in folders and 'relative' not in folders


def test_the_launcher_needs_only_the_standard_library():
    tree = ast.parse(serve.LAUNCHER_SOURCE, feature_version=(3, 8))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.name.split('.')[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            names.add(node.module.split('.')[0])
    assert names <= sys.stdlib_module_names
    assert (launcher.POINTER, launcher.MEMORY, launcher.LOG) == (serve.POINTER, serve.LAUNCHER_MEMORY, serve.LOG)
    script = (Path(__file__).parents[1] / 'scripts' / 'bootstrap_runtime.py').read_text(encoding='utf-8')
    assert f'REPAIRING = "{launcher.REPAIRING}"' in script and f'TRY_LATER = {launcher.TRY_LATER}\n' in script
    assert f'OWN_COPY = "{Path(launcher.SCRIPT).as_posix()}"' in script and f'"{launcher.RECEIPT}"' in script


def test_setup_updates_an_installed_launcher(tmp_path):
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    copy = state / serve.LAUNCHER
    write_private_json(state / serve.POINTER, {'version': 1, 'executable': str(tmp_path / 'aot'),
                                               'aot_version': '999.0.0'})
    copy.write_text('old', encoding='utf-8')
    # A newer release's launcher is left alone.
    assert serve.follow(state, tmp_path / 'new') is False and copy.read_text(encoding='utf-8') == 'old'
    write_private_json(state / serve.POINTER, {'version': 1, 'executable': str(tmp_path / 'aot'),
                                               'aot_version': '0.1.0'}, overwrite=True)
    # Also when the service already runs this runtime.
    assert serve.follow(state, tmp_path / 'aot') is False
    assert copy.read_text(encoding='utf-8') == serve.LAUNCHER_SOURCE
    copy.write_text('old', encoding='utf-8')
    assert serve.follow(state, tmp_path / 'new') is True
    assert copy.read_text(encoding='utf-8') == serve.LAUNCHER_SOURCE
    if os.name != 'nt':
        assert copy.stat().st_mode & 0o777 == 0o600


def test_setup_without_a_service_writes_no_launcher(tmp_path):
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    assert serve.follow(state, tmp_path / 'aot') is False
    assert list(state.iterdir()) == []
