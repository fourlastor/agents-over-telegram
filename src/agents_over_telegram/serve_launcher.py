"""Start AOT's collector on the runtime named in serve-runtime.json.

``aot serve --install`` copies this file to serve_launch.py in the state
directory, and setup updates the copy. The service manager runs the copy with
the system Python, so it uses only the standard library, never imports AOT,
and avoids syntax that an older Python 3 lacks: AOT's runtime may be the very
thing that is broken.

On Linux and macOS it replaces itself with the collector, and the service
manager starts it again when the collector stops. Windows has no exec and Task
Scheduler does not restart a task that exits, so there it stays and restarts
the collector itself until the service is uninstalled.

A collector that keeps stopping soon after its start is started again after a
growing pause. When the runtime's Python is gone it cannot start at all: the
launcher then rebuilds the runtime with another Python, and tells the owner once
in their private chat how that went. If it cannot, it waits until the runtime
works again or setup has named another one.
"""
import json
import os
import re
import stat
import sys
import tempfile
import time

STATE = os.path.dirname(os.path.abspath(__file__))
POINTER = 'serve-runtime.json'
# What the launcher remembers between starts: the last start, how many quick
# stops in a row ("failures"), how many checks in a row found a runtime that
# cannot start ("blocked"), how many rebuilds were started ("rebuilds"), why the
# last one failed ("reason"), and which owners were told. Never the bot token.
MEMORY = 'serve-launch.json'
LOG = 'serve.log'
API = 'https://api.telegram.org'
# A collector that ran this long started fine; one that stopped sooner failed.
HEALTHY = 60
PAUSE = 5
PAUSE_MAX = 600
# A pause ends early when the runtime changed; this is how often it looks.
LOOK = 5
# An upgrade can remove a Python moments before it installs the next one, so
# the launcher acts only when it is still gone at this check, about 35s in.
NOTICE_AT = 4
# A rebuild that only has to wait (no network yet) delays the notice until this
# check, about 10 minutes in; the launcher keeps trying after it.
WAIT_AT = 8
# A rebuild that fails is not tried again. One that was stopped halfway (the
# computer was switched off) is, but not forever.
REBUILDS = 3
# In the runtime folder: the script that made it, its receipt, and the mark of
# an unfinished rebuild. bootstrap_runtime.py explains them.
SCRIPT = os.path.join('scripts', 'bootstrap_runtime.py')
RECEIPT = '.ready.json'
REPAIRING = '.repairing'
TRY_LATER = 75
# What could not be saved (a full or read-only disk), so pauses still grow
# while this process runs.
unsaved = None


def log(text):
    line = 'aot serve launcher: ' + text
    if os.name == 'nt':
        # pythonw has no output streams.
        try:
            with open(os.path.join(STATE, LOG), 'a', encoding='utf-8') as stream:
                stream.write(line + '\n')
        except OSError:
            pass
    else:
        print(line, flush=True)


def executable():
    """The AOT executable setup recorded, or None when it cannot be read."""
    try:
        with open(os.path.join(STATE, POINTER), encoding='utf-8') as stream:
            program = json.load(stream)['executable']
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return program if isinstance(program, str) and os.path.isabs(program) else None


def home_of(program):
    """The runtime folder of <folder>/.venv/bin/aot."""
    return os.path.dirname(os.path.dirname(os.path.dirname(program)))


def missing(program):
    """The file whose absence keeps this runtime from starting, or None."""
    if not os.path.exists(program):
        return program
    folder = os.path.dirname(program)
    if os.path.exists(os.path.join(home_of(program), REPAIRING)):
        return program  # half built, even if it looks complete
    config = os.path.join(os.path.dirname(folder), 'pyvenv.cfg')
    if os.name == 'nt':
        # python.exe in a Windows venv is a copy that starts the one in "home".
        python = os.path.join(folder, 'python.exe')
        if os.path.exists(config) and not os.path.exists(python):
            return python
        return _missing_home(config)
    python = os.path.join(folder, 'python')
    if (os.path.lexists(python) or os.path.exists(config)) and not os.path.exists(python):
        # Name what the link points at: that is what was removed.
        return os.path.realpath(python)
    return None


def _missing_home(config):
    try:
        with open(config, encoding='utf-8') as stream:
            values = dict(line.split('=', 1) for line in stream if '=' in line)
    except (OSError, ValueError):
        return None
    home = next((value.strip() for key, value in values.items() if key.strip().lower() == 'home'), '')
    if not home:
        return None
    try:
        names = [name.lower() for name in os.listdir(home)]
    except (FileNotFoundError, NotADirectoryError):
        return home
    except OSError:
        return None  # it is there but cannot be listed: let it try
    return None if any(name.startswith('python') and name.endswith('.exe') for name in names) else home


