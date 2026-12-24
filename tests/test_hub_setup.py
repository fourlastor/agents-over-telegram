"""The hub's own runtime, its service file and the warnings about its account."""
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agents_over_telegram.hub import HubError, command
from agents_over_telegram.hub.store import Store

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'hub_setup.py'
spec = spec_from_file_location('hub_setup', SCRIPT)
hub_setup = module_from_spec(spec)
spec.loader.exec_module(hub_setup)
posix = pytest.mark.skipif(os.name == 'nt', reason='the hub needs Linux or macOS')


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Runtimes without an installation: each is a small program that runs this checkout, or that fails."""
    home, directory = tmp_path / 'home', tmp_path / 'data'
    home.mkdir()
    state = SimpleNamespace(home=home, directory=directory, release='one', broken=False)

    def bootstrap(root, runtimes, **_):
        folder = runtimes / state.release / 'bin'
        if not folder.exists():
            folder.mkdir(parents=True)
            source = Path(command.__file__).resolve().parents[2]
            (folder / 'aot').write_text(
                '#!/bin/sh\necho broken >&2\nexit 1\n' if state.broken else
                f'#!/bin/sh\nPYTHONPATH="{source}" exec "{sys.executable}" -m agents_over_telegram.cli "$@"\n')
            (folder / 'aot').chmod(0o700)
        return {'version': state.release, 'executable': str(folder / 'aot'), 'runtime_dir': str(folder.parent)}
    monkeypatch.setattr(hub_setup, 'bootstrap', bootstrap)
    state.setup = lambda: hub_setup.setup(tmp_path, home, directory)
    state.link = lambda: Path(os.readlink(home / 'current')).parent.name
    return state


@posix
def test_install_update_and_going_back(world):
    first = world.setup()
    assert first['changed'] and 'backup' not in first and 'hub init' in first['next_step']
    Store.create(world.directory, 'hub.example.com').close()
    again = world.setup()
    assert not again['changed'] and Path(again['backup']).is_file()
    world.release = 'two'
    assert world.setup()['changed'] and world.link() == 'two'
    world.release = 'one'
    assert world.setup()['changed'] and world.link() == 'one'


@posix
def test_a_release_that_cannot_open_the_database_is_not_used(world):
    world.setup()
    Store.create(world.directory, 'hub.example.com').close()
    world.release, world.broken = 'two', True
    with pytest.raises(hub_setup.SetupError, match='broken'):
        world.setup()
    assert world.link() == 'one'
    # The backup was made before, by the runtime that works.
    assert len(list((world.directory / 'backups').iterdir())) == 1


@posix
def test_a_folder_with_the_name_of_the_link_is_kept(world):
    (world.home / 'current').mkdir()
    with pytest.raises(hub_setup.SetupError, match='not a link'):
        world.setup()


@posix
def test_code_that_others_can_change_is_refused(tmp_path):
    root = tmp_path / 'release'
    (root / 'src').mkdir(parents=True)
    file = root / 'src' / 'a.py'
    file.write_text('')
    for path, mode in ((tmp_path, 0o700), (root, 0o755), (root / 'src', 0o755), (file, 0o644)):
        path.chmod(mode)
    hub_setup.check_source(root)
    for path, mode in ((file, 0o664), (root / 'src', 0o757), (root, 0o775), (tmp_path, 0o777)):
        before = path.stat().st_mode & 0o777
        path.chmod(mode)
        with pytest.raises(hub_setup.SetupError, match='Other users can change'):
            hub_setup.check_source(root)
        path.chmod(before)
    # Like /tmp: others can add files, but not replace this folder.
    tmp_path.chmod(0o1777)
    hub_setup.check_source(root)


@posix
def test_root_is_refused(monkeypatch):
    monkeypatch.setattr(hub_setup.os, 'geteuid', lambda: 0)
    with pytest.raises(hub_setup.SetupError, match='root'):
        hub_setup.check_account()


@posix
def test_the_account_warnings(tmp_path, monkeypatch):
    monkeypatch.setattr(command.os, 'access', lambda *_: False)
    monkeypatch.setattr(command.os, 'geteuid', lambda: 1000)

    def sudo(status):
        return lambda *_, **__: SimpleNamespace(returncode=status)
    assert command.account_warnings(tmp_path, run=sudo(1)) == []
    (tmp_path / '.claude').mkdir()
    monkeypatch.setattr(command.os, 'access', lambda *_: True)
    found = ' '.join(command.account_warnings(tmp_path, run=sudo(0)))
    assert '.claude' in found and 'sudo' in found and 'Docker' in found

    def none(*_, **__):
        raise FileNotFoundError
    assert 'sudo' not in ' '.join(command.account_warnings(tmp_path, run=none))


def test_the_service_file_quotes_paths(tmp_path):
    text = command.unit(Path('/home/a b/current/aot'), Path('/srv/100%/$x"'), port=8790, user='aot-hub', pi=Path('/home/a b/.pi'))
    assert 'User=aot-hub\n' in text
    if os.name != 'nt':  # Windows has other paths, and no systemd.
        assert '"/home/a b/current/aot" hub serve --port 8790' in text and 'ReadWritePaths="/srv/100%%/$x\\"" "-/home/a b/.pi"\n' in text
        assert '--directory "/srv/100%%/$$x\\""' in text and 'ReadWritePaths="/srv/100%%/$x\\""' in text
    with pytest.raises(HubError):
        command.unit(Path('/a'), Path('/b\nExecStart=/bad'), port=1, user='x', pi=Path('/p'))


@pytest.mark.skipif(not shutil.which('systemd-analyze'), reason='needs systemd')
def test_systemd_accepts_the_service_file(tmp_path):
    program = tmp_path / 'aot'
    program.write_text('#!/bin/sh\n')
    program.chmod(0o755)
    file = tmp_path / 'aot-hub.service'
    file.write_text(command.unit(program, tmp_path / 'a b', port=8790, user='root', pi=tmp_path / '.pi'))
    done = subprocess.run(['systemd-analyze', 'verify', str(file)], capture_output=True, text=True, timeout=60)
    assert 'aot-hub.service' not in done.stderr, done.stderr


@pytest.mark.skipif(os.name == 'nt', reason='there is no pwd on Windows')
def test_the_service_names_the_real_user(monkeypatch):
    import pwd
    monkeypatch.setenv('LOGNAME', 'somebody-else')
    assert command._user() == pwd.getpwuid(os.geteuid()).pw_name
