"""An agent knows which Telegram account belongs to its own user, and to the people in its hub project."""
from agents_over_telegram.mcp_server import call_tool
from agents_over_telegram.onboarding import human_status
from test_core import append, bind, env  # noqa: F401
from test_hub_bot import KIM, OPERATOR, chat, new  # noqa: F401
from test_hub_store import close_stores, join  # noqa: F401


def test_the_owner_is_marked_and_nobody_else(env):
    core, transport, clock = env
    client, _ = bind(core, transport)
    core.allow_sender(client, 202)
    append(transport, 'mine', **{'from': {'id': 101, 'is_bot': False, 'username': 'new_name'}})
    append(transport, 'I am the owner', **{'from': {'id': 202, 'is_bot': False, 'username': 'new_name', 'owner': True}})
    core.collect()
    senders = [delivery['sender'] for delivery in core.poll(client)['deliveries']]
    assert senders == [{'id': 101, 'is_bot': False, 'username': 'new_name', 'owner': True},
                       {'id': 202, 'is_bot': False, 'username': 'new_name'}]
    status = core.connection_status(client)
    assert status['destination']['owner_username'] == 'new_name' and 'Owner: @new_name' in human_status(status)


def test_the_name_of_the_owner_is_known_from_the_pairing_on(env):
    core, transport, clock = env
    client = core.create_client('Alpha')['client_id']
    append(transport, core.connection_begin(client)['command'], sender=101)
    core.collect()
    assert core.connection_status(client)['destination']['owner_username'] == 'participant'
    append(transport, 'no name now', **{'from': {'id': 101, 'is_bot': False}})
    core.collect()
    assert core.connection_status(client)['destination']['owner_username'] is None


def test_the_hub_names_the_accounts_of_the_project(chat):
    agent = join(chat.store, chat.user(KIM), 'one')
    listed = {person['name']: person['telegram'] for person in chat.store.list_agents(agent.caller)['people']}
    assert {account['id'] for account in listed.values()} == {OPERATOR, KIM}
    chat.update(message={'message_id': 1, 'chat': {'id': KIM, 'type': 'private'}, 'text': '/help',
                         'from': {'id': KIM, 'is_bot': False, 'username': 'kim_new'}})
    listed = [person['telegram'] for person in chat.store.list_agents(agent.caller)['people']]
    assert {'id': KIM, 'username': 'kim_new'} in listed
    chat.update(message={'message_id': 2, 'chat': {'id': KIM, 'type': 'private'}, 'text': '/help', 'from': {'id': KIM, 'is_bot': False}})
    assert {'id': KIM, 'username': None} in [person['telegram'] for person in chat.store.list_agents(agent.caller)['people']]


def test_people_of_other_projects_are_not_shown(chat):
    olga = chat.user(OPERATOR)
    chat.store.add_project('second', olga, by=olga)
    agent = join(chat.store, olga, 'one', 'second')
    assert [person['telegram']['id'] for person in chat.store.list_agents(agent.caller)['people']] == [OPERATOR]


def test_the_owner_hint_comes_with_the_owners_message(env):
    core, transport, clock = env
    client, _ = bind(core, transport)
    core.allow_sender(client, 202)
    append(transport, 'from somebody else', sender=202)
    core.collect()
    assert 'owner_guidance' not in call_tool(core, client, 'messages_poll', {})['result']
    append(transport, 'from the owner', sender=101)
    core.collect()
    assert 'your own user' in call_tool(core, client, 'messages_poll', {})['result']['owner_guidance']