def recall(program):
    """What is remembered about this runtime; empty for another one, so it starts at once."""
    value = unsaved
    if value is None:
        try:
            with open(os.path.join(STATE, MEMORY), encoding='utf-8') as stream:
                value = json.load(stream)
        except (OSError, ValueError):
            pass
    if not isinstance(value, dict) or value.get('executable') != program:
        value = {}
    started, told = value.get('started'), value.get('told')

    def count(key):
        return value[key] if type(value.get(key)) is int and value[key] > 0 else 0
    return {'executable': program, 'failures': count('failures'), 'blocked': count('blocked'),
            'rebuilds': count('rebuilds'), 'reason': value['reason'] if isinstance(value.get('reason'), str) else '',
            'started': started if type(started) in (int, float) else None,
            'told': told if isinstance(told, dict) else {}}


def remember(memory):
    """Save it; False when it could not be saved."""
    global unsaved
    temp = None
    try:
        fd, temp = tempfile.mkstemp(prefix='.aot-', dir=STATE)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(memory, stream)
        os.replace(temp, os.path.join(STATE, MEMORY))
        unsaved = None
        return True
    except OSError:
        unsaved = memory
        if temp is not None:
            try:
                os.unlink(temp)
            except OSError:
                pass
        return False


def growing(failures):
    return min(PAUSE_MAX, PAUSE * 2 ** min(failures - 1, 16))


def pause(seconds):
    """Wait, but no longer than until setup names another runtime or this one is repaired."""
    def look():
        program = executable()
        return program, program and missing(program)
    before = look()
    end = time.monotonic() + seconds
    while True:
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(LOOK, left))
        if look() != before:
            return


def read_private(name):
    """A private JSON file, by the same rules as AOT's credentials.py; ValueError when unsafe."""
    path = os.path.join(STATE, name)
    if os.path.islink(path):
        raise ValueError()
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)), 'r', encoding='utf-8') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError()
        if os.name != 'nt' and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError()
        value = json.loads(stream.read(65536))
    if not isinstance(value, dict):
        raise ValueError()
    return value


def owners():
    """The people who connected this bot's agents. Their user id is their private chat with the bot."""
    import pathlib
    import sqlite3
    # Not mode=ro: the database uses WAL, and SQLite removes its -wal and -shm
    # files when the last connection closes, so they are absent while the
    # collector is down. Some Pythons (Apple's 3.9) cannot open it read-only
    # then. rw never creates a missing database, and it also reads the -wal
    # file a killed collector left behind. query_only keeps this from writing.
    database = pathlib.Path(STATE, 'state.sqlite3').as_uri() + '?mode=rw'
    db = sqlite3.connect(database, uri=True, timeout=5)
    try:
        db.execute('PRAGMA query_only=ON')
        rows = db.execute('SELECT DISTINCT b.owner_id FROM bindings b JOIN clients c ON c.id=b.client_id '
                          'WHERE b.connected=1 AND b.suspended IS NULL AND c.active=1 ORDER BY b.owner_id').fetchall()
    finally:
        db.close()
    return [row[0] for row in rows if type(row[0]) is int and row[0] > 0]


def send(token, chat_id, text):
    """(outcome, seconds to wait): sent, refused, unknown (it may have arrived) or retry (it did not)."""
    import urllib.error
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    body = {'chat_id': chat_id, 'text': text, 'link_preview_options': {'is_disabled': True}}
    request = urllib.request.Request(API + '/bot' + token + '/sendMessage', data=json.dumps(body).encode(),
                                     headers={'Content-Type': 'application/json'}, method='POST')
    try:
        # No proxy from the environment, like AOT's own transport.
        opener = urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=15) as response:
            answer = json.loads(response.read(1000000))
        return ('sent' if answer.get('ok') is True else 'unknown'), 0
    except urllib.error.HTTPError as error:
        if error.code == 429:
            try:
                wait = int(json.loads(error.read(16384))['parameters']['retry_after'])
            except Exception:
                wait = 30
            return 'retry', max(1, min(86400, wait))
        return ('unknown' if error.code >= 500 else 'refused'), 0
    except urllib.error.URLError:
        return 'retry', 0  # no connection, so nothing was sent
    except Exception:
        return 'unknown', 0


def search_path():
    """PATH, plus where uv and newer Pythons usually are: a service manager's PATH leaves those folders out."""
    folders = os.environ.get('PATH', os.defpath).split(os.pathsep)
    if os.name == 'nt':
        more = [os.path.join('~', '.local', 'bin')]
    else:
        more = ['~/.local/bin', '~/.cargo/bin', '/opt/homebrew/bin', '/usr/local/bin']
    folders += [os.path.expanduser(folder) for folder in more]
    return os.pathsep.join(dict.fromkeys(folder for folder in folders if os.path.isabs(folder)))


