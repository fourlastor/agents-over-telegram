"""Approve AOT's Codex hooks on several computers with one question.

This does what Codex's own ``/hooks`` screen does, through the same app-server
calls: ``hooks/list`` gives each hook with a hash of its definition and of the
whole plugin folder, and ``config/batchWrite`` stores the hash that the human
saw. If the plugin changes in between, the stored hash no longer matches and
Codex does not run the hook. Another computer needs only Codex and ssh.

The question is for the human, so this needs a terminal.
"""
from __future__ import annotations

import json
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading

from .codex_trust import PLUGIN_ID
from .credentials import CredentialError

ANSWER_TIMEOUT = 30
CONNECT_TIMEOUT = 120  # ssh may ask the human for a password or a touch first.
MAX_LINE = 4 * 1024 * 1024
_HOST = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.@:%-]{0,254}')
MAX_COMMAND = 2000
# The hash of the hook's definition, then the hash of the plugin's files. Both are needed:
# without the second one, a later change of the files would not stop the hooks.
_HASH = re.compile(r'sha256:[0-9a-f]{64}/sha256:[0-9a-f]{64}')
_OLD_HASH = re.compile(r'sha256:[0-9a-f]{64}')  # Seen with Codex 0.151.0.
# A non-interactive ssh command has a short PATH, so look where codex usually is.
# No single quote and no backslash: it must mean the same in sh and in fish.
_REMOTE = ("exec sh -c 'for d in \"$HOME/.local/bin\" \"$HOME/.local/share/npm-global/bin\" \"$HOME/.npm-global/bin\" "
           "/opt/homebrew/bin /usr/local/bin \"$HOME\"/.nvm/versions/node/*/bin; do PATH=\"$PATH:$d\"; done; "
           "export PATH; exec codex app-server'")


class Problem(Exception):
    """A computer that cannot be asked, with a text for the human."""


def _clean(text) -> str:
    """Text from another program, without anything that could change the terminal."""
    return ''.join(char if char.isprintable() else '?' for char in str(text))[:400]


def _shown(text) -> bool:
    """Whether the question can show this text completely and exactly."""
    return isinstance(text, str) and 0 < len(text) <= MAX_COMMAND and bool(text.strip()) and text.isprintable()


class Codex:
    """One ``codex app-server``, here or on another computer."""

    def __init__(self, command):
        self._errors = tempfile.TemporaryFile()
        try:
            self._process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._errors)
        except OSError:
            self._errors.close()
            raise Problem('the program could not be started') from None
        self._lines: queue.Queue = queue.Queue()
        self._number = 0
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            while line := self._process.stdout.readline(MAX_LINE):
                self._lines.put(line)
        except (OSError, ValueError):
            pass
        self._lines.put(None)

    def _write(self, message):
        try:
            self._process.stdin.write(json.dumps(message).encode() + b'\n')
            self._process.stdin.flush()
        except OSError:
            raise Problem(self._why()) from None

    def _why(self) -> str:
        try:
            self._process.wait(2)
        except subprocess.TimeoutExpired:
            pass
        self._errors.seek(0)
        lines = [line for line in self._errors.read(65536).decode('utf-8', 'replace').splitlines() if line.strip()]
        return 'Codex did not start' + (f': {_clean(lines[-1])}' if lines else '')

    def call(self, method, params, timeout=ANSWER_TIMEOUT):
        self._number += 1
        self._write({'id': self._number, 'method': method, 'params': params})
        while True:
            try:
                line = self._lines.get(timeout=timeout)
            except queue.Empty:
                raise Problem('Codex did not answer in time') from None
            if line is None:
                raise Problem(self._why())
            try:
                answer = json.loads(line)
            except ValueError:
                continue  # A login script on the other computer can print something first.
            if isinstance(answer, dict) and answer.get('id') == self._number and 'method' not in answer:
                if 'error' in answer:
                    raise Problem('this version of Codex cannot do this. Use /hooks in Codex there')
                return answer.get('result')

    def start(self):
        self.call('initialize', {'clientInfo': {'name': 'agents-over-telegram', 'version': '1'}}, CONNECT_TIMEOUT)
        self._write({'method': 'initialized'})

    def hooks(self) -> list[dict]:
        """AOT's plugin hooks: key, event, command, hash and whether they are approved."""
        try:
            entries = [hook for entry in self.call('hooks/list', {'cwds': []})['data'] for hook in entry['hooks']]
            found = {hook['key']: {'key': hook['key'], 'event': hook['eventName'], 'command': hook.get('command'),
                                   'hash': hook['currentHash'], 'approved': hook['trustStatus'] == 'trusted'}
                     for hook in entries if hook.get('pluginId') == PLUGIN_ID and hook['source'] == 'plugin'
                     and hook['key'].startswith(PLUGIN_ID + ':')}
            if any(_OLD_HASH.fullmatch(hook['hash']) for hook in found.values()):
                raise Problem('this version of Codex is too old: it does not check the files of the plugin. '
                              'Update Codex there, then run this command again')
            if not all(_HASH.fullmatch(hook['hash']) for hook in found.values()):
                raise ValueError
        except (KeyError, TypeError, AttributeError, ValueError):
            raise Problem('this version of Codex cannot do this. Use /hooks in Codex there') from None
        # The question shows all hooks of a computer that needs an approval, also the approved ones.
        if not all(hook['approved'] for hook in found.values()) and not all(
                _shown(hook['command']) and _shown(hook['event']) for hook in found.values()):
            raise Problem('a hook cannot be shown completely here, so it cannot be approved here. Use /hooks in Codex there')
        return [found[name] for name in sorted(found)]

    def approve(self, hooks):
        """Store the hashes the human saw, then check that Codex accepts them."""
        self.call('config/batchWrite', {'edits': [{'keyPath': 'hooks.state', 'mergeStrategy': 'upsert', 'value': {
            hook['key']: {'trusted_hash': hook['hash']} for hook in hooks}}], 'reloadUserConfig': True})
        seen = {hook['key']: hook['hash'] for hook in hooks}
        now = {hook['key']: hook['hash'] for hook in self.hooks() if hook['approved']}
        if any(now.get(name) != value for name, value in seen.items()):
            raise Problem('Codex did not keep the approval. The plugin may have changed. Run this command again')

    def close(self):
        try:
            self._process.stdin.close()
        except OSError:
            pass
        try:
            self._process.wait(5)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
        self._errors.close()


