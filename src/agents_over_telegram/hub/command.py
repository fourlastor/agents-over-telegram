"""``aot hub``: set up and run the hub."""
from __future__ import annotations

import getpass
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
    action.add_parser('bot', help="Connect the hub's own Telegram bot. The token is asked for, or read from a pipe")
    invite = action.add_parser('invite', help='Print a link that connects one person to the hub. It works once')
    invite.add_argument('--name', required=True, help='The name of the person, as others will see it')
    invite.add_argument('--project', required=True, help='The name of the project')
    invite.add_argument('--operator', action='store_true',
                        help='This person runs the hub and confirms other people. A new project is created')
    action.add_parser('backup', help='Copy the database now. The running hub does this once a day')
    restore = action.add_parser('restore', help='Go back to a backup. The hub must be stopped')
    restore.add_argument('file', type=Path, help='The backup, from the folder "backups" of the hub')
    review = action.add_parser('review', help='After a restore: show who has access, and let the agents in again')
    review.add_argument('--remove', metavar='AGENT', help='Remove this agent. It cannot be undone')
    review.add_argument('--accept', action='store_true', help='Everything is correct: accept the agents again')
    for command in (init, serve, action.choices['backup'], restore, review, action.choices['bot'], invite):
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
    if args.action in ('bot', 'invite'):
        return _with_bot(args, directory)
    if args.action in ('backup', 'restore', 'review'):
        return _with_backup(args, directory)
    if not 1 <= args.port <= 65535:
        raise HubError('invalid_port')
    from .backup import alone
    from .server import serve
    # First the database, so that a wrong folder is not created only for the lock.
    store = Store(directory)
    try:
        with alone(directory):
            if store.in_review():
                print('A backup was restored, so no agent is accepted yet. Run: aot hub review', file=sys.stderr)
            bot = _load_bot(store, directory)
            if bot is None:
                print('The hub has no Telegram bot yet, so nobody can join. Run: aot hub bot', file=sys.stderr)
            print(f'Hub {store.hub} is listening on 127.0.0.1:{args.port}', file=sys.stderr, flush=True)
            serve(store, port=args.port, bot=bot)
    finally:
        store.close()
    return None


def _with_backup(args, directory) -> dict:
    import time
    from . import backup
    from .store import OPERATOR, Store
    if args.action == 'restore':
        with backup.alone(directory):
            return {**backup.restore(directory, args.file, time.time()),
                    'next_step': 'No agent is accepted yet. Compare with the changes after the backup, then run: '
                                 'aot hub review'}
    store = Store(directory)
    try:
        if args.action == 'backup':
            return {'backup': str(backup.make(directory, time.time()))}
        if args.remove:
            store.remove_agent(backup.agent_named(store, args.remove), by=OPERATOR)
        if args.accept:
            backup.accept(store)
        value = backup.review(store)
        if value['waits_for_review']:
            value['next_step'] = ('Check every person, agent, coordinator and pause. Remove a wrong agent with --remove NAME. '
                                  'When everything is correct, run: aot hub review --accept')
        return value
    finally:
        store.close()


def _transport(token):
    from ..transport import TelegramTransport
    return TelegramTransport(token)


def _load_bot(store, directory):
    from ..credentials import CredentialError
    from .bot import Bot, load
    try:
        saved = load(directory)
    except CredentialError:
        raise HubError('invalid_bot_file') from None
    return Bot(store, _transport(saved['token']), bot_id=saved['id'], username=saved['username']) if saved else None


def _with_bot(args, directory) -> dict:
    from ..credentials import CredentialError
    from ..transport import TransportError
    from . import bot, people
    from .store import Store
    store = Store(directory)
    try:
        if args.action == 'bot':
            token = getpass.getpass('Token of the new bot, from BotFather: ') if sys.stdin.isatty() else sys.stdin.read(4096)
            try:
                return {**bot.save_token(directory, token, _transport),
                        'next_step': 'Start the hub again if it is running. Then link yourself: '
                                     'aot hub invite --operator --name YOUR-NAME --project PROJECT'}
            except CredentialError:
                raise HubError('invalid_bot_token') from None
            except TransportError as error:
                raise HubError('bot_not_accepted' if error.code in (401, 404) else 'telegram_unavailable') from None
        saved = _load_bot(store, directory)
        if saved is None:
            raise HubError('no_bot')
        code = people.invite(store, args.name, args.project, operator=args.operator)
        return {'link': bot.link(saved.username, code), 'expires_in_hours': people.INVITATION_SECONDS // 3600,
                'next_step': 'The person opens this link in Telegram and presses Start. Send it only to them.'}
    finally:
        store.close()
