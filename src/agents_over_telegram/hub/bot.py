"""The hub's Telegram bot: the only place where an owner can give access (issue #185).

It answers only in private chats, and only to linked accounts. In a group it
does nothing but post summaries, when the lead of a project wants that. It runs inside
``aot hub serve``. One thread reads Telegram, and another one tells owners
what the hub has to say.
"""
from __future__ import annotations

import html
import logging
import re
import threading
from dataclasses import dataclass, field

from ..credentials import CredentialError, read_private_json, validate_token, write_private_json
from ..transport import TransportError, UnknownSend
from . import HubError, dashboard, people, updates
from .pages import left
from .pi import REASONS
from .store import SETTINGS, Store

LOG = logging.getLogger(__name__)
FILE = 'bot.json'
POLL_SECONDS = 20
LOOK_SECONDS = 1.0
BACKOFF, BACKOFF_MAX = 2.0, 60.0
STOP_SECONDS = 2.0
MAX_BUTTONS = 30
MAX_LIST = 3000  # Characters. A message has at most 4,096, and a list is not alone in it.
COMMANDS = {
    'agent': 'Add an agent',
    'agents': 'Your agents, and requests that wait for you',
    'rename': 'Give an agent another name',
    'exchanges': 'Pause or resume an exchange between agents',
    'coordinators': 'Choose coordinators and their backups',
    'updates': 'Choose how often a summary comes, and where',
    'dashboard': 'Open the dashboard in a browser',
    'invite': 'Invite a person, or cancel an invitation (operators only)',
    'settings': 'Choose the AI model for summaries (operators only)',
    'project': 'Create or remove a project (operators only)',
    'people': 'Show who is in a project, or remove a person (operators only)',
    'help': 'What this bot can do',
}
FOR_OPERATORS = {'invite', 'settings', 'project', 'people'}
_LINK = re.compile(r'[A-Za-z0-9_-]{16,64}')
_PRESS = re.compile(r'([A-Za-z0-9_-]{16}):([0-9]{1,5}|more|cancel)')

_PROBLEMS = {
    'request_closed': 'This request is already over.',
    'unknown_request': 'This request no longer exists.',
    'unknown_agent': 'This agent no longer exists.',
    'not_allowed': 'You may not do this.',
    'name_taken': 'Another agent has this name, or had it before. Choose another one.',
    'invalid_name': 'A name has 1 to 63 lowercase letters, digits and hyphens.',
    'invalid_role': 'One of these agents can no longer have this role.',
    'project_lead': 'The lead of a project cannot be removed from it.',
    'unknown_user': 'This person is no longer in the project.',
    'hub_in_review': 'The hub was restored from a backup. The dashboard opens again when the operator has finished the review.',
    'unknown_project': 'This project no longer exists, or you cannot change it.',
    'test_is_running': 'The hub is still testing another model. Try again in a few minutes.',
    'pi_not_found': 'Summaries need the program Pi, and the hub does not have it yet. /settings can install it.',
    'pi_not_supported': "Pi has no build for the hub's computer.",
    'pi_not_working': "Pi is installed on the hub's computer, but it did not answer with its list of models.",
    'group_taken': 'Another project sends its summaries to this group. A group can have only one project.',
    'operator_needed': 'The hub needs a linked operator first.',
    'invalid_user': 'A name has 1 to 100 characters, on one line.',
    'too_many_projects': f'At most {people.MAX_PROJECTS} projects at once.',
    'invitation_opened': 'Somebody opened this link in the meantime. Answer the question about it: write /invite to see it again.',
}


@dataclass
class Screen:
    """A message with buttons. ``details`` and the buttons' values are stored, and never sent to Telegram."""

    text: str
    kind: str = ''
    details: dict = field(default_factory=dict)
    buttons: list = field(default_factory=list)  # (label, value), one in each row
    html: bool = False
    # What a Cancel button leaves. Without a text there is no such button: the message has a "no" of its own, or it only reports.
    cancel: str | None = 'Cancelled. Nothing was changed.'
    start: int = 0  # The first button to show.
    always: int = 0  # So many buttons at the end are on every page.
    back: str = 'Cancel'  # The label of that button. It is Close when there is nothing to cancel.


# --- The token ----------------------------------------------------------------

def save_token(directory, token: str, transport_for) -> dict:
    """Check a new bot token with Telegram, and store it in the hub's private folder."""
    transport = transport_for(validate_token(token.strip()))
    me = transport.get_me()
    if transport.get_webhook_info()['url']:
        raise HubError('bot_has_webhook')
    path = directory / FILE
    write_private_json(path, {'token': token.strip(), 'id': me['id'], 'username': me['username']},
                       overwrite=path.exists())
    return {'bot': me['username']}


def load(directory) -> dict | None:
    path = directory / FILE
    if not path.exists() and not path.is_symlink():
        return None
    value = read_private_json(path)
    if not isinstance(value.get('username'), str) or type(value.get('id')) is not int:
        raise CredentialError('invalid_credentials')
    validate_token(value.get('token'))
    return value


# What Telegram calls the bot while it is in a group.
_IN_GROUP = ('member', 'administrator', 'restricted')


def _plain(name) -> str:
    """The name of a group, on one line."""
    return ' '.join(''.join(c if c.isprintable() and c != '"' else ' ' for c in str(name or '')).split())[:64] or 'without a name'


def link(username: str, code: str) -> str:
    return f'https://t.me/{username}?start={code}'


# --- The bot ------------------------------------------------------------------

def _account(sender: dict) -> str:
    """How Telegram describes a person, with one value on each line. A stranger chose the name, so it comes last."""
    name = ''.join(c if c.isprintable() and c not in '"' else ' '
                   for c in f"{sender.get('first_name') or ''} {sender.get('last_name') or ''}")
    username = re.sub('[^A-Za-z0-9_]', '', str(sender.get('username') or ''))[:32]
    return (f"Telegram ID: {sender['id']}\nUsername: {'@' + username if username else 'none'}\n"
            f"Name in Telegram: {' '.join(name.split())[:64] or 'none'}")


