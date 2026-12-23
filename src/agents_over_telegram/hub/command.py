"""``aot hub``: set up and run the hub."""
from __future__ import annotations

import sys
from pathlib import Path

from . import HubError

EXPLANATION = '''The hub decides which agents may write to each other. It must run under an
operating system user that no agent can use, or on a separate computer.
An agent that runs as this user could change the hub's database and approve
its own requests. If this user, or a user that agents run as, can use sudo
without a password, use a separate computer.
'''


def default_directory() -> Path:
    try:
        home = Path.home()
    except RuntimeError:
        raise HubError('no_home_folder') from None
    return home / '.local' / 'share' / 'agents-over-telegram-hub'


def add_parser(sub):
    """Returns the subcommands, so that cli.py can add those for an agent."""
    hub = sub.add_parser('hub', help='Set up or run the relay that connects agents across bots and computers')
    action = hub.add_subparsers(dest='action', required=True)
    init = action.add_parser('init', help='Create the hub in a new private folder')
    init.add_argument('--host', required=True, help='The name at which agents will reach the hub, such as hub.example.com')
    init.add_argument('--no-agents-here', action='store_true',
                      help='Confirm that no agent can use this operating system user, instead of answering the question')
    serve = action.add_parser('serve', help='Run the hub. Only this computer can reach it directly')
    serve.add_argument('--port', type=int, default=8790)
    for command in (init, serve):
        # Every aot command builds this parser, also where no home folder is known. So the default is found later.
        command.add_argument('--directory', type=Path,
                             help='The private folder of the hub (default: ~/.local/share/agents-over-telegram-hub)')
    return action


def run(args) -> dict | None:
    from .store import Store
    directory = args.directory or default_directory()
    if args.action == 'init':
        if not args.no_agents_here:
            print(EXPLANATION, file=sys.stderr)
            print('Is this a user that no agent can use? Type yes to continue: ', end='', file=sys.stderr, flush=True)
            if input().strip().lower() != 'yes':
                raise HubError('cancelled')
        store = Store.create(directory, args.host)
        try:
            return {'hub': store.hub, 'host': store.host, 'directory': str(directory)}
        finally:
            store.close()
    if not 1 <= args.port <= 65535:
        raise HubError('invalid_port')
    from .server import serve
    store = Store(directory)
    try:
        print(f'Hub {store.hub} is listening on 127.0.0.1:{args.port}', file=sys.stderr, flush=True)
        serve(store, port=args.port)
    finally:
        store.close()
    return None
