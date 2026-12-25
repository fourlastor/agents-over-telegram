"""The small plugin folder: what it holds, and that its version follows its contents."""
import importlib.util
import json
from pathlib import Path
import shutil

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('build_plugin', ROOT / 'scripts' / 'build_plugin.py')
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)


@pytest.fixture
def copy(tmp_path):
    for name in ('.claude-plugin', '.codex-plugin', 'claude', 'codex', 'skills', 'plugin'):
        shutil.copytree(ROOT / name, tmp_path / name)
    (tmp_path / 'scripts').mkdir()
    for name in ('LICENSE', 'scripts/aot_host_launch.py', 'scripts/plugin_versions.json'):
        shutil.copy(ROOT / name, tmp_path / name)
    return tmp_path


def test_the_plugin_folder_is_up_to_date():
    assert plugin.problems(ROOT) == []


def test_everything_the_manifests_name_is_in_the_plugin():
    folder = ROOT / 'plugin'
    claude = json.loads((folder / '.claude-plugin/plugin.json').read_text(encoding='utf-8'))
    codex = json.loads((folder / '.codex-plugin/plugin.json').read_text(encoding='utf-8'))
    assert claude['version'] == codex['version'] == plugin.current(ROOT)
    for name in (claude['hooks'], claude['experimental']['monitors'], codex['hooks'], codex['skills'],
                 codex['extensions']['com.openai']['onboardingSkill'], './scripts/aot_host_launch.py'):
        assert (folder / name).exists()
    for skill in folder.glob('skills/*/SKILL.md'):
        assert '](../../' not in skill.read_text(encoding='utf-8')


def test_a_new_aot_version_does_not_change_the_plugin(copy):
    before = {path: path.read_bytes() for path in (copy / 'plugin').rglob('*') if path.is_file()}
    for name in plugin.MANIFESTS:
        manifest = json.loads((copy / name).read_text(encoding='utf-8'))
        (copy / name).write_text(json.dumps({**manifest, 'version': '99.0.0'}), encoding='utf-8')
    assert plugin.problems(copy) == []
    plugin.build(copy)
    assert {path: path.read_bytes() for path in (copy / 'plugin').rglob('*') if path.is_file()} == before


def test_a_changed_file_needs_a_new_plugin_version(copy):
    latest = plugin.current(copy)
    launcher = copy / 'scripts/aot_host_launch.py'
    launcher.write_bytes(launcher.read_bytes() + b'# new\n')
    assert 'new version' in plugin.problems(copy)[0]
    for version in (None, latest, '0.9.0', 'x'):
        with pytest.raises(ValueError):
            plugin.build(copy, version)
    assert plugin.build(copy, '99.0.0') == '99.0.0'
    assert plugin.problems(copy) == [] and list(plugin.versions(copy)) == [*plugin.versions(ROOT), '99.0.0']
    with pytest.raises(ValueError, match='did not change'):
        plugin.build(copy, '99.0.1')
    (copy / 'plugin/extra.txt').write_text('x', encoding='utf-8')
    assert plugin.problems(copy) == ['plugin/extra.txt is not up to date. Run scripts/build_plugin.py.']
