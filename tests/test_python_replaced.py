"""A running process notices when the Python install it started on is removed or replaced."""
import os

from agents_over_telegram import compat


def test_this_process_python_is_in_place():
    assert compat.python_replaced() is False


def test_a_removed_install_counts_as_replaced(tmp_path):
    old = tmp_path / '3.15.2' / 'lib'
    old.mkdir(parents=True)
    identity = (str(old), compat._stdlib_identity(str(old)))
    assert compat.python_replaced(identity) is False
    old.rmdir()
    assert compat.python_replaced(identity) is True


def test_a_new_install_at_the_same_path_counts_as_replaced(tmp_path):
    lib = tmp_path / 'lib'
    lib.mkdir()
    identity = (str(lib), compat._stdlib_identity(str(lib)))
    keep = tmp_path / 'keep'
    keep.mkdir()  # keeps the old inode number from being reused at once
    os.rename(lib, tmp_path / 'old-lib')
    lib.mkdir()
    assert compat.python_replaced(identity) is True


def test_an_unknown_install_is_never_reported_as_replaced():
    assert compat.python_replaced((None, None)) is False
    assert compat.python_replaced(('/somewhere', None)) is False
