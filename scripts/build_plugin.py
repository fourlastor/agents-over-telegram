#!/usr/bin/env python3
"""Write plugin/, the small folder that Claude Code and Codex install.

Codex asks its user to approve the hooks again after any change in the plugin
folder, and an open Claude Code session loads a new plugin only after a reload.
So the plugin has only the files that the host itself loads, and its own
version. A release that does not change these files does not change the plugin.

    python3 scripts/build_plugin.py                  # write plugin/ again
    python3 scripts/build_plugin.py --version 1.0.1  # after a change of its files

plugin_versions.json next to this script remembers what each version contained.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = 'plugin'
MANIFESTS = ('.claude-plugin/plugin.json', '.codex-plugin/plugin.json')
FILES = ('.claude-plugin/icon.png', 'claude/hooks.json', 'claude/monitors.json', 'codex/hooks.json',
         'scripts/aot_host_launch.py', 'LICENSE')
DOCS = 'https://github.com/fourlastor/agents-over-telegram/blob/main/docs/'


def contents(root: Path, version: str) -> dict[str, bytes]:
    """Every file of the plugin with this version, by its path in the plugin."""
    files = {name: (root / name).read_bytes() for name in FILES}
    for name in MANIFESTS:
        manifest = json.loads((root / name).read_text(encoding='utf-8'))
        manifest['version'] = version
        files[name] = (json.dumps(manifest, indent=2, ensure_ascii=False) + '\n').encode()
    for path in sorted((root / 'skills').rglob('*')):
        if path.is_file() and '__pycache__' not in path.parts and path.name != '.DS_Store':
            # The docs are not in the plugin, so its skills link to them on GitHub.
            files[path.relative_to(root).as_posix()] = path.read_bytes().replace(b'](../../docs/', f']({DOCS}'.encode())
    return files


def digest(root: Path) -> str:
    """Identifies what the plugin contains, apart from its version."""
    found = hashlib.sha256()
    for name, data in sorted(contents(root, '').items()):
        found.update(f'{name}\0{hashlib.sha256(data).hexdigest()}\n'.encode())
    return found.hexdigest()


def versions(root: Path) -> dict[str, str]:
    return json.loads((root / 'scripts' / 'plugin_versions.json').read_text(encoding='utf-8'))


def current(root: Path) -> str:
    return list(versions(root))[-1]


def problems(root: Path) -> list[str]:
    """Why plugin/ is not what this script would write; empty when it is."""
    version = current(root)
    if versions(root)[version] != digest(root):
        return ['The files of the plugin changed. Run scripts/build_plugin.py with --version and a new version.']
    wanted, output = contents(root, version), root / OUTPUT
    found = {path.relative_to(output).as_posix(): path.read_bytes() for path in output.rglob('*')
             if path.is_file() and '__pycache__' not in path.parts and path.name != '.DS_Store'}
    return [f'{OUTPUT}/{name} is not up to date. Run scripts/build_plugin.py.'
            for name in sorted(wanted.keys() | found.keys()) if wanted.get(name) != found.get(name)]


def build(root: Path, version: str | None = None) -> str:
    known = versions(root)
    latest = current(root)
    if known[latest] != digest(root):
        if version is None:
            raise ValueError(f'The files of the plugin changed since {latest}. Pass --version with a new version.')
        if not re.fullmatch(r'\d+\.\d+\.\d+', version) or key(version) <= key(latest):
            raise ValueError(f'The new version must look like 1.2.3 and be higher than {latest}.')
        known[version] = digest(root)
        latest = version
        (root / 'scripts' / 'plugin_versions.json').write_text(json.dumps(known, indent=2) + '\n', encoding='utf-8', newline='\n')
    elif version not in (None, latest):
        raise ValueError(f'The files of the plugin did not change, so its version stays {latest}.')
    output = root / OUTPUT
    if output.exists():
        shutil.rmtree(output)
    for name, data in contents(root, latest).items():
        (output / name).parent.mkdir(parents=True, exist_ok=True)
        (output / name).write_bytes(data)
    return latest


def key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split('.'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--version', help='The new version, when the files of the plugin changed')
    try:
        print(f'Wrote {OUTPUT}/ with version {build(ROOT, parser.parse_args().version)}')
    except ValueError as error:
        sys.exit(str(error))