def _command(host):
    if host is None:
        codex = shutil.which('codex')
        if codex is None:
            raise Problem('Codex is not installed, or not on PATH')
        return [codex, 'app-server']
    return ['ssh', '-T', '-o', 'ConnectTimeout=15', '--', host, _REMOTE]


def run(hosts, command=_command, ask=input, terminal=None) -> int | None:
    if any(not _HOST.fullmatch(host) for host in hosts):
        raise CredentialError('invalid_host')
    if not (sys.stdin.isatty() and sys.stdout.isatty() if terminal is None else terminal):
        raise CredentialError('private_terminal_required')
    opened, waiting, failed = [], [], False
    try:
        for host in [None, *dict.fromkeys(hosts)]:
            name = host or 'This computer'
            try:
                codex = Codex(command(host))
                opened.append(codex)
                codex.start()
                hooks = codex.hooks()
            except Problem as problem:
                # Without Codex here, there is nothing to approve here.
                failed = failed or host is not None or not hosts
                print(f'{name}: {problem}.')
                continue
            if not hooks:
                print(f'{name}: the Codex plugin of Agents over Telegram is not installed.')
                failed = failed or host is not None or not hosts
            elif all(hook['approved'] for hook in hooks):
                print(f'{name}: already approved.')
            else:
                waiting.append((name, codex, hooks))
        groups: dict = {}
        for name, codex, hooks in waiting:
            groups.setdefault(tuple((hook['key'], hook['hash']) for hook in hooks), []).append((name, hooks))
        for number, group in enumerate(groups.values()):
            print(f"\n{', '.join(name for name, _ in group)}: Codex wants to run these commands"
                  + ('. The plugin files are the same on all of them.' if len(group) > 1 else ':'))
            # The same hooks can have other commands, because the plugin's folder is part of them.
            commands: dict = {}
            for name, hooks in group:
                commands.setdefault(tuple((hook['event'], hook['command']) for hook in hooks), []).append(name)
            for lines, names in commands.items():
                if len(commands) > 1:
                    print(f"  On {', '.join(names)}:")
                for event, text in lines:
                    print(f'  {event}: {text}')
            if number:
                print('  These are not the same hooks or plugin files as above. An older plugin version is a common reason.')
        if waiting:
            names = ', '.join(name for name, _, _ in waiting)
            try:
                answer = ask(f'\nApprove them on: {names}? Type yes: ')
            except EOFError:
                answer = ''
            if answer.strip().lower() != 'yes':
                raise CredentialError('approval_not_given')
            for name, codex, hooks in waiting:
                try:
                    codex.approve(hooks)
                    print(f'{name}: approved.')
                except Problem as problem:
                    failed = True
                    print(f'{name}: {problem}.')
    finally:
        for codex in opened:
            codex.close()
    if failed:
        raise CredentialError('hooks_not_approved_everywhere')
    return None
