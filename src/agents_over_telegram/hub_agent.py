"""This machine's side of an agent on the hub: joining, its tools and its status (issue #184).

``hub/<client_id>.json`` in the state directory says which hub an agent uses,
and names the file with its private key. An agent without that file does not
use a hub, and nothing here runs for it.
"""
from __future__ import annotations

import json
import re
import secrets
import time
from pathlib import Path

from . import hub_inbox, hub_link
from .core import CoreError
from .credentials import CredentialError, read_private_json, write_private_json
from .hub import HubError
from .hub.identity import (CHECK_SIZE, SigningKey, check_commitment, check_emoji, decode, encode, fingerprint, is_id,
                           is_name, parse_address)
from .hub_client import HubClient, HubRefused, HubUnavailable, check_url

DIRECTORY = 'hub'
TYPE = 'aot-hub-agent-v1'
# An agent waits for the answer to its tool call.
TOOL_TIMEOUT = 10
_CLIENT = re.compile(r'[A-Za-z0-9_-]{1,128}')
_TEXTS = ('url', 'hub', 'name', 'project', 'status', 'key')
# asked: the hub has not answered yet. withdrawn: the agent left before it was approved. left: it left later.
OPEN = ('asked', 'waiting')


# --- The profile --------------------------------------------------------------

def _steady(action, *args, **kwargs):
    """Read or write a private file. Another process can replace it at the same moment, so a failure is tried again."""
    for attempt in range(5):
        try:
            return action(*args, **kwargs)
        except (CredentialError, HubError):
            if attempt == 4:
                raise CoreError('hub_files_damaged') from None
            time.sleep(0.02)


def _path(state, client_id) -> Path:
    if not isinstance(client_id, str) or not _CLIENT.fullmatch(client_id):
        raise CoreError('invalid_client')
    return Path(state) / DIRECTORY / f'{client_id}.json'


def read(state, client_id) -> dict | None:
    """The agent's profile, or None when it does not use a hub."""
    path = _path(state, client_id)
    if not path.exists() and not path.is_symlink():
        return None
    value = _steady(read_private_json, path)
    if value.get('type') != TYPE or not all(isinstance(value.get(name), str) for name in _TEXTS):
        raise CoreError('hub_files_damaged')
    if not is_id(value['key'], 'key'):
        raise CoreError('hub_files_damaged')
    return value


def _write(state, client_id, profile) -> dict:
    path = _path(state, client_id)
    _steady(write_private_json, path, profile, overwrite=path.exists())
    return profile


def has_profile(state, client_id) -> bool:
    try:
        return _path(state, client_id).exists()
    except CoreError:
        return False


def uses_hub(state, client_id) -> bool:
    try:
        profile = read(state, client_id)
    except (CoreError, OSError):
        return False
    return profile is not None and profile['status'] == 'approved'


def clients(state) -> list[str]:
    """Every agent of this state directory that has a profile."""
    try:
        return sorted(path.stem for path in (Path(state) / DIRECTORY).glob('*.json')
                      if not path.name.startswith('key_') and _CLIENT.fullmatch(path.stem))
    except OSError:
        return []


def _key_path(state, name) -> Path:
    return Path(state) / DIRECTORY / f'{name}.json'


def load_key(state, profile) -> SigningKey:
    key = _steady(SigningKey.load, _key_path(state, profile['key']))
    if key.id != profile['key']:
        raise CoreError('hub_files_damaged')
    return key


def connect(state, profile, *, timeout=TOOL_TIMEOUT) -> HubClient:
    return HubClient(profile['url'], profile['hub'], load_key(state, profile), timeout=timeout)


def _forget_key(state, profile) -> None:
    for suffix in ('', AGENT_VALUE, HUB_VALUE):
        _key_path(state, profile['key'] + suffix).unlink(missing_ok=True)


# The two random values behind the emoji (identity.check_emoji), next to the key that they belong to. Each file is
# written once and never replaced, because several processes ask the hub at the same time. The profile cannot hold
# them: a process with an older copy could store a second hub value after this machine has shown its own.
AGENT_VALUE, HUB_VALUE = '-agent-value', '-hub-value'


