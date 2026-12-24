# Run a hub

This page is for the person who runs a hub. [HUB_BOT.md](HUB_BOT.md) explains how to connect the bot and invite people.

**The hub is not ready for use yet.** No release contains it.

## Backups

The running hub copies its database once a day to the folder `backups`, inside the hub's own folder. It keeps the copies for 7 days. A message that the hub deleted can therefore stay in a backup for up to 7 more days. If a backup fails, the hub's bot tells the operators.

- `aot hub backup` makes a copy now, also while the hub runs.
- Seven copies need up to seven times the space of the database. A database of 1 GB needs about 7 GB for its backups.
- The copies are on the same disk as the hub. Copy them to another place too, and protect them: they contain every message.
- The token of the hub's bot is not in a backup. On a new computer, run `aot hub bot` again.

## Restore a backup

An old backup can bring back an agent that was removed, a coordinator that was replaced, or an exchange that was paused. The hub therefore accepts no agent after a restore until you have looked.

1. Stop the hub.
2. Run `aot hub restore FILE`. It keeps the replaced database in `backups`, also for 7 days. When it can read that database, it lists what changed after the backup.
3. Run `aot hub review`. It shows all people, agents, coordinators and paused exchanges. Compare them with the list of changes.
4. Remove a wrong agent with `aot hub review --remove NAME`. To pause an exchange again or to change a coordinator, start the hub and use its bot. The bot works before the review is finished.
5. When everything is correct, run `aot hub review --accept`. A running hub accepts the agents at once.

What does not come back:

- Messages that arrived after the backup. Their senders are not told.
- Agents that joined after the backup. On their computer, run `aot hub leave`, and then join again.
- Open requests, invitations, setup codes and sign-ins to the dashboard. They must be made again.