def python(path):
    """A Python 3.11 or newer to rebuild the runtime with, or None. The one running this is tried first.

    Without uv it also needs ensurepip, which Debian and Ubuntu leave out of
    the system Python. If none has it, any will do: the script then says which
    package is missing.
    """
    import shutil
    import subprocess
    own = sys.executable or ''
    if os.name == 'nt':
        # pythonw.exe runs this; its neighbour python.exe has output streams.
        beside = os.path.join(os.path.dirname(own), 'python.exe')
        own = beside if os.path.exists(beside) else own
    candidates = [own]
    if os.name != 'nt':
        names = ['python3'] + ['python3.' + str(minor) for minor in range(20, 10, -1)]
        candidates += [os.path.join(folder, name) for folder in path.split(os.pathsep) for name in names]
    uv = shutil.which('uv', path=path) is not None
    check = ('import sys, importlib.util as u; '
             'sys.exit(1 if sys.version_info < (3, 11) else 0 if u.find_spec("ensurepip") else 3)')
    flags = {'creationflags': 0x08000000} if os.name == 'nt' else {}
    fallback = None
    for candidate in candidates:
        if not os.path.exists(candidate):
            continue
        try:
            code = subprocess.call([candidate, '-I', '-c', check], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20, **flags)
        except (OSError, subprocess.SubprocessError):
            continue
        if code == 0 or (code == 3 and uv):
            return candidate
        if code == 3:
            fallback = fallback or candidate
    return fallback


def rebuild(memory, program):
    """Rebuild the runtime in its folder: done, failed, later (try again), or None when it is not possible here."""
    import subprocess
    script = os.path.join(home_of(program), SCRIPT)
    # The receipt says the script made this folder: never touch a developer's checkout.
    if not os.path.isfile(script) or not os.path.isfile(os.path.join(home_of(program), RECEIPT)):
        return None
    if memory['rebuilds'] >= REBUILDS:
        return 'failed'
    path = search_path()
    interpreter = python(path)
    if interpreter is None:
        log('cannot rebuild the runtime: no Python 3.11 or newer found')
        return None
    # Counted before it starts, so one that takes the computer down is not repeated forever.
    memory['rebuilds'] += 1
    if not remember(memory):
        memory['rebuilds'] -= 1
        log('cannot rebuild the runtime yet (the state directory is not writable)')
        return 'later'
    log('rebuilding the runtime with ' + interpreter)
    flags = {'creationflags': 0x08000000} if os.name == 'nt' else {}
    try:
        result = subprocess.run([interpreter, '-I', script, '--repair'], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                env=dict(os.environ, PATH=path), **flags)
        code, output = result.returncode, result.stderr.decode('utf-8', 'replace')
    except OSError:
        code, output = 2, ''
    if code == 0:
        log('the runtime is rebuilt')
        return 'done'
    if code < 0:
        log('the rebuild was stopped')
        return 'later'
    # The script's own message: fixed text, without the output of what it ran.
    try:
        reason = str(json.loads(output.strip().splitlines()[-1])['message'])[:500]
    except (ValueError, KeyError, TypeError, IndexError):
        reason = 'The rebuild stopped unexpectedly.'
    if code == TRY_LATER:
        memory['rebuilds'] -= 1
    else:
        memory['rebuilds'] = REBUILDS
    memory['reason'] = reason
    remember(memory)
    log('the runtime could not be rebuilt' + (' yet: ' if code == TRY_LATER else ': ') + reason)
    return 'later' if code == TRY_LATER else 'failed'


def repaired():
    return ('[Agents over Telegram]\n'
            'The always-on collector could not start, because the Python it was installed with was gone or its files '
            'were damaged. I rebuilt its runtime with another Python on this computer, and it is starting again.\n\n'
            'You don\'t need to do anything. If an agent\'s Telegram tools stop working, restart that agent.')


def notice(program, gone, result=None, reason=''):
    what = ('its files are gone or cannot be run' if gone == program else
            'the Python it was installed with is gone, often because a system upgrade replaced it')
    return ('[Agents over Telegram]\n'
            f'The always-on collector can\'t start: {what}.\n'
            f'File: {gone}\n\n'
            + {'failed': f'I tried to rebuild it and could not. {reason}'.strip() + '\n\n',
               'later': f'I could not rebuild it yet, and I keep trying. {reason}'.strip() + '\n\n'}.get(result, '') +
            'Until this is fixed, new messages may not reach your agents, and settings and approvals may not '
            'respond.\n\n'
            'To fix it, ask a coding agent in one of your connected projects: "Rebuild the Agents over Telegram '
            'runtime and run setup again". Or do it yourself:\n'
            '1. Get the source: git clone https://github.com/fourlastor/agents-over-telegram\n'
            '2. Run its scripts/bootstrap_runtime.py with Python 3.11 or newer.\n'
            '3. Run setup in the project with the executable it prints.\n\n'
            'The collector then starts by itself. You get this notice once.')