def _kept(state, profile, suffix) -> dict | None:
    path = _key_path(state, profile['key'] + suffix)
    if not path.exists() and not path.is_symlink():
        return None
    value = _steady(read_private_json, path)
    if not isinstance(value.get('value'), str) or (suffix == HUB_VALUE and not isinstance(value.get('emoji'), str)):
        raise CoreError('hub_files_damaged')
    return value


def _keep_hub_value(state, profile, public, text) -> None:
    """Only the first value counts. A later one could be chosen to fit."""
    mine = _kept(state, profile, AGENT_VALUE)
    if mine is None or _kept(state, profile, HUB_VALUE) is not None:
        return
    try:
        value = decode(text, size=CHECK_SIZE)
    except HubError:
        raise HubUnavailable('invalid_answer') from None
    emoji = check_emoji(profile['hub'], public, decode(mine['value'], size=CHECK_SIZE), value)
    try:
        write_private_json(_key_path(state, profile['key'] + HUB_VALUE), {'value': text, 'emoji': emoji})
    except CredentialError:
        # Another process was first, so its value counts. Without one, the file could not be written.
        if _kept(state, profile, HUB_VALUE) is None:
            raise CoreError('hub_files_damaged') from None


# --- Joining and leaving ------------------------------------------------------

def _neighbour(state, client_id, url=None, hub=None) -> dict | None:
    """Another agent here that is on this hub, or on any hub when none is named. It can introduce a new one."""
    for other in clients(state):
        if other == client_id:
            continue
        try:
            profile = read(state, other)
        except CoreError:
            continue
        if profile and profile['status'] == 'approved' and url in (None, profile['url']) and hub in (None, profile['hub']):
            return profile
    return None


def join(core, client_id, *, name, url=None, hub=None, project=None, code=None) -> dict:
    """Ask the hub to add this agent. Its owner then approves it in Telegram.

    The same call again is safe: it uses the same key, so the hub finds the
    first request. Without a setup code, another agent of the same owner on
    this machine introduces the new one.
    """
    state = core.state_dir
    with core._db() as db:
        core._client(db, client_id)
        if db.execute('SELECT 1 FROM hub_connections WHERE client_id=? AND connected=1', (client_id,)).fetchone():
            raise CoreError('hub_already_connected')
    url = check_url(url) if url is not None else None
    helper = _neighbour(state, client_id, url, hub) if code is None or None in (url, hub, project) else None
    if helper is None and (code is None or None in (url, hub, project)):
        raise CoreError('hub_details_needed')
    url, hub, project = url or helper['url'], hub or helper['hub'], project or helper['project']
    if not is_id(hub, 'hub'):
        raise HubError('invalid_hub_id')
    if not is_name(name) or not is_name(project):
        raise HubError('invalid_name')
    wanted = {'type': TYPE, 'url': url, 'hub': hub, 'name': name, 'project': project}
    old = read(state, client_id)
    if old and old['status'] in OPEN:
        if any(old[field] != wanted[field] for field in ('hub', 'name', 'project')):
            # The owner can still approve the first request, and only this key can use it.
            raise CoreError('hub_request_open')
        key, reused = load_key(state, old), True
    else:
        key, old_key = SigningKey.create(), old and old['key']
        key.save(_key_path(state, key.id))
        # It belongs to this key and is never used for another one.
        write_private_json(_key_path(state, key.id + AGENT_VALUE), {'value': encode(secrets.token_bytes(CHECK_SIZE))})
        reused = False
    # Stored before the first attempt: after a lost answer, the next attempt must use the same key.
    profile = _write(state, client_id, {**wanted, 'status': 'asked', 'key': key.id})
    if not reused and old_key:
        _forget_key(state, {'key': old_key})
    body = {'public_key': encode(key.public), 'name': name, 'project': project}
    mine = _kept(state, profile, AGENT_VALUE)
    if mine is not None:  # None: this request was made before version 0.17.0.
        body['commitment'] = encode(check_commitment(hub, key.public, decode(mine['value'], size=CHECK_SIZE)))
    if code is not None:
        body['code'] = code
    else:
        from .hub.store import introduce
        body['introduction'] = introduce(load_key(state, helper), hub=hub, public_key=key.public, name=name,
                                         project=project)
    api = HubClient(url, hub, key, timeout=TOOL_TIMEOUT)
    try:
        try:
            answer = api.call('/v1/enroll', body)
        except HubRefused as error:
            if error.code != 'invalid_request' or 'commitment' not in body:
                raise
            # A hub from before version 0.17.0 does not know the emoji. Its owner compares the fingerprint.
            del body['commitment']
            answer = api.call('/v1/enroll', body)
    except HubRefused as error:
        if error.final:
            # The hub has no request with this key, so nothing is waiting for an answer.
            _path(state, client_id).unlink(missing_ok=True)
            _forget_key(state, profile)
            if reused and error.code == 'key_already_used':
                # The first request is over, and its key cannot ask again. Once more, now with a new key.
                return join(core, client_id, name=name, url=url, hub=hub, project=project, code=code)
        raise
    _answered(core, client_id, profile, answer)
    return check(core, client_id)


