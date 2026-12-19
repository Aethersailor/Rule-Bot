"""Monotonic sliding windows shared by ingress and successful writes."""

from collections import OrderedDict, deque
from collections.abc import Hashable
from time import monotonic


class HourlyLimit:
    """Reservations are synchronous, so check-and-append cannot yield to another task."""

    def __init__(self, max_subjects: int | None = None):
        self.max_subjects = max_subjects
        self._history: OrderedDict[Hashable, deque[float]] = OrderedDict()

    def remaining(self, key: Hashable, limit: int) -> int:
        cutoff = monotonic() - 3600
        # Ordered by last reservation. Expire inactive users without scanning
        # every history on every request, including when at capacity.
        while self._history and next(iter(self._history.values()))[-1] <= cutoff:
            self._history.popitem(last=False)
        history = self._history.get(key)
        if history:
            while history and history[0] <= cutoff:
                history.popleft()
            if history:
                return max(0, limit - len(history))
            del self._history[key]
        if self.max_subjects is not None and len(self._history) >= self.max_subjects:
            return 0
        return limit

    def reserve(self, key: Hashable, limit: int) -> float | None:
        if self.remaining(key, limit) <= 0:
            return None
        now = monotonic()
        if key not in self._history:
            self._history[key] = deque()
        else:
            self._history.move_to_end(key)
        self._history[key].append(now)
        return now

    def rollback(self, key: Hashable, timestamp: float) -> None:
        history = self._history.get(key)
        if history and timestamp in history:
            history.remove(timestamp)
            if not history:
                del self._history[key]
