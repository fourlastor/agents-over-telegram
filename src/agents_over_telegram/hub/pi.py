"""Pi, the program that asks an AI model, as the hub installs and updates it (issue #226).

The hub keeps Pi in its own folder, with its own sign-ins. The files come from
the releases of Pi on GitHub, and their checksums from the same release. So a
damaged file is found, but the hub trusts the makers of Pi and GitHub.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import select
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from . import HubError
from .mail import DAY

LOG = logging.getLogger(__name__)
RELEASE = 'https://github.com/earendil-works/pi/releases/latest/download/'
MAX_DOWNLOAD = 300_000_000
MAX_UNPACKED = 1_000_000_000
LOOK_SECONDS = 600
RETRY_SECONDS = 3600
SIGN_IN_SECONDS = 900
ANSWER_SECONDS = 5
MAX_SHOWN = 8000
MAX_ANSWER = 4000
_ESCAPES = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])')
_PROVIDER = re.compile(r'[a-z0-9][a-z0-9-]{0,63}')

# Pi does not say who has accounts. For the others it asks for a key, also when it should use an account.
ACCOUNTS = {
    'anthropic': 'Claude Pro or Max', 'github-copilot': 'GitHub Copilot', 'google-ai-ultra': 'Google AI Ultra',
    'kimi-coding': 'Kimi Code', 'meta': 'Muse', 'openai': 'ChatGPT', 'openai-codex': 'ChatGPT Plus or Pro', 'openrouter': 'OpenRouter',
    'radius': 'Radius', 'xai': 'Grok or X'}
NO_KEYS = {'google-ai-ultra', 'openai-codex'}

REASONS = {
    'pi_not_supported': 'Pi has no build for this computer',
    'pi_download_failed': 'the download did not work',
    'pi_download_damaged': 'the downloaded file was damaged',
    'pi_not_working': 'the new version did not start',
}


def environment(program: str, path: str | None = None) -> dict:
    """What a process of Pi gets. A Pi that the hub installed also has its sign-ins in the hub's folder."""
    result = {**os.environ, **({'PATH': path} if path else {})}
    parents = Path(program).parents
    if len(parents) > 2 and parents[1].name == 'current' and parents[2].name == 'pi':
        result['PI_CODING_AGENT_DIR'] = str(parents[2] / 'agent')
    return result


def _asset() -> str:
    system = {'linux': 'linux', 'darwin': 'darwin'}.get(sys.platform)
    machine = {'x86_64': 'x64', 'amd64': 'x64', 'arm64': 'arm64', 'aarch64': 'arm64'}.get(platform.machine().lower())
    if system is None or machine is None:
        raise HubError('pi_not_supported')
    return f'pi-{system}-{machine}.tar.gz'


def _download(name: str, target) -> str:
    """Returns the SHA-256 of the file."""
    digest, size = hashlib.sha256(), 0
    try:
        with urllib.request.urlopen(RELEASE + name, timeout=60) as answer:
            if not answer.url.startswith(RELEASE.partition('//')[0]):
                raise HubError('pi_download_failed')
            while part := answer.read(1 << 20):
                size += len(part)
                if size > MAX_DOWNLOAD:
                    raise HubError('pi_download_failed')
                digest.update(part)
                target.write(part)
    except (OSError, ValueError):
        raise HubError('pi_download_failed') from None
    return digest.hexdigest()


def _unpack(archive: Path, folder: Path) -> None:
    """Only files and folders inside ``folder``."""
    try:
        with tarfile.open(archive) as tar:
            members, size = tar.getmembers(), 0
            for member in members:
                size += member.size
                parts = Path(member.name).parts
                if not (member.isreg() or member.isdir()) or Path(member.name).is_absolute() or '..' in parts or size > MAX_UNPACKED:
                    raise HubError('pi_download_damaged')
                member.uid = member.gid = 0
                member.uname = member.gname = ''
                member.mode = 0o700 if member.isdir() or member.mode & 0o100 else 0o600
            tar.extractall(folder, members, **({'filter': 'data'} if hasattr(tarfile, 'data_filter') else {}))
    except (tarfile.TarError, EOFError, ValueError):
        raise HubError('pi_download_damaged') from None