class Bot:
    def __init__(self, store: Store, transport, *, bot_id: int, username: str):
        self.store, self.transport = store, transport
        self.bot_id, self.username = bot_id, username
        store.bot_id = bot_id
        self.chooser = updates.Chooser(store)  # ``serve`` gives it the one of the dashboard.
        self.closing = threading.Event()
        self.failed_until: dict[int, float] = {}
        self.told: dict[int, set[int]] = {}
        self.has_commands = False
        self.threads = [threading.Thread(target=self._repeat, args=(step, pause), name=f'aot-hub-bot-{name}', daemon=True)
                        for name, step, pause in (('read', self.read, 0.0), ('tell', self.tell, LOOK_SECONDS))]

    def start(self) -> None:
        for thread in self.threads:
            thread.start()

    def stop(self) -> None:
        self.closing.set()
        for thread in self.threads:
            if thread.ident:
                thread.join(STOP_SECONDS)

    def _repeat(self, step, pause):
        failures = 0
        while not self.closing.is_set():
            try:
                step()
                failures, wait = 0, pause
            except Exception as error:
                failures += 1
                wait = max(getattr(error, 'retry_after', None) or 0, min(BACKOFF_MAX, BACKOFF * 2 ** min(failures - 1, 8)))
                if failures in (1, 10):
                    # Only the kind of error: its text could contain a token or a name.
                    LOG.error('the hub bot failed: %s', getattr(error, 'code', type(error).__name__))
            self.closing.wait(wait)

    # --- Reading ---

    def read(self, timeout: int = POLL_SECONDS) -> None:
        if not self.has_commands:
            self.transport.set_my_commands([{'command': name, 'description': text} for name, text in COMMANDS.items()],
                                           {'type': 'all_private_chats'})
            self.has_commands = True
        with self.store.tx() as db:
            row = db.execute('SELECT next_update FROM bot WHERE id=?', (self.bot_id,)).fetchone()
        for update in self.transport.get_updates(row[0] if row else 0, timeout):
            if self.closing.is_set():
                return
            if type(update.get('update_id')) is not int:
                continue
            try:
                self.handle(update)
            except (HubError, TransportError) as error:
                if isinstance(error, HubError) and error.code in ('storage_busy', 'storage_error'):
                    raise  # Nothing was done, so read the same update again.
                LOG.error('the hub bot could not answer: %s', error.code)
            except (KeyError, TypeError, AttributeError, ValueError) as error:
                LOG.error('the hub bot could not read an update: %s', type(error).__name__)
            with self.store.tx() as db:
                db.execute('INSERT INTO bot(id, next_update) VALUES(?, ?) ON CONFLICT(id) DO UPDATE SET '
                           'next_update=excluded.next_update', (self.bot_id, update['update_id'] + 1))

    def handle(self, update: dict) -> None:
        self._handle(update)
        for kind in ('message', 'callback_query'):  # After it, because /start can link the account.
            sender = (update.get(kind) or {}).get('from') if isinstance(update.get(kind), dict) else None
            if isinstance(sender, dict) and type(sender.get('id')) is int:
                try:
                    people.saw_account(self.store, sender)
                except HubError:
                    # The work is done, and an error here would do it again. The next message brings the name too.
                    pass

    def _handle(self, update: dict) -> None:
        if isinstance(update.get('callback_query'), dict):
            self._pressed(update['callback_query'])
        elif isinstance(update.get('my_chat_member'), dict):
            self._membership(update['my_chat_member'])
        elif isinstance(update.get('message'), dict):
            message = update['message']
            self._moved(message)
            sender, chat = message.get('from') or {}, message.get('chat') or {}
            text = message.get('text')
            # Never a group: other people could read a code there.
            if (chat.get('type') == 'private' and type(sender.get('id')) is int and chat.get('id') == sender['id']
                    and sender.get('is_bot') is not True and isinstance(text, str)):
                self._command(sender, text)
            elif (type(sender.get('id')) is int and sender.get('is_bot') is not True and not message.get('sender_chat')
                  and isinstance(text, str) and text.strip().lower() == f'/updates@{self.username}'.lower()):
                self._asked_in_group(sender['id'], chat)

    def _asked_in_group(self, person: int, chat: dict) -> None:
        """For a group that the bot is in already. The answer goes to the private chat, like after it was added."""
        user = people.linked_user(self.store, person)
        if user is not None and chat.get('type') in ('group', 'supergroup') and type(chat.get('id')) is int:
            self.show(person, self._ask_group(user, chat['id'], _plain(chat.get('title')), added=False))

    def _membership(self, change: dict) -> None:
        """Somebody added the bot to a group, or removed it. Nothing is said in the group, and only a lead is asked."""
        chat, sender = change.get('chat') or {}, change.get('from') or {}
        if chat.get('type') not in ('group', 'supergroup') or type(chat.get('id')) is not int:
            return
        before, now = ((change.get(name) or {}).get('status') in _IN_GROUP for name in ('old_chat_member', 'new_chat_member'))
        if not now:
            try:
                self.transport.get_chat_member(chat['id'], self.bot_id)
            except TransportError as error:
                if error.migrate_to_chat_id is not None:  # The old group only became a supergroup.
                    people.move_group(self.store, chat['id'], error.migrate_to_chat_id)
                    return
            people.lose_group(self.store, chat['id'])
            return
        user = people.linked_user(self.store, sender['id']) if type(sender.get('id')) is int else None
        if not before and user is not None:
            self.show(sender['id'], self._ask_group(user, chat['id'], _plain(chat.get('title'))))

    def _ask_group(self, user, chat: int, title: str, before: str = '', *, added: bool = True) -> Screen:
        projects = [project for project in people.projects_of(self.store, user['id']) if project['lead']]
        start = f'You added me to the group "{title}".' if added else f'You asked about the group "{title}".'
        if not projects:
            return Screen(f'{start} I do nothing there, because only the lead of a project can send its '
                          'summaries to a group.')
        return Screen(
            f'{before}{start} Which project should send its summaries there?\n\nEverybody in the group can '
            'then read them, also people who are not in the project. The summaries stop coming to the private chats of the members. When an '
            'exchange makes no progress, the owners of its agents still get a private message.', 'group', {'chat': chat, 'title': title, 'added': added},
            [(project['name'], {'project': project['id'], 'name': project['name']}) for project in projects])

    def _on_group(self, user, details, project):
        with self.store.tx() as db:
            before = people.group_of(db, project['project']) or {'chat': None}
        chat, title = details['chat'], details['title']
        people.set_group(self.store, project['project'], chat, title, by=user['id'])
        text = f"The summaries of the project {project['name']} will come here."
        try:
            try:
                self.show(chat, text)
            except TransportError as error:
                if error.migrate_to_chat_id is None:
                    raise
                chat = error.migrate_to_chat_id
                people.move_group(self.store, details['chat'], chat)
                self.show(chat, text)
        except TransportError as error:
            people.set_group(self.store, project['project'], **before, by=user['id'])
            if not _is_final(error):
                return self._ask_group(user, chat, title, 'Telegram did not answer, so nothing was changed. Please press the project again.\n\n',
                                       added=details.get('added', True))  # An older question does not have it.
            return ('Nothing was changed, because I could not write in the group. Allow me to send messages there. Then write '
                    f'in the group: /updates@{self.username}')
        return f"The summaries of {project['name']} now go to the group \"{title}\". /updates can change that."

    def _moved(self, message: dict) -> None:
        """Telegram says in the old group and in the new one that a group became a supergroup."""
        chat = (message.get('chat') or {}).get('id')
        old, new = message.get('migrate_from_chat_id', chat), message.get('migrate_to_chat_id', chat)
        if type(old) is int and type(new) is int and old != new:
            people.move_group(self.store, old, new)

    def _command(self, sender: dict, text: str) -> None:
        name, _, rest = text.strip().partition(' ')
        name = name.removeprefix('/').partition('@')[0].lower() if name.startswith('/') else ''
        chat, rest = sender['id'], rest.strip()
        if name == 'start' and rest:
            self._opened(sender, rest)
            return
        user = people.linked_user(self.store, chat)
        if user is None:
            if name == 'start':
                self.show(chat, 'This bot is private. To use it, open the invitation link from the operator of the hub.')
            return  # Strangers get no other answer.
        if name in FOR_OPERATORS and not user['operator']:
            self.show(chat, 'Only an operator of this hub can use this command. /help shows what you can do.')
            return
        action = getattr(self, f'_do_{name}', None) if name in COMMANDS else self._do_help
        try:
            for screen in action(user, rest):
                self.show(chat, screen)
        except HubError as error:
            if error.code in ('storage_busy', 'storage_error'):
                raise
            self.show(chat, _PROBLEMS.get(error.code, 'That did not work.'))

    def show(self, chat: int, screen, *, message_id: int | None = None) -> None:
        """Send a screen, or put it in place of an earlier message."""
        if isinstance(screen, str):
            screen = Screen(screen)
        markup, question = None, None
        if screen.buttons:
            buttons, start, end = screen.buttons, screen.start, screen.start + MAX_BUTTONS
            last = len(buttons) - screen.always
            more = {'more': {'text': screen.text, 'html': screen.html, 'always': screen.always, 'back': screen.back, 'labels': [label for label, _ in buttons],
                             'start': end if end < last else 0}} if last > MAX_BUTTONS else {}
            question = people.ask(self.store, chat, screen.kind,
                                  {**screen.details, **more, 'cancel': screen.cancel, 'values': [value for _, value in buttons]})
            shown = [(label, number) for number, (label, _) in enumerate(buttons)]
            shown = [*shown[start:min(end, last)], *shown[last:]]
            markup = {'inline_keyboard': [[{'text': label[:64], 'callback_data': f'{question}:{number}'}]
                                          for label, number in [*shown, *([('More', 'more')] if more else []),
                                                                *([(screen.back, 'cancel')] if screen.cancel else [])]]}
        mode = 'HTML' if screen.html else None
        if message_id is None:
            result = self.transport.send_message(chat, screen.text, reply_markup=markup, parse_mode=mode)
            message_id = result.get('message_id') if isinstance(result, dict) else None
        else:
            self.transport.edit_message_text(chat, message_id, screen.text, parse_mode=mode, reply_markup=markup)
        if question is not None and type(message_id) is int:
            people.sent(self.store, question, message_id)

    def _pressed(self, query: dict) -> None:
        sender, message = query.get('from') or {}, query.get('message') or {}
        match = _PRESS.fullmatch(str(query.get('data') or ''))
        chat = sender.get('id')
        if type(chat) is not int or (message.get('chat') or {}).get('id') != chat or match is None:
            return
        user = people.linked_user(self.store, chat)
        taken = people.take(self.store, match.group(1), chat) if user else None
        if taken is None:
            self._acknowledge(query, 'This was already answered, or it is too old.')
            return
        kind, details = taken
        try:
            if match.group(2) == 'more':
                more = details['more']
                screen = Screen(more['text'], kind, _without(details), list(zip(more['labels'], details['values'])), more['html'],
                                details.get('cancel'), more['start'], more.get('always', 0), more.get('back', 'Cancel'))
            elif match.group(2) == 'cancel':
                screen = details['cancel']
            elif (number := int(match.group(2))) >= len(details['values']):
                raise HubError('invalid_request')
            else:
                screen = getattr(self, f'_on_{kind}')(user, details, details['values'][number])
        except HubError as error:
            if error.code in ('storage_busy', 'storage_error'):
                # The question is used up. The owner can open it again with a command.
                screen = 'The hub is busy, so nothing was changed. Please try again.'
            else:
                screen = 'Nothing was changed. ' + _PROBLEMS.get(error.code, 'That did not work.')
        self._acknowledge(query, '')
        try:
            self.show(chat, screen, message_id=message.get('message_id'))
        except TransportError:
            self.show(chat, screen)  # The owner must learn the result, also when the old message is gone.

    def _acknowledge(self, query, text) -> None:
        try:
            self.transport.answer_callback_query(query['id'], text)
        except TransportError:
            pass  # Only the small animation on the button.

    # --- Joining the hub ---

    def _opened(self, sender: dict, code: str) -> None:
        chat, account = sender['id'], _account(sender)
        try:
            if not _LINK.fullmatch(code):
                raise HubError('invalid_invitation')
            found = people.open_invitation(self.store, code, chat, account)
        except HubError as error:
            if error.code != 'invalid_invitation':
                raise
            self.show(chat, 'This link is not valid any more. Ask the operator of the hub for a new one.')
            return
        if found['joined']:
            self.show(chat, f"Your account is linked as {found['name']}. You are an operator of this hub, and the project is "
                            f"{found['project']}.\n\n" + self._help(operator=True)
                            + '\n\nThe hub can summarize what the agents write. For that it needs an AI model: choose one with '
                              '/settings.')
            return
        self.show(chat, 'Thank you. The operator of the hub must confirm your account now. You will get a message here.\n\n'
                        'The people and agents of your projects can see your Telegram ID and username.')

    @staticmethod
    def _invitation(row: dict) -> Screen:
        linked = f"\n\nThis account is already linked as {row['linked']}, and keeps this name." if row['linked'] else ''
        return Screen(f"Someone opened your invitation.\n\nInvited: {row['name']}\n{_projects(row['projects'])}\n\n"
                      f"{row['account']}{linked}\n\nCheck the ID or the username, because anyone can "
                      'choose any name. If you confirm, this person can read every message there, also the old ones, and add their own '
                      'agents. If you refuse, the invitation ends.',
                      'invitation', {'invitation': row['hash']}, [(f"Confirm {row['linked'] or row['name']}", True), ('Refuse this account', False)], cancel=None)

    def _tell_invitation_opened(self, notice):
        for row in people.opened_invitations(self.store, notice['invitation']):
            self._show_all(notice, people.operators(self.store, row['projects']), self._invitation(row))

    def _tell_invitation_answered(self, notice):
        self.show(notice['telegram_id'], f"Your account is linked as {notice['name']}. {_projects(notice['project'].split(', '))}."
                                         f"\n\n{self._help()}" if notice['accepted'] else
                  'The operator did not confirm your account.')

    def _on_invitation(self, user, details, accept):
        done = people.confirm_invitation(self.store, details['invitation'], accept=accept, by=user['id'])
        if accept:
            return f"{done['name']} can now use the hub, in: {_listed(done['projects'])}."
        return f"The account was refused. {done['name']} needs a new invitation."

    def _do_invite(self, user, name):
        if not user['operator']:
            raise HubError('not_allowed')
        if not name:
            return [*map(self._invitation, people.opened_invitations(self.store, by=user['id'])), self._sent_invitations(user)]
        projects = [project['name'] for project in people.managed(self.store, user['id'])]
        if not projects:
            return ['You are not in a project yet. Use /project to create one.']
        if len(projects) == 1:
            return [self._invite(user, name, projects)]
        return [self._choose_projects(user, name, [])]

    def _sent_invitations(self, user) -> Screen:
        lines, buttons = [], []
        for row in people.open_invitations(self.store, user['id']):
            lines.append(f"{row['name']}: {_listed(row['projects'], 3)}{', as an operator' if row['operator'] else ''}. The link ends in "
                         f"{left(row['expires'], self.store.clock())}")
            buttons.append((f"Cancel invitation: {row['name']}, {row['project']}", row['hash']))
        return _overview(('Nobody has opened these invitations yet:\n\n' + _short(lines) if lines else 'No invitation is open.')
                         + '\n\nTo invite a person, write the name after the command, for example: /invite Kim', 'sent', buttons)

    def _on_sent(self, user, _details, invitation):
        done = people.cancel_invitation(self.store, invitation, by=user['id'])
        return f"The invitation of {done['name']} was cancelled, and its link does not work any more. {_projects(done['projects'])}."

    def _choose_projects(self, user, name, chosen, pressed=None) -> Screen:
        projects = [project['name'] for project in people.managed(self.store, user['id'])]
        chosen = [project for project in projects if project in chosen]
        ready = [(f"Create the link ({len(chosen)} project{'' if len(chosen) == 1 else 's'})", True)] if chosen else []
        place = projects.index(pressed) if pressed in projects else 0
        full = f' These are {len(chosen)}, and one link cannot have more.' if len(chosen) == people.MAX_PROJECTS else ''
        return Screen(f'Which projects should {name[:100]} join? Press each one, and then create the link.{full}', 'invite',
                      {'name': name, 'chosen': chosen},
                      [*((f"{'✅' if project in chosen else '⬜'} {project}", project) for project in projects), *ready],
                      start=place - place % MAX_BUTTONS, always=len(ready))

    def _on_invite(self, user, details, pressed):
        chosen = details.get('chosen', [])
        if pressed is True:
            return self._invite(user, details['name'], chosen)
        if pressed not in [project['name'] for project in people.managed(self.store, user['id'])]:
            raise HubError('not_allowed')
        if pressed in chosen:
            chosen = [project for project in chosen if project != pressed]
        elif len(chosen) < people.MAX_PROJECTS:
            chosen = [*chosen, pressed]
        return self._choose_projects(user, details['name'], chosen, pressed)

    def _invite(self, user, name, projects) -> Screen:
        code = people.invite(self.store, name, projects, by=user['id'])
        return Screen(f'Send this link to {name}. It works once, for 24 hours. {_projects(projects)}.\n\n'
                      f'{link(self.username, code)}\n\nWhen it is opened, you get a message here and confirm the account. To cancel an '
                      'invitation, write /invite.')

    # --- Projects and people ---

    def _do_project(self, user, name):
        if not user['operator']:
            raise HubError('not_allowed')
        if not name:
            mine = people.projects_of(self.store, user['id'])
            return [Screen(f"Your projects: {_listed([project['name'] for project in mine])}.\n\nTo create one, write its name "
                           'after the command, for example: /project website', 'project', {},
                           [(project['name'], {'project': project['id'], 'name': project['name']}) for project in mine])]
        try:
            self.store.add_project(name, user['id'], by=user['id'])
        except HubError as error:
            problem = {'invalid_name': 'A project name has 1 to 63 lowercase letters, digits and hyphens.',
                       'name_taken': 'This hub already has a project with this name.'}.get(error.code)
            if problem is None:
                raise
            return [problem]
        return [f'The project {name} is ready, and you lead it. Nobody else is in it yet. Use /invite to add a person, also '
                'one who already uses this hub.']

    def _on_project(self, user, _details, project):
        mine = {found['id']: found for found in people.projects_of(self.store, user['id'])}
        if project['project'] not in mine:
            raise HubError('unknown_project')
        members, agents, messages = people.size_of(self.store, project['project'])
        choices = [('Choose the AI model', 'model'), ('How often summaries come', 'hours'), ('People', 'people')]
        return Screen(f"Project {project['name']}\n\nPeople, with you: {members}\nAgents: {agents}\nMessages: {messages}\n"
                      + self._plan_text(project['project']), 'manage', project,
                      choices + ([('Remove the project', 'remove')] if mine[project['project']]['lead'] else []))

    def _on_manage(self, user, details, what):
        project = _without(details)
        if what == 'remove':
            return self._ask_remove_project(user, project)
        if what == 'people':
            return self._on_people(user, {}, {'id': project['project']})
        return self._providers(user, project) if what == 'model' else self._ask_hours(user, project)

    def _ask_remove_project(self, user, project):
        if project['project'] not in [mine['id'] for mine in people.projects_of(self.store, user['id']) if mine['lead']]:
            raise HubError('unknown_project')
        members, agents, messages = people.size_of(self.store, project['project'])
        return Screen(f"Remove the project {project['name']}?\n\nPeople, with you: {members}\nAgents: {agents}\nMessages: "
                      f'{messages}\n\nAll its agents and messages are removed at once, and nobody can open it any more. This '
                      'cannot be undone, and no other agent can get the names of these agents. Backups keep the messages for up '
                      'to 7 more days.', 'remove_project', project, [(f"Remove {project['name']}", True), ('Cancel', False)], cancel=None)

    def _on_remove_project(self, user, details, remove):
        if not remove:
            return f"The project {details['name']} was not removed."
        agents = self.store.remove_project(details['project'], by=user['id'])
        return f"The project {details['name']} was removed. Removed agents: {_listed(agents)}."

    def _do_people(self, user, _rest):
        if not user['operator']:
            raise HubError('not_allowed')
        projects = people.projects_of(self.store, user['id'])
        if not projects:
            return ['You are not in a project yet.']
        if len(projects) == 1:
            return [self._people(projects[0])]
        lines = [f"{project['name']}: " + _listed(['you' if person['id'] == user['id'] else person['name'] for person in
                                                  people.members_of(self.store, project['id'])], 5) for project in projects]
        return [_overview(f'People by project:\n\n{_short(lines)}', 'people',
                          [(project['name'], {'id': project['id']}) for project in projects], 'Which project?')]

    def _on_people(self, user, _details, choice):
        for project in people.projects_of(self.store, user['id']):
            if project['id'] == choice['id']:
                return self._people(project)
        raise HubError('unknown_project')

    def _people(self, project) -> Screen:
        lines, buttons = [], []
        for person in people.members_of(self.store, project['id']):
            count = len(people.agents_of(self.store, person['id'], project['id']))
            lines.append(f"{person['name']}{' (lead)' if person['lead'] else ''}: {count} agent{'' if count == 1 else 's'}")
            if not person['lead']:
                buttons.append((f"Remove {person['name']}", {'user': person['id'], 'name': person['name'], 'project':
                                                             project['id'], 'project_name': project['name']}))
        return _overview(f"People in {project['name']}:\n\n{_short(lines)}", 'person', buttons)

    def _on_person(self, user, _details, person):
        members = {row['id']: row for row in people.members_of(self.store, person['project'])}
        if user['id'] not in members:
            raise HubError('not_allowed')
        found = members.get(person['user'])
        if found is None:
            raise HubError('unknown_user')
        agents = [agent['name'] for agent in people.agents_of(self.store, person['user'], person['project'])]
        return Screen(f"Remove {person['name']} from {person['project_name']}?\n\nTelegram ID: {found['telegram_id']}\n"
                      f"Agents: {_listed(agents)}\n\nAll their agents in this project are removed at once. "
                      'This cannot be undone, and no other agent can get these names. They can no longer read the project '
                      'on the dashboard. The messages stay. You can invite the person again later.',
                      'remove_person', person, [(f"Remove {person['name']}", True), ('Cancel', False)], cancel=None)

    def _on_remove_person(self, user, details, remove):
        if not remove:
            return f"{details['name']} was not removed."
        agents = self.store.remove_member(details['project'], details['user'], by=user['id'])
        return (f"{details['name']} was removed from {details['project_name']}. "
                f"Removed agents: {_listed(agents)}.")

    def _tell_access_wanted(self, notice):
        chat = self._telegram_of(notice['by'])
        with self.store.tx() as db:
            person = db.execute('SELECT * FROM users WHERE id=?', (notice['user'],)).fetchone()
        there = {project['id'] for project in people.projects_of(self.store, notice['user'])}
        projects = [project for project in people.managed(self.store, notice['by'])
                    if project['id'] in notice['projects'] and project['id'] not in there]
        if chat is None or person is None or not projects:
            return
        names = [project['name'] for project in projects]
        self.show(chat, Screen(f"You asked for this on the dashboard.\n\nAdd {person['name']} to more projects?\n{_projects(names)}\n"
                               f"Telegram ID: {person['telegram_id']}\n\nThey can then read every message there, also the old ones, and add "
                               'their own agents.', 'give', {'user': person['id'], 'name': person['name'],
                                                             'projects': [project['id'] for project in projects]},
                               [(f"Add {person['name']}", True)]))

    def _on_give(self, user, details, _yes):
        names = people.give(self.store, details['user'], details['projects'], by=user['id'])
        return f"{details['name']} was added. {_projects(names)}."

    def _tell_access_given(self, notice):
        chat = self._telegram_of(notice['user'])
        names = [project['name'] for project in people.projects_of(self.store, notice['user']) if project['id'] in notice['projects']]
        if chat is not None and names:
            self.show(chat, f'An operator added you to more projects. {_projects(names)}.\n\nUse /agent to add an agent.')

    def _tell_member_removed(self, notice):
        chat = self._telegram_of(notice['user'])
        back = any(row['id'] == notice['project_id'] for row in people.projects_of(self.store, notice['user']))
        if chat is not None and not back:  # A late notice must not confuse a person who was invited again.
            self.show(chat, f"You are no longer in the project {notice['project']}. Your agents in it were removed from this hub.")

    # --- Agents ---

    def _do_agent(self, user, _rest):
        projects = people.projects_of(self.store, user['id'])
        if not projects:
            return ['You are not in a project yet.']
        if len(projects) == 1:
            return [self._on_code(user, {}, projects[0]['name'])]
        return [Screen('In which project should the new agent work?', 'code', {},
                       [(project['name'], project['name']) for project in projects])]

    def _on_code(self, user, _details, project):
        code = self.store.setup_code(user['id'])
        command = (f'aot hub join --name NAME --url {self.store.url} --hub {self.store.hub} '
                   f'--project {project} --code {code}')
        return Screen('Give this command to your agent. NAME is the name that others will see: lowercase letters, '
                      f'digits and hyphens.\n\n<code>{html.escape(command)}</code>\n\nThe code works once, for 10 minutes. '
                      'You then get a request here, and only you can approve it. More agents on the same computer '
                      'need only: <code>aot hub join --name NAME</code>', html=True)

    def _request(self, wanted: str) -> Screen | None:
        request = self.store.open_request(wanted)
        if request['status'] != 'waiting' or not request['ready']:
            return None
        if request['emoji']:
            shown, same = f"Emoji: {request['emoji']}", 'the same four emoji in the same order'
        else:  # An agent from before version 0.17.0.
            shown, same = f"Key fingerprint: {request['fingerprint']}", 'the same fingerprint'
        with self.store.tx() as db:
            limits = {name: self.store.setting(db, name) for name in SETTINGS}
        return Screen(
            f"A new agent wants to join.\n\nName: {request['name']}\nProject: {request['project_name']}\n"
            f'{shown}\n\n'
            'If you approve it, it can write to your other agents in this project. Agents of other people can be reached '
            'only through coordinators.\n'
            f"Limits: {limits['agent_hour']} messages per hour in total, {limits['pair_hour']} per hour to one agent, "
            f"{limits['pair_day']} per day between two agents.\n\n"
            f'Approve it only if your agent shows {same}.',
            'request', {'request': wanted, 'name': request['name']}, [('Approve', True), ('Decline', False)], cancel=None)

    def _on_request(self, user, details, approve):
        self.store.answer_request(details['request'], approve=approve, by=user['id'])
        return f"{details['name']} {'can now use the hub.' if approve else 'was declined.'}"

    def _do_agents(self, user, _rest):
        """Short steps: a project, an agent, and what to do with it. A step with only one answer is skipped."""
        screens = [screen for wanted in people.waiting_requests(self.store, user['id'])
                   if (screen := self._request(wanted)) is not None]
        projects = {}
        for agent in self._changeable(user):
            projects.setdefault(agent['project'], []).append(agent)
        if len(projects) == 1:
            screens.append(self._on_agents(user, {}, *projects))
        elif projects:
            lines = [f'{name}: ' + _listed([_labelled(agent, offline=True) for agent in projects[name]], 5) for name in sorted(projects)]
            screens.append(_overview(f'Agents by project:\n\n{_short(lines)}', 'agents', [(name, name) for name in sorted(projects)],
                                     'Which project?'))
        return screens or ['You have no agents on this hub. Use /agent to add one.']

    def _changeable(self, user) -> list[dict]:
        """The agents that this person can rename and remove, their own first."""
        return [*people.agents_of(self.store, user['id']), *people.others_agents(self.store, user['id'])]

    def _on_agents(self, user, _details, project):
        agents = [agent for agent in self._changeable(user) if agent['project'] == project]
        if not agents:
            return f'You have no agents in {project} any more.'
        if len(agents) == 1:
            return self._on_agent(user, {}, agents[0])
        lines = [f"{_labelled(agent)}: {'online' if agent['online'] else 'offline'}" for agent in agents]
        return _overview(f'Agents in {project}:\n\n{_short(lines)}', 'agent',
                         [(agent['name'], {'id': agent['id']}) for agent in agents], 'Which agent?')

    def _on_agent(self, user, _details, choice):
        agent = next((agent for agent in self._changeable(user) if agent['id'] == choice['id']), None)
        if agent is None:
            raise HubError('unknown_agent')
        return _overview(f"{agent['name']}\n\nProject: {agent['project']}\nOwner: {agent.get('owner', 'you')}\n"
                         f"Now: {'online' if agent['online'] else 'offline'}", 'change_agent',
                         [('Rename', 'rename'), ('Remove', 'remove')],
                         details={name: agent[name] for name in ('id', 'name', 'owner') if name in agent})

    def _on_change_agent(self, _user, details, what):
        agent = _without(details)
        if what == 'rename':
            return Screen(f"To rename {html.escape(agent['name'])}, send me this with the new name at the end:\n\n"
                          f"<code>/rename {html.escape(agent['name'])} new-name</code>", html=True)
        owner = f"It belongs to {agent['owner']}, who gets a message about this. " if 'owner' in agent else ''
        return Screen(f"Remove {agent['name']}?\n\n{owner}It can no longer send or receive messages. Messages that nobody has "
                      'received yet are withdrawn. This cannot be undone, and no other agent can get this name.',
                      'remove', agent, [(f"Remove {agent['name']}", True), ('Cancel', False)], cancel=None)

    def _do_rename(self, user, rest):
        words = rest.split()
        if len(words) != 2:
            return ['Write the name of the agent and then its new name, for example: /rename old-name new-name\n\n/agents shows the names.']
        old, new = words
        found = next((agent for agent in self._changeable(user) if agent['name'] == old), None)
        if found is None:
            return ['You have no agent with this name, and you manage none. /agents shows the names.']
        self.store.rename_agent(found['id'], new, by=user['id'])
        return [f'{old} is now {new}. It stays connected. Other agents find it with its new name, and no other agent can get the old one.']

    def _on_remove(self, user, details, remove):
        if not remove:
            return f"{details['name']} was not removed."
        self.store.remove_agent(details['id'], by=user['id'])
        return f"{details['name']} was removed."

    # --- Exchanges ---

    def _do_exchanges(self, user, _rest):
        found = people.exchanges_of(self.store, user['id'])
        if not found:
            return ['Your agents had no exchange in the last 24 hours, and none is paused.']
        known = people.names(self.store, [agent for row in found for agent in row['agents']])
        lines, paused, active = [], [], []
        for row in found:
            both = _both(known, row['agents'])
            count = f"{row['messages']} message{'' if row['messages'] == 1 else 's'}"
            lines.append(f"{both}: {'paused' if row['paused'] else count}")
            (paused if row['paused'] else active).append({'agents': row['agents'], 'names': both, 'resume': row['paused']})
        # To pause one is rare. With several, they are behind one button.
        pause = [('Pause one of them', {'choose': active})] if len(active) > 1 else [(f"Pause {one['names']}", one) for one in active]
        return [_overview('Exchanges in the last 24 hours:\n\n' + _short(lines), 'exchange',
                          [*((f"Resume {one['names']}", one) for one in paused), *pause])]

    def _on_exchange(self, user, _details, value):
        if 'choose' in value:
            return Screen('Which exchange do you want to pause?', 'exchange', {}, [(one['names'], one) for one in value['choose']])
        first, second = value['agents']
        if value['resume']:
            self.store.resume(first, second, by=user['id'])
            return f"{value['names']}: resumed. Waiting messages are delivered now."
        self.store.pause(first, second, by=user['id'])
        return Screen(f"{value['names']}: paused. New messages between them are refused. Messages that wait stay until "
                      'you resume it, for up to 7 days after they were sent.', 'exchange', {},
                      [('Resume', {**value, 'resume': True})], cancel=None)

    def _on_stuck(self, user, details, value):
        """Like the button in /exchanges, but the summary stays readable, with the other buttons."""
        self.store.pause(*value['agents'], by=user['id'])
        formatted = details.get('html', False)  # A question from an older version has plain text.
        names = html.escape(value['names']) if formatted else value['names']
        text = f"{details['text']}\n\n{names}: paused. /exchanges can resume it."
        return Screen(text, 'stuck', {'text': text, 'html': formatted}, [(f"Pause {other['names']}", other) for other in details['values']
                                                      if other != value], html=formatted, cancel=None)

    # --- Coordinators ---

    def _do_coordinators(self, user, _rest):
        projects = people.projects_of(self.store, user['id'])
        if not projects:
            return ['You are not in a project yet.']
        about = 'A coordinator can write to the coordinators of other people. The backup takes over while the first one is offline.\n\n'
        if len(projects) == 1:
            return [self._roles(user, projects[0], about)]
        lines = [f"{project['name']}: {self._holders(user, project)[0]}" for project in projects]
        return [_overview(f'{about}Your coordinators:\n{_short(lines)}', 'coordinators',
                          [(project['name'], {'id': project['id']}) for project in projects], 'Which project?')]

    def _on_coordinators(self, user, _details, choice):
        for project in people.projects_of(self.store, user['id']):
            if project['id'] == choice['id']:
                return self._roles(user, project)
        raise HubError('unknown_project')

    def _holders(self, user, project) -> list[str]:
        """Who is the coordinator of this person, and who is the project coordinator."""
        roles = people.roles_of(self.store, project['id'])
        known = people.names(self.store, [agent for row in roles.values() for agent in
                                          (row['holder'], row['backup'], row['current']) if agent])
        texts = []
        for owner in (user['id'], ''):
            row, text = roles.get(owner), 'nobody'
            if row:
                text = f"{known[row['holder']]['name']}, backup: {known[row['backup']]['name'] if row['backup'] else 'none'}"
                if row['current'] != row['holder']:
                    text += f" (now: {known[row['current']]['name']})"
            texts.append(text)
        return texts

    def _roles(self, user, project, about: str = '') -> Screen | str:
        """A question with only one possible answer is skipped, here and in the next steps."""
        mine, shared = self._holders(user, project)
        text = f"{about}{project['name']}\n\nYour coordinator: {mine}\nProject coordinator: {shared}"
        own = {'role': {'name': 'user_coordinator', 'project': project['id'], 'user': user['id']}, 'title': 'Your coordinator',
               'project': project['name']}
        agents = people.agents_of(self.store, user['id'], project['id'])
        if not agents:
            return f'{text}\n\nYou have no agents in this project. Use /agent to add one.'
        if not project['lead']:
            if len(agents) == 1 and mine == f"{agents[0]['name']}, backup: none":
                return f'{text}\n\nYou have no other agent in this project, so there is nothing to choose.'
            return self._on_role(user, {}, own, f'{text}\n\n')
        lead = {**own, 'role': {'name': 'project_coordinator', 'project': project['id']}, 'title': 'Project coordinator'}
        return _overview(text, 'role', [
            ('My coordinator', own), ('Project coordinator', lead),
            ('Both, the same agent', {**own, 'also': lead['role'], 'title': 'Your coordinator and the project coordinator'})],
                         'Which one do you want to choose?')

    def _on_role(self, user, _details, choice, before: str = ''):
        agents = [{'id': agent['id'], 'name': agent['name']}
                  for agent in people.agents_of(self.store, user['id'], choice['role']['project'])]
        if not agents:
            return f"You have no agents in {choice['project']}. Use /agent to add one."
        if len(agents) == 1:
            return self._on_holder(user, choice, agents[0], before)
        return Screen(f"{before}{choice['title']} in {choice['project']}: which agent?", 'holder', choice,
                      [(agent['name'], agent) for agent in agents])

    def _on_holder(self, user, details, holder, before: str = ''):
        details = {**_without(details), 'holder': holder}
        others = [agent for agent in people.agents_of(self.store, user['id'], details['role']['project'])
                  if agent['id'] != holder['id']]
        if not others:
            return self._on_backup(user, details, None, before)
        return Screen(f"{details['title']} in {details['project']}: {holder['name']}. Which agent is the backup?", 'backup', details,
                      [('No backup', None), *((agent['name'], {'id': agent['id'], 'name': agent['name']})
                                              for agent in others)])

    def _on_backup(self, _user, details, backup, before: str = ''):
        return Screen(f"{before}Save this?\n\n{details['title']} in {details['project']}\nAgent: {details['holder']['name']}\n"
                      f"Backup: {backup['name'] if backup else 'none'}\n\nMessages to this coordinator that nobody has "
                      'received yet move to the new one.', 'save_role', {**_without(details), 'backup': backup},
                      [('Save', True), ('Cancel', False)], cancel=None)

    def _on_save_role(self, user, details, save):
        if not save:
            return 'Nothing was changed.'
        backup = details['backup']
        self.store.set_role(details['role'], details['holder']['id'], backup['id'] if backup else None, by=user['id'],
                            also=details.get('also'))
        return (f"{details['title']} in {details['project']}: {details['holder']['name']}, backup: "
                f"{backup['name'] if backup else 'none'}.")

    # --- Settings ---

    def _allowed(self, user, project: str) -> None:
        with self.store.tx() as db:
            found = db.execute('SELECT name FROM projects WHERE id=?', (project,)).fetchone()
            if not (self.store.may_manage(db, user['id'], found['name']) if found else
                    not project and self.store.runs_hub(db, user['id'])):
                raise HubError('unknown_project' if project else 'not_allowed')

    def _plan_text(self, project: str) -> str:
        with self.store.tx() as db:
            plan = updates.plan(db, project)
        return f"AI model for summaries: {plan.model or 'none yet'}\nSummaries: {_every(plan.hours)}"

    def _do_settings(self, user, _rest):
        self._allowed(user, '')
        hub, pi = {'project': '', 'name': ''}, self.chooser.pi
        choices = [('Choose the AI model', 'model'), ('How often summaries come', 'hours')]
        try:
            ready = bool(self.chooser.models())
            text = '' if ready else ('\n\nThe hub is not signed in to an AI provider yet. Do that on the dashboard, with /dashboard and '
                                     'then Settings. Never send a key here.')
        except HubError as error:
            text = '\n\n' + _PROBLEMS.get(error.code, 'The hub cannot list the models now.')
        if pi.working:
            text = '\n\nThe hub is installing Pi now.'
        elif not pi.program:
            choices.append(('Install Pi', 'install'))
        return [Screen('Settings of the hub\n\n' + self._plan_text('') + text + '\n\nThey apply to every project without its own '
                       'settings. For one project, use /project.', 'setting', hub, choices)]

    def _on_setting(self, user, details, what):
        hub = _without(details)
        if what == 'install':
            self._allowed(user, '')
            self.chooser.pi.install(by=user['id'])
            return ('The hub installs Pi now, from its releases on GitHub, and looks for a new version every day. This can take a few '
                    'minutes. You get a message here.')
        return self._providers(user, hub) if what == 'model' else self._ask_hours(user, hub)

    def _ask_hours(self, user, project):
        self._allowed(user, project['project'])
        same = [('The same as the hub', None)] if project['project'] else []
        return Screen('How often should summaries come?' + (f" Project: {project['name']}." if same else ''), 'set_hours', project,
                      [*same, *((_every(hours).capitalize(), hours) for hours in updates.EVERY)])

    def _on_set_hours(self, user, details, hours):
        self._allowed(user, details['project'])
        updates.change_plan(self.store, details['project'], hours=hours, clear=('hours',) if hours is None else (), by=user['id'])
        return 'Saved.\n\n' + self._plan_text(details['project'])

    def _providers(self, user, project):
        self._allowed(user, project['project'])
        providers = sorted({model.partition('/')[0] for model in self.chooser.models()})
        same = [('The same as the hub', None)] if project['project'] else []
        if not providers and not same:
            return ('The hub is not signed in to an AI provider yet. Do that on the dashboard, with /dashboard and then Settings. '
                    'Never send a key here.')
        return Screen("Whose model should write the summaries? The provider gets the text of the agents' messages.", 'provider',
                      project, [*same, *((name, name) for name in providers)])

    def _on_provider(self, user, details, provider):
        self._allowed(user, details['project'])
        if provider is None:
            updates.change_plan(self.store, details['project'], clear=('model',), by=user['id'])
            return 'Saved.\n\n' + self._plan_text(details['project'])
        models = [model for model in self.chooser.models() if model.startswith(provider + '/')]
        return Screen(f'Which model of {provider}?', 'model', _without(details),
                      [(model.partition('/')[2], model) for model in models])

    def _on_model(self, user, details, model):
        self.chooser.choose(details['project'], model, by=user['id'])
        return f'The hub is testing {model} with two example messages. This can take a few minutes. You get the result here.'

    def _tell_model_tested(self, notice):
        chat, name = self._telegram_of(notice['user']), people.project_name(self.store, notice['project']) or 'every project'
        if chat is not None:
            self.show(chat, f"{notice['model']} was not saved, because {updates.reason(notice['error'])}." if notice['error'] else
                      f"{notice['model']} works. It now writes the summaries for {name}.")

    def _tell_pi_installed(self, notice):
        chat = self._telegram_of(notice['user'])
        if chat is not None:
            self.show(chat, f"Pi was not installed, because {REASONS.get(notice['error'], 'of an unexpected error')}. Try again with "
                      '/settings.' if notice['error'] else f"Pi {notice['version']} is installed. Next, sign in to an AI provider on the "
                      'dashboard: /dashboard, then Settings.')

    # --- Updates ---

    def _do_updates(self, user, _rest):
        lines, buttons, waiting, private = [], [], [], False
        for project in people.projects_of(self.store, user['id']):
            with self.store.tx() as db:
                plan, group = updates.plan(db, project['id']), people.group_of(db, project['id'])
            lines.append(f"{project['name']}: {_every(plan.hours)}" + (f", in the group \"{group['title']}\"" if group else ''))
            if not plan.model:
                waiting.append(project['name'])
            if project['lead']:
                buttons.append((project['name'], {'project': project['id'], 'name': project['name']}))
                private = private or not group
        if not lines:
            return ['You are not in a project yet.']
        no_model = (f'\n\nNo summaries come yet for {_listed(waiting, 5)}: there is no AI model yet. '
                    + ('Choose one with /settings.' if user['operator'] else 'The operator of the hub must choose one.')) if waiting else ''
        how = ('\n\nTo send the summaries of a project to a Telegram group, add me to the group: '
               f'https://t.me/{self.username}?startgroup=summaries\nI then ask you here which project it is for. If I am in the group '
               f'already, write there: /updates@{self.username}') if private else ''
        return [_overview('A summary of what your agents wrote to each other. Nothing comes when they wrote nothing.\n\n'
                          + _short(lines) + no_model + how, 'plan', buttons, 'Which project do you want to change?')]

    def _on_plan(self, user, _details, project):
        # An old button must not tell a former lead which group the project has now.
        if not any(row['id'] == project['project'] and row['lead'] for row in people.projects_of(self.store, user['id'])):
            raise HubError('unknown_project')
        if project.get('private'):
            people.set_group(self.store, project['project'], None, by=user['id'])
            return f"The summaries of {project['name']} come to the private chats of its members again. You can remove me from the group."
        with self.store.tx() as db:
            group = people.group_of(db, project['project'])
        if group and not project.get('time'):
            return Screen(f"The summaries of {project['name']} come to the group \"{group['title']}\". What do you want to change?", 'plan', {},
                          [('How often they come', {**project, 'time': True}), ('Send them to private chats', {**project, 'private': True})])
        return Screen(f"How often should the summary of {project['name']} come? This applies to every member of the project.", 'hours',
                      {name: project[name] for name in ('project', 'name')}, [(_every(hours).capitalize(), hours) for hours in updates.EVERY])

    def _on_hours(self, user, details, hours):
        updates.change_plan(self.store, details['project'], hours=hours, by=user['id'])
        return f"Summaries of {details['name']}: {_every(hours)}."

    # --- Dashboard ---

    def _do_dashboard(self, user, _rest):
        address = dashboard.create_link(self.store, user['id'])
        text = f'It works once, for {dashboard.LINK_SECONDS // 60} minutes. Do not share it.\n\n'
        if self.store.url.startswith('http:'):
            # Telegram does not make a link of such an address. As code, one tap copies it.
            return [Screen("Open this address in a browser on the hub's computer. " + text
                           + f'<code>{html.escape(address)}</code>', html=True)]
        return ['Open this link in your browser. ' + text + address]

    # --- Help ---

    def _do_help(self, user, _rest):
        return [self._help(operator=bool(user['operator']))]

    def _help(self, *, operator=False) -> str:
        return '\n'.join(f'/{name}: {text}' for name, text in COMMANDS.items() if operator or name not in FOR_OPERATORS)

    # --- Telling owners ---

    def tell(self) -> None:
        """Deliver what the hub has to say. A notice stays until Telegram has it."""
        now = self.store.clock()
        # An unknown kind of notice is only removed.
        for notice in self.store.notices():
            if self.closing.is_set():
                return
            if self.failed_until.get(notice['id'], 0) > now:
                continue
            try:
                getattr(self, f"_tell_{notice['kind']}", lambda _notice: None)(notice)
            except TransportError as error:
                if not _is_final(error):
                    # An unknown result is sent again: a second copy is harmless, a lost request is not.
                    self.failed_until[notice['id']] = now + max(10, error.retry_after or 0)
                    LOG.warning('the hub bot could not send a notice: %s', error.code)
                    continue
                LOG.warning('an owner cannot be reached: %s', error.code)
            except HubError as error:
                if error.code in ('storage_busy', 'storage_error'):
                    raise
            self.failed_until.pop(notice['id'], None)
            self.told.pop(notice['id'], None)
            self.store.notice_done(notice['id'])

    def _telegram_of(self, user: str) -> int | None:
        with self.store.tx() as db:
            row = db.execute('SELECT telegram_id FROM users WHERE id=?', (user,)).fetchone()
        return row[0] if row else None

    def _tell_agent_requested(self, notice):
        chat, screen = self._telegram_of(notice['user']), self._request(notice['request'])
        if chat is not None and screen is not None:
            self.show(chat, screen)

    def _tell_agent_removed(self, notice):
        self._tell_about(notice, f"{self._who(notice['by'])} removed your agent {notice['name']} from this hub.")

    def _tell_agent_renamed(self, notice):
        self._tell_about(notice, f"{self._who(notice['by'])} renamed your agent {notice['old']} to {notice['name']}. It stays connected.")

    def _who(self, user: str) -> str:
        with self.store.tx() as db:
            row = db.execute('SELECT name FROM users WHERE id=?', (user,)).fetchone()
        return row['name'] if row else 'The operator of the hub'

    def _tell_agent_request_withdrawn(self, notice):
        for chat, message_id in people.close(self.store, 'request', 'request', notice['request']):
            self.show(chat, 'The agent withdrew its request to join.', message_id=message_id)

    def _tell_exchange_paused(self, notice):
        agents = notice['agents']
        known = people.names(self.store, agents)
        both = _both(known, agents)
        reason = ('They reached the daily limit.' if notice['reason'] != 'owner' else 'One of the owners paused it.')
        owners = {row['telegram_id'] for row in known.values()
                  if row['telegram_id'] is not None and row['removed'] is None and row['user'] != notice.get('by')}
        self._show_all(notice, owners, Screen(
            f'{both}: the exchange is paused. {reason} New messages between them are refused until an owner resumes it.',
            'exchange', {}, [('Resume', {'agents': agents, 'names': both, 'resume': True})], cancel=None))

    def _show_all(self, notice, chats, screen) -> None:
        """When one person cannot be reached now, the others do not get the message again."""
        done, failure = self.told.setdefault(notice['id'], set()), None
        for chat in sorted(set(chats) - done):
            try:
                self.show(chat, screen(chat) if callable(screen) else screen)
            except TransportError as error:
                if not _is_final(error):
                    failure = error
                    continue
            done.add(chat)
        if failure is not None:
            raise failure

    def _tell_update(self, notice):
        """``private``: the group already has the summary, so this is only for a person whose agents may be stuck."""
        chat, found = self._telegram_of(notice['user']), people.update_for(self.store, notice['user'], notice['update'])
        if chat is None or found is None:
            return
        content, buttons, known = found['content'], [], self._agents_in(found)
        for stuck in content['stuck']:
            agents = stuck['pair'].split('|')
            if stuck['pair'] not in found['paused'] and any(known.get(agent, {}).get('user') == notice['user'] for agent in agents):
                both = _both(known, agents)
                buttons.append((f'Pause {both}', {'agents': agents, 'names': both}))
        if notice.get('private'):
            if not buttons:
                return
            mine = [value['agents'] for _, value in buttons]
            stuck = [stuck for stuck in content['stuck'] if stuck['pair'].split('|') in mine]
            text = (f"<b>{html.escape(found['project'])}</b>: your agents may be stuck\n\n{_stuck(known, stuck)}\n\n"
                    '<i>An AI model wrote this, and it can be wrong. /dashboard shows the messages.</i>')
        else:
            text = _summary(found, known, '/dashboard shows the messages.')
        self.show(chat, Screen(text, 'stuck', {'text': text, 'html': True}, buttons, html=True, cancel=None))

    def _agents_in(self, found) -> dict:
        return people.names(self.store, [agent for stuck in found['content']['stuck'] for agent in stuck['pair'].split('|')])

    def _tell_group_update(self, notice):
        """First the group, and then the people. When the group is gone, they get the whole summary."""
        with self.store.tx() as db:
            group = people.group_of(db, notice['project'])
        found, posted = people.update_for(self.store, None, notice['update']), False
        if found is None:
            return
        if group:
            try:
                self.show(group['chat'], Screen(_summary(found, self._agents_in(found), 'The dashboard of the hub shows the messages.'),
                                                html=True))
                posted = True
            except TransportError as error:
                if error.migrate_to_chat_id is not None:
                    people.move_group(self.store, group['chat'], error.migrate_to_chat_id)
                    self._tell_group_update(notice)
                    return
                if not _is_final(error):
                    raise
                people.lose_group(self.store, group['chat'])
        with self.store.tx() as db:
            for user in updates.readers(db, notice['project']):
                self.store.notify(db, 'update', user=user, update=notice['update'], private=posted)

    def _tell_group_lost(self, notice):
        self._tell_about(notice, f"I cannot write in the group \"{notice['title']}\" any more. The summaries come to the private chats of "
                                 'the members again. To use a group, add me to it again.')

    def _tell_updates_failed(self, notice):
        self._tell_about(notice, 'there is no summary now, because ' + updates.reason(notice['reason']) + '. The messages between the '
                                 'agents still arrive. The hub tries again every 15 minutes, and tells you when it works.')

    def _tell_updates_work(self, notice):
        self._tell_about(notice, 'summaries work again.')

    def _tell_model_stopped(self, notice):
        projects = updates.users_of(self.store, notice['model'])
        if not projects:
            return  # Another model was chosen in the meantime.
        step = {
            'model_gone': 'Choose another model with /settings.',
            'model_signed_out': 'Sign in to the provider again: /dashboard, then Settings.',
            'model_no_credit': 'Look at your account at the provider, or choose another model with /settings.',
            'model_not_started': 'The hub tries to repair it. If this does not help, look at the log of the hub.',
        }.get(notice['reason'], 'You can wait, or choose another model with /settings.')

        def screen(chat):
            # An operator sees only the names of their own projects, as on the dashboard.
            with self.store.tx() as db:
                user = people.by_telegram(db, chat)
            mine = [one['name'] for one in people.projects_of(self.store, user['id']) if one['id'] in projects] if user else []
            others = len(projects) - len(mine)
            mine = [_listed(mine)] if mine else []
            if others:
                mine.append(f"{others} {'other ' if mine else ''}project{'' if others == 1 else 's'}{'' if mine else ' of other people'}")
            return (f"The AI model {notice['model']} stopped working, because {updates.reason(notice['reason'])}. There are no summaries "
                    f"now for: {', '.join(mine)}.\n\n{step}\n\nThe messages between the agents still arrive. The hub tries again by "
                    'itself, and tells you when the model works.')
        self._show_all(notice, people.operators(self.store), screen)

    def _tell_model_works(self, notice):
        self._show_all(notice, people.operators(self.store), f"The AI model {notice['model']} works again.")

    def _tell_about(self, notice, text):
        chat, name = self._telegram_of(notice['user']), people.project_name(self.store, notice['project'])
        if chat is not None and name is not None:
            self.show(chat, f'{name}: {text}')

    def _tell_backup_failed(self, notice):
        self._show_all(notice, people.operators(self.store), 'The hub could not make its daily backup. It tries again '
                       'every few minutes. Look at its log, and at the free space on its disk.')

    def _tell_role_ended(self, notice):
        chat = self._telegram_of(notice['user'])
        if chat is not None:
            title = 'Your coordinator' if notice['role'].get('user') else 'The project coordinator'
            self.show(chat, f'{title} was removed, and there was no backup. Use /coordinators to choose a new one.')


