"""Host integration helpers: hook answers and the per-project runtime pointer.

Host plugins (Claude Code, Pi, Amp) are installed once but must start the
runtime chosen for each project. Setup records that runtime in a small,
non-secret ``.aot-runtime.json`` next to the project profile. Plugin launchers
read only that exact project directory; they never search parent directories.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

from . import compat
from .credentials import CredentialError

RUNTIME_POINTER = '.aot-runtime.json'
MAX_HOOK_INPUT = 1024 * 1024


def runtime_pointer(executable: Path) -> str:
    return json.dumps({'version': 1, 'executable': str(executable)}, indent=2) + '\n'


# A long-running waiter that the plugin launcher started with
# AOT_FOLLOW_RUNTIME=1 exits with this status once the project's runtime
# pointer names another runtime, and the launcher starts it again on that
# one. Without the variable (an older launcher) it keeps running as before.
RUNTIME_MOVED_EXIT = 3


def runtime_moved(project: Path) -> bool:
    """True when following is on and .aot-runtime.json names a runtime other than this one."""
    if os.environ.get('AOT_FOLLOW_RUNTIME') != '1':
        return False
    pointer = read_runtime_pointer(project)
    if pointer is None:
        return False
    own = compat.own_aot()
    return os.path.realpath(pointer) != os.path.realpath(own)


def read_runtime_pointer(project: Path) -> Path | None:
    """Return the recorded executable, or None if the pointer is absent or unsafe."""
    from .onboarding import _read_local
    path = Path(project) / RUNTIME_POINTER
    if not path.exists() and not path.is_symlink():
        return None
    try:
        # Same rule as the plugin launcher: owned, single link, not group or world writable.
        if not compat.private(path.lstat(), 0o022):
            return None
        value = json.loads(_read_local(path))
        if not isinstance(value, dict) or set(value) != {'version', 'executable'}:
            return None
        executable = value['executable']
        if (type(value['version']) is not int or value['version'] != 1 or not isinstance(executable, str)
                or '\x00' in executable or not Path(executable).is_absolute()):
            return None
        return Path(executable)
    except (CredentialError, OSError, ValueError, TypeError, KeyError):
        return None


class _NoTransport:
    """Hooks never contact Telegram; any attempt fails closed."""

    def __getattr__(self, name):
        raise CredentialError('hook_transport_refused')


def _hook_project(args, payload: dict) -> Path:
    if args.project_dir is not None:
        return Path(args.project_dir)
    if args.host == 'claude' and os.environ.get('CLAUDE_PROJECT_DIR'):
        return Path(os.environ['CLAUDE_PROJECT_DIR'])
    # Antigravity sends its workspace too; its cwd can be a subfolder.
    workspaces = payload.get('workspacePaths')
    cwd = workspaces[0] if isinstance(workspaces, list) and len(workspaces) == 1 else payload.get('cwd')
    if isinstance(cwd, str) and cwd and '\x00' not in cwd:
        return Path(cwd)
    return Path.cwd()


def hook_answer(args, raw: str) -> dict | None:
    from .cli import _client
    from .core import Core
    from .onboarding import read_profile
    from .push import hook_response

    payload = json.loads(raw) if raw.strip() else {}
    if not isinstance(payload, dict):
        return None
    if args.host == 'antigravity':
        return antigravity_answer(args, payload)
    event = payload.get('hook_event_name')
    if not isinstance(event, str):
        return None
    profile = read_profile(_hook_project(args, payload).resolve())
    if profile is None:
        return None
    state = Path(profile['state_dir'])
    if not state.is_dir():
        return None
    payload = _with_listener(payload, profile['client_id'], payload.get('session_id'))
    payload = _with_host(payload, args.host)
    answer = _relayed_hook(state, Path(profile['client_file']), event, payload)
    if answer is _NO_RELAY:
        # No relay: this hook does the inbox work on its own database handle.
        core = Core(state, _NoTransport(), recover_sends=False)
        client_id = _client(core, Path(profile['client_file']), profile['client_id'])
        _maybe_collect(core, state, profile['mode'] == 'fake', getattr(args, 'collect_interval', 0))
        answer = hook_response(core, client_id, event, payload)
    if answer is not None and args.host == 'claude':
        from .push import with_shell_fallback
        for container, key in ((answer, 'reason'), (answer.get('hookSpecificOutput'), 'additionalContext')):
            if isinstance(container, dict) and isinstance(container.get(key), str):
                container[key] = with_shell_fallback(container[key])
    return answer


_NO_RELAY = object()


# Antigravity (the agy CLI and the desktop app) runs plugin hooks with its own
# event names and output. Each event is answered like the Claude Code event
# with the same job: PreInvocation runs before every model call, so it
# announces only new deliveries, like PostToolUse.
ANTIGRAVITY_EVENTS = {'SessionStart': 'SessionStart', 'PreInvocation': 'PostToolUse', 'Stop': 'Stop'}
ANTIGRAVITY_ASKS = 'antigravity-asks'
_SESSION_CHARS = set('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_')


def _session_id(value) -> str | None:
    if isinstance(value, str) and 0 < len(value) <= 128 and set(value) <= _SESSION_CHARS:
        return value
    return None


def waiter_command(project: Path, session: str) -> str:
    """The exact background command that keeps an idle Antigravity agent listening."""
    import shlex
    parts = [str(compat.own_aot()), 'wake', '--host', 'antigravity', '--project-dir', str(project),
             '--session', session]
    return ' '.join(shlex.quote(part) for part in parts)


def waiter_instruction(project: Path, session: str) -> str:
    return ('[Agents over Telegram] To hear new Telegram messages while this agent is idle, start this '
            'command now as a background task: use run_command with WaitMsBeforeAsync 500, do not wait for it, '
            'and do not change it: ' + waiter_command(project, session) + ' . It prints a notice and exits '
            'when a message arrives. Then continue with your work, or end your turn if there is nothing else to do.')


def _waiter_running(state: Path, key: str) -> bool:
    """True when a waiter for this client and session holds its lock."""
    path = state / 'wake-locks' / f'{key}.lock'
    try:
        fd = os.open(path, os.O_RDWR | compat.O_CLOEXEC)
    except OSError:
        return False
    try:
        compat.lock(fd)
    except OSError:
        return True
    finally:
        os.close(fd)
    return False


def _prompt_hash(payload: dict) -> str:
    import hashlib
    prompt = payload.get('lastUserInput')
    return hashlib.sha256(prompt.encode('utf-8', 'replace')).hexdigest() if isinstance(prompt, str) else ''


def _record_ask(state: Path, key: str, payload: dict) -> None:
    asks = state / ANTIGRAVITY_ASKS
    asks.mkdir(mode=0o700, exist_ok=True)
    _write_owner(asks / key, json.dumps({'at': time.time(), 'prompt': _prompt_hash(payload)}))


def _may_ask(state: Path, key: str, payload: dict) -> bool:
    """Whether a Stop hook may ask again for the waiter, without looping.

    Antigravity 1.5.9 never sets continuationActive, so a Stop hook that keeps
    answering "continue" runs the agent forever. Ask once, then again only
    after a new user prompt or after a waiter started (and has since ended).
    """
    path = state / ANTIGRAVITY_ASKS / key
    prompt = _prompt_hash(payload)
    try:
        previous = json.loads(path.read_text(encoding='utf-8'))
        asked, asked_prompt = float(previous['at']), previous['prompt']
    except (OSError, ValueError, TypeError, KeyError):
        asked, asked_prompt = None, None
    if asked is not None and asked_prompt == prompt:
        try:
            started = (state / 'wake-locks' / f'{key}.owner').stat().st_mtime
        except OSError:
            started = 0
        if started <= asked:
            return False
    return True


def antigravity_answer(args, payload: dict) -> dict | None:
    """Answer one Antigravity hook event in its own output format."""
    from .onboarding import read_profile
    event = payload.get('hookEventName')
    mapped = ANTIGRAVITY_EVENTS.get(event) if isinstance(event, str) else None
    if mapped is None:
        return None
    project = _hook_project(args, payload).resolve()
    profile = read_profile(project)
    if profile is None:
        return None
    state = Path(profile['state_dir'])
    if not state.is_dir():
        return None
    answer = _inbox_answer(args, state, profile, mapped,
                           _with_listener({'hook_event_name': mapped}, profile['client_id'],
                                          payload.get('conversationId')))
    notice = None
    if isinstance(answer, dict):
        notice = answer.get('reason') or (answer.get('hookSpecificOutput') or {}).get('additionalContext')
    notices = [notice] if isinstance(notice, str) and notice else []
    session = _session_id(payload.get('conversationId'))
    key = wake_key(profile['client_id'], session) if session else None
    if key and event in ('SessionStart', 'Stop') and not _waiter_running(state, key):
        # SessionStart always names the waiter; Stop only within the loop guard.
        if event == 'SessionStart' or _may_ask(state, key, payload):
            _record_ask(state, key, payload)
            notices.append(waiter_instruction(project, session))
    if not notices:
        return None
    text = '\n'.join(notices)
    if event == 'Stop':
        return {'decision': 'continue', 'reason': text}
    return {'injectSteps': [{'systemMessage': {'systemMessage': text}}]}


def _inbox_answer(args, state: Path, profile: dict, event: str, payload: dict):
    """The Claude Code shaped hook answer from the relay, or from this process."""
    from .cli import _client
    from .core import Core
    from .push import hook_response
    answer = _relayed_hook(state, Path(profile['client_file']), event, payload)
    if answer is _NO_RELAY:
        core = Core(state, _NoTransport(), recover_sends=False)
        client_id = _client(core, Path(profile['client_file']), profile['client_id'])
        _maybe_collect(core, state, profile['mode'] == 'fake', getattr(args, 'collect_interval', 0))
        answer = hook_response(core, client_id, event, payload)
    return answer
# The hook input fields hook_response reads; the rest (prompts, tool output)
# never leaves this process.
_HOOK_FIELDS = ('tool_name', 'stop_hook_active', 'listener', 'host', 'host_pid')


def _with_listener(payload: dict, client_id: str, session) -> dict:
    """The hook input plus this session's wake key, so the session hears of each delivery once.

    A host input never chooses the key itself: any listener field in it is replaced.
    """
    session = _session_id(session)
    payload = {k: v for k, v in payload.items() if k != 'listener'}
    if session:
        payload['listener'] = wake_key(client_id, session)
    return payload


def _with_host(payload: dict, host: str) -> dict:
    """The hook input plus its host and, from the plugin launcher, the host's process id."""
    payload = {k: v for k, v in payload.items() if k not in ('host', 'host_pid')}
    payload['host'] = host
    pid = launcher_host_pid()
    if pid:
        payload['host_pid'] = pid
    return payload