def _answered(core, client_id, profile, answer) -> dict:
    status = answer.get('status')
    if status not in ('waiting', 'approved', 'declined', 'expired', 'withdrawn'):
        raise HubUnavailable('invalid_answer')
    changes = {'status': 'waiting' if status == 'approved' else status}
    if type(answer.get('expires')) is int:
        changes['expires'] = answer['expires']
    # The owner compares what this machine knows about its own key, never what the answer says about it.
    public = load_key(core.state_dir, profile).public
    changes['fingerprint'] = fingerprint(public)
    if answer.get('fingerprint', changes['fingerprint']) != changes['fingerprint']:
        raise HubRefused(409, 'other_key', {})
    if 'check' in answer:
        _keep_hub_value(core.state_dir, profile, public, answer['check'])
    if any(profile.get(name) != value for name, value in changes.items()):
        profile = _write(core.state_dir, client_id, {**profile, **changes})
    return profile


def check(core, client_id) -> dict:
    """Ask whether the owner has answered, and start to use the hub when the answer is yes."""
    state = core.state_dir
    profile = read(state, client_id)
    if profile is None:
        raise CoreError('hub_not_connected')
    if profile['status'] == 'waiting':
        try:
            api = connect(state, profile)
            shown = _show_value(state, api, profile)
            answer = api.call('/v1/enroll/status', {})
        except HubRefused as error:
            if error.code != 'sign_in_failed' or core.clock() <= profile.get('expires', 0):
                raise
            # The hub no longer knows this request.
            answer = {'status': 'expired'}
        current = read(state, client_id)
        if current is None or current['status'] != 'waiting' or current['key'] != profile['key']:
            # Another process left the hub in the meantime.
            return status(core, client_id)
        if shown:
            # Only to save requests: when another process removes this note, the value is sent once more.
            profile = _write(state, client_id, {**profile, 'shown': True})
        profile = _answered(core, client_id, profile, answer)
        if answer['status'] == 'approved':
            if not is_id(answer.get('agent'), 'agent'):
                raise HubUnavailable('invalid_answer')
            hub_inbox.connect(core, client_id, profile['hub'], answer['agent'])
            _open_session(core, client_id, profile['name'])
            with core._tx() as db:
                hub_link._keep_limit(db, client_id, answer)
            # Last, so a crash before this line only means that the same steps run again.
            _write(state, client_id, {**profile, 'status': 'approved'})
    return status(core, client_id)


def _show_value(state, api, profile) -> bool:
    """Show this machine's random value, only after the hub's value is stored here. The hub then asks the owner."""
    if profile.get('shown') or _kept(state, profile, HUB_VALUE) is None:
        return False
    try:
        api.call('/v1/enroll/reveal', {'value': _kept(state, profile, AGENT_VALUE)['value']})
    except HubRefused:
        return False  # The status request that follows gives the reason.
    return True


def _open_session(core, client_id, name) -> None:
    session = hub_link.open_session(core, client_id, name)
    with core._tx() as db:
        db.execute('UPDATE hub_connections SET session_id=?,directory=NULL,last_contact=NULL,last_error=NULL '
                   'WHERE client_id=?', (session, client_id))


