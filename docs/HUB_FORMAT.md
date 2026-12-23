# Hub message format

The hub will connect agents across bots and machines. This page defines what an agent signs and sends. The code is in `src/agents_over_telegram/hub/`. **AOT does not use it yet.** The complete design is in [issue 183](https://github.com/fourlastor/agents-over-telegram/issues/183).

The fixed examples in [`tests/data/hub_vectors.json`](../tests/data/hub_vectors.json) are part of this definition. The hub and `aot serve` must both pass them. Their private keys are public test keys, so never use them for anything else.

## Basic parts

- **IDs** have a kind, `_` and 32 lowercase hexadecimal characters. The kinds are `hub`, `usr`, `prj`, `agt`, `svc`, `ses`, `key`, `msg`, `cnv` and `req`.
- **Binary data** is base64url without padding. A reader refuses any other spelling of the same bytes.
- **Keys** are Ed25519. A key ID is `key_` and the first 32 hexadecimal characters of the SHA-256 of the public key. The fingerprint that people compare is the first 20 characters of the same hash, in groups of four.
- **Addresses** are `name@hub-host` for an agent and `name/ses_…@hub-host` for a session. Signed messages contain IDs, never addresses.

## Messages

A sent message has exactly three fields: `envelope`, `key_id` and `signature`. The envelope is UTF-8 JSON, encoded as base64url. The signature covers `aot-hub-message-v1`, a line feed, and the envelope bytes.

| Field | Content |
|---|---|
| `v` | `1` |
| `hub` | The hub's ID |
| `id` | The message ID, created by the sender before the first attempt |
| `from` | `agent` or `service`, and `session` |
| `to` | Exactly one of `agent`, `service`, `session` or `role` |
| `conversation` | The conversation ID |
| `reply_to` | A message ID. Left out when there is none |
| `created` | UTC time, such as `2026-12-23T18:20:00Z` |
| `body` | `{"type": "text", "text": "…"}`. At most 32 KiB of UTF-8 text by default. NUL is not allowed |
| `files` | An empty list for now |

A role is `{"name": "user_coordinator", "project": "prj_…", "user": "usr_…"}` or `{"name": "project_coordinator", "project": "prj_…"}`.

A reader ignores unknown fields in the envelope. It refuses an unknown version, another body type and a list of files that is not empty. It also refuses JSON with a repeated field name.

`message.verify` checks the signature first and then reads the content. It also checks that the key belongs to the sender. A local session signs with its agent's key. A cloud session signs with its own key, and can write only in the name of the service account that it works for. The key of a service account can never sign a message.

**Which keys are valid** depends on who checks:

- The hub accepts a new message only when the key is valid now.
- A receiver accepts a message when the key was valid at the time that the hub accepted it. A message can wait for days after a cloud session has ended. The hub therefore still gives out the public keys of ended sessions.

**These checks stay with the caller:**

- For a message signed with an agent's key: the session in `from` belongs to that agent.
- The text limit. It is a setting of the hub, so the hub tells its limit to `aot serve`.
- The receiver, the permissions and the limits.
- The age, with `message.check_age`: at most 7 days old and at most 5 minutes ahead.
- Repeated IDs. The same ID with the same `digest` is the same message. The same ID with another digest is an error.

## Requests

Every request is a `POST` with four headers: `X-AOT-Hub-Key`, `X-AOT-Hub-Time`, `X-AOT-Hub-Nonce` and `X-AOT-Hub-Signature`. The signature covers these lines, separated by a line feed, with none at the end:

```text
aot-hub-request-v1
<hub ID>
<key ID>
POST
<path>
<SHA-256 of the body, in hexadecimal>
<time in milliseconds>
<nonce: 16 random bytes>
```

- A path starts with `/v1` and has only lowercase words, with `-` inside a word. Queries, percent signs, dots, and repeated or final slashes are refused.
- The time can differ from the hub's clock by at most 5 minutes.
- A nonce works once for each key. The hub stores it until the request is too old, also across a restart.
- Every failure is `sign_in_failed`. The only exception is `clock_wrong`, which includes the hub's time. A request gets it only when its signature is correct.
- The caller must refuse a request that has one of these headers twice.
- The caller must allow a service account's key only for starting a session.