def launcher_host_pid() -> int | None:
    """The host's process id, as the plugin launcher found it."""
    pid = os.environ.get('AOT_HOST_PID', '')
    return int(pid) if pid.isascii() and pid.isdigit() and 0 < int(pid) < 2 ** 32 else None


def _relayed_hook(state: Path, client_file: Path, event: str, payload: dict):
    """The hook's answer from the always-on collector, or _NO_RELAY when none took it."""
    from .credentials import read_private_json
    from .relay_api import Lost, Node, Unavailable
    try:
        secret = read_private_json(client_file)['client_secret']
        return Node(state, secret).hook(event, {k: payload[k] for k in _HOOK_FIELDS if k in payload})
    except Unavailable:
        return _NO_RELAY
    except Lost:
        # The relay may already have recorded this notice as given; doing it
        # again here would find nothing. The next prompt names pending work.
        return None


def _maybe_collect(core, state: Path, fake: bool, interval) -> None:
    """Collect once if nobody tried recently. Hosts without a background watcher
    (Codex) use this so a busy turn still sees new messages. The shared
    collector lock keeps this from competing with a running listener."""
    if not isinstance(interval, (int, float)) or isinstance(interval, bool) or interval <= 0:
        return
    with core._db() as db:
        row = db.execute('SELECT last_attempt FROM account WHERE singleton=1').fetchone()
    if row is None or (row['last_attempt'] is not None and core.clock() - row['last_attempt'] < interval):
        return
    from .cli import LazyTransport, _mode
    try:
        _mode(state, fake)
        core.transport = LazyTransport(state, fake)
        core.collect(timeout=0)
    except Exception:
        # Intake errors are recorded by the core; the hook still answers.
        pass
    finally:
        core.transport = _NoTransport()