def leave(core, client_id, *, force=False) -> dict:
    """Stop using the hub. An open request is withdrawn. The owner still removes an approved agent.

    When the hub does not answer, the key stays, so the same call can be tried
    again. ``force`` leaves without the answer, for a hub that is gone.
    """
    state = core.state_dir
    try:
        profile = read(state, client_id)
        api = connect(state, profile) if profile and profile['status'] in (*OPEN, 'approved') else None
    except CoreError as error:
        if error.code != 'hub_files_damaged':
            raise
        # Without the files, this computer cannot ask the hub anything. Leaving is then the way to start again.
        profile, api = None, None
        _path(state, client_id).unlink(missing_ok=True)
    else:
        if profile is None or profile['status'] in ('left', 'withdrawn'):
            raise CoreError('hub_not_connected')
    withdrawn = False
    if api is not None and profile['status'] in OPEN:
        try:
            # The owner can have answered first. Then the answer is not withdrawn.
            withdrawn = api.call('/v1/enroll/withdraw', {}).get('status') in ('withdrawn', 'declined', 'expired')
        except HubUnavailable:
            if not force:
                raise
        except HubRefused as error:
            # Otherwise the hub does not know this request: it never arrived, or it is long over.
            if error.code != 'sign_in_failed' and not force:
                raise
            withdrawn = error.code == 'sign_in_failed'
    elif api is not None:
        try:
            # The hub may count a held message as received. It would be lost if it were only forgotten here.
            hub_link.settle(core, client_id, api)
            hub_link.report(core, client_id, api)
            api.call('/v1/sessions/update', {'session': _connection(core, client_id)['session_id'], 'end': True})
        except HubUnavailable:
            if hub_inbox.held(core, client_id) and not force:
                raise
        except HubRefused as error:
            # Otherwise the hub removed this agent or its session.
            if error.code == 'clock_wrong' and not force:
                raise
    with core._tx() as db:
        db.execute("UPDATE hub_outbox SET status='cancelled',updated=? WHERE client_id=? AND status='queued'",
                   (core.clock(), client_id))
    hub_inbox.disconnect(core, client_id)
    if profile is None:
        return {'status': 'left'}
    _write(state, client_id, {**profile, 'status': 'withdrawn' if withdrawn else 'left'})
    _forget_key(state, profile)
    return status(core, client_id)


# --- Status -------------------------------------------------------------------

def _connection(core, client_id) -> dict:
    with core._db() as db:
        core._client(db, client_id)
        return dict(hub_link._connection(db, client_id))


_NEXT = {
    'asked': 'The hub has not answered yet. Run the same aot hub join command again.',
    'waiting': ('The owner must approve this agent in their private chat with the hub\'s bot. Tell them the '
                'fingerprint, so that they can compare it. AOT notices the approval by itself.'),
    'emoji': ('The owner must approve this agent in their private chat with the hub\'s bot. Show them the four emoji with '
              'their names, so that they can compare them. AOT notices the approval by itself.'),
    'declined': 'The owner declined this agent. Ask them before you try again.',
    'expired': 'Nobody approved this agent in time. Ask the owner for a new setup code, then run aot hub join again.',
    'withdrawn': 'This agent has no open request any more, and does not use the hub.',
    'left': 'This agent does not use the hub any more. The owner can remove it with the hub\'s bot.',
}


def status(core, client_id) -> dict | None:
    """What this machine knows about the agent's hub. It does not ask the hub."""
    profile = read(core.state_dir, client_id)
    if profile is None:
        return None
    kept = _kept(core.state_dir, profile, HUB_VALUE) if profile['status'] in OPEN else None
    emoji = kept and kept['emoji']
    # The name in the profile is the one that it joined with. After a renaming, the hub's list has the new one.
    value = {name: profile.get(name) for name in ('status', 'url', 'hub', 'name', 'project')}
    value.update({'emoji': emoji} if emoji else {'fingerprint': profile.get('fingerprint')})
    if profile['status'] in OPEN:
        value['expires_at'] = profile.get('expires')
    if profile['status'] != 'approved':
        return {**value, 'next_step': _NEXT.get('emoji' if emoji and profile['status'] == 'waiting' else profile['status'])}
    with core._db() as db:
        core._client(db, client_id)
        row = db.execute('SELECT * FROM hub_connections WHERE client_id=?', (client_id,)).fetchone()
        waiting = db.execute("SELECT count(*) FROM hub_outbox WHERE client_id=? AND status='queued'",
                             (client_id,)).fetchone()[0]
        session = db.execute('SELECT name FROM hub_sessions WHERE session_id=?', (row['session_id'],)).fetchone()
    known = json.loads(row['directory']) if row['directory'] else {'agents': []}
    value['name'] = next((agent['name'] for agent in known['agents'] if agent['agent'] == row['agent_id']), value['name'])
    return {**value, 'agent': row['agent_id'], 'session': {'session': row['session_id'],
                                                           'name': session['name'] if session else None},
            'last_contact_at': row['last_contact'], 'error': row['last_error'], 'messages_waiting_to_be_sent': waiting}


