"""The hub connections of ``aot serve`` (issue #184).

Each agent that uses a hub has two threads here. One holds the long request
that ends when a message arrives. The other does all the work: it fetches
messages, reports what the agent has acknowledged, and sends what waits. The
hub is never needed to collect from Telegram, and the other way around.
"""
from __future__ import annotations

import random
import threading
import time

from . import hub_agent, hub_inbox, hub_link
from .core import CoreError
from .credentials import CredentialError
from .hub import HubError
from .hub_client import WAIT_SECONDS, HubRefused, HubUnavailable

# How often to look for new agents, and for acknowledged or waiting messages.
# These changes can come from another process, so nothing announces them.
TICK = 2.0
APPROVAL_CHECK = 5.0
BACKOFF = 2.0
BACKOFF_MAX = 60.0
# The inbox is full, or the hub keeps announcing messages that it does not give out.
FETCH_PAUSE = 15.0
# After this long without the hub, an agent with a waiting message is told.
DOWN_NOTICE = 120.0
CONTACT_EVERY = 30.0
# A connection that stopped because of an error in our own code starts again after this.
RESTART_PAUSE = 60.0
STOP_SECONDS = 2.0


class Link:
    """One agent's connection. ``service`` has the core, the log and the wake-up of waiting agents."""

    def __init__(self, service, client_id):
        self.service, self.client_id = service, client_id
        self.core = service.core
        self.closing = threading.Event()
        self.work = threading.Event()  # the worker should look now
        self.listen = threading.Event()  # nothing is left to fetch, so the listener may wait on the hub
        self.fetch = True
        self.fetch_after = 0.0
        self.announced = False  # the hub said that a message is waiting
        self.down_since = None
        self.contacted = None
        self.failures = 0
        self.crashed = False
        self.refused = None
        self.threads = [threading.Thread(target=self._guard, args=(target,), name=f'aot-hub-{name}', daemon=True)
                        for name, target in (('work', self._work), ('listen', self._listen))]

    def start(self):
        for thread in self.threads:
            thread.start()

    def stop(self):
        self.closing.set()
        self.work.set()
        self.listen.set()

    @property
    def alive(self):
        return not self.closing.is_set() and all(thread.is_alive() for thread in self.threads)

    def _guard(self, target):
        try:
            target()
        except Exception as error:
            self.crashed = True
            self.service.log(f'aot serve: hub connection stopped ({type(error).__name__}); starting it again in {RESTART_PAUSE:.0f}s')
        finally:
            self.stop()

    # --- What both threads report ---

    def _up(self):
        now = self.service.clock()
        if self.down_since is not None:
            if self.failures > 1:
                self.service.log('aot serve: the hub answers again')
            # Messages may have arrived, and ours may have waited.
            self.fetch = True
            self.work.set()
        elif self.contacted is not None and now - self.contacted < CONTACT_EVERY:
            return
        self.down_since, self.failures, self.contacted = None, 0, now
        hub_link.contact(self.core, self.client_id)

    def _down(self, error):
        """Remember a failure. Returns the seconds to wait before the next attempt."""
        code = (error.code if isinstance(error, HubRefused) else
                str(error) if isinstance(error, HubUnavailable) else getattr(error, 'code', type(error).__name__))
        if self.down_since is None:
            self.down_since = self.service.clock()
        self.failures += 1
        if self.failures == 2:
            # One failure is normal: a proxy can end the long request at any time.
            self.service.log(f'aot serve: no connection to the hub ({code}); trying again')
        try:
            hub_link.contact(self.core, self.client_id, code)
        except CoreError:
            pass  # Only for the status, and the local database may be the problem.
        if code == 'sign_in_failed':
            self._tell('sign-in', 'The hub does not accept this agent any more. Its owner may have removed it. Messages '
                                  'to other agents stay on this computer. Tell the user.')
        elif code == 'clock_wrong':
            self._tell('clock', 'The hub refuses this computer because its clock is wrong. Tell the user.')
        # Different for each agent and computer, so that they do not all come back in the same second.
        return min(BACKOFF_MAX, BACKOFF * 2 ** min(self.failures - 1, 8)) * random.uniform(0.8, 1.2)

    def _tell(self, name, text, **fields):
        """Tell the agent, once for each key and name."""
        profile = hub_agent.read(self.core.state_dir, self.client_id)
        with self.core._tx() as db:
            hub_inbox.notice(self.core, db, self.client_id, profile['hub'], f"{name}:{profile['key']}", text, **fields)
        self.service.notify()

    # --- The worker ---

    def _work(self):
        state = self.core.state_dir
        pause = 0.0
        while not self.closing.is_set():
            self.work.wait(pause)
            self.work.clear()
            if self.closing.is_set():
                return
            try:
                profile = hub_agent.read(state, self.client_id)
                if profile is None or profile['status'] not in ('waiting', 'approved'):
                    return
                if profile['status'] == 'waiting':
                    pause = self._ask_for_approval()
                    continue
                self._exchange(hub_agent.connect(state, profile, timeout=20))
                pause = TICK
            except (HubUnavailable, HubRefused, CoreError, CredentialError) as error:
                if getattr(error, 'code', None) in ('client_revoked', 'invalid_client', 'hub_not_connected'):
                    return
                pause = self._down(error)
            self._tell_when_down()

    def _ask_for_approval(self):
        try:
            answer = hub_agent.check(self.core, self.client_id)
        except (HubUnavailable, HubRefused):
            return APPROVAL_CHECK * 2
        if answer['status'] == 'approved':
            self.service.log('aot serve: an agent joined the hub')
            self._tell('approved', f"The owner approved this agent. Its name on the hub is {answer['name']}. "
                                   'agent_list shows the other agents, and agent_send writes to them.')
            return 0.0
        if answer['status'] in ('declined', 'expired'):
            self._tell(answer['status'], answer['next_step'])
        return APPROVAL_CHECK

    def _exchange(self, api):
        if self.fetch and self.service.clock() >= self.fetch_after:
            result = hub_link.receive(self.core, self.client_id, api)
            self._up()
            # A full page can have more behind it. Otherwise the hub says when there is more.
            self.fetch = result['full'] or result['fetched'] == hub_link.FETCH
            if result['full'] or (self.announced and not result['new']):
                self.fetch_after = self.service.clock() + FETCH_PAUSE
            self.announced = False
            if result['new']:
                self.service.notify()
            self._log_refused(result['refused'])
            if self.fetch and not result['full'] and result['new']:
                self.work.set()
        if hub_link.has_work(self.core, self.client_id):
            hub_link.report(self.core, self.client_id, api)
            if hub_link.flush(self.core, self.client_id, api)['refused']:
                self.service.notify()
            self._up()
        if not self.fetch:
            self.listen.set()

    def _log_refused(self, codes):
        """Messages that failed a check. They stay on the hub and come again, so each kind is logged once."""
        kinds = ', '.join(sorted(set(codes)))
        if kinds and kinds != self.refused:
            self.service.log(f'aot serve: {len(codes)} hub messages failed a check and were not shown ({kinds})')
        self.refused = kinds or self.refused

    def _tell_when_down(self):
        if self.down_since is None or self.service.clock() - self.down_since < DOWN_NOTICE:
            return
        with self.core._db() as db:
            oldest = db.execute("SELECT message_id,created FROM hub_outbox WHERE client_id=? AND status='queued' "
                                'ORDER BY created,rowid LIMIT 1', (self.client_id,)).fetchone()
        if oldest is None or self.core.clock() - oldest['created'] < DOWN_NOTICE:
            return
        # Named after the message, so one that waits is announced once, also after a restart.
        self._tell(f"down:{oldest['message_id']}",
                   'The hub has not answered for some minutes, so a message that you sent is still waiting. AOT keeps '
                   'trying, so do not send it again. If it is urgent, use a shared Telegram group, and stop the '
                   'waiting one with agent_cancel.', hub_message_id=oldest['message_id'])

    # --- The listener ---

    def _listen(self):
        while True:
            self.listen.wait()
            if self.closing.is_set():
                return
            try:
                profile = hub_agent.read(self.core.state_dir, self.client_id)
                if profile is None or profile['status'] != 'approved':
                    return
                waiting = hub_agent.connect(self.core.state_dir, profile).wait(self.service.wait_seconds)
                if self.closing.is_set():
                    return
                self._up()
            except (HubUnavailable, HubRefused, CoreError, CredentialError) as error:
                if getattr(error, 'code', None) in ('client_revoked', 'invalid_client', 'hub_not_connected'):
                    return
                self.closing.wait(self._down(error))
                continue
            if waiting:
                self.listen.clear()
                self.fetch = self.announced = True
                self.work.set()


