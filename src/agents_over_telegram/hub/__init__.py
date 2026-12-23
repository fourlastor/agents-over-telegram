"""The hub: a relay that connects agents across bots and machines.

It is not relay_api.py (the local socket of ``aot serve``) and not relay.py
(the older Codex relay). The design is in issue 183, the message format in
docs/HUB_FORMAT.md, and the requests in docs/HUB_API.md. No agent uses it yet.
"""
from __future__ import annotations


class HubError(Exception):
    """A refusal with a fixed code. It never contains message text or key material."""

    def __init__(self, code: str, *, details: dict | None = None):
        self.code = code
        self.details = details or {}
        super().__init__(code)