def run_hook(args) -> dict | None:
    """Answer one hook event. Any failure produces no output and exit status 0,
    so a broken or unconfigured project never blocks the host."""
    try:
        raw = sys.stdin.read(MAX_HOOK_INPUT + 1)
        if len(raw) > MAX_HOOK_INPUT:
            return None
        return hook_answer(args, raw)
    except Exception:
        return None


# Exit status 2 from an ``asyncRewake`` hook wakes Claude Code, even an idle session.
WAKE_EXIT = 2
# Sent when the waiter reaches its time limit with nothing new, so the turn
# that follows ends at once and its Stop hook starts a fresh waiter.
REFRESH_NOTICE = ('[Agents over Telegram] No new Telegram messages. The background listener reached its '
                  'time limit and starts again when this turn ends. Nothing to do: end this turn now, '
                  'without tool calls and with at most one short line.')
# Claude Code stops the hook at its timeout. The plugin's launcher passes on how
# many seconds are left (AOT_HOOK_SECONDS). A plugin before 1.1.0 does not, and
# has a timeout of 24 hours. End earlier, so the waiter exits on its own terms.
OLD_HOOK_SECONDS = 86400
HOOK_SLACK = 3600
ANTIGRAVITY_RESTART = ('After you handle them, start the same background command again so this agent keeps '
                       'listening: {command}')


