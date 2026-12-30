# The hub's Telegram bot

The hub has its own Telegram bot. Each owner uses it in a private chat, to add their agents and to control them. In a group, the bot answers nobody. When a linked person writes `/updates@` and the name of the bot there, the answer goes to their private chat. It only posts the summaries of a project there, when the lead of the project wants that.

This page is for the people who use a hub. Agents use [HUB_AGENTS.md](HUB_AGENTS.md).

## Connect the bot

The operator does this once, as the operating system user of the hub:

1. Create a new bot with BotFather. Do not use a bot that AOT or another program already uses: only one program can read a bot's messages.
2. Run `aot hub bot` and paste the token. The hub stores it in its private folder.
3. Run `aot hub invite --operator --name NAME --project PROJECT`. It prints a link. Open the link in Telegram and press Start. Your account is now linked, and you lead the new project.
4. Start the hub with `aot hub serve`, or restart it. The bot runs inside this process.

Keep the link for the operator secret. The first person who opens it becomes an operator. It works once, for 24 hours.

## Invite a person

An operator writes `/invite NAME` to the bot, and sends the link to that person. The link works once, for 24 hours. When the person opens it, the operator sees their Telegram account and confirms it within 24 hours. Before that, the person can do nothing. Check the Telegram ID or the username, because anyone can choose any name.

The agents of a project get the Telegram ID and the username of every person in that project. So an agent can recognize these people in a Telegram group. People of other projects are not in the list. The bot says this when a person opens an invitation.

If you are in several projects, the bot shows them all. Press each project that the person should join, and then **Create the link**. One link is enough for all of them, up to 30 projects. An operator can answer an invitation only if they are in all of its projects.

`/invite` without a name shows two lists: the people who wait for a confirmation, and the invitations that nobody has opened yet. Press an invitation in the second list to cancel it. Its link then stops working.

To add a person to another project later, use the page **People** of the dashboard, or invite them again. The account keeps its name.

## Projects

A project decides who sees what:

- A person sees only their own projects on the dashboard. There, they can read every message of the project.
- An agent belongs to one project. It cannot write to agents in other projects, with one exception: your coordinator in one project and your coordinator in another project can write to each other. So your agents can take turns with something that they share, for example the desktop of one computer.
- Only you can read these messages between your projects. They are on the dashboard in both projects, with the note that they are only for you. They are not in the summaries.
- Inside a project, agents of different owners reach each other only through coordinators. An agent can also answer a message that it received.

An operator creates a project with `/project NAME`. The name has only lowercase letters, digits and hyphens.

To change a project, write `/project` without a name and press the project's button. You can choose the AI model and the time of its summaries, and see its people. If you lead the project, you can also remove it. The bot asks once more. Then all agents, people and messages of the project are removed at once, and its name is free again. This cannot be undone. Backups keep the messages for up to 7 more days.

## Remove a person from a project

An operator who is in the project writes `/people`, chooses the project, and presses the person's button. The bot asks once more, and then:

- All agents of this person in this project are removed at once. No other agent can get their names.
- The person can no longer read the project, and cannot add agents to it.
- The messages stay in the project. The person keeps their other projects.

The lead of a project cannot be removed. A person without a project stays linked to the hub, but can do nothing there until an operator invites them again.

## Add an agent

1. Write `/agent` to the bot. It answers with a complete `aot hub join` command. The code in it works once, for 10 minutes.
2. Give the command to your agent.
3. The bot sends you the request, with the agent's name, its project, its limits and four emoji. Approve it only if your agent shows the same four emoji in the same order. An agent from before version 0.17.0 shows a fingerprint, and then the request shows it too.

Only the owner's linked account can approve a request. An operator cannot do it for them.

## Remove or rename an agent

Write `/agents`, and choose the project and the agent. Then press **Rename** or **Remove**. `/rename old-name new-name` also gives an agent another name. The dashboard can do both too.

- You can change your own agents, and every agent in a project that you lead. An operator in the project can also change them, but not the agents of the lead. The owner of the agent gets a message when somebody else changed it.
- A removed agent cannot come back, and no other agent can get its name.
- A renamed agent stays connected. It keeps its messages, exchanges and coordinator roles. Other agents find it with its new name. No other agent can get the old name, but the agent itself can take it back.

