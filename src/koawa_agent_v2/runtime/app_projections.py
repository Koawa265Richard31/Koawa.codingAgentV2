"""P0 应用层：结果投影与 turn 结论的发布。

这些旁路事实都是 best-effort、可重启恢复的可观测性数据；它们从不重写已
完成的工具结果，也不重放工具。本模块与档位无关。
"""

from __future__ import annotations

from ..control.event_store import StreamId
from ..disclosure import DisclosureMode, DisclosureRecipient
from .app_base import _turn_document_from_state


class ProjectionCommands:
    """结果投影、结论持久化与可恢复的发布状态。"""

    def _turn_document_with_projections(self, turn_id) -> dict:
        document = _turn_document_from_state(
            self.assembled.runtime.get_turn(turn_id),
        )
        document["result_projections"] = self._durable_projection_status(turn_id)
        return document

    def _durable_projection_status(self, turn_id) -> dict:
        """Durable, restart-safe projection status (WP-D/R1 residual).

        Reads the projection stream and the run-execution facts instead of
        the process-local publication dict, so pending projections stay
        visible after a restart.  A reader-level failure is reported via
        ``scan_error``; it never silently reads as all-published.
        """

        try:
            from ..retrieval.projection import read_publication_status

            return read_publication_status(self.assembled.store, turn_id)
        except Exception as exc:
            return {
                "published": 0,
                "failed": 0,
                "pending": [],
                "scan_error": type(exc).__name__,
            }

    def _publish_result_projections(self, turn) -> dict:
        """Hardening WP-D/R1: publish metadata-only projections for the run's
        test-result facts at terminal.

        A publication failure never fails the turn, never rewrites the
        completed tool results, and never re-executes tools: the failing
        fact is registered durably as a pending projection
        (``result.projection-publication-failed.v1``) and every later fact
        still publishes.  The returned status is also stored on the app and
        merged into the turn outcome, so no projection gap can silently
        pass as complete.
        """

        status: dict = {
            "published": 0,
            "failed": 0,
            "pending": [],
            "scan_error": None,
            "untrusted": 0,
            "unverified": 0,
            "revoked": 0,
        }
        self._projection_publications[turn.turn_id] = status
        try:
            from ..retrieval.projection import (
                ResultProjectionStore,
                publish_test_fact,
                scan_test_results,
            )

            projection_store = ResultProjectionStore(self.assembled.store)
            scan = scan_test_results(self.assembled.store, turn.turn_id)
        except Exception as exc:
            # The scan itself failed: no fact is known, so nothing counts as
            # published or failed - scan_error keeps the gap observable.
            status["scan_error"] = type(exc).__name__
            return status
        status["untrusted"] = scan.untrusted
        status["unverified"] = scan.unverified
        # Closure-review gap fill: facts whose projection was REVOKED (or
        # scheduled to expire) are terminal read verdicts - never
        # re-published, never counted as pending work.
        revoked = _revoked_fact_keys(self.assembled.store, turn.turn_id)
        status["revoked"] = len(revoked)
        for fact in scan.facts:
            if (
                f"{fact['model_turn_id']}:{fact['call_id']}" in revoked
            ):
                continue
            fact["turn_id"] = str(turn.turn_id)
            turn_mode = turn.disclosure_mode
            if not isinstance(turn_mode, DisclosureMode):
                turn_mode = self.config.disclosure_mode
            turn_recipient = (
                turn.recipient
                if isinstance(turn.recipient, DisclosureRecipient)
                else self.config.disclosure_recipient
            )
            try:
                publish_test_fact(
                    self.assembled.store,
                    turn_id=turn.turn_id,
                    thread_id=turn.thread_id,
                    run_id=turn.current_run_id,
                    fact=fact,
                    disclosure_mode=turn_mode,
                    recipient=turn_recipient,
                )
                status["published"] += 1
            except Exception as exc:
                # error_code stays a class name: exception text can carry
                # paths or payloads and must not enter durable events.
                self._register_projection_failure(
                    turn,
                    projection_store=projection_store,
                    call_id=fact.get("call_id"),
                    body_ref={
                        "stream": "run-execution",
                        "turn_id": str(turn.turn_id),
                        "model_turn_id": fact.get("model_turn_id"),
                        "source_content_sha256": fact.get("source_content_sha256"),
                    },
                    error_code=type(exc).__name__,
                    status=status,
                )
        return status

    def _register_projection_failure(
        self,
        turn,
        *,
        projection_store,
        call_id,
        body_ref,
        error_code: str,
        status: dict,
    ) -> None:
        status["failed"] += 1
        status["pending"].append({"call_id": call_id, "error_code": error_code})
        if projection_store is None:
            return
        try:
            projection_store.register_publication_failure(
                turn_id=turn.turn_id,
                thread_id=turn.thread_id,
                run_id=turn.current_run_id,
                call_id=call_id,
                body_ref=body_ref,
                error_code=error_code,
            )
        except Exception as registration_error:
            # The durable marker itself failed (e.g. store-level outage):
            # keep the in-memory + outcome exposure truthful rather than
            # masking the original failure.
            status["pending"][-1]["registration_error"] = (
                type(registration_error).__name__
            )

    def _record_turn_conclusion(self, turn) -> None:
        """Audit F13: persist a TurnConclusion for every terminal Turn.

        Best-effort and gated on memory.conclusions_enabled: a conclusion is
        an enhancement for later sessions (the SessionHistory conclusion
        block), never a turn-terminal side effect.  Non-terminal Turns
        (waiting/approval) are rejected by build() and simply skipped.
        """
        if not self.config.memory.conclusions_enabled:
            return
        try:
            from .turn_conclusion import TurnConclusionStore

            turn_mode = turn.disclosure_mode
            if not isinstance(turn_mode, DisclosureMode):
                turn_mode = self.config.disclosure_mode
            turn_recipient = (
                turn.recipient
                if isinstance(turn.recipient, DisclosureRecipient)
                else self.config.disclosure_recipient
            )
            store = TurnConclusionStore(
                self.assembled.store,
                self.assembled.runtime,
                disclosure_mode=turn_mode,
                recipient=turn_recipient,
            )
            conclusion = store.build(turn.turn_id)
            store.persist(conclusion)
        except Exception:
            return


def _revoked_fact_keys(store, turn_id) -> set[str]:
    """Fact identities carrying a revocation/expiry verdict (gap fill)."""

    from ..retrieval.projection import (
        PROJECTION_EXPIRED_EVENT,
        PROJECTION_REVOKED_EVENT,
    )

    keys: set[str] = set()
    cursor = -1
    while True:
        page = store.read_stream(
            StreamId("result-projection", turn_id),
            after_version=cursor,
            limit=500,
        )
        if not page:
            return keys
        for event in page:
            if event.event_type in (
                PROJECTION_REVOKED_EVENT,
                PROJECTION_EXPIRED_EVENT,
            ):
                payload = dict(event.payload)
                keys.add(
                    str(payload.get("model_turn_id"))
                    + ":"
                    + str(payload.get("call_id"))
                )
        cursor = page[-1].stream_version
        if len(page) < 500:
            return keys