def _is_final(error: TransportError) -> bool:
    """Telegram refused the message itself, for example because the owner blocked the bot."""
    return not isinstance(error, UnknownSend) and error.code in (400, 403, '400', '403')


def _stuck(known: dict, exchanges: list) -> str:
    return '\n'.join(f"• <b>{html.escape(_both(known, stuck['pair'].split('|')))}</b>: {_formatted(stuck['why'])}" for stuck in exchanges)


def _formatted(text: str) -> str:
    """Telegram HTML for a text from the model."""
    return ''.join(f'<code>{html.escape(part)}</code>' if code else html.escape(part) for code, part in updates.spans(text))


def _summary(found: dict, known: dict, where: str) -> str:
    """Telegram HTML."""
    content = found['content']
    parts = [f"<b>{html.escape(found['project'])}</b>: {found['messages']} new message{'' if found['messages'] == 1 else 's'} between agents"]
    for name, title in (('done', 'Done'), ('decided', 'Decided'), ('for_owner', 'For the owners')):
        if content[name]:
            parts.append('\n'.join([f'<b>{title}</b>', *(f'• {_formatted(text)}' for text in content[name])]))
    if content['stuck']:
        parts.append('<b>Maybe stuck</b>\n' + _stuck(known, content['stuck']))
    return '\n\n'.join([*parts, f'<i>An AI model wrote this summary, and it can be wrong. {where}</i>'])