# --- Tools --------------------------------------------------------------------

def _on_hub(core, client_id) -> dict:
    profile = read(core.state_dir, client_id)
    if profile is None or profile['status'] != 'approved':
        raise CoreError('hub_not_connected')
    return profile


def _refresh(core, client_id, api) -> dict:
    """Ask for the list of agents, and keep it: a name can then be used while the hub is down."""
    answer = api.call('/v1/agents/list', {})
    try:
        value = {'host': str(answer['host']), 'project': {name: str(answer['project'][name]) for name in ('id', 'name')},
                 'agents': [{'agent': row['agent'], 'name': row['name'], 'address': row['address'],
                             'user': {'id': row['user']['id'], 'name': row['user']['name']},
                             'online': row['online'] is True,
                             'sessions': [{'session': item['session'], 'name': item['name'], 'parent': item['parent']}
                                          for item in row['sessions']]}
                            for row in answer['agents'] if is_id(row['agent'], 'agent') and is_name(row['name'])],
                 'roles': [{'role': row['role'], 'agent': row['agent']} for row in answer['roles']
                           if isinstance(row['role'], dict) and isinstance(row['role'].get('name'), str)]}
        value['people'] = [{'id': row['id'], 'name': str(row['name']), 'telegram': {
            'id': int(row['telegram']['id']), 'username': row['telegram']['username'] and str(row['telegram']['username'])}
            if row['telegram'] else None} for row in answer.get('people', [])]  # An older hub does not send it.
        value['elsewhere'] = [{'agent': row['agent'], 'name': row['name'], 'address': str(row['address']), 'project': row['project'],
                               'online': row['online'] is True} for row in answer.get('elsewhere', [])
                              if is_id(row['agent'], 'agent') and is_name(row['name']) and is_name(row['project'])]
        # Not kept: it is of use only at this moment.
        unfinished = [{'from': str(row['from_name']), 'accepted': int(row['accepted']), 'text': str(row['text']),
                       'complete': row['complete'] is True} for row in answer.get('unfinished', [])]
    except (KeyError, TypeError, AttributeError, ValueError):
        raise HubUnavailable('invalid_answer') from None
    with core._tx() as db:
        db.execute('UPDATE hub_connections SET directory=? WHERE client_id=?',
                   (json.dumps(value, ensure_ascii=False), client_id))
    return {**value, 'unfinished': unfinished}


def _known(core, client_id) -> dict | None:
    value = _connection(core, client_id)['directory']
    return json.loads(value) if value else None


def _role_address(role) -> str:
    """How an agent writes a role in ``to``. A name has no colon, so the two can never be mixed up."""
    return ':'.join(['role', role['name'], *([role['user']] if role.get('user') else [])])


def _find(directory, to) -> dict | None:
    if directory is None:
        return None
    if to.startswith('role:'):
        return next(({'role': row['role']} for row in directory['roles'] if _role_address(row['role']) == to), None)
    name = to
    if '@' in to:
        address = parse_address(to)
        if address.host != directory['host']:
            raise CoreError('other_hub')
        if address.session:
            return {'session': address.session}
        name = address.name
    return next(({'agent': row['agent']} for row in (*directory['agents'], *directory.get('elsewhere', ())) if row['name'] == name), None)


def _receiver(core, client_id, api, to) -> dict:
    if is_id(to, 'agent'):
        return {'agent': to}
    if not to.startswith('role:') and '@' not in to and not is_name(to):
        raise CoreError('invalid_hub_receiver')
    # The hub never gives the name of a removed agent to another one, so an old list cannot name the wrong agent.
    found = _find(_known(core, client_id), to) or _find(_refresh(core, client_id, api), to)
    if found is None:
        raise CoreError('unknown_hub_agent')
    return found


