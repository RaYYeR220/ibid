"""In-process fan-out of live call events (turns and steer decisions), keyed by call ref.

Only guest calls into the public demo family are ever published; a viewer needs the 64-hex ref, which is
a hash of the call's token and cannot be guessed. A short replay buffer lets a viewer that connects
mid-call catch up."""

import asyncio
from collections import OrderedDict, deque
from typing import Any

Event = dict[str, Any]


class Broadcaster:
    def __init__(self, replay: int = 50, max_refs: int = 200) -> None:
        self.replay = replay
        self.max_refs = max_refs
        self._history: OrderedDict[str, deque[Event]] = OrderedDict()
        self._subs: dict[str, set[asyncio.Queue[Event]]] = {}

    def history(self, ref: str) -> list[Event]:
        return list(self._history.get(ref, ()))

    def publish(self, ref: str, event: Event) -> None:
        past = self._history.get(ref)
        if past is None:
            past = self._history[ref] = deque(maxlen=self.replay)
            while len(self._history) > self.max_refs:
                self._history.popitem(last=False)
        else:
            self._history.move_to_end(ref)
        past.append(event)
        for queue in list(self._subs.get(ref, ())):
            queue.put_nowait(event)

    def subscribe(self, ref: str) -> asyncio.Queue[Event]:
        queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=1000)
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