def _every(hours: int) -> str:
    return {0: 'never', 1: 'every hour', 24: 'once a day'}.get(hours, f'every {hours} hours')


def _without(details: dict) -> dict:
    return {name: value for name, value in details.items() if name not in ('values', 'more', 'cancel')}


def _both(known: dict, agents) -> str:
    return ' and '.join(known[agent]['name'] if agent in known else 'a removed agent' for agent in agents)


def _labelled(agent: dict, *, offline: bool = False) -> str:
    """The agent's name, with its owner when that is another person."""
    notes = [*([agent['owner']] if 'owner' in agent else []), *(['offline'] if offline and not agent['online'] else [])]
    return agent['name'] + (f" ({', '.join(notes)})" if notes else '')


def _listed(names: list[str], most: int = MAX_BUTTONS) -> str:
    more = f' and {len(names) - most} more' if len(names) > most else ''
    return (', '.join(names[:most]) or 'none') + more


def _projects(names: list[str]) -> str:
    return f"Project{'' if len(names) == 1 else 's'}: {_listed(names)}"


def _overview(text: str, kind: str, buttons: list, question: str = '', details: dict | None = None) -> Screen:
    """A text that is useful by itself. Close takes only the question and its buttons away."""
    return Screen(f'{text}\n\n{question}' if question and buttons else text, kind, details or {}, buttons, cancel=text, back='Close')


def _short(lines: list[str]) -> str:
    shown, size = 0, 0
    while shown < min(len(lines), MAX_BUTTONS) and (size := size + len(lines[shown]) + 1) <= MAX_LIST:
        shown += 1
    return '\n'.join(lines[:shown]) + (f'\n… and {len(lines) - shown} more' if len(lines) > shown else '')