class SignIn:
    """One ``pi auth login``. Pi asks in a terminal, and the dashboard shows its questions."""

    def __init__(self, program: str, provider: str, *, key: bool):
        import fcntl
        import pty
        import struct
        import termios
        self.provider, self.key = provider, key
        self.ended: int | None = None
        self.answered = False  # Pi has an answer, and has not written anything after it.
        self._text, self._secrets = '', []
        self._changed = threading.Condition()
        self._main, side = pty.openpty()
        os.set_blocking(self._main, False)  # answer() writes under the lock, and stop() needs the lock.
        try:
            fcntl.ioctl(side, termios.TIOCSWINSZ, struct.pack('HHHH', 50, 4000, 0, 0))  # So that no link is cut in two.
            self._process = subprocess.Popen(
                [program, 'auth', 'login', provider, '--api-key' if key else '--no-browser'], stdin=side, stdout=side, stderr=side,
                env={**environment(program), 'TERM': 'dumb', 'NO_COLOR': '1'}, cwd=Path(program).parent, start_new_session=True)
        except OSError:
            os.close(self._main)
            raise HubError('pi_not_working') from None
        finally:
            os.close(side)
        self._timer = threading.Timer(SIGN_IN_SECONDS, self.stop)
        self._timer.daemon = True
        self._timer.start()
        threading.Thread(target=self._read, name='aot-hub-pi-sign-in', daemon=True).start()

    def _read(self) -> None:
        while True:
            try:
                select.select([self._main], [], [])
                part = os.read(self._main, 4096)
            except BlockingIOError:
                continue
            except OSError:  # Linux says it this way when the other side is closed.
                part = b''
            if not part:
                break
            with self._changed:
                self._text = (self._text + part.decode('utf-8', 'replace'))[-4 * MAX_SHOWN:]
                self.answered = self.answered and not _ESCAPES.sub('', part.decode('utf-8', 'replace')).strip()
                self._changed.notify_all()
        while True:
            # Under the lock, so that stop() never uses the process number after the system may give it away.
            with self._changed:
                code = self._process.poll()
                if code is not None:
                    os.close(self._main)
                    self._main, self.ended = -1, code
                    self._changed.notify_all()
                    break
            time.sleep(0.02)
        self._timer.cancel()

    @property
    def shown(self) -> str:
        """What Pi wrote, without what the operator answered: that can be a key."""
        with self._changed:
            text = _ESCAPES.sub('', self._text).replace('\r\n', '\n').replace('\r', '\n')
            for secret in self._secrets:
                text = text.replace(secret, '…')
                # Pi can write it in pieces.
                begun = next((size for size in range(len(secret) - 1, 0, -1) if text.endswith(secret[:size])), 0)
                text = text[:-begun] + '…' if begun else text
        return ''.join(c for c in text if c == '\n' or c.isprintable())[-MAX_SHOWN:].strip()

    def settle(self, seconds: float = 6.0, quiet: float = 0.7) -> None:
        """Wait until Pi has asked something or ended, so that the next page can show it."""
        end = time.monotonic() + seconds
        if not self.key:  # Pi first writes how it signs in, and then waits for the provider's code.
            quiet = 2.5
        with self._changed:
            while self.ended is None and (left := end - time.monotonic()) > 0:
                written = self._text and not self.answered
                if not self._changed.wait(min(left, quiet if written else left)) and written:
                    return

    def answer(self, text: str) -> None:
        text = text.strip()
        # Pi runs a key that starts with ! as a command, and the dashboard must not start commands.
        if not text or len(text) > MAX_ANSWER or not text.isprintable() or text.startswith('!'):
            raise HubError('invalid_answer')
        with self._changed:
            if self.ended is not None:
                raise HubError('sign_in_over')
            if len(text) > 3:
                self._secrets.append(text)
            self.answered = True
            data, end = text.encode() + b'\r', time.monotonic() + ANSWER_SECONDS
            while data and self.ended is None and time.monotonic() < end:
                try:
                    data = data[os.write(self._main, data):]
                except BlockingIOError:
                    self._changed.wait(0.05)  # This gives the lock away.
                except OSError:
                    break
            if data:  # Pi does not read. A part of a key must not be used either.
                self.stop()
                raise HubError('pi_not_working')
            self._changed.wait(0.3)

    def stop(self) -> None:
        self._timer.cancel()
        with self._changed:
            if self.ended is None:
                try:
                    os.killpg(self._process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass


class Pi:
    """Installs Pi when the operator asks for it, and then looks for a new version every day."""

    def __init__(self, store):
        self.store, self.root = store, store.path.parent / 'pi'
        self.working, self.error = False, None  # type: bool, str | None
        self.sign_in: SignIn | None = None
        self._lock, self._closing = threading.Lock(), threading.Event()
        self._threads: list[threading.Thread] = []
        self._retry = 0.0
        self._providers: tuple[str, list[str]] | None = None

    # --- What is there ---

    @property
    def program(self) -> str | None:
        """The path stays the same after an update."""
        path = self.root / 'current' / 'pi' / 'pi'
        return str(path) if path.exists() else None

    def state(self) -> dict:
        try:
            value = json.loads((self.root / 'current' / 'installed.json').read_text('utf-8'))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def _run(self, *arguments: str, program: str | None = None) -> subprocess.CompletedProcess:
        program = program or self.program
        if program is None:
            raise HubError('pi_not_found')
        try:
            return subprocess.run([program, *arguments], stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
                                  env={**environment(program), 'PI_CODING_AGENT_DIR': str(self.root / 'agent')},
                                  cwd=Path(program).parent)
        except (OSError, subprocess.SubprocessError):
            raise HubError('pi_not_working') from None

    def signed_in(self) -> dict[str, str]:
        """The providers, and 'account' or 'key'. The keys themselves are never shown."""
        try:
            value = json.loads((self.root / 'agent' / 'auth.json').read_text('utf-8'))
            return {name: 'key' if one.get('type') == 'api_key' else 'account' for name, one in sorted(value.items())}
        except (OSError, ValueError, AttributeError):
            return {}

    def providers(self) -> list[str]:
        """All that Pi knows. It lists them when it gets an unknown name."""
        version = self.state().get('sha256', '')
        if self._providers is None or self._providers[0] != version:
            answer = self._run('auth', 'login', 'unknown-provider-name')
            found = re.search(r'^Providers: (.+)$', (answer.stderr + answer.stdout).decode('utf-8', 'replace'), re.MULTILINE)
            names = [name for name in found.group(1).strip().split(', ') if _PROVIDER.fullmatch(name)] if found else []
            if not names:
                raise HubError('pi_not_working')
            self._providers = version, names
        return self._providers[1]

    # --- Installing ---

    def install(self, *, by: str | None = None) -> None:
        """In its own thread. ``by`` is the operator who gets the result in Telegram."""
        _asset()
        with self._lock:
            if self.working or self._closing.is_set():
                return
            self.working, self.error = True, None
        thread = threading.Thread(target=self._install, args=(by,), name='aot-hub-pi-install', daemon=True)
        self._threads = [one for one in self._threads if one.is_alive()] + [thread]
        thread.start()

    def _install(self, by: str | None) -> None:
        error = None
        try:
            self.update()
        except Exception as problem:
            error = getattr(problem, 'code', None) or 'unexpected'
            LOG.warning('Pi was not installed or updated: %s', error if error != 'unexpected' else type(problem).__name__)
        self._retry = self.store.clock() + (RETRY_SECONDS if error else DAY)
        try:
            if by:
                with self.store.tx() as db:
                    self.store.notify(db, 'pi_installed', user=by, version=self.state().get('version'), error=error)
        except Exception as problem:
            LOG.error('the result of installing Pi was not stored: %s', getattr(problem, 'code', type(problem).__name__))
        with self._lock:
            self.working, self.error = False, error

    def _starts(self) -> bool:
        try:
            return self._run('--version').returncode == 0
        except HubError:
            return False

    def repair(self) -> None:
        """Install it again if it does not start. Nothing happens when the hub never installed Pi."""
        if (self.root / 'current').is_symlink():
            self.install()

    def update(self) -> bool:
        """Install the newest version. Returns False when it is already there."""
        name = _asset()
        for folder in (self.root, self.root / 'agent'):
            folder.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='new-', dir=self.root) as new:
            new = Path(new)
            with open(new / 'sums', 'wb') as file:
                _download('SHA256SUMS', file)
            sums = dict(reversed(line.split(maxsplit=1)) for line in (new / 'sums').read_text('utf-8', 'replace').splitlines()
                        if re.fullmatch(r'[0-9a-f]{64} [ *]\S+', line))
            wanted = sums.get(name) or sums.get('*' + name)
            if wanted is None:
                raise HubError('pi_download_failed')
            if self.program and self.state().get('sha256') == wanted and self._starts():
                return False
            with open(new / name, 'wb') as file:
                if _download(name, file) != wanted:
                    raise HubError('pi_download_damaged')
            ready = new / 'ready'
            ready.mkdir(mode=0o700)
            _unpack(new / name, ready)
            answer = self._run('--version', program=str(ready / 'pi' / 'pi'))
            version = answer.stdout.decode('utf-8', 'replace').strip()
            if answer.returncode or not re.fullmatch(r'[\w.+-]{1,40}', version):
                raise HubError('pi_not_working')
            (ready / 'installed.json').write_text(json.dumps({'version': version, 'sha256': wanted}), 'utf-8')
            place = self.root / f'version-{wanted[:16]}'
            if place.exists():
                shutil.rmtree(place)
            ready.rename(place)
            link = new / 'link'
            link.symlink_to(place.name)
            before = os.readlink(self.root / 'current') if (self.root / 'current').is_symlink() else None
            link.replace(self.root / 'current')
        # The one before stays, because a question to a model can still use it.
        for old in self.root.glob('version-*'):
            if old.name not in (place.name, before):
                shutil.rmtree(old, ignore_errors=True)
        LOG.info('Pi %s is installed', version)
        return True

    def start(self) -> None:
        thread = threading.Thread(target=self._repeat, name='aot-hub-pi', daemon=True)
        self._threads.append(thread)
        thread.start()

    def _repeat(self) -> None:
        while not self._closing.wait(LOOK_SECONDS):
            if self.program and self.store.clock() >= self._retry:
                try:
                    self.install()
                except HubError as error:
                    LOG.error('Pi cannot be updated: %s', error.code)

    # --- Providers ---

    def begin(self, provider: str, *, key: bool) -> None:
        if provider not in self.providers():
            raise HubError('unknown_provider')
        with self._lock:
            if self.sign_in:
                self.sign_in.stop()
            self.sign_in = SignIn(self.program, provider, key=key)
        self.sign_in.settle()
        if key and self.sign_in.ended and 'has no API key login' in self.sign_in.shown:  # A provider that is newer than NO_KEYS.
            self.begin(provider, key=False)

    def cancel(self) -> None:
        with self._lock:
            if self.sign_in:
                self.sign_in.stop()
            self.sign_in = None

    def sign_out(self, provider: str) -> None:
        if provider not in self.signed_in():
            raise HubError('unknown_provider')
        if self._run('auth', 'logout', provider).returncode:
            raise HubError('pi_not_working')

    def stop(self) -> None:
        self._closing.set()
        self.cancel()
        for thread in self._threads:
            thread.join(2)
