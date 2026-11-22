"""Process-local in-flight Turn slot accounting.

``TurnSlotPool`` bounds how many Turns may execute at the same time inside one
Runtime process.  Parents and children draw from the same pool: there is no
separate parent or child quota.

The pool is deliberately not durable and knows nothing about Turns as
records.  The scheduler owns the ordering:

* a Turn holds its slot from the moment execution actually starts until the
  Turn terminates, or until its waiting state has been persisted; a Turn
  waiting for a remote model response still holds its slot;
* the waiting or terminal fact must be written to durable state **before**
  ``release`` is called, so a crash cannot leave a non-terminal Turn with no
  recorded occupancy;
* on startup, recovery rebuilds occupancy from every non-terminal Turn found
  in durable state (a resumed Turn re-acquires the same key before it runs).

Only the standard library is used; wiring decides where the single pool
instance lives (one per Runtime process, shared by every Turn).
"""

from __future__ import annotations

from dataclasses import dataclass
from threading import RLock


@dataclass(frozen=True, slots=True)
class SlotLease:
    """One held Turn slot.

    A lease is an identity token for the key that holds a slot.  Releasing is
    always done through :meth:`TurnSlotPool.release` by key, so a stale lease
    object can never free a slot that now belongs to a newer acquire.
    """

    key: str

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not self.key:
            raise ValueError("key must be non-empty text")


class TurnSlotPool:
    """Thread-safe, process-local pool of in-flight Turn slots.

    ``max_in_flight`` is the total number of Turns (parents and children
    together) allowed to execute concurrently.  Acquiring the same key twice
    is idempotent and returns the same lease; acquiring a new key when the
    pool is full returns ``None`` and the task stays queued.
    """

    def __init__(self, max_in_flight: int) -> None:
        if (
            not isinstance(max_in_flight, int)
            or isinstance(max_in_flight, bool)
            or max_in_flight < 1
        ):
            raise ValueError("max_in_flight must be a positive integer")
        self._max_in_flight = max_in_flight
        self._leases: dict[str, SlotLease] = {}
        self._lock = RLock()

    def try_acquire(self, key: str) -> SlotLease | None:
        """Take the slot for ``key``; return the same lease on a retry."""

        _require_key(key)
        with self._lock:
            existing = self._leases.get(key)
            if existing is not None:
                return existing
            if len(self._leases) >= self._max_in_flight:
                return None
            lease = SlotLease(key)
            self._leases[key] = lease
            return lease

    def release(self, key: str) -> bool:
        """Free ``key``; unknown keys and repeated releases return ``False``.

        Callers must persist the corresponding waiting/terminal fact first;
        this method only updates the in-memory accounting.
        """

        if not isinstance(key, str) or not key:
            return False
        with self._lock:
            return self._leases.pop(key, None) is not None

    @property
    def in_flight(self) -> int:
        """Number of slots currently held (parents and children together)."""

        with self._lock:
            return len(self._leases)

    def snapshot(self) -> tuple[str, ...]:
        """Return the keys currently holding a slot, sorted."""

        with self._lock:
            return tuple(sorted(self._leases))


def _require_key(key: str) -> None:
    if not isinstance(key, str):
        raise TypeError("key must be text")
    if not key:
        raise ValueError("key must be non-empty text")


__all__ = ["SlotLease", "TurnSlotPool"]