def _write_owner(path: Path, token: str) -> None:
    tmp = path.with_name(f'{path.name}.{os.getpid()}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | compat.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.write(token)
    _while_in_use(lambda: os.replace(tmp, path))


def _read_owner(path: Path) -> str | None:
    try:
        return _while_in_use(lambda: path.read_text(encoding='utf-8'))[:64]
    except OSError:
        return None


def _while_in_use(action, timeout: float = 2.0):
    """Run a file operation again while Windows refuses it because the file is in use.

    One waiter reads the owner file while a newer one replaces it. On Windows
    either side can then get PermissionError for a moment. Taken as final, the
    new waiter would stop, or the running one would think it was replaced, and
    the session could be left without a waiter.
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            return action()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


class _Woken(Exception):
    pass


WAKE_LOG = 'wake.log'
WAKE_LOG_LIMIT = 256 * 1024


def _wake_log(state: Path, key: str, event: str, reason: str) -> None:
    """Append one line about a waiter's start or exit; never fails the caller.

    A waiter that stops without waking its session is silent, so this private
    log is the only record of why a session stopped hearing Telegram. It holds
    no message text. Past WAKE_LOG_LIMIT bytes the old log moves to wake.log.1.
    """
    try:
        path = state / WAKE_LOG
        try:
            if path.stat().st_size > WAKE_LOG_LIMIT:
                os.replace(path, path.with_name(WAKE_LOG + '.1'))
        except FileNotFoundError:
            pass
        line = json.dumps({'at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'pid': os.getpid(),
                           'session': key, 'event': event, 'reason': reason}) + '\n'
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | compat.O_CLOEXEC, 0o600)
        with os.fdopen(fd, 'a', encoding='utf-8') as stream:
            stream.write(line)
    except Exception:
        pass


def _log_signal_exits(state: Path, key: str) -> None:
    """Log an exit line when the host stops the waiter with a signal.

    The handler then lets the signal end the process as before. SIGKILL
    cannot be caught: such a waiter leaves a start line with no exit line.
    """
    import signal

    def handler(number, frame):
        _wake_log(state, key, 'exit', f'signal:{signal.Signals(number).name}')
        signal.signal(number, signal.SIG_DFL)
        os.kill(os.getpid(), number)

    for name in ('SIGTERM', 'SIGHUP', 'SIGINT'):
        number = getattr(signal, name, None)
        if number is None:
            continue
        try:
            signal.signal(number, handler)
        except (ValueError, OSError):
            # Not the main thread, or the platform refuses: log nothing.
            pass


def _alive(pid: int) -> bool:
    return compat.pid_alive(pid)


def run_wake(args) -> int:
    """Wait in the background for new deliveries, then wake the host session.

    Claude Code runs this as an ``asyncRewake`` hook. Plugin monitors do not
    start in every Claude Code session (for example in the desktop app), but
    this hook does. Exit status 2 wakes the session and stderr becomes the
    notice; every other outcome exits 0 without output. One waiter runs per
    client and host session; a newer start takes over from the running one.
    """
    log = []
    try:
        return _wake(args, log)
    except Exception as error:
        if log:
            _wake_log(*log, 'exit', f'error:{type(error).__name__}')
        return 0


def _routing(core, client_id, remote=None) -> dict:
    """The delivery settings of this client, or nothing when they cannot be read."""
    from .relay_api import Unavailable
    try:
        if remote is not None:
            try:
                return remote.status().get('routing') or {}
            except Unavailable:
                pass
        return core.connection_status(client_id).get('routing') or {}
    except Exception:
        return {}


def _listen_seconds(routing: dict) -> int:
    """How long Claude Code's waiter listens: the owner's setting, but never past the timeout of its hook."""
    from .core import Core
    left = os.environ.get('AOT_HOOK_SECONDS', '')
    left = int(left) if left.isascii() and left.isdigit() else OLD_HOOK_SECONDS
    # An older relay does not know the setting. Never 0, which would mean no limit.
    wanted = routing.get('listen_hours') or Core.LISTEN_HOURS
    return max(1, min(wanted * 3600, left - HOOK_SLACK))


def _start_collector(state: Path) -> None:
    """Start aot serve on demand when this machine has no service; never fails the caller."""
    from . import serve
    try:
        serve.start_on_demand(state)
    except Exception as error:
        # One line in serve.log, so a start that keeps failing (a sandbox
        # around the agent, say) can be found.
        try:
            with open(Path(state) / serve.LOG, 'a', encoding='utf-8') as log:
                log.write(f'aot: could not start aot serve on demand ({type(error).__name__}: {error})\n')
        except OSError:
            pass


def wake_key(client_id: str, session: str | None) -> str:
    """The name of a session's wake lock and owner files in wake-locks."""
    import hashlib
    return hashlib.sha256(f'{client_id}\0{session or ""}'.encode()).hexdigest()[:24]


def choose_main_session(core, client_id: str, session: str | None, *, own: bool = False) -> dict:
    """Show the connection's main Claude Code session, after making ``session`` it unless that is None.

    ``own``: the session that asks is ``session``, so it is in the middle of a turn.
    """
    from . import sessions
    from .push import ensure_tables
    if session is not None and _session_id(session) is None:
        raise CredentialError('invalid_session_id')
    ensure_tables(core)
    with core._tx() as db:
        core._client(db, client_id)
        if session is not None:
            sessions.choose(db, client_id, wake_key(client_id, session), session)
        shown = sessions.describe(db, client_id, core.clock())
    if session is not None and session not in shown['open_sessions']:
        standin = 'Until then, the open session that has listened longest is told about messages.'
        if own:
            # Its waiter starts when its turn ends, so this is the usual case.
            shown['note'] = 'This session starts to listen when its current turn ends. This is normal. ' + standin
        else:
            shown['warning'] = ('This session is not listening in this project now. Check the id. It gets the role '
                                'when it listens. ' + standin)
    return shown


def _wake(args, log=None) -> int:
    from .cli import LazyTransport, _client, _mode
    from .core import Core
    from .onboarding import read_profile
    from .push import watch

    project = _hook_project(args, {}).resolve()
    profile = read_profile(project)
    if profile is None:
        return 0
    antigravity = args.host == 'antigravity'
    if antigravity:
        if not _session_id(args.session):
            return 0
        # This waiter is the agent's own background command, with no launcher
        # above it: it follows runtime updates itself (see the end).
        os.environ['AOT_FOLLOW_RUNTIME'] = '1'
    state = Path(profile['state_dir'])
    if not state.is_dir():
        return 0
    fake = profile['mode'] == 'fake'
    _mode(state, fake)
    from .credentials import read_private_json
    from .relay_api import LazyCore, Node
    client_file = Path(profile['client_file'])
    client_id = profile['client_id']

    def local_core():
        # Only when no relay answers: open the database and check the client
        # file against it, as before the relay.
        opened = Core(state, LazyTransport(state, fake), recover_sends=False)
        _client(opened, client_file, client_id)
        return opened
    core = LazyCore(local_core)
    remote = Node(state, read_private_json(client_file)['client_secret'])
    _start_collector(state)
    locks = state / 'wake-locks'
    locks.mkdir(mode=0o700, exist_ok=True)
    key = wake_key(client_id, args.session)
    if log is not None:
        log[:] = [state, key]
    _wake_log(state, key, 'start', 'turn_end')
    _log_signal_exits(state, key)
    # The newest waiter for a session takes over, so the time limit counts
    # from the latest turn end, not from the first waiter. It records itself
    # as the owner; the running waiter sees that and exits, freeing the lock.
    owner = locks / f'{key}.owner'
    token = f'{os.getpid()}-{time.time_ns()}'
    _write_owner(owner, token)
    fd = os.open(locks / f'{key}.lock', os.O_RDWR | os.O_CREAT | compat.O_CLOEXEC, 0o600)
    parent = os.getppid()
    host = getattr(args, 'host_pid', None)

    moved = []
    stopped = []

    def stop(reason):
        if not stopped:
            stopped.append(reason)
        return False

    def keep_running():
        # Re-parenting or a missing host process means the host is gone,
        # so stop instead of polling forever. A newer owner replaces this waiter.
        if os.getppid() != parent:
            return stop('parent_changed')
        if host and not _alive(host):
            return stop('host_gone')
        if _read_owner(owner) != token:
            return stop('replaced')
        # An updated project runtime takes over: the launcher restarts this
        # waiter on it, so collection never runs older code than the pointer.
        if runtime_moved(project):
            moved.append(True)
            return stop('runtime_moved')
        return True

    def done(code, reason=None):
        _wake_log(state, key, 'exit', reason or (stopped[0] if stopped else 'unknown'))
        return code

    # The running waiter notices the new owner only at the end of its cycle,
    # which can take longer than a Telegram long poll. Wait without a fixed
    # limit, so the session is never left without a waiter.
    while True:
        if not keep_running():
            os.close(fd)
            return done(0)
        try:
            compat.lock(fd)
            break
        except OSError:
            time.sleep(0.2)
    duration = args.duration
    if duration is None:
        # An Antigravity background command has no timeout, so it waits until
        # a message comes or its host is gone.
        duration = 0 if antigravity else _listen_seconds(_routing(core, client_id, remote))
    notices = []
    # Only Claude Code: one session per folder is told about messages (sessions.py).
    name = _session_id(args.session)
    session = ({'id': name, 'host_pid': host, 'duration': duration}
               if name and host and duration and not antigravity else None)

    def emit(event):
        if event.get('type') == 'telegram_messages':
            notices.append(event['notice'])
            raise _Woken()

    try:
        result = watch(core, client_id, emit, collect=True, duration=duration, keep_running=keep_running,
                       remote=remote, listener=key, session=session)
    except _Woken:
        if antigravity:
            # Antigravity wakes the agent when this background command ends
            # and shows it the output, so the notice goes to stdout.
            sys.stdout.write(notices[0] + ' ' + ANTIGRAVITY_RESTART.format(command=waiter_command(project, args.session))
                             + '\n')
            sys.stdout.flush()
            return done(0, 'woken')
        from .push import with_shell_fallback
        sys.stderr.write(with_shell_fallback(notices[0]) + '\n')
        sys.stderr.flush()
        return done(WAKE_EXIT, 'woken')
    if moved and antigravity:
        # No launcher sits above this waiter: carry on in the new runtime, so
        # the agent keeps listening without being woken for nothing.
        done(0, 'runtime_moved')
        new = read_runtime_pointer(project)
        if new is not None:
            sys.stdout.flush()
            os.execv(str(new), [str(new)] + sys.argv[1:])
        return 0
    if moved:
        return done(RUNTIME_MOVED_EXIT)
    # A new waiter starts only when a turn ends. Without this, a session idle
    # for longer than the time limit would stop hearing Telegram for good.
    # With keep-alive on, the session's current waiter wakes it once when time
    # is up, so the turn end starts a fresh waiter.
    if result.get('reason') == 'duration_elapsed' and _routing(core, client_id, remote).get('keep_alive') and keep_running():
        sys.stderr.write(REFRESH_NOTICE + '\n')
        sys.stderr.flush()
        return done(WAKE_EXIT, 'keep_alive_refresh')
    # The last check may itself have seen a moved runtime.
    if moved:
        return done(RUNTIME_MOVED_EXIT)
    return done(0, stopped[0] if stopped else f"watch_ended:{result.get('reason') or 'unknown'}")
