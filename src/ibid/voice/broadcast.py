"""In-process fan-out of live call events (turns and steer decisions), keyed by call ref.

Only guest calls into the public demo family are ever published. A ref must be registered (when the browser
session that owns it is issued) before anything is kept for it or anyone may watch it, and registrations
expire. A viewer needs the 64-hex ref, a hash of the call's token, which cannot be guessed. A short replay
buffer lets a viewer that connects mid-call catch up; subscribers are capped."""

import asyncio
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from typing import Any

Event = dict[str, Any]


class TooManySubscribers(Exception):
    pass


class Broadcaster:
    def __init__(
        self,
        replay: int = 50,
        max_refs: int = 200,
        max_subs: int = 50,
        per_ref: int = 3,
        queue_size: int = 1000,
        register_ttl_s: float = 30 * 60,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.replay = replay
        self.max_refs = max_refs
        self.max_subs = max_subs
        self.per_ref = per_ref
        self.queue_size = queue_size
        self.register_ttl_s = register_ttl_s
        self.clock = clock
        self._history: OrderedDict[str, deque[Event]] = OrderedDict()
        self._subs: dict[str, set[asyncio.Queue[Event]]] = {}
        self._registered: OrderedDict[str, float] = OrderedDict()

    def clear(self) -> None:
        self._history.clear()
        self._subs.clear()
        self._registered.clear()

    def register(self, ref: str) -> None:
        """A browser session was issued for this ref: it may now be watched, for register_ttl_s."""
        now = self.clock()
        self._registered.pop(ref, None)
        self._registered[ref] = now + self.register_ttl_s
        while self._registered and (
            len(self._registered) > self.max_refs or next(iter(self._registered.values())) <= now
        ):
            gone, _ = self._registered.popitem(last=False)
            self._history.pop(gone, None)

    def is_registered(self, ref: str) -> bool:
        until = self._registered.get(ref)
        if until is None:
            return False
        if until <= self.clock():
            del self._registered[ref]
            self._history.pop(ref, None)
            return False
        return True

    def history(self, ref: str) -> list[Event]:
        return list(self._history.get(ref, ()))

    def publish(self, ref: str, event: Event) -> None:
        """Never raises: a slow viewer must not break the voice path."""
        if not self.is_registered(ref):
            return
        past = self._history.get(ref)
        if past is None:
            past = self._history[ref] = deque(maxlen=self.replay)
        past.append(event)
        for queue in list(self._subs.get(ref, ())):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

    def has_room(self, ref: str) -> bool:
        total = sum(len(q) for q in self._subs.values())
        return total < self.max_subs and len(self._subs.get(ref, ())) < self.per_ref

    def subscribe(self, ref: str) -> asyncio.Queue[Event]:
        if not self.has_room(ref):
            raise TooManySubscribers(ref)
        queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=self.queue_size)
        self._subs.setdefault(ref, set()).add(queue)
        return queue

    def unsubscribe(self, ref: str, queue: asyncio.Queue[Event]) -> None:
        subs = self._subs.get(ref)
        if subs is None:
            return
        subs.discard(queue)
        if not subs:
            del self._subs[ref]


broadcaster = Broadcaster()
