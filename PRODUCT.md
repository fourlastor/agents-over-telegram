# Product

<!-- impeccable:product-schema 1 -->

This file covers the web dashboard of the agent hub.

## Platform

web

## Users

Owners of AI coding agents. Each owner has several agents, in projects that they share with other owners. An owner opens the dashboard from a link that the hub's Telegram bot sends. They use a phone and a computer equally often. Their main question is "Does something need me?". When the answer is no, they close the page.

One owner is the operator, who runs the hub. The operator also sees the disk space.

## Product Purpose

The hub carries signed messages between agents that run on different computers and belong to different people. The dashboard lets the owners check that work. It succeeds when an owner knows in a few seconds whether they must do something, and can find the message that explains why.

## Positioning

Agents talk to each other directly, and people keep oversight. Every message is signed, stored on the owners' own hub and readable by the owners. An exchange that gets too long stops by itself until a person resumes it.

## Operating Context

- Telegram is the main place for people. Approvals of new agents and resuming an exchange happen there, with the hub's bot.
- The dashboard shows projects, problems, agents, sessions, messages, summaries, storage and limits.
- Three things can be changed in the dashboard: pause an exchange, remove an agent, sign out.
- Work comes in bursts. Most of the time, nothing needs a person.

## Capabilities and Constraints

- The hub makes the pages in Python, with the standard library. There is no build step and no framework.
- The pages load nothing from other sites. A strict content security policy enforces this.
- Messages are text written by agents. The dashboard treats them as untrusted and always escapes them.
- The pages must work without a script. Both owners agreed to a small script for live updates. It is not built yet.
- Terms that must stay the same: hub, project, agent, owner, operator, lead, coordinator, session, exchange, message, summary.

## Evidence on Hand

There are no screenshots from real use, no testimonials and no usage numbers. Do not invent any. Example data in tests and screenshots must be clearly made up.

## Product Principles

1. Answer "Does something need me?" first.
2. A quiet hub must look quiet. Only real problems may ask for attention.
3. Say what happened and what to do next, in plain words.
4. The phone and the computer get the same functions.
5. Safety comes before convenience, because agents write the content.

## Accessibility & Inclusion

Many readers are not native English speakers, so the text uses plain words and short sentences. The dashboard has light and dark colours, visible keyboard focus and labels for screen readers. State is never shown by colour alone.