def tell(memory, text, kind=''):
    """Tell each owner once per kind of message; returns how long Telegram asked to wait before a retry.

    Logs only outcomes: an exception's text could contain the request's URL,
    and with it the bot token.
    """
    try:
        if read_private('mode.json').get('mode') != 'live':
            return 0
        token = read_private('credentials.json').get('token')
        if not isinstance(token, str) or not re.match(r'[0-9]{1,20}:[A-Za-z0-9_-]{20,200}\Z', token):
            raise ValueError()
        people = owners()
    except Exception as error:
        log('cannot tell the owner yet (' + type(error).__name__ + ' while reading the state directory)')
        return 0
    wait = 0
    for owner in people:
        key = kind + str(owner)
        if key in memory['told']:
            continue
        # Saved before sending: a launcher stopped halfway must not send it
        # again, and one that cannot remember must not send it at all.
        memory['told'][key] = 'unknown'
        if not remember(memory):
            del memory['told'][key]
            log('cannot tell the owner yet (the state directory is not writable)')
            return wait
        outcome, seconds = send(token, owner, text)
        if outcome == 'retry':
            del memory['told'][key]
            wait = max(wait, seconds)
        else:
            memory['told'][key] = outcome
        remember(memory)
        log('notice to the owner: ' + {'sent': 'sent', 'refused': 'refused by Telegram',
                                       'unknown': 'outcome unknown, not sent again',
                                       'retry': 'not sent, trying again later'}[outcome])
    return wait


def run(program):
    """Run the collector. On Linux and macOS this never returns; raises OSError when it cannot start."""
    if os.name != 'nt':
        os.execv(program, [program, '--state-dir', STATE, 'serve'])
    # Windows: this launcher supervises the collector. Mark it, so the collector
    # stops once the service is removed even if stopping the task left it running.
    os.environ['AOT_SERVE_SUPERVISED'] = '1'
    import subprocess
    path = os.path.join(STATE, LOG)
    try:
        if os.path.getsize(path) > 1000000:
            os.replace(path, path + '.1')
    except OSError:
        pass
    try:
        output = open(path, 'ab')
    except OSError:
        output = open(os.devnull, 'ab')
    with output:
        # CREATE_NO_WINDOW: no console window for the collector.
        return subprocess.call([program, '--state-dir', STATE, 'serve'], stdin=subprocess.DEVNULL,
                               stdout=output, stderr=output, creationflags=0x08000000)


def main():
    unreadable = 0
    while True:
        if os.name == 'nt' and not os.path.exists(os.path.join(STATE, POINTER)):
            return  # uninstalled
        program = executable()
        if program is None:
            unreadable += 1
            log(f'cannot read {POINTER}; run setup again. Next try in {growing(unreadable)}s')
            pause(growing(unreadable))
            continue
        unreadable = 0
        memory = recall(program)
        gone = missing(program)
        if memory['started'] is not None:
            # The collector ran since the last look, and stopped.
            if 0 <= time.time() - memory['started'] < HEALTHY:
                memory['failures'] += 1
            else:
                memory['failures'], memory['told'], memory['rebuilds'], memory['reason'] = 0, {}, 0, ''
            # It did start, so whatever blocked it before is over.
            memory['started'], memory['blocked'] = None, 0
            remember(memory)
            # The first quick stop is often a planned restart, so it costs nothing extra.
            if memory['failures'] > 1 and gone is None:
                seconds = growing(memory['failures'])
                log(f'the collector stopped soon after its start {memory["failures"]} times in a row; '
                    f'starting it again in {seconds}s')
                pause(seconds)
                continue
        if gone is None:
            memory['started'] = time.time()
            remember(memory)
            try:
                code = run(program)
            except OSError:
                memory['started'] = None
                gone = program
            else:
                if code == 3:
                    # A newer runtime is installed; start it at once.
                    memory['started'], memory['blocked'] = None, 0
                    remember(memory)
                time.sleep(1 if code == 3 else PAUSE)
                continue
        # Counted apart from quick stops, so a repaired runtime starts afresh.
        memory['blocked'] += 1
        memory['failures'] = 0
        remember(memory)
        seconds = growing(memory['blocked'])
        log(f'the collector cannot start: {gone} is missing or cannot be run. '
            f'Next try in {seconds}s, or as soon as that changed')
        if memory['blocked'] >= NOTICE_AT:
            result = rebuild(memory, program)
            if result == 'done':
                tell(memory, repaired(), 'repaired:')
                memory['blocked'] = 0
                remember(memory)
                continue
            if result != 'later' or memory['blocked'] >= WAIT_AT:
                seconds = max(seconds, tell(memory, notice(program, gone, result, memory['reason'])))
        pause(seconds)


if __name__ == '__main__':
    main()
