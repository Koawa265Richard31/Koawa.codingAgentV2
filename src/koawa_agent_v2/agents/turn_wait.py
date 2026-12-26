"""#51 durable parent child-wait set and result ordering.

A parent Turn that dispatches child TASKs records *which* child messages it is
aggregating in ``delegation.wait-registered.v1`` before its wait state is
persisted and before its execution slot is released.  The wait set is replayed
from the event log on restart, so a parent that was already parked when the
process died still knows what it was waiting for.

Two streams are written atomically for one registration:

* ``delegation-wait-<parent_turn_id>`` holds the wait set itself plus the
  ``wait-ready`` / ``wait-resumed`` transitions;
* ``delegation-waiter-<child_agent_id>`` is the reverse index used by the
  notification path: a settled child looks up its waiting parents without
  scanning the whole log.

Every write is one typed event guarded by the exact stream head version and a
deterministic command id, so replaying the same registration is idempotent.
The module stores JSON documents only and never holds handlers or clients.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Mapping
from uuid import NAMESPACE_URL, UUID, uuid5

from ..control.event_store import (
    IdempotencyConflict,
    StreamId,
    StreamWrite,
    WrongExpectedVersion,
)
from .events import (
    MAX_CAS_RETRIES,
    _correlation,
    _event,
    _fingerprint,
    _read_all,
    _read_receipt,
)
from .graph import AgentError
from .messages import MessageKind

WAIT_REGISTERED = "delegation.wait-registered.v1"
WAIT_READY = "delegation.wait-ready.v1"
WAIT_RESUMED = "delegation.wait-resumed.v1"
WAIT_ADVANCE = "delegation.wait-advance.v1"
WAITER_LINKED = "delegation.waiter-linked.v1"

WAIT_STREAM_CATEGORY = "delegation-wait"
WAITER_STREAM_CATEGORY = "delegation-waiter"


def _as_uuid(value: object, name: str) -> UUID:
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        raise AgentError("delegation_wait_invalid") from None


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


@dataclass(frozen=True, slots=True)
class WaitEntry:
    """One child task the parent is aggregating."""

    child_agent_id: UUID
    child_message_id: UUID

    def to_document(self) -> dict[str, str]:
        return {
            "child_agent_id": str(self.child_agent_id),
            "child_message_id": str(self.child_message_id),
        }


@dataclass(frozen=True, slots=True)
class ParentWaitSet:
    """Projection of the latest wait set registered for one parent Turn."""

    parent_turn_id: UUID
    parent_agent_id: UUID
    wait_id: UUID
    entries: tuple[WaitEntry, ...]
    registered_at: str
    ready_at: str | None = None
    resumed_at: str | None = None
    version: int = -1
    #: Global position of the registration event; results delivered after it
    #: are new work for this open wait epoch (results before it were already
    #: visible when the parent registered/waited again).
    registered_position: int = -1

    def to_document(self) -> dict[str, object]:
        return {
            "parent_turn_id": str(self.parent_turn_id),
            "parent_agent_id": str(self.parent_agent_id),
            "wait_id": str(self.wait_id),
            "entries": [entry.to_document() for entry in self.entries],
            "child_agent_ids": [str(item.child_agent_id) for item in self.entries],
            "child_message_ids": [str(item.child_message_id) for item in self.entries],
            "registered_at": self.registered_at,
            "ready_at": self.ready_at,
            "resumed_at": self.resumed_at,
        }


def wait_stream_id(parent_turn_id: UUID) -> StreamId:
    return StreamId(WAIT_STREAM_CATEGORY, parent_turn_id)


def waiter_stream_id(child_agent_id: UUID) -> StreamId:
    return StreamId(WAITER_STREAM_CATEGORY, child_agent_id)


def _parse_entry(value: object) -> WaitEntry:
    if not isinstance(value, Mapping):
        raise AgentError("corrupt_delegation_wait_stream")
    child_agent_id = value.get("child_agent_id")
    child_message_id = value.get("child_message_id")
    if not isinstance(child_agent_id, str) or not isinstance(child_message_id, str):
        raise AgentError("corrupt_delegation_wait_stream")
    try:
        return WaitEntry(UUID(child_agent_id), UUID(child_message_id))
    except ValueError:
        raise AgentError("corrupt_delegation_wait_stream") from None


def rebuild_wait_sets(
    parent_turn_id: UUID, events: tuple,
) -> tuple[ParentWaitSet, ...]:
    """Replay one ``delegation-wait`` stream into registered wait sets."""

    sets: dict[UUID, ParentWaitSet] = {}
    order: list[UUID] = []
    for event in events:
        payload = event.payload
        if payload.get("parent_turn_id") != str(parent_turn_id):
            raise AgentError("corrupt_delegation_wait_stream")
        wait_id = payload.get("wait_id")
        if not isinstance(wait_id, str):
            raise AgentError("corrupt_delegation_wait_stream")
        try:
            parsed_wait_id = UUID(wait_id)
        except ValueError:
            raise AgentError("corrupt_delegation_wait_stream") from None
        if event.event_type == WAIT_REGISTERED:
            parent_agent_id = payload.get("parent_agent_id")
            registered_at = payload.get("registered_at")
            raw_entries = payload.get("entries")
            if (
                not isinstance(parent_agent_id, str)
                or not isinstance(registered_at, str)
                or not isinstance(raw_entries, (list, tuple))
            ):
                raise AgentError("corrupt_delegation_wait_stream")
            try:
                parsed_parent = UUID(parent_agent_id)
            except ValueError:
                raise AgentError("corrupt_delegation_wait_stream") from None
            entries = tuple(_parse_entry(item) for item in raw_entries)
            sets[parsed_wait_id] = ParentWaitSet(
                parent_turn_id=parent_turn_id,
                parent_agent_id=parsed_parent,
                wait_id=parsed_wait_id,
                entries=entries,
                registered_at=registered_at,
                version=event.stream_version,
                registered_position=event.global_position,
            )
            order.append(parsed_wait_id)
        elif event.event_type == WAIT_READY:
            current = sets.get(parsed_wait_id)
            if current is None or current.ready_at is not None:
                raise AgentError("corrupt_delegation_wait_stream")
            ready_at = payload.get("ready_at")
            if not isinstance(ready_at, str):
                raise AgentError("corrupt_delegation_wait_stream")
            sets[parsed_wait_id] = replace(
                current,
                ready_at=ready_at,
                version=event.stream_version,
            )
        elif event.event_type == WAIT_RESUMED:
            current = sets.get(parsed_wait_id)
            if current is None:
                raise AgentError("corrupt_delegation_wait_stream")
            resumed_at = payload.get("resumed_at")
            if not isinstance(resumed_at, str):
                raise AgentError("corrupt_delegation_wait_stream")
            # A parent Turn may be woken once per arriving result while it
            # still waits for the rest of its set: the last wake wins.
            sets[parsed_wait_id] = replace(
                current,
                resumed_at=resumed_at,
                version=event.stream_version,
            )
        elif event.event_type == WAIT_ADVANCE:
            current = sets.get(parsed_wait_id)
            if current is None:
                raise AgentError("corrupt_delegation_wait_stream")
            if not isinstance(payload.get("requested_at"), str):
                raise AgentError("corrupt_delegation_wait_stream")
            sets[parsed_wait_id] = replace(
                current,
                version=event.stream_version,
            )
        else:
            raise AgentError("unknown_delegation_wait_event")
    return tuple(sets[wait_id] for wait_id in order)


def rebuild_waiter_links(
    child_agent_id: UUID, events: tuple,
) -> tuple[tuple[UUID, UUID], ...]:
    """Replay one reverse-index stream into ``(parent_turn_id, wait_id)``."""

    links: list[tuple[UUID, UUID]] = []
    for event in events:
        payload = event.payload
        if payload.get("child_agent_id") != str(child_agent_id):
            raise AgentError("corrupt_delegation_wait_stream")
        if event.event_type != WAITER_LINKED:
            raise AgentError("unknown_delegation_wait_event")
        parent_turn_id = payload.get("parent_turn_id")
        wait_id = payload.get("wait_id")
        if not isinstance(parent_turn_id, str) or not isinstance(wait_id, str):
            raise AgentError("corrupt_delegation_wait_stream")
        try:
            link = (UUID(parent_turn_id), UUID(wait_id))
        except ValueError:
            raise AgentError("corrupt_delegation_wait_stream") from None
        if link not in links:
            links.append(link)
    return tuple(links)


class DelegationWaitRegistry:
    """Durable wait-set registration and notification index."""

    def __init__(self, event_store, *, now) -> None:
        self._event_store = event_store
        self._now = now

    # -- reads ---------------------------------------------------------

    def load_sets(self, parent_turn_id: UUID) -> tuple[ParentWaitSet, ...]:
        events = _read_all(self._event_store, wait_stream_id(parent_turn_id))
        return () if not events else rebuild_wait_sets(parent_turn_id, events)

    def load_latest(self, parent_turn_id: UUID) -> ParentWaitSet | None:
        sets = self.load_sets(parent_turn_id)
        return sets[-1] if sets else None

    def waiting_parent_turns(self) -> tuple[UUID, ...]:
        """Every parent Turn with a durable wait set, in log order.

        Reads the whole event log so a fresh process (empty in-memory caches)
        still finds parents that were already parked before a restart.
        """

        parents: list[UUID] = []
        seen: set[UUID] = set()
        after = 0
        while True:
            page = self._event_store.read_all(
                after_position=after, limit=500,
            )
            if not page:
                break
            for event in page:
                if (
                    event.event_type != WAIT_REGISTERED
                    or event.stream_id.category != WAIT_STREAM_CATEGORY
                ):
                    continue
                try:
                    parent_turn_id = UUID(str(event.stream_id.aggregate_id))
                except (TypeError, ValueError):
                    continue
                if parent_turn_id not in seen:
                    seen.add(parent_turn_id)
                    parents.append(parent_turn_id)
            if len(page) < 500:
                break
            after = page[-1].global_position
        return tuple(parents)

    def waiters_for_child(self, child_agent_id: UUID) -> tuple[UUID, ...]:
        events = _read_all(self._event_store, waiter_stream_id(child_agent_id))
        if not events:
            return ()
        parent_ids: list[UUID] = []
        for parent_turn_id, _wait_id in rebuild_waiter_links(child_agent_id, events):
            if parent_turn_id not in parent_ids:
                parent_ids.append(parent_turn_id)
        return tuple(parent_ids)

    # -- writes --------------------------------------------------------

    def register_wait(
        self,
        *,
        parent_turn_id: UUID,
        parent_agent_id: UUID,
        entries: tuple[WaitEntry, ...],
    ) -> ParentWaitSet:
        entries = tuple(sorted(set(entries), key=lambda item: (
            item.child_agent_id, item.child_message_id,
        )))
        if not entries:
            raise AgentError("delegation_wait_empty")
        for _ in range(MAX_CAS_RETRIES):
            wait_events = _read_all(
                self._event_store, wait_stream_id(parent_turn_id),
            )
            existing_sets = (
                () if not wait_events
                else rebuild_wait_sets(parent_turn_id, wait_events)
            )
            latest = existing_sets[-1] if existing_sets else None
            if latest is not None and latest.resumed_at is None:
                existing_entries = set(latest.entries)
                incoming = set(entries)
                if incoming <= existing_entries:
                    # Equal or subset replay observes the already-registered
                    # open set; only a real superset opens a new epoch.
                    return latest
                # Incremental dispatch before the parent starts waiting:
                # extend the open set into a new registered epoch.
                entries = tuple(sorted(
                    existing_entries | incoming,
                    key=lambda item: (item.child_agent_id, item.child_message_id),
                ))
            epoch = len(existing_sets) + 1
            wait_id = uuid5(
                NAMESPACE_URL,
                "koawa-v2:delegation-wait:"
                + str(parent_turn_id)
                + ":"
                + str(epoch)
                + ":"
                + ",".join(
                    str(item.child_agent_id) + "=" + str(item.child_message_id)
                    for item in entries
                ),
            )
            command_id = uuid5(
                NAMESPACE_URL,
                "koawa-v2:delegation-wait-command:register:"
                + str(parent_turn_id)
                + ":"
                + str(wait_id),
            )
            observed_at = self._now()
            registered_at = _iso(observed_at)
            fingerprint = _fingerprint({
                "operation": "register_wait",
                "parent_turn_id": str(parent_turn_id),
                "parent_agent_id": str(parent_agent_id),
                "wait_id": str(wait_id),
                "entries": [item.to_document() for item in entries],
            })
            receipt = _read_receipt(self._event_store, command_id, fingerprint)
            if receipt is not None:
                return self._latest_or_raise(parent_turn_id)
            wait_version = (
                wait_events[-1].stream_version if wait_events else -1
            )
            registered = _event(
                command_id,
                "wait-registered",
                WAIT_REGISTERED,
                {
                    "parent_turn_id": str(parent_turn_id),
                    "parent_agent_id": str(parent_agent_id),
                    "wait_id": str(wait_id),
                    "entries": [item.to_document() for item in entries],
                    "registered_at": registered_at,
                },
                occurred_at=observed_at,
                correlation_id=_correlation(command_id),
                turn_id=parent_turn_id,
            )
            writes = [
                StreamWrite(
                    wait_stream_id(parent_turn_id),
                    wait_version,
                    (registered,),
                ),
            ]
            link_specs = self._link_writes(
                entries=entries,
                parent_turn_id=parent_turn_id,
                parent_agent_id=parent_agent_id,
                wait_id=wait_id,
                command_id=command_id,
                observed_at=observed_at,
                registered_links=(
                    set()
                    if not wait_events
                    else self._registered_links(wait_events)
                ),
            )
            writes.extend(link_specs)
            try:
                self._event_store.append_batch(
                    tuple(writes),
                    idempotency_key=command_id,
                    request_fingerprint=fingerprint,
                )
            except WrongExpectedVersion:
                continue
            except IdempotencyConflict:
                return self._latest_or_raise(parent_turn_id)
            return self._latest_or_raise(parent_turn_id)
        raise AgentError("delegation_wait_stream_conflict")

    def mark_ready(self, parent_turn_id: UUID) -> ParentWaitSet | None:
        return self._mark_transition(parent_turn_id, WAIT_READY, "ready_at")

    def mark_resumed(
        self, parent_turn_id: UUID, *, trigger_child_id: UUID | None = None,
    ) -> ParentWaitSet | None:
        return self._mark_transition(
            parent_turn_id, WAIT_RESUMED, "resumed_at",
            trigger_child_id=trigger_child_id,
        )

    def mark_advance(self, parent_turn_id: UUID) -> ParentWaitSet | None:
        """Record one advance request for a parked parent.

        The event only advances the wait stream head; its purpose is to let a
        closing driver's ``cancel_turn`` carry a wait-stream version
        precondition, so a slot release that signs up a new driver after the
        closing driver's recheck makes that cancel lose atomically instead of
        cancelling a parent that is being driven again.
        """

        for _ in range(MAX_CAS_RETRIES):
            events = _read_all(self._event_store, wait_stream_id(parent_turn_id))
            sets = () if not events else rebuild_wait_sets(parent_turn_id, events)
            latest = sets[-1] if sets else None
            if latest is None:
                return None
            head_version = events[-1].stream_version if events else -1
            command_id = uuid5(
                NAMESPACE_URL,
                "koawa-v2:delegation-wait-command:advance:"
                + str(parent_turn_id)
                + ":"
                + str(latest.wait_id)
                + ":"
                + str(head_version),
            )
            observed_at = self._now()
            observed_text = _iso(observed_at)
            payload = {
                "parent_turn_id": str(parent_turn_id),
                "parent_agent_id": str(latest.parent_agent_id),
                "wait_id": str(latest.wait_id),
                "requested_at": observed_text,
            }
            fingerprint = _fingerprint({
                "operation": "advance_requested",
                "parent_turn_id": str(parent_turn_id),
                "wait_id": str(latest.wait_id),
                "head_version": head_version,
            })
            receipt = _read_receipt(self._event_store, command_id, fingerprint)
            if receipt is not None:
                return self._latest_or_raise(parent_turn_id)
            event = _event(
                command_id,
                "advance-requested",
                WAIT_ADVANCE,
                payload,
                occurred_at=observed_at,
                correlation_id=_correlation(command_id),
                turn_id=parent_turn_id,
            )
            try:
                self._event_store.append_batch(
                    (
                        StreamWrite(
                            wait_stream_id(parent_turn_id),
                            head_version,
                            (event,),
                        ),
                    ),
                    idempotency_key=command_id,
                    request_fingerprint=fingerprint,
                )
            except WrongExpectedVersion:
                continue
            except IdempotencyConflict:
                return self._latest_or_raise(parent_turn_id)
            return self._latest_or_raise(parent_turn_id)
        raise AgentError("delegation_wait_stream_conflict")

    # -- internals -----------------------------------------------------

    def _mark_transition(
        self,
        parent_turn_id: UUID,
        event_type: str,
        field: str,
        *,
        trigger_child_id: UUID | None = None,
    ) -> ParentWaitSet | None:
        repeatable = field == "resumed_at"
        for _ in range(MAX_CAS_RETRIES):
            events = _read_all(self._event_store, wait_stream_id(parent_turn_id))
            sets = () if not events else rebuild_wait_sets(parent_turn_id, events)
            latest = sets[-1] if sets else None
            if latest is None:
                return None
            if not repeatable and getattr(latest, field) is not None:
                return latest
            command_key = (
                "koawa-v2:delegation-wait-command:"
                + field
                + ":"
                + str(parent_turn_id)
                + ":"
                + str(latest.wait_id)
                + ("" if not repeatable else ":" + str(trigger_child_id or "manual"))
            )
            command_id = uuid5(NAMESPACE_URL, command_key)
            observed_at = self._now()
            observed_text = _iso(observed_at)
            payload = {
                "parent_turn_id": str(parent_turn_id),
                "parent_agent_id": str(latest.parent_agent_id),
                "wait_id": str(latest.wait_id),
                field: observed_text,
            }
            if trigger_child_id is not None:
                payload["trigger_child_agent_id"] = str(trigger_child_id)
            fingerprint = _fingerprint({
                "operation": field,
                "parent_turn_id": str(parent_turn_id),
                "wait_id": str(latest.wait_id),
                "trigger_child_agent_id": (
                    None if trigger_child_id is None else str(trigger_child_id)
                ),
            })
            receipt = _read_receipt(self._event_store, command_id, fingerprint)
            if receipt is not None:
                return self._latest_or_raise(parent_turn_id)
            event = _event(
                command_id,
                field,
                event_type,
                payload,
                occurred_at=observed_at,
                correlation_id=_correlation(command_id),
                turn_id=parent_turn_id,
            )
            try:
                self._event_store.append_batch(
                    (
                        StreamWrite(
                            wait_stream_id(parent_turn_id),
                            events[-1].stream_version if events else -1,
                            (event,),
                        ),
                    ),
                    idempotency_key=command_id,
                    request_fingerprint=fingerprint,
                )
            except WrongExpectedVersion:
                continue
            except IdempotencyConflict:
                return self._latest_or_raise(parent_turn_id)
            return self._latest_or_raise(parent_turn_id)
        raise AgentError("delegation_wait_stream_conflict")

    def _latest_or_raise(self, parent_turn_id: UUID) -> ParentWaitSet:
        latest = self.load_latest(parent_turn_id)
        if latest is None:
            raise AgentError("delegation_wait_missing")
        return latest

    @staticmethod
    def _registered_links(wait_events: tuple) -> set[tuple[str, str]]:
        links: set[tuple[str, str]] = set()
        for event in wait_events:
            if event.event_type != WAIT_REGISTERED:
                continue
            for item in event.payload.get("entries", ()):
                if isinstance(item, Mapping):
                    child_id = item.get("child_agent_id")
                    message_id = item.get("child_message_id")
                    if isinstance(child_id, str) and isinstance(message_id, str):
                        links.add((child_id, message_id))
        return links

    def _link_writes(
        self,
        *,
        entries: tuple[WaitEntry, ...],
        parent_turn_id: UUID,
        parent_agent_id: UUID,
        wait_id: UUID,
        command_id: UUID,
        observed_at: datetime,
        registered_links: set[tuple[str, str]],
    ) -> list[StreamWrite]:
        # A child may be waited on with several messages: every link event to
        # the same waiter stream must ride one StreamWrite (a batch may carry
        # each stream at most once) with that stream's exact head version.
        grouped: dict[StreamId, list] = {}
        heads: dict[StreamId, tuple] = {}
        versions: dict[StreamId, int] = {}
        for entry in entries:
            pair = (str(entry.child_agent_id), str(entry.child_message_id))
            if pair in registered_links:
                continue
            stream = waiter_stream_id(entry.child_agent_id)
            if stream not in heads:
                link_events = _read_all(self._event_store, stream)
                heads[stream] = link_events
                versions[stream] = (
                    link_events[-1].stream_version if link_events else -1
                )
            already_linked = False
            for event in heads[stream]:
                if event.event_type != WAITER_LINKED:
                    continue
                payload = event.payload
                if (
                    payload.get("parent_turn_id") == str(parent_turn_id)
                    and payload.get("child_message_id") == pair[1]
                ):
                    already_linked = True
                    break
            if already_linked:
                continue
            link_event = _event(
                command_id,
                "waiter-linked:" + pair[0] + ":" + pair[1],
                WAITER_LINKED,
                {
                    "child_agent_id": pair[0],
                    "child_message_id": pair[1],
                    "parent_turn_id": str(parent_turn_id),
                    "parent_agent_id": str(parent_agent_id),
                    "wait_id": str(wait_id),
                },
                occurred_at=observed_at,
                correlation_id=_correlation(command_id),
                turn_id=parent_turn_id,
            )
            grouped.setdefault(stream, []).append(link_event)
        return [
            StreamWrite(stream, versions[stream], tuple(events))
            for stream, events in grouped.items()
        ]


def persisted_message_times(
    event_store, agent_id: UUID,
) -> dict[UUID, datetime]:
    """Return each message's persisted delivery time from its mailbox stream.

    A ``message.delivered.v2`` event's ``delivered_at`` wins when present;
    otherwise the enqueue event's ``occurred_at`` is the delivery time.  These
    are durable facts, not wall-clock guesses made by the reader.
    """

    events = _read_all(event_store, StreamId("mailbox", agent_id))
    times: dict[UUID, datetime] = {}
    for event in events:
        payload = event.payload
        raw_id = payload.get("message_id")
        if not isinstance(raw_id, str):
            continue
        try:
            message_id = UUID(raw_id)
        except ValueError:
            continue
        if event.event_type == "message.enqueued.v1":
            times.setdefault(message_id, event.occurred_at)
        elif event.event_type == "message.delivered.v2":
            value = payload.get("delivered_at")
            if isinstance(value, str):
                try:
                    parsed = datetime.fromisoformat(value)
                except ValueError:
                    parsed = None
                if parsed is not None:
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    times[message_id] = parsed.astimezone(timezone.utc)
    return times


def persisted_message_positions(
    event_store, agent_id: UUID,
) -> dict[UUID, int]:
    """Return each mailbox message's enqueue ``global_position``.

    Positions are durable log order, so comparing them with a wait
    registration's position never depends on wall-clock resolution.
    """

    events = _read_all(event_store, StreamId("mailbox", agent_id))
    positions: dict[UUID, int] = {}
    for event in events:
        if event.event_type != "message.enqueued.v1":
            continue
        raw_id = event.payload.get("message_id")
        if not isinstance(raw_id, str):
            continue
        try:
            message_id = UUID(raw_id)
        except ValueError:
            continue
        positions.setdefault(message_id, event.global_position)
    return positions


def result_ready(control, parent_agent_id: UUID, child_agent_id: UUID) -> bool:
    """Whether the parent mailbox already holds this child's RESULT message."""

    for message in control.mailbox.load(parent_agent_id):
        if (
            message.kind is MessageKind.RESULT
            and message.from_agent_id == child_agent_id
        ):
            return True
    return False


__all__ = [
    "DelegationWaitRegistry",
    "ParentWaitSet",
    "WAIT_ADVANCE",
    "WAIT_READY",
    "WAIT_REGISTERED",
    "WAIT_RESUMED",
    "WAITER_LINKED",
    "WaitEntry",
    "persisted_message_positions",
    "persisted_message_times",
    "rebuild_wait_sets",
    "rebuild_waiter_links",
    "result_ready",
    "wait_stream_id",
    "waiter_stream_id",
]