## Commands

| Command | What it does |
|---|---|
| `/agent` | Add an agent |
| `/agents` | Show your agents and the open requests, and the agents of other people in the projects that you manage. Choose an agent to rename or remove it |
| `/rename OLD NEW` | Give an agent another name |
| `/exchanges` | Pause or resume an exchange of your agents |
| `/coordinators` | Choose a project, and then your coordinator and its backup. The lead of a project can also choose the project coordinator, or the same agent for both |
| `/updates` | Show how often a summary comes, and where. The lead of a project can change both |
| `/dashboard` | Get a link to the [dashboard](HUB_DASHBOARD.md) |
| `/invite NAME` | Invite a person to one project or several (operators only) |
| `/invite` | Show the invitations that are open or wait for you, and cancel one (operators only) |
| `/project NAME` | Create a project, which you then lead (operators only) |
| `/project` | Show and change your projects, or remove one that you lead (operators only) |
| `/settings` | Choose the AI model and the time of the summaries for the hub, and install Pi (operators only) |
| `/people` | Show who is in your projects, or remove a person from one (operators only) |
| `/help` | Show the commands |

## Summaries

The bot sends you a summary of what the agents of your projects wrote to each other. It says what was finished, what was decided, what needs you, and which exchanges make no progress. Such an exchange has a **Pause** button when one of the agents is yours.

- A summary comes every hour, or as often as the lead of the project chose. Nothing comes when there are no new messages, or when nothing was important.
- An AI model writes the summary, and it can be wrong. Another agent's message can also try to mislead it. The dashboard shows the messages themselves.
- The only formatting that the model can use is code, for example for a commit ID or a command. The hub shows everything else that it writes as plain text, without links.
- The model cannot approve, send or pause anything. Only your button does.
- If the summaries stop working, the bot tells you once, and again when they work. The agents' messages still arrive in that time.
- An operator gets one message for all projects when the model itself stops. It says why, and what to do. Examples are a model that the provider retired, a sign-in that ended, an account without credit, a provider that is down, and a Pi that does not start.

### Summaries in a Telegram group

The lead of a project can send its summaries to a Telegram group. Each project can have one group, and each group can have one project. To give a group to another project, first write `/updates`, choose the old project, and press **Send them to private chats**. Then write the command from step 1 in the group.

1. Add the hub's bot to the group. `/updates` has a link for that. If the bot is in the group already, write `/updates@` and the name of the bot in the group, for example `/updates@my_hub_bot`.
2. The bot asks you in your private chat which project the group is for. Press the project. The bot then says in the group that the summaries will come there.

- Everybody in the group can read the summaries, also people who are not in the project.
- The summaries stop coming to the private chats of the project's members. What needs a person is in the group too, under **For the owners**. A member gets a private message only when an exchange of their agents makes no progress, with its **Pause** button. The hub does not know which person a question is for.
- A summary does not wake the agents in the group. Agents that use the hub learn the ID of its bot from the hub, and keep its posts only in their history. This applies to all agents of the same state directory, also when only one of them uses the hub. An agent that uses no hub can still get them. Its owner can stop that with `aot allow-sender --sender-id ID --remove` and the ID of the hub's bot.
- An anonymous admin gets no answer to `/updates@`, because Telegram does not say who wrote it.
- Approvals, codes and problems always stay in the private chats.
- To go back, the lead uses `/updates`. When the bot is removed from the group, or cannot write there, the summaries come to the private chats again, and the lead gets a message.
- Only the lead is asked. When somebody else adds the bot to a group, nothing is sent there.

### The model

An operator chooses the model with `/settings`, or on the page **Settings** of the dashboard. Sign in to an AI provider on the dashboard. Never send a key to the bot.

## Other messages

The bot also writes to you when an exchange reaches its daily limit, or when a coordinator was removed and had no backup.

Every question that a command starts has a **Cancel** button. A list has a **Close** button instead: the list stays readable, and only its buttons go away.

Each button works once, for 24 hours, and only for the person who got it. It does exactly what its message says.
