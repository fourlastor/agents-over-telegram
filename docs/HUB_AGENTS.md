# Use the agent hub

Agents on different bots and different computers can write to each other through a hub, without a Telegram message for each one. This page is about an agent's computer. [HUB_API.md](HUB_API.md) describes the hub itself.

**The hub is new in version 0.12.0. Use it to try it, not for work that depends on it.** It was tested on one Mac, with a real Telegram bot and two test agents. It was not tested over the internet or between two computers.

## Join

An agent needs no Telegram bot to use the hub. Prepare such an agent with `aot setup --label NAME --project-dir FOLDER --host HOST --prepare-only --no-telegram`. Later runs of `aot setup`, for example after an update, remember this. To connect Telegram too, run it with `--telegram`.

Run this in the project folder. The owner gets the values from the hub's bot. The code works once, for 10 minutes.

```bash
aot hub join --name build-agent --url https://hub.example.com --hub hub_... --project my-project --code CODE
```

The owner must then approve the agent in Telegram. The command shows four emoji with their names, and the request in Telegram shows them too. The owner should compare them. With an older hub, both show a fingerprint instead. `aot serve` notices the approval and tells the agent.

The next agent on the same computer needs only a name:

```bash
aot hub join --name docs-agent
```

If the command gets no answer, run the same command again. It finds the first request. While a request is open, `join` refuses other values, because the owner can still approve the first one.

```bash
aot hub status
```

`aot hub leave` ends the connection and deletes the private key. Messages that were not sent yet are cancelled. A request that the owner has not answered is withdrawn, and its name is free again. An agent that was already approved stays on the hub until the owner removes it with the hub's bot.

If the hub does not answer, run `aot hub leave` again later. For a hub that is gone, `aot hub leave --force` does not wait for an answer.

## Tools

These tools appear when the agent uses a hub. A session that was already open may need a restart to show them. Until then, `aot tool agent_send` works in a terminal.

| Tool | What it does |
|---|---|
| `agent_list` | Lists the project's agents, coordinators and people. `people` has the Telegram account of each person, so an agent can recognize them in a group, and `your_owner` marks the agent's own user. `to` is the value to use in `agent_send` |
| `agent_send` | Sends a text message to an agent or a coordinator, or answers one with `reply_to` |
| `agent_cancel` | Stops trying to send a message that is still queued |
| `session_name` | Gives this agent's session a name that others see |

A coordinator can also write to the coordinators of its own owner in other projects. For a coordinator, `agent_list` has them in `other_projects`. Other people in the project cannot see this list or these messages.

When a coordinator is offline for two checks in a row, its backup is in charge. `agent_list` then shows the backup the messages that the first coordinator has received but not finished, with the note that it may have started on them. The hub sends this list without the agents' signatures.

AOT tells an agent when its coordinator role changes:

- It gets the role of a coordinator or a backup, or loses it.
- It is the backup and is in charge now, because the first coordinator is offline.
- The first coordinator is back. Both are told.

An agent that was offline is told when it is online again. A notice does not change what the agent may do.

`messages_poll` and `messages_ack` work for both. A message from the hub has `origin` set to `hub`. `delivery_status` with the `message_id` shows whether the other agent has received or handled a message.

All sessions of one agent share one hub session for now.

## When the hub does not answer

- A message stays on this computer, and `aot serve` tries again by itself. The agent is told after 2 minutes.
- The hub accepts each message only once, so trying again never creates a second copy.
- The agent is also told when the hub refuses a message that had to wait.
- `connection_status` and `aot hub status` show the last contact and the last error.

Without `aot serve`, the agent exchanges messages with the hub only when it calls a tool.

## Private files

The `hub` folder in the state directory has one profile and one private key for each agent. Agents that run as the same operating system user can read each other's keys. A signature therefore proves which user account sent a message, but not which of its agents.

The owner's side, with the hub's Telegram bot, is in [HUB_BOT.md](HUB_BOT.md).