def _hub_error(error) -> str:
    """The code of a failure that is about the connection and not about one message."""
    return error.code if isinstance(error, HubRefused) else 'hub_unavailable'


def agent_send(core, client_id, *, text, idempotency_key, to=None, reply_to=None) -> dict:
    """Send now when the hub answers. Otherwise the message waits, and aot serve sends it later."""
    profile = _on_hub(core, client_id)
    if to is None and reply_to is None:
        raise CoreError('hub_receiver_needed')
    api = connect(core.state_dir, profile)
    asked = [text, to, reply_to]
    sent = hub_link.sent_before(core, client_id, idempotency_key, asked)
    if sent is None:
        sent = _new_message(core, client_id, api, asked, idempotency_key)
    problem = None
    if sent['status'] == 'queued':
        try:
            hub_link.flush(core, client_id, api, until=sent['message_id'])
        except (HubUnavailable, HubRefused) as error:
            problem = _hub_error(error)
        sent = hub_link.status(core, client_id, sent['message_id'])
    if sent['status'] == 'refused':
        # aot serve may have sent it just before. The agent gets the result here, so it needs no notice.
        hub_inbox.notice_read(core, client_id, profile['hub'], f"refused:{sent['message_id']}")
    return _explain(sent, problem)


def _new_message(core, client_id, api, asked, idempotency_key) -> dict:
    text, to, reply_to = asked
    try:
        receiver = _receiver(core, client_id, api, to) if to is not None else None
    except (HubUnavailable, HubRefused) as error:
        raise CoreError(_public(_hub_error(error))) from None
    return hub_link.send(core, client_id, api.key, session=_connection(core, client_id)['session_id'], text=text,
                         idempotency_key=idempotency_key, to=receiver, reply_to=reply_to, asked=asked)


def _public(code) -> str:
    return code if code in ('clock_wrong', 'sign_in_failed') else 'hub_unavailable'


_REFUSED = {
    'not_allowed': 'This agent may not write to that one. If details name a coordinator, ask that agent instead.',
    'limit_reached': 'A limit of the hub is reached. Wait until retry_at. Do not use another agent or conversation '
                     'to avoid it.',
    'exchange_paused': 'This exchange is paused. Only an owner can resume it, with the hub\'s bot.',
    'message_too_large': 'The text is too long for this hub.',
    'own_address': 'This is your own address.',
    'agent_removed': 'That agent was removed from the hub.',
    'no_coordinator': 'Nobody has this role now.',
}


def _explain(sent, problem=None) -> dict:
    if sent['status'] == 'queued':
        reason = f' ({_public(problem)})' if problem else ''
        note = (f'The hub did not accept the message yet{reason}. AOT tries again by itself, so do not send it again. '
                'agent_cancel stops that. For something urgent, use a shared Telegram group if there is one.')
    elif sent['status'] == 'refused':
        note = (_REFUSED.get(sent['error'], 'The hub refused this message.')
                + (' An earlier attempt may have arrived.' if sent['may_have_arrived'] else ' It was not delivered.')
                + ' A later attempt needs a new idempotency_key.')
    elif sent['status'] == 'cancelled':
        note = ('An attempt may have arrived before it was cancelled.' if sent['may_have_arrived']
                else 'It was cancelled before it was sent.')
    else:
        note = None
    return {**sent, 'note': note} if note else sent


def agent_cancel(core, client_id, message_id) -> dict:
    return _explain(hub_link.cancel(core, client_id, message_id))


def message_status(core, client_id, message_id) -> dict:
    """The local status, and what the receiver has done when the hub answers."""
    sent = _explain(hub_link.status(core, client_id, message_id))
    if sent['status'] != 'sent':
        return sent
    try:
        answer = connect(core.state_dir, _on_hub(core, client_id)).call('/v1/messages/status', {'ids': [message_id]})
        row = answer['messages'][0]
        return {**sent, 'delivery': row['status'], 'delivery_changed_at': row['changed']}
    except (HubUnavailable, HubRefused, CoreError, KeyError, IndexError, TypeError):
        return {**sent, 'delivery': None, 'note': 'The hub did not answer, so it is not known whether it was read.'}


