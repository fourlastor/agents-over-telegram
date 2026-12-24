#!/usr/bin/env python3
"""Install or update the hub's own runtime (issue #186). Run it as the hub's operating system user.

It installs exactly the release that this file belongs to. The hub starts
through the link ``current``, which moves only after the new runtime has
opened the hub's database. To go back, run this file from the older release.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bootstrap_runtime import BootstrapError, bootstrap  # noqa: E402

LINK = "current"
TIMEOUT = 300


class SetupError(ValueError):
    """What the operator must change. It contains no secret."""


def check_account() -> None:
    if os.name != "posix":
        raise SetupError("The hub's own runtime needs Linux or macOS.")
    if os.geteuid() == 0:
        raise SetupError("Do not run this as root. Run it as the operating system user of the hub, for example with "
                         "sudo -u aot-hub -H.")


def check_source(root: Path) -> None:
    """Another user, for example one that agents run as, must not be able to change the code that is installed."""
    trusted = {0, os.geteuid()}
    for path in (root, *root.parents):
        info = path.stat()
        # In a folder like /tmp, others can write, but they cannot replace the files of this user.
        shared = info.st_mode & 0o022 and not (info.st_mode & stat.S_ISVTX and path != root)
        if info.st_uid not in trusted or shared:
            raise SetupError(f"Other users can change {path}. Download the release into the home folder of the hub's user.")
    for directory, _, names in os.walk(root):
        for path in (Path(directory), *(Path(directory) / name for name in names)):
            info = path.lstat()
            if info.st_uid not in trusted or (not stat.S_ISLNK(info.st_mode) and info.st_mode & 0o022):
                raise SetupError(f"Other users can change {path}. Download the release again as the hub's user, with umask 022.")


def run(program: Path, *arguments: str) -> dict:
    try:
        done = subprocess.run([str(program), "hub", *arguments], capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        raise SetupError(f"This program did not run: {program} hub {arguments[0]}") from None
    if done.returncode:
        raise SetupError(f"\"aot hub {arguments[0]}\" failed: {(done.stderr or done.stdout).strip()[-500:]}")
    return json.loads(done.stdout)


def switch(link: Path, target: Path) -> None:
    """Move the link in one step, so that it always points to a complete runtime."""
    new = link.with_name(link.name + ".new")
    new.unlink(missing_ok=True)
    new.symlink_to(target)
    os.replace(new, link)


def setup(root: Path, home: Path, directory: Path, **options) -> dict:
    link = home / LINK
    if link.exists() and not link.is_symlink():
        raise SetupError(f"{link} exists and is not a link. Move it away first.")
    before = os.readlink(link) if link.is_symlink() else None
    made = bootstrap(root, home / "runtimes", **options)
    program = Path(made["executable"])
    result = {"version": made["version"], "runtime": made["runtime_dir"], "program": str(link / program.name)}
    exists = (directory / "hub.sqlite3").exists()
    if exists:
        folder = ("--directory", str(directory))
        # The old runtime makes the copy, because it certainly knows this database.
        old = link / program.name
        result["backup"] = run(old if old.exists() else program, "backup", *folder)["backup"]
        # Only reads. A release that cannot open the database stops here, and the hub keeps its old runtime.
        run(program, "review", *folder)
    switch(link, program.parent)
    changed = before != str(program.parent)
    result["changed"] = changed
    if not exists:
        result["next_step"] = f"Create the hub: {link / program.name} hub init --host NAME"
    elif changed:
        result["next_step"] = "Restart the hub, for example: sudo systemctl restart aot-hub"
    else:
        result["next_step"] = "This release was already in use. Nothing must be done."
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--home", type=Path, help="Where the runtimes go (default: the home folder of this user)")
    parser.add_argument("--directory", type=Path, help="The hub's data (default: ~/.local/share/agents-over-telegram-hub)")
    parser.add_argument("--offline", action="store_true", help="Install without a network, from the cache of uv")
    args = parser.parse_args()
    try:
        check_account()
        root = Path(__file__).resolve().parents[1]
        check_source(root)
        result = setup(root, (args.home or Path.home()).absolute(),
                       (args.directory or Path.home() / ".local/share/agents-over-telegram-hub").absolute(), offline=args.offline)
    except (SetupError, BootstrapError) as error:
        print(json.dumps({"status": "error", "message": str(error)}), file=sys.stderr)
        return 2
    except OSError as error:
        print(json.dumps({"status": "error", "message": f"A file operation failed: {error.strerror}"}), file=sys.stderr)
        return 2
    print(json.dumps({"status": "ready", **result}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