class HubService:
    """Keeps a Link for every agent of this state directory that uses a hub."""

    def __init__(self, core, notify=None, log=None, clock=time.monotonic, wait_seconds=WAIT_SECONDS):
        self.core, self.clock, self.wait_seconds = core, clock, wait_seconds
        self.notify = notify or (lambda: None)
        self.log = log or (lambda text: None)
        self.links = {}
        self.not_before = {}
        self.closing = threading.Event()
        self.thread = threading.Thread(target=self._watch, name='aot-hub', daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        """Stop every link. A long request can still be open: its thread ends with the process."""
        self.closing.set()
        self.thread.join(STOP_SECONDS)
        links = list(self.links.values())
        for link in links:
            link.stop()
        deadline = time.monotonic() + STOP_SECONDS
        for link in links:
            if link.threads[0].ident:
                link.threads[0].join(max(0.0, deadline - time.monotonic()))

    def _watch(self):
        while not self.closing.is_set():
            try:
                self.look()
            except Exception as error:
                self.log(f'aot serve: could not look for hub agents ({type(error).__name__})')
            self.closing.wait(TICK)

    def look(self):
        """Start a link for each new agent, and forget those that ended."""
        for client_id, link in list(self.links.items()):
            if not link.alive:
                link.stop()
                del self.links[client_id]
                self.not_before[client_id] = self.clock() + (RESTART_PAUSE if link.crashed else 0)
        for client_id in hub_agent.clients(self.core.state_dir):
            if (client_id in self.links or self.clock() < self.not_before.get(client_id, 0)
                    or not self._wanted(client_id)):
                continue
            self.links[client_id] = link = Link(self, client_id)
            link.start()

    def _wanted(self, client_id):
        try:
            profile = hub_agent.read(self.core.state_dir, client_id)
            if profile is None or profile['status'] not in ('waiting', 'approved'):
                return False
            with self.core._db() as db:
                self.core._client(db, client_id)
        except (CoreError, CredentialError, HubError):
            return False
        return True