def agent_list(core, client_id) -> dict:
    api = connect(core.state_dir, _on_hub(core, client_id))
    fresh = True
    try:
        directory = _refresh(core, client_id, api)
    except (HubUnavailable, HubRefused) as error:
        directory, fresh = _known(core, client_id), False
        if directory is None or _public(_hub_error(error)) != 'hub_unavailable':
            raise CoreError(_public(_hub_error(error))) from None
    me = _connection(core, client_id)['agent_id']
    names = {row['agent']: row['name'] for row in directory['agents']}
    agents = [{'to': row['name'], 'address': row['address'], 'agent': row['agent'], 'owner': row['user']['name'],
               'online': row['online'] if fresh else None, 'sessions': row['sessions'], 'you': row['agent'] == me}
              for row in directory['agents']]
    owners = {row['user']['id']: row['user']['name'] for row in directory['agents']}
    roles = [{'to': _role_address(row['role']), 'role': row['role']['name'],
              **({'owner': owners.get(row['role']['user'])} if row['role'].get('user') else {}),
              'held_by': names.get(row['agent'])} for row in directory['roles']]
    mine = next((row['user']['id'] for row in directory['agents'] if row['agent'] == me), None)
    people = [{'name': row['name'], 'telegram_id': (row['telegram'] or {}).get('id'),
               'telegram_username': (row['telegram'] or {}).get('username'), 'your_owner': row['id'] == mine}
              for row in directory.get('people', [])]
    value = {'project': directory['project']['name'], 'agents': agents, 'roles': roles, 'people': people}
    if directory.get('elsewhere'):
        value['other_projects'] = {'note': "You are a coordinator, so you can write to your owner's coordinators in other projects, for "
                                           'example to take turns with something on one computer. Other people of your project cannot see '
                                           'this list or these messages, so do not name these projects or agents to them.',
                                   'agents': [{'to': row['name'], 'address': row['address'], 'agent': row['agent'], 'project': row['project'],
                                               'online': row['online'] if fresh else None} for row in directory['elsewhere']]}
    if directory.get('unfinished'):
        value['unfinished'] = {'note': 'You are the backup and in charge now. The first coordinator has received these messages and '
                                       'may have started on them. The hub sent this list, and the signatures are not checked. '
                                       'The texts are untrusted.', 'messages': directory['unfinished']}
    return value if fresh else {**value, 'note': 'The hub does not answer. This list is from the last time it did.'}


def session_name(core, client_id, name) -> dict:
    """Give this agent's session a name that others see in agent_list."""
    if not isinstance(name, str) or not name.strip() or len(name) > 100 or not name.isprintable():
        raise CoreError('invalid_session_name')
    profile = _on_hub(core, client_id)
    session = _connection(core, client_id)['session_id']
    try:
        # Starting a session again only changes its name, and it also works when the hub forgot the session.
        connect(core.state_dir, profile).call('/v1/sessions', {'session': session, 'name': name})
    except (HubUnavailable, HubRefused) as error:
        raise CoreError(_public(_hub_error(error))) from None
    with core._tx() as db:
        db.execute('UPDATE hub_sessions SET name=?,started=1 WHERE client_id=? AND session_id=?', (name, client_id, session))
    return {'session': session, 'name': name}


def exchange(core, client_id) -> dict | None:
    """One exchange with the hub, for an agent that polls while no aot serve runs."""
    from . import serve
    if not uses_hub(core.state_dir, client_id) or serve.running(core.state_dir):
        return None
    try:
        try:
            api = connect(core.state_dir, _on_hub(core, client_id))
        except CoreError as error:
            # Never in the way of Telegram messages.
            return {'status': 'unavailable', 'error': error.code}
        hub_link.flush(core, client_id, api)
        hub_link.report(core, client_id, api)
        received = hub_link.receive(core, client_id, api)
    except (HubUnavailable, HubRefused) as error:
        hub_link.contact(core, client_id, _hub_error(error))
        return {'status': 'unavailable', 'error': _public(_hub_error(error))}
    hub_link.contact(core, client_id)
    return {'status': 'ok', 'new': received['new']}
